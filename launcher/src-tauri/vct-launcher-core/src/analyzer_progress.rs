// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//
//! The ONE reader of `analyze_code_graph.py --json-progress`.
//!
//! The analyzer prints, on stdout, one JSON object per file it is about to
//! analyse, one when the cross-reference pass starts, and a last one with
//! `"final": true`; its human-readable lines (statistics, `PRUNE_FAILURES=`,
//! `CODEGRAPH_PROVENANCE …`) are printed on the same stream in between.
//!
//! Three launcher paths read that stream — the code-graph build
//! (`commands::codegraph`), Re-analyze (`commands::codegraph_reanalyze`) and
//! the extra-folder sync (`commands::project_codegraph_extras`). They all
//! classify a line HERE ([`parse_line`]); the build also folds the progress
//! lines into the two-line display HERE ([`WalkProgress`]), and a detached
//! walk's progress, which reaches the launcher through the hub's
//! `code_graph_builds` row instead of a pipe, is rendered by the same
//! [`WalkProgress`] so the two cannot read differently.
//!
//! Pure except [`pump_stdout`], which only reads the stream it is given, and
//! [`run_streaming`], which runs the analyzer command it is handed.

use crate::activity::tray_view::thousands;

/// `phase` of the line the analyzer emits when every file is done and the
/// cross-reference pass starts.
// must match templates/scripts/analyze_code_graph.py (JSON_PROGRESS_PHASE_XREF)
pub const PHASE_CROSS_REFERENCES: &str = "cross-references";

/// One progress line. `seen` / `total` are the analyzer's own file counters
/// (files finished / files dispatched this walk); an analyzer that predates
/// them sends only the `progress` fraction, and then there is no total.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct AnalyzerProgress {
    /// Fraction in `[0, 1]` (clamped here; the analyzer bounds it too).
    pub progress: f64,
    /// `"Analyzing src/foo.py"`, `"Linking cross-references"`, …
    pub message: String,
    /// Root-relative POSIX path of the file about to be analysed; empty on a
    /// line that is not about a file.
    pub file: String,
    /// Canonical language id of that file (`"python"`, `"typescript"`, …).
    pub lang: String,
    pub seen: Option<u64>,
    pub total: Option<u64>,
    /// A stage that is not a file ([`PHASE_CROSS_REFERENCES`]).
    pub phase: Option<String>,
}

/// What one stdout line of the analyzer is.
#[derive(Debug, Clone, PartialEq)]
pub enum AnalyzerLine {
    Progress(AnalyzerProgress),
    /// The `{"final": true, …}` report, whole: each caller deserialises the
    /// fields it needs.
    Final(serde_json::Value),
    /// A human-readable line (or anything that is not one of the two above).
    Other,
}

/// Classify one stdout line. A JSON object with `"final": true` is the final
/// report; one with a `progress` key is a progress line; everything else —
/// non-JSON text, a JSON array, an object with neither key — is [`AnalyzerLine::Other`].
pub fn parse_line(line: &str) -> AnalyzerLine {
    let trimmed = line.trim();
    if !trimmed.starts_with('{') {
        return AnalyzerLine::Other;
    }
    let value: serde_json::Value = match serde_json::from_str(trimmed) {
        Ok(v) => v,
        Err(_) => return AnalyzerLine::Other,
    };
    let Some(obj) = value.as_object() else {
        return AnalyzerLine::Other;
    };
    if obj.get("final").and_then(|v| v.as_bool()) == Some(true) {
        return AnalyzerLine::Final(value);
    }
    if !obj.contains_key("progress") {
        return AnalyzerLine::Other;
    }
    let text = |key: &str| {
        obj.get(key)
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string()
    };
    let total = obj.get("total").and_then(|v| v.as_u64()).filter(|t| *t > 0);
    // A counter without its total is not a counter the display can use, and
    // a `seen` past the total is clamped (a bar never overshoots).
    let seen = match total {
        Some(t) => obj.get("seen").and_then(|v| v.as_u64()).map(|s| s.min(t)),
        None => None,
    };
    let progress = obj.get("progress").and_then(|v| v.as_f64()).unwrap_or(0.0);
    AnalyzerLine::Progress(AnalyzerProgress {
        progress: if progress.is_finite() {
            progress.clamp(0.0, 1.0)
        } else {
            0.0
        },
        message: text("message"),
        file: text("file"),
        lang: text("lang"),
        seen,
        total: seen.and(total),
        phase: obj
            .get("phase")
            .and_then(|v| v.as_str())
            .map(str::trim)
            .filter(|p| !p.is_empty())
            .map(str::to_string),
    })
}

/// Where a code-graph walk is, folded from its progress lines — and the two
/// lines the launcher shows for it.
///
/// - line 1 (the step): `Code graph: 1,120 / 3,310 files`, with the counter
///   as a bar because the total is the analyzer's own;
/// - line 2 (live): `Analyzing src/commands/codegraph.rs`.
///
/// Never carries elapsed time (the display adds it) and never a total the
/// analyzer did not send.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct WalkProgress {
    pub seen: Option<u64>,
    pub total: Option<u64>,
    /// Fraction of an analyzer that sends no counters (text only, no bar).
    pub fraction: Option<f64>,
    pub file: Option<String>,
    pub lang: Option<String>,
    pub phase: Option<String>,
    pub message: Option<String>,
}

fn non_empty(s: &str) -> Option<String> {
    let t = s.trim();
    (!t.is_empty()).then(|| t.to_string())
}

impl WalkProgress {
    /// A walk known only by its counters (what the hub's row stores for a
    /// detached walk). `total == 0` means "no total".
    pub fn from_counters(seen: u64, total: u64, current: Option<&str>) -> Self {
        let mut me = Self::default();
        if total > 0 {
            me.seen = Some(seen.min(total));
            me.total = Some(total);
        }
        me.message = current.and_then(non_empty);
        me
    }

    /// Fold one progress line in.
    pub fn apply(&mut self, p: &AnalyzerProgress) {
        if let Some(phase) = &p.phase {
            // A stage after the files: every dispatched file is done.
            self.phase = Some(phase.clone());
            self.file = None;
            self.lang = None;
            if let Some(total) = self.total {
                self.seen = Some(total);
            }
        } else if !p.file.is_empty() {
            self.phase = None;
            self.file = Some(p.file.clone());
            self.lang = non_empty(&p.lang);
            match (p.seen, p.total) {
                (Some(seen), Some(total)) => {
                    self.seen = Some(seen);
                    self.total = Some(total);
                    self.fraction = None;
                }
                _ => {
                    self.seen = None;
                    self.total = None;
                    self.fraction = Some(p.progress);
                }
            }
        }
        if let Some(message) = non_empty(&p.message) {
            self.message = Some(message);
        }
    }

    /// The build's live phase: the stage after the files when there is one,
    /// else the language of the file being analysed (`"python"`, …).
    pub fn current_phase(&self) -> Option<&str> {
        self.phase.as_deref().or(self.lang.as_deref())
    }

    /// `(seen, total)` when the analyzer sent a real total.
    pub fn counter(&self) -> Option<(u64, u64)> {
        match (self.seen, self.total) {
            (Some(seen), Some(total)) if total > 0 => Some((seen, total)),
            _ => None,
        }
    }

    /// Line 1 — the step.
    pub fn line1(&self) -> String {
        if self.phase.as_deref() == Some(PHASE_CROSS_REFERENCES) {
            return match self.counter() {
                Some((_, total)) => format!(
                    "Code graph: linking cross-references ({} files)",
                    thousands(total)
                ),
                None => "Code graph: linking cross-references".to_string(),
            };
        }
        if let Some(phase) = &self.phase {
            return format!("Code graph: {phase}");
        }
        if let Some((seen, total)) = self.counter() {
            return format!(
                "Code graph: {} / {} files",
                thousands(seen),
                thousands(total)
            );
        }
        match self.fraction {
            Some(f) => format!(
                "Code graph: analysing files ({}%)",
                (f * 100.0).floor() as u64
            ),
            None => "Code graph: analysing files".to_string(),
        }
    }

    /// Line 2 — what the analyzer is doing now, in its own words.
    pub fn line2(&self) -> Option<String> {
        self.message.clone()
    }

    /// The same report for the activity registry: a bar only with a real total.
    pub fn to_activity(&self) -> crate::activity::Progress {
        let mut report = crate::activity::Progress::step(self.line1());
        if let Some(line2) = self.line2() {
            report = report.detail(line2);
        }
        match self.counter() {
            // The cross-reference stage has no counter of its own.
            Some((seen, total)) if self.phase.is_none() => report.of(seen, total),
            _ => report,
        }
    }
}

/// What [`pump_stdout`] kept of the stream.
#[derive(Debug, Default)]
pub struct PumpedStdout {
    /// Every line that is NOT a progress line or the final report, in order,
    /// newline-terminated: the human-readable output the end-of-run parsers
    /// (`Files analyzed:`, `PRUNE_FAILURES=`, `CODEGRAPH_PROVENANCE`) and the
    /// log tail read. The JSON lines are left out on purpose — a file path in
    /// one of them must never be mistaken for one of those markers, and
    /// thousands of them would push the real output out of the log tail.
    pub kept: String,
    pub final_report: Option<serde_json::Value>,
}

/// Read the analyzer's stdout to EOF, handing each progress line to
/// `on_progress` as it arrives.
///
/// Bytes are split on `\n` and decoded lossily, so output that is not valid
/// UTF-8 (a Windows path in a warning) cannot stop the read — a reader that
/// stops while the child still writes would leave the child blocked on a
/// full pipe. Run it concurrently with a stderr drain for the same reason.
pub async fn pump_stdout<R>(
    stdout: R,
    mut on_progress: impl FnMut(&AnalyzerProgress),
) -> PumpedStdout
where
    R: tokio::io::AsyncRead + Unpin,
{
    use tokio::io::AsyncBufReadExt as _;
    let mut reader = tokio::io::BufReader::new(stdout);
    let mut out = PumpedStdout::default();
    let mut buf: Vec<u8> = Vec::new();
    loop {
        buf.clear();
        match reader.read_until(b'\n', &mut buf).await {
            Ok(0) | Err(_) => break,
            Ok(_) => {}
        }
        let text = String::from_utf8_lossy(&buf);
        let line = text.trim_end_matches(['\n', '\r']);
        match parse_line(line) {
            AnalyzerLine::Progress(p) => on_progress(&p),
            AnalyzerLine::Final(v) => out.final_report = Some(v),
            AnalyzerLine::Other => {
                out.kept.push_str(line);
                out.kept.push('\n');
            }
        }
    }
    out
}

/// What a finished analyzer run left, in the shape the build task's
/// end-of-run code already reads.
pub struct AnalyzerRun {
    pub status: std::process::ExitStatus,
    /// The human-readable stdout (the JSON progress lines are not in it —
    /// see `PumpedStdout::kept`).
    pub stdout: String,
    /// The whole stderr, as `.output()` returned it.
    pub stderr: String,
}

/// Spawn `cmd` (the analyzer, already given [`JSON_PROGRESS_FLAG`]) and wait
/// for it with NO deadline, exactly as the `.output()` it replaces did.
/// `on_progress` gets the folded [`WalkProgress`] after every progress line.
///
/// stdout is read line by line and stderr drained to its end CONCURRENTLY
/// (`tokio::join!`), then the child is reaped: a pipe nobody reads fills its
/// kernel buffer and blocks the analyzer on `write` forever.
pub async fn run_streaming(
    mut cmd: tokio::process::Command,
    mut on_progress: impl FnMut(&WalkProgress),
) -> std::io::Result<AnalyzerRun> {
    use tokio::io::AsyncReadExt as _;

    cmd.stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped());
    let mut child = cmd.spawn()?;
    let stdout = child.stdout.take();
    let stderr = child.stderr.take();

    let mut walk = WalkProgress::default();
    let read_stdout = async {
        match stdout {
            Some(stream) => {
                pump_stdout(stream, |line| {
                    walk.apply(line);
                    on_progress(&walk);
                })
                .await
                .kept
            }
            None => String::new(),
        }
    };
    let read_stderr = async {
        let mut bytes = Vec::new();
        if let Some(mut stream) = stderr {
            // An error mid-stream keeps what was read; the wait below still
            // reaps the child.
            let _ = stream.read_to_end(&mut bytes).await;
        }
        String::from_utf8_lossy(&bytes).into_owned()
    };
    let (stdout, stderr) = tokio::join!(read_stdout, read_stderr);
    let status = child.wait().await?;
    Ok(AnalyzerRun {
        status,
        stdout,
        stderr,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn progress(line: &str) -> AnalyzerProgress {
        match parse_line(line) {
            AnalyzerLine::Progress(p) => p,
            other => panic!("not a progress line: {other:?}"),
        }
    }

    #[test]
    fn a_per_file_line_carries_the_analyzers_counters() {
        let p = progress(
            r#"{"progress": 0.25, "message": "Analyzing a/b.py", "file": "a/b.py", "lang": "python", "seen": 5, "total": 20}"#,
        );
        assert_eq!(p.seen, Some(5));
        assert_eq!(p.total, Some(20));
        assert_eq!(p.file, "a/b.py");
        assert_eq!(p.lang, "python");
        assert_eq!(p.phase, None);
        assert!((p.progress - 0.25).abs() < 1e-9);
    }

    #[test]
    fn an_older_analyzers_line_has_no_total() {
        let p = progress(
            r#"{"progress": 0.42, "message": "Analyzing x.go", "file": "x.go", "lang": "go"}"#,
        );
        assert_eq!((p.seen, p.total), (None, None));
        // A total of 0, or a counter without its total, is no counter either.
        let p = progress(r#"{"progress": 0, "seen": 3, "total": 0}"#);
        assert_eq!((p.seen, p.total), (None, None));
        let p = progress(r#"{"progress": 0, "seen": 3}"#);
        assert_eq!((p.seen, p.total), (None, None));
        let p = progress(r#"{"progress": 0, "total": 9}"#);
        assert_eq!((p.seen, p.total), (None, None));
    }

    #[test]
    fn out_of_range_values_are_clamped() {
        let p = progress(r#"{"progress": 7.5, "seen": 99, "total": 10}"#);
        assert_eq!(p.progress, 1.0);
        assert_eq!((p.seen, p.total), (Some(10), Some(10)));
        assert_eq!(progress(r#"{"progress": -1}"#).progress, 0.0);
    }

    #[test]
    fn the_final_report_and_everything_else_are_told_apart() {
        match parse_line(r#"{"final": true, "files_analyzed": 12}"#) {
            AnalyzerLine::Final(v) => assert_eq!(v["files_analyzed"], 12),
            other => panic!("{other:?}"),
        }
        for other in [
            "",
            "   Files analyzed: 12",
            "PRUNE_FAILURES=0",
            "CODEGRAPH_PROVENANCE model=m dim=1 rev=2 commit=none",
            "{not json",
            "[1, 2]",
            r#"{"final": false}"#,
            r#"{"something": "else"}"#,
        ] {
            assert_eq!(parse_line(other), AnalyzerLine::Other, "{other}");
        }
    }

    #[test]
    fn the_two_lines_show_the_real_counter_and_the_analyzers_own_words() {
        let mut w = WalkProgress::default();
        assert_eq!(w.line1(), "Code graph: analysing files");
        assert_eq!(w.to_activity().total, None);

        w.apply(&progress(
            r#"{"progress": 0.338, "message": "Analyzing src/commands/codegraph.rs", "file": "src/commands/codegraph.rs", "lang": "rust", "seen": 1120, "total": 3310}"#,
        ));
        assert_eq!(w.line1(), "Code graph: 1,120 / 3,310 files");
        assert_eq!(
            w.line2().as_deref(),
            Some("Analyzing src/commands/codegraph.rs")
        );
        assert_eq!(w.current_phase(), Some("rust"));
        let a = w.to_activity();
        assert_eq!((a.done, a.total), (Some(1120), Some(3310)));
        assert_eq!(a.line1.as_deref(), Some("Code graph: 1,120 / 3,310 files"));
        // Never elapsed time in the text: the display computes it.
        assert!(!a.line2.unwrap().contains("min"));
    }

    #[test]
    fn an_analyzer_without_counters_gets_text_and_no_bar() {
        let mut w = WalkProgress::default();
        w.apply(&progress(
            r#"{"progress": 0.349, "message": "Analyzing x.go", "file": "x.go", "lang": "go"}"#,
        ));
        assert_eq!(w.line1(), "Code graph: analysing files (34%)");
        assert_eq!(w.counter(), None);
        let a = w.to_activity();
        assert_eq!((a.done, a.total), (None, None));
    }

    #[test]
    fn the_cross_reference_stage_replaces_the_file_and_draws_no_bar() {
        let mut w = WalkProgress::default();
        w.apply(&progress(
            r#"{"progress": 0.9, "message": "Analyzing z.py", "file": "z.py", "lang": "python", "seen": 9, "total": 10}"#,
        ));
        w.apply(&progress(
            r#"{"progress": 1.0, "message": "Linking cross-references", "file": "", "lang": "", "phase": "cross-references"}"#,
        ));
        assert_eq!(w.current_phase(), Some(PHASE_CROSS_REFERENCES));
        assert_eq!(w.line1(), "Code graph: linking cross-references (10 files)");
        assert_eq!(w.line2().as_deref(), Some("Linking cross-references"));
        assert_eq!(w.counter(), Some((10, 10)));
        let a = w.to_activity();
        assert_eq!((a.done, a.total), (None, None));
        // The analyzer's closing line ("Analyzed N files", no file, no phase)
        // keeps the stage and only changes the live text.
        w.apply(&progress(
            r#"{"progress": 1.0, "message": "Analyzed 10 files", "file": "", "lang": ""}"#,
        ));
        assert_eq!(w.current_phase(), Some(PHASE_CROSS_REFERENCES));
        assert_eq!(w.line2().as_deref(), Some("Analyzed 10 files"));
    }

    #[test]
    fn a_walk_known_only_by_its_counters_reads_the_same() {
        let w = WalkProgress::from_counters(1120, 3310, Some("Analyzing a.py"));
        assert_eq!(w.line1(), "Code graph: 1,120 / 3,310 files");
        assert_eq!(w.line2().as_deref(), Some("Analyzing a.py"));
        // No total stored → no counter, no bar.
        let w = WalkProgress::from_counters(7, 0, None);
        assert_eq!(w.counter(), None);
        assert_eq!(w.line1(), "Code graph: analysing files");
        assert_eq!(w.line2(), None);
    }

    #[tokio::test]
    async fn the_pump_reports_progress_keeps_the_human_lines_and_the_final_report() {
        let stream = concat!(
            "📂 Found 2 python files to analyze\n",
            "{\"progress\": 0.0, \"message\": \"Analyzing Files analyzed: 9.py\", \"file\": \"Files analyzed: 9.py\", \"lang\": \"python\", \"seen\": 0, \"total\": 2}\r\n",
            "{\"progress\": 0.5, \"message\": \"Analyzing b.py\", \"file\": \"b.py\", \"lang\": \"python\", \"seen\": 1, \"total\": 2}\n",
            "{\"final\": true, \"files_analyzed\": 2}\n",
            "   Files analyzed: 2\n",
            "PRUNE_FAILURES=0",
        );
        let mut seen = Vec::new();
        let out = pump_stdout(stream.as_bytes(), |p| seen.push((p.seen, p.total))).await;
        assert_eq!(seen, vec![(Some(0), Some(2)), (Some(1), Some(2))]);
        assert_eq!(out.final_report.unwrap()["files_analyzed"], 2);
        // The JSON lines are gone, so a file NAMED like a marker cannot be
        // read as the marker; the real markers survive, the last one even
        // without a trailing newline.
        assert_eq!(
            out.kept,
            "📂 Found 2 python files to analyze\n   Files analyzed: 2\nPRUNE_FAILURES=0\n"
        );
    }

    #[tokio::test]
    async fn the_pump_reads_past_bytes_that_are_not_utf8() {
        let mut stream: Vec<u8> = b"warning: C:\\caf\xe9\\x.py\n".to_vec();
        stream.extend_from_slice(b"{\"progress\": 1.0, \"message\": \"m\", \"file\": \"a\", \"lang\": \"go\", \"seen\": 1, \"total\": 1}\n");
        let mut n = 0;
        let out = pump_stdout(stream.as_slice(), |_| n += 1).await;
        assert_eq!(n, 1, "the read must continue after the invalid byte");
        assert!(out.kept.starts_with("warning: C:\\caf"));
    }

    fn shell(script: &str) -> tokio::process::Command {
        if cfg!(windows) {
            let mut c = tokio::process::Command::new("cmd");
            c.args(["/C", script]);
            c
        } else {
            let mut c = tokio::process::Command::new("sh");
            c.args(["-c", script]);
            c
        }
    }

    /// The streaming run returns what `.output()` returned — exit status,
    /// human stdout, whole stderr — and a child that writes far more than a
    /// pipe buffer (~64 KiB) to stderr BEFORE it writes its stdout still
    /// finishes: the two reads run concurrently. (Reading stdout to its end
    /// first would leave this child blocked on a full stderr pipe.)
    #[tokio::test]
    async fn both_pipes_are_drained_and_the_exit_status_is_kept() {
        const N: u64 = 3000;
        let dir = std::env::temp_dir().join(format!(
            "vct-analyzer-progress-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_nanos())
                .unwrap_or(0)
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let mut out = String::new();
        let mut err = String::new();
        for i in 0..N {
            out.push_str(&format!(
                "{{\"progress\": 0.5, \"message\": \"Analyzing f{i}\", \"file\": \"f{i}\", \"lang\": \"go\", \"seen\": {i}, \"total\": {N}}}\n"
            ));
            err.push_str(&format!(
                "warning line {i} padded so that stderr outgrows a pipe buffer\n"
            ));
        }
        out.push_str(&format!("   Files analyzed: {N}\n"));
        std::fs::write(dir.join("out.txt"), &out).unwrap();
        std::fs::write(dir.join("err.txt"), &err).unwrap();
        let script = if cfg!(windows) {
            "type err.txt 1>&2 & type out.txt & exit 3"
        } else {
            "cat err.txt 1>&2; cat out.txt; exit 3"
        };
        let mut cmd = shell(script);
        cmd.current_dir(&dir);

        let mut reports = 0u64;
        let mut last = None;
        let run = tokio::time::timeout(
            std::time::Duration::from_secs(120),
            run_streaming(cmd, |w| {
                reports += 1;
                last = w.counter();
            }),
        )
        .await;
        let _ = std::fs::remove_dir_all(&dir);
        let run = run
            .expect("the run must not deadlock on a full pipe")
            .expect("spawned");
        assert_eq!(run.status.code(), Some(3));
        assert_eq!(reports, N);
        assert_eq!(last, Some((N - 1, N)));
        assert_eq!(run.stdout.trim(), format!("Files analyzed: {N}"));
        assert_eq!(run.stderr.lines().count() as u64, N);
        assert!(run.stderr.len() > 64 * 1024);
    }

    #[tokio::test]
    async fn a_command_that_cannot_start_is_an_error_like_output() {
        let cmd = tokio::process::Command::new("vct-definitely-not-a-real-binary-xyz");
        assert!(run_streaming(cmd, |_| {}).await.is_err());
    }
}
