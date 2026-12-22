// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
// image_pull_progress — where an image pull is, read from the engine's own
// output.
//
// `docker pull` / `podman pull` with no terminal print one line per layer
// event. Reading them turns a static "Pulling image" (minutes, for a
// multi-GB image) into a count of layers and the engine's latest line.
// Layers are counted, not megabytes: without a terminal neither engine
// prints byte counts.
//
// What each engine prints (no terminal):
//
//   docker (stdout)                         podman (stderr)
//   1.27-alpine: Pulling from library/nginx Trying to pull docker.io/…
//   39c2ddfd6010: Pulling fs layer          Getting image source signatures
//   d7e507024086: Pulling fs layer          Copying blob sha256:39c2ddfd60…
//   d7e507024086: Download complete         Copying blob sha256:d7e5070240…
//   2a84448aca9c: Download complete         Copying config sha256:…
//   d7e507024086: Pull complete             Writing manifest to image destination
//   Digest: sha256:…
//
// Docker lists every layer before the first one completes, so its count has
// a total. Podman announces a blob when its copy STARTS (and, when it draws
// progress, when it is done), a few at a time, so it has a count and no
// total. Docker also prints `Download complete` for blobs that are not
// layers (the image config, the manifest): an id is a layer only once the
// engine has called it one.
//
// Everything here is pure; `container_runtime::bounded_authed_pull_reporting`
// feeds it the lines.

use std::collections::HashSet;

/// Longest layer line a report carries (characters).
const LINE_CHARS: usize = 70;
/// Length of a layer id as shown (the engines' short form).
const SHORT_ID_CHARS: usize = 12;

/// One pull progress report in the launcher's two-line shape: `line1` is
/// the step with its layer count, `line2` the engine's latest layer line,
/// `done` / `total` the layers finished of the layers the engine listed
/// (both `None` when the engine gives no total). Never carries elapsed
/// time — the display computes it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PullProgress {
    pub line1: String,
    pub line2: Option<String>,
    pub done: Option<u64>,
    pub total: Option<u64>,
}

/// What a layer line says about its layer.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum LayerState {
    /// The engine named it as a layer of the image (docker `Pulling fs
    /// layer` / `Waiting`; podman: its copy started).
    Listed,
    /// Something is happening to it (downloading, verifying, extracting).
    /// Says nothing about whether the id is a layer.
    Working,
    /// It is in the local store (pulled, or already there).
    Done,
}

/// Which engine's form a line has: it decides whether the count has a total.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PullStyle {
    Docker,
    Podman,
}

/// One line of pull output that is about a layer.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LayerLine {
    /// The layer's short id (12 hex characters).
    pub id: String,
    pub state: LayerState,
    pub style: PullStyle,
    /// The line as shown on line 2: progress bars removed, cut to length.
    pub text: String,
}

fn is_hex(text: &str) -> bool {
    !text.is_empty() && text.chars().all(|c| c.is_ascii_hexdigit())
}

/// Collapse whitespace, drop a drawn progress bar (`[=====>    ]`), cut to
/// [`LINE_CHARS`].
fn tidy(text: &str) -> String {
    let mut out = String::new();
    let mut in_bar = false;
    for c in text.chars() {
        match c {
            '[' => in_bar = true,
            ']' if in_bar => in_bar = false,
            _ if in_bar => {}
            _ => out.push(c),
        }
    }
    let out = out.split_whitespace().collect::<Vec<_>>().join(" ");
    if out.chars().count() <= LINE_CHARS {
        out
    } else {
        let cut: String = out.chars().take(LINE_CHARS).collect();
        format!("{cut}…")
    }
}

/// Docker: `<short id>: <status>`.
fn docker_layer_line(line: &str) -> Option<LayerLine> {
    let (id, status) = line.split_once(": ")?;
    let id = id.trim();
    if id.len() < 8 || id.len() > 64 || !is_hex(id) {
        return None;
    }
    let status = status.trim();
    let state = if status == "Pulling fs layer" || status == "Waiting" {
        LayerState::Listed
    } else if status == "Pull complete" || status == "Already exists" {
        LayerState::Done
    } else if [
        "Downloading",
        "Extracting",
        "Verifying Checksum",
        "Download complete",
    ]
    .iter()
    .any(|known| status.starts_with(known))
    {
        LayerState::Working
    } else {
        // `<tag>: Pulling from <repo>` with an all-hex tag, or a status this
        // parser does not know: not counted, not shown.
        return None;
    };
    Some(LayerLine {
        id: id.chars().take(SHORT_ID_CHARS).collect(),
        state,
        style: PullStyle::Docker,
        text: tidy(&format!("{id}: {status}")),
    })
}

/// Podman: `Copying blob <digest or short id> [progress | done | skipped: already exists]`.
fn podman_layer_line(line: &str) -> Option<LayerLine> {
    let rest = line.strip_prefix("Copying blob ")?.trim();
    let (digest, after) = match rest.split_once(char::is_whitespace) {
        Some((digest, after)) => (digest, after.trim()),
        None => (rest, ""),
    };
    let digest = digest.strip_prefix("sha256:").unwrap_or(digest);
    if digest.len() < 8 || !is_hex(digest) {
        return None;
    }
    let id: String = digest.chars().take(SHORT_ID_CHARS).collect();
    let after = tidy(after);
    let state = if after.starts_with("done") || after.starts_with("skipped") {
        LayerState::Done
    } else {
        LayerState::Listed
    };
    // `done   |` keeps a trailing column separator when progress is drawn.
    let after = after.trim_end_matches('|').trim();
    Some(LayerLine {
        text: tidy(&format!("Copying blob {id} {after}")),
        id,
        state,
        style: PullStyle::Podman,
    })
}

/// What one line of `docker pull` / `podman pull` output says about a
/// layer, or `None` for every other line (the header, the digest, the
/// config blob, signatures). Pure.
pub fn pull_layer_line(line: &str) -> Option<LayerLine> {
    // A carriage return redraws the line: the last redraw is the state.
    let line = line
        .rsplit('\r')
        .map(str::trim)
        .find(|part| !part.is_empty())?;
    podman_layer_line(line).or_else(|| docker_layer_line(line))
}

fn layers(count: usize) -> &'static str {
    if count == 1 {
        "layer"
    } else {
        "layers"
    }
}

/// Follows one pull: feed it every output line, it answers with a report
/// each time the picture changes.
#[derive(Debug, Default)]
pub struct PullTracker {
    /// Ids the engine has called layers.
    listed: HashSet<String>,
    /// Layers in the local store.
    done: HashSet<String>,
    /// True once a docker-form line was read (its count has a total).
    docker: bool,
    last: Option<PullProgress>,
}

impl PullTracker {
    pub fn new() -> Self {
        Self::default()
    }

    /// Take one line of output. `Some(report)` when it is a layer line and
    /// the report differs from the previous one.
    pub fn observe(&mut self, line: &str) -> Option<PullProgress> {
        let layer = pull_layer_line(line)?;
        if layer.style == PullStyle::Docker {
            self.docker = true;
        }
        match layer.state {
            LayerState::Listed => {
                self.listed.insert(layer.id.clone());
            }
            LayerState::Done => {
                self.listed.insert(layer.id.clone());
                self.done.insert(layer.id.clone());
            }
            LayerState::Working => {}
        }
        let report = self.report(&layer.text);
        if self.last.as_ref() == Some(&report) {
            return None;
        }
        self.last = Some(report.clone());
        Some(report)
    }

    /// The report for the current counts with `text` on line 2.
    ///
    /// Docker: `Pulling image - 7/12 layers`, with `7/12` as the bar (it
    /// lists every layer before the first completes). Podman: `Pulling
    /// image - 3 layers done`, or `- 5 layers started` while none is known
    /// to be done; no total, so no bar.
    fn report(&self, text: &str) -> PullProgress {
        let (listed, done) = (self.listed.len(), self.done.len());
        let line2 = Some(text.to_string());
        if listed == 0 {
            return PullProgress {
                line1: "Pulling image".to_string(),
                line2,
                done: None,
                total: None,
            };
        }
        if self.docker {
            return PullProgress {
                line1: format!("Pulling image - {done}/{listed} {}", layers(listed)),
                line2,
                done: Some(done as u64),
                total: Some(listed as u64),
            };
        }
        let line1 = if done > 0 {
            format!("Pulling image - {done} {} done", layers(done))
        } else {
            format!("Pulling image - {listed} {} started", layers(listed))
        };
        PullProgress {
            line1,
            line2,
            done: Some(if done > 0 { done } else { listed } as u64),
            total: None,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// `docker pull nginx:1.27-alpine` with stdout piped, Docker 29.1.3
    /// (containerd image store), captured 2026-12-22. Nine ids appear, seven
    /// are layers: `2a84448aca9c` and `9261b9aff737` only ever say
    /// `Download complete`.
    const DOCKER_PULL: &str = "\
1.27-alpine: Pulling from library/nginx
39c2ddfd6010: Pulling fs layer
d7e507024086: Pulling fs layer
b464cfdf2a63: Pulling fs layer
197eb75867ef: Pulling fs layer
81bd8ed7ec67: Pulling fs layer
34a64644b756: Pulling fs layer
61ca4f733c80: Pulling fs layer
d7e507024086: Download complete
197eb75867ef: Download complete
b464cfdf2a63: Download complete
81bd8ed7ec67: Download complete
34a64644b756: Download complete
2a84448aca9c: Download complete
61ca4f733c80: Download complete
9261b9aff737: Download complete
b464cfdf2a63: Pull complete
61ca4f733c80: Pull complete
d7e507024086: Pull complete
81bd8ed7ec67: Pull complete
197eb75867ef: Pull complete
39c2ddfd6010: Download complete
34a64644b756: Pull complete
39c2ddfd6010: Pull complete
Digest: sha256:65645c7bb6a0661892a8b03b89d0743208a18dd2f3f17a54ef4b76fb8e2f2a10
Status: Downloaded newer image for nginx:1.27-alpine
docker.io/library/nginx:1.27-alpine
";

    /// `podman pull` with stderr piped. NOT captured from a run (no podman
    /// on the machine this was written on): the line FORMAT is the one
    /// containers/image prints without a terminal — one `Copying blob
    /// sha256:<digest>` when a blob's copy starts, no drawn progress — and
    /// the digests are made up.
    const PODMAN_PULL: &str = "\
Trying to pull docker.io/library/nginx:1.27-alpine...
Getting image source signatures
Copying blob sha256:39c2ddfd6010082a4a646e7ca44e95aca9bf3eaebc00f17f7ccc2954004f2a7d
Copying blob sha256:d7e5070240863957ebb0b5a44a5729963c3462666baa2947d00628cb5f2d5773
Copying blob sha256:b464cfdf2a6319875aeb27359ec549790ce14d8214fcb16ef915e4530e5ed235
Copying config sha256:6769dc3a703c719c1d2756bda113659be28ae16cf0da58dd5fd823d6b9a050ea
Writing manifest to image destination
Storing signatures
";

    /// `podman pull` in a terminal (same caveat: the format, not a
    /// capture): each blob's line is redrawn in place and ends `done`, or
    /// `skipped: already exists`.
    const PODMAN_PULL_DRAWN: &str = "\
Copying blob 39c2ddfd6010 [=====>------------------------] 12.0MiB / 50.0MiB
Copying blob 39c2ddfd6010 done   | \n\
Copying blob d7e507024086 skipped: already exists  \n\
Copying config 6769dc3a70 done   | \n";

    fn run(output: &str) -> Vec<PullProgress> {
        let mut tracker = PullTracker::new();
        output
            .lines()
            .filter_map(|line| tracker.observe(line))
            .collect()
    }

    #[test]
    fn docker_layer_lines_are_read_and_other_lines_ignored() {
        let listed = pull_layer_line("39c2ddfd6010: Pulling fs layer").expect("a layer line");
        assert_eq!(listed.id, "39c2ddfd6010");
        assert_eq!(listed.state, LayerState::Listed);
        assert_eq!(listed.style, PullStyle::Docker);
        assert_eq!(listed.text, "39c2ddfd6010: Pulling fs layer");
        assert_eq!(
            pull_layer_line("39c2ddfd6010: Pull complete")
                .unwrap()
                .state,
            LayerState::Done
        );
        assert_eq!(
            pull_layer_line("39c2ddfd6010: Already exists")
                .unwrap()
                .state,
            LayerState::Done
        );
        assert_eq!(
            pull_layer_line("2a84448aca9c: Download complete")
                .unwrap()
                .state,
            LayerState::Working
        );
        for other in [
            "1.27-alpine: Pulling from library/nginx",
            "Digest: sha256:65645c7bb6a0661892a8b03b89d0743208a18dd2f3f17a54ef4b76fb8e2f2a10",
            "Status: Downloaded newer image for nginx:1.27-alpine",
            "docker.io/library/nginx:1.27-alpine",
            // An all-hex tag is still the header, not a layer.
            "deadbeef1234: Pulling from library/nginx",
            "",
        ] {
            assert_eq!(pull_layer_line(other), None, "{other:?}");
        }
    }

    #[test]
    fn docker_progress_text_keeps_the_bytes_and_drops_the_drawn_bar() {
        // The terminal form (not printed without one): bytes are shown on
        // line 2 when the engine gives them, never counted.
        let line =
            pull_layer_line("39c2ddfd6010: Downloading [=========>            ]  12.3MB/50.1MB")
                .expect("a layer line");
        assert_eq!(line.state, LayerState::Working);
        assert_eq!(line.text, "39c2ddfd6010: Downloading 12.3MB/50.1MB");
    }

    #[test]
    fn a_real_docker_pull_counts_seven_layers_and_ends_complete() {
        let reports = run(DOCKER_PULL);
        // The seven layers are listed before anything completes.
        assert_eq!(reports[6].line1, "Pulling image - 0/7 layers");
        assert_eq!((reports[6].done, reports[6].total), (Some(0), Some(7)));
        // The two blobs that only say "Download complete" are not layers:
        // the total never becomes 9.
        assert!(reports.iter().all(|r| r.total.unwrap_or(0) <= 7));
        let last = reports.last().expect("reports");
        assert_eq!(last.line1, "Pulling image - 7/7 layers");
        assert_eq!(last.line2.as_deref(), Some("39c2ddfd6010: Pull complete"));
        assert_eq!((last.done, last.total), (Some(7), Some(7)));
        // The count on line 1 never goes back.
        let done: Vec<u64> = reports.iter().filter_map(|r| r.done).collect();
        assert!(done.windows(2).all(|w| w[0] <= w[1]), "{done:?}");
    }

    #[test]
    fn the_latest_docker_line_is_line_two_even_when_the_count_stays() {
        let mut tracker = PullTracker::new();
        tracker.observe("39c2ddfd6010: Pulling fs layer");
        let report = tracker
            .observe("39c2ddfd6010: Download complete")
            .expect("line 2 changed");
        assert_eq!(report.line1, "Pulling image - 0/1 layer");
        assert_eq!(
            report.line2.as_deref(),
            Some("39c2ddfd6010: Download complete")
        );
        // The same line again changes nothing: no report.
        assert_eq!(tracker.observe("39c2ddfd6010: Download complete"), None);
    }

    #[test]
    fn a_podman_pull_counts_started_layers_and_claims_no_total() {
        let reports = run(PODMAN_PULL);
        assert_eq!(reports.len(), 3, "one per blob; config and notes ignored");
        assert_eq!(reports[0].line1, "Pulling image - 1 layer started");
        assert_eq!(
            reports[0].line2.as_deref(),
            Some("Copying blob 39c2ddfd6010")
        );
        let last = reports.last().unwrap();
        assert_eq!(last.line1, "Pulling image - 3 layers started");
        assert_eq!(last.line2.as_deref(), Some("Copying blob b464cfdf2a63"));
        assert!(
            reports.iter().all(|r| r.total.is_none()),
            "podman never lists the layers up front: no total, no bar"
        );
    }

    #[test]
    fn podman_done_lines_count_finished_layers() {
        let reports = run(PODMAN_PULL_DRAWN);
        assert_eq!(reports[0].line1, "Pulling image - 1 layer started");
        assert_eq!(
            reports[0].line2.as_deref(),
            Some("Copying blob 39c2ddfd6010 12.0MiB / 50.0MiB")
        );
        assert_eq!(reports[1].line1, "Pulling image - 1 layer done");
        assert_eq!(
            reports[1].line2.as_deref(),
            Some("Copying blob 39c2ddfd6010 done")
        );
        let last = reports.last().unwrap();
        assert_eq!(last.line1, "Pulling image - 2 layers done");
        assert_eq!(
            last.line2.as_deref(),
            Some("Copying blob d7e507024086 skipped: already exists")
        );
        assert_eq!((last.done, last.total), (Some(2), None));
    }

    #[test]
    fn a_redrawn_line_is_read_from_its_last_redraw() {
        let line = pull_layer_line(
            "Copying blob 39c2ddfd6010 [>---] 1.0MiB / 50.0MiB\rCopying blob 39c2ddfd6010 done   | \r",
        )
        .expect("a layer line");
        assert_eq!(line.state, LayerState::Done);
    }

    #[test]
    fn a_report_never_carries_elapsed_time() {
        for report in run(DOCKER_PULL).into_iter().chain(run(PODMAN_PULL)) {
            let text = format!("{} {}", report.line1, report.line2.unwrap_or_default());
            assert!(!text.contains(" min"), "{text}");
            assert!(!text.contains(" s "), "{text}");
        }
    }
}
