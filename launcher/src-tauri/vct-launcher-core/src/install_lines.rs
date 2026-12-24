// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! The two progress lines of an `install.py` run, folded from its
//! `[VCO-EVENT] <step> <phase> <detail>` lines (grammar:
//! `vco_lib/progress_event.py`).
//!
//! install.py speaks in two kinds of event:
//!
//! * a NUMBERED step (`4/10`, `7c/10`) — one of its own steps. It becomes
//!   line 1, and it is what moves the percentage;
//! * an UN-NUMBERED producer (`kg-sync`, `pip-install`, `model-download`,
//!   `doctor`, …) — something happening INSIDE the current step: a pip line,
//!   a download's bytes, a sync tick. It becomes line 2 and leaves line 1 and
//!   the percentage alone.
//!
//! Before this fold existed both kinds replaced one message, so a KG-sync
//! tick wiped the step's name while the bar stood still, and a step that
//! takes twenty minutes showed one sentence for twenty minutes.
//!
//! Pure: no clock, no I/O. The launcher's reader
//! (`commands/update_pipeline.rs`) owns the percentage and the emit.

/// One `[VCO-EVENT] <step> <phase> <detail>` line, split.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct EventLine<'a> {
    pub step: &'a str,
    pub phase: &'a str,
    /// Free text; keeps its own spaces. Empty when the line has none.
    pub detail: &'a str,
}

/// Split one stdout line of install.py (or of a `vco_lib` CLI run with
/// `VCO_PROGRESS_STREAM=1`) into its event; `None` for any other line.
///
/// MUST MATCH `vco_lib/progress_event.py` — `EVENT_PREFIX` (the literal
/// below, trailing space included) and `EVENT_FIELD_COUNT` (the `splitn`
/// below). That module is the ONE Python home for the grammar; every
/// producer (`install.py::_log_install_event`,
/// `templates/scripts/sync_knowledge_graph.py::_emit_sync_event`,
/// `vco_lib/subprocess_progress.py`) and the relay filter
/// (`vco_lib/child_process.py::_EVENT_LINE_RE`) build their lines from it.
/// Parity is enforced by
/// `tests/test_v0296_lane_python_core.py::VcoEventLineGrammarParity`, which
/// reads THIS file and compares — not a marker scan. Change either side
/// alone and every progress tick stops reaching the GUI, which looks
/// identical to a stalled update. Pure.
pub fn parse_event_line(line: &str) -> Option<EventLine<'_>> {
    let rest = line.strip_prefix("[VCO-EVENT] ")?;
    let mut parts = rest.splitn(3, ' ');
    Some(EventLine {
        step: parts.next().unwrap_or(""),
        phase: parts.next().unwrap_or(""),
        detail: parts.next().unwrap_or(""),
    })
}

/// The phase of a "still running, silent for N seconds" report
/// (`vco_lib/subprocess_progress.py::LiveLineTicker.idle`).
pub const IDLE_PHASE: &str = "idle";

/// `[VCO-EVENT] <token> idle <seconds> <text>`: a child of install.py is
/// running and has printed nothing for `<seconds>`; `<text>` is its last
/// line (or "<label> is running").
///
/// The text stays on line 2. The seconds are what the stall notice goes by:
/// such a report is NOT a sign of progress — the runner being alive says
/// nothing about its child — so the reader sets its stall clock to "last
/// real output `silent_for` ago" instead of to "now".
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct IdleReport<'a> {
    pub silent_for: std::time::Duration,
    pub text: &'a str,
}

impl<'a> IdleReport<'a> {
    /// Parse an idle report; `None` for any other event or a malformed one
    /// (which the reader then treats as an ordinary line). MUST MATCH
    /// `LiveLineTicker.idle` in `vco_lib/subprocess_progress.py` (parity:
    /// `tests/test_subprocess_progress.py`). Pure.
    pub fn parse(event: &EventLine<'a>) -> Option<Self> {
        if event.phase != IDLE_PHASE {
            return None;
        }
        let (seconds, text) = event.detail.split_once(' ').unwrap_or((event.detail, ""));
        Some(Self {
            silent_for: std::time::Duration::from_secs(seconds.parse::<u64>().ok()?),
            text: text.trim(),
        })
    }
}

/// The step token of a download's byte report
/// (`vco_lib/subprocess_progress.py::ByteTicker`).
pub const DOWNLOAD_STEP: &str = "model-download";
/// Its phase. Not `start` / `ok`: the detail is numbers for the launcher to
/// format, not a sentence, so a reader that only forwards `start` / `ok`
/// text (an older launcher) ignores it instead of showing raw digits.
pub const BYTES_PHASE: &str = "bytes";

/// A download's position: `[VCO-EVENT] model-download bytes <done> <total>
/// <name>`, `<total>` being `0` when the size is not known.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DownloadBytes {
    pub name: String,
    pub done: u64,
    /// The REAL total, when the producer knows it.
    pub total: Option<u64>,
}

impl DownloadBytes {
    /// Parse a byte report; `None` for any other event or a malformed one.
    /// MUST MATCH `ByteTicker.update` in `vco_lib/subprocess_progress.py`
    /// (parity: `tests/test_subprocess_progress.py`). Pure.
    pub fn parse(event: &EventLine<'_>) -> Option<Self> {
        if event.step != DOWNLOAD_STEP || event.phase != BYTES_PHASE {
            return None;
        }
        let mut parts = event.detail.splitn(3, ' ');
        let done = parts.next()?.parse::<u64>().ok()?;
        let total = parts.next()?.parse::<u64>().ok()?;
        let name = parts.next().unwrap_or("").trim();
        if name.is_empty() {
            return None;
        }
        Some(Self {
            name: name.to_string(),
            done,
            total: (total > 0).then_some(total),
        })
    }

    /// The pair a progress bar draws; `None` without a real total.
    pub fn progress(&self) -> Option<crate::line_stream::ByteProgress> {
        crate::line_stream::ByteProgress::new(self.done, self.total?)
    }

    /// The same report for the activity registry: the step is the download
    /// (`Downloading <name>`), line 2 the bytes, and the bar is drawn only
    /// from a real total.
    pub fn activity_progress(&self) -> crate::activity::Progress {
        let step = crate::activity::Progress::step(format!("Downloading {}", self.name));
        match self.progress() {
            Some(p) => step.detail(p.label()).of(p.done, p.total),
            None => step.detail(crate::units::human_bytes(self.done)),
        }
    }

    /// `Downloading qwen3-embedding 393.2 MB / 609.5 MB`, or only the bytes
    /// done when there is no total (one is never invented).
    pub fn line(&self) -> String {
        match self.progress() {
            Some(p) => format!("Downloading {} {}", self.name, p.label()),
            None => format!(
                "Downloading {} {}",
                self.name,
                crate::units::human_bytes(self.done)
            ),
        }
    }
}

/// A parsed numbered step tag: `7c/10` is step 7, sub-step `c`, of 10.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct StepTag {
    pub n: u32,
    /// The sub-step letter (`b`, `c`, …), when the tag has one.
    pub sub: Option<char>,
    pub total: u32,
}

/// Parse a numbered step tag (`N/M`, `N<letter>/M`); `None` for anything
/// else (`kg-sync`, `session`, `x/10`, `4/0`). Pure.
pub fn parse_step_tag(step: &str) -> Option<StepTag> {
    let (n_part, m_part) = step.split_once('/')?;
    let total = m_part.trim().parse::<u32>().ok().filter(|m| *m > 0)?;
    let digits_end = n_part
        .char_indices()
        .find(|(_, c)| !c.is_ascii_digit())
        .map(|(i, _)| i)
        .unwrap_or(n_part.len());
    let n = n_part[..digits_end].parse::<u32>().ok()?;
    let sub = n_part[digits_end..]
        .chars()
        .next()
        .filter(|c| c.is_ascii_lowercase());
    Some(StepTag { n, sub, total })
}

/// Where in a run of `M` numbered steps an event puts the bar, `0.0..=1.0`;
/// `None` for an event that carries no position (un-numbered producers).
/// A step that STARTS sits at the beginning of its slot, one that is `ok` a
/// fifth into it, a letter sub-step (`7c`) between `N` and `N+1` (b = 1/5 of
/// the slot, c = 2/5, … capped below the next step), and the final
/// `session ok` is the end. Pure.
pub fn step_fraction(step: &str, phase: &str) -> Option<f32> {
    if step == "session" {
        return (phase == "ok").then_some(1.0);
    }
    let tag = parse_step_tag(step)?;
    let sub = tag
        .sub
        .map(|c| ((c as u8 - b'a') as f32 / 5.0).min(0.8))
        .unwrap_or(0.0);
    let done = if phase == "ok" { 1.0 / 5.0 } else { 0.0 };
    let slot = ((tag.n as f32 - 1.0).max(0.0) + sub + done) / tag.total as f32;
    Some(slot.clamp(0.0, 1.0))
}

/// Longest detail shown as a line; a longer one is a data dump, not a
/// sentence (the limit the step-label fallback always used).
pub const DETAIL_MAX_BYTES: usize = 200;

/// What to show after an event.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LinesReport {
    /// The step.
    pub line1: String,
    /// What is happening inside it now, when something said so.
    pub line2: Option<String>,
}

/// Line 1 for a numbered step: `Install - step 4/10: Installing Python
/// dependencies`. The label's trailing ellipsis / full stop is dropped (the
/// display draws a spinner); the sub-step letter is not shown — `7c/10` is
/// still step 7 of 10 to the reader. Pure.
pub fn step_line1(tag: StepTag, label: &str) -> String {
    let label = label.trim().trim_end_matches(['…', '.']).trim_end();
    format!("Install - step {}/{}: {}", tag.n, tag.total, label)
}

fn showable(detail: &str) -> Option<&str> {
    let detail = detail.trim();
    (!detail.is_empty() && detail.len() < DETAIL_MAX_BYTES).then_some(detail)
}

/// The fold. One per install.py run.
#[derive(Debug, Default, Clone)]
pub struct InstallLines {
    line1: Option<String>,
    line2: Option<String>,
}

impl InstallLines {
    pub fn new() -> Self {
        Self::default()
    }

    /// Fold one `start` / `ok` event. `known_label` is the launcher's own
    /// wording for a step it knows (`None` for any other step). Returns what
    /// to show, or `None` when the event changes nothing (an unknown step
    /// with no showable detail).
    pub fn event(
        &mut self,
        step: &str,
        detail: &str,
        known_label: Option<&str>,
    ) -> Option<LinesReport> {
        if let Some(tag) = parse_step_tag(step) {
            // A step of install.py's own: line 1. A step the launcher has no
            // wording for is named by its own detail.
            let label = known_label.or_else(|| showable(detail))?;
            self.line1 = Some(step_line1(tag, label));
            self.line2 = None;
            return self.current();
        }
        let detail = showable(detail)?;
        if self.line1.is_none() {
            // Nothing numbered yet (an event before step 1): the detail is
            // all there is to show. Not kept as the step — the first
            // numbered step takes line 1.
            return Some(LinesReport {
                line1: detail.to_string(),
                line2: None,
            });
        }
        self.line2 = Some(detail.to_string());
        self.current()
    }

    /// A notice from the launcher itself about the run (the stall watchdog):
    /// shown as line 2 under the current step, or alone before any step.
    pub fn notice(&mut self, text: &str) -> LinesReport {
        if self.line1.is_none() {
            return LinesReport {
                line1: text.to_string(),
                line2: None,
            };
        }
        self.line2 = Some(text.to_string());
        self.current().expect("line1 is set")
    }

    /// The lines as they stand; `None` before the first numbered step.
    pub fn current(&self) -> Option<LinesReport> {
        self.line1.as_ref().map(|line1| LinesReport {
            line1: line1.clone(),
            line2: self.line2.clone(),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_idle_report_carries_the_real_silence_and_the_last_line() {
        let line = "[VCO-EVENT] pip-install idle 630 Downloading torch-2.11.0 (2.4 GB)";
        let event = parse_event_line(line).unwrap();
        assert_eq!(
            IdleReport::parse(&event),
            Some(IdleReport {
                silent_for: std::time::Duration::from_secs(630),
                text: "Downloading torch-2.11.0 (2.4 GB)",
            })
        );
        // Seconds alone: no text to show.
        let bare = parse_event_line("[VCO-EVENT] pip-install idle 30").unwrap();
        assert_eq!(IdleReport::parse(&bare).unwrap().text, "");
    }

    #[test]
    fn only_a_well_formed_idle_event_is_an_idle_report() {
        for line in [
            "[VCO-EVENT] pip-install start Downloading torch",
            "[VCO-EVENT] pip-install idle soon Downloading torch",
            "[VCO-EVENT] pip-install idle -5 x",
            "[VCO-EVENT] pip-install idle",
            "[VCO-EVENT] model-download bytes 1 2 m",
        ] {
            let event = parse_event_line(line).unwrap();
            assert_eq!(IdleReport::parse(&event), None, "{line}");
        }
    }

    #[test]
    fn event_lines_split_into_step_phase_and_a_detail_that_keeps_its_spaces() {
        let event =
            parse_event_line("[VCO-EVENT] 7c/10 ok syncing knowledge: 42/100 nodes").unwrap();
        assert_eq!(
            (event.step, event.phase, event.detail),
            ("7c/10", "ok", "syncing knowledge: 42/100 nodes")
        );
        let bare = parse_event_line("[VCO-EVENT] session ok").unwrap();
        assert_eq!((bare.step, bare.phase, bare.detail), ("session", "ok", ""));
        assert_eq!(parse_event_line("Collecting torch"), None);
        assert_eq!(parse_event_line("[VCO-EVENT]no-space"), None);
    }

    #[test]
    fn a_byte_report_parses_into_a_line_and_a_bar_with_a_real_total() {
        let event = parse_event_line(
            "[VCO-EVENT] model-download bytes 412300000 639150592 qwen3-embedding:0.6b",
        )
        .unwrap();
        let bytes = DownloadBytes::parse(&event).unwrap();
        assert_eq!(bytes.name, "qwen3-embedding:0.6b");
        assert_eq!(
            bytes.line(),
            "Downloading qwen3-embedding:0.6b 393.2 MB / 609.5 MB"
        );
        let bar = bytes.progress().unwrap();
        assert_eq!((bar.done, bar.total), (412_300_000, 639_150_592));
    }

    #[test]
    fn a_byte_report_without_a_total_shows_bytes_done_and_no_bar() {
        let event =
            parse_event_line("[VCO-EVENT] model-download bytes 5242880 0 some model").unwrap();
        let bytes = DownloadBytes::parse(&event).unwrap();
        assert_eq!(bytes.total, None);
        assert_eq!(bytes.progress(), None);
        assert_eq!(bytes.line(), "Downloading some model 5.0 MB");
    }

    #[test]
    fn a_byte_report_gives_the_activity_a_bar_only_with_a_real_total() {
        let with_total = DownloadBytes {
            name: "qwen3".into(),
            done: 412_300_000,
            total: Some(639_150_592),
        }
        .activity_progress();
        assert_eq!(with_total.line1.as_deref(), Some("Downloading qwen3"));
        assert_eq!(with_total.line2.as_deref(), Some("393.2 MB / 609.5 MB"));
        assert_eq!(
            (with_total.done, with_total.total),
            (Some(412_300_000), Some(639_150_592))
        );
        let without = DownloadBytes {
            name: "qwen3".into(),
            done: 5_242_880,
            total: None,
        }
        .activity_progress();
        assert_eq!(without.line2.as_deref(), Some("5.0 MB"));
        assert_eq!((without.done, without.total), (None, None));
    }

    #[test]
    fn only_a_well_formed_byte_report_is_one() {
        for line in [
            "[VCO-EVENT] model-download start Downloading x",
            "[VCO-EVENT] kg-sync bytes 1 2 x",
            "[VCO-EVENT] model-download bytes 1 2",
            "[VCO-EVENT] model-download bytes one 2 x",
            "[VCO-EVENT] model-download bytes 1 -2 x",
        ] {
            let event = parse_event_line(line).unwrap();
            assert_eq!(DownloadBytes::parse(&event), None, "{line}");
        }
    }

    #[test]
    fn step_tags_parse_numbered_steps_only() {
        assert_eq!(
            parse_step_tag("4/10"),
            Some(StepTag {
                n: 4,
                sub: None,
                total: 10
            })
        );
        assert_eq!(
            parse_step_tag("7c/10"),
            Some(StepTag {
                n: 7,
                sub: Some('c'),
                total: 10
            })
        );
        for not_numbered in [
            "kg-sync",
            "session",
            "x/10",
            "4/0",
            "4/x",
            "",
            "pip-install",
        ] {
            assert_eq!(parse_step_tag(not_numbered), None, "{not_numbered}");
        }
    }

    #[test]
    fn step_fraction_places_steps_sub_steps_and_the_end() {
        assert_eq!(step_fraction("1/10", "start"), Some(0.0));
        assert_eq!(step_fraction("session", "ok"), Some(1.0));
        assert_eq!(step_fraction("session", "start"), None);
        assert_eq!(step_fraction("kg-sync", "start"), None);
        assert_eq!(step_fraction("4/0", "ok"), None, "no division by zero");
        let close = |a: f32, b: f32| (a - b).abs() < 1e-6;
        assert!(close(step_fraction("4/10", "start").unwrap(), 0.3));
        assert!(close(step_fraction("4/10", "ok").unwrap(), 0.32));
        assert!(close(step_fraction("7c/10", "start").unwrap(), 0.64));
        // Forward only within a step's own slot, and never past the end.
        assert!(step_fraction("7c/10", "ok").unwrap() < step_fraction("8/10", "start").unwrap());
        assert!(step_fraction("12/10", "ok").unwrap() <= 1.0);
    }

    #[test]
    fn a_numbered_step_is_line_one_and_clears_the_previous_detail() {
        let mut lines = InstallLines::new();
        let first = lines
            .event(
                "4/10",
                "pip install (production)",
                Some("Installing Python dependencies…"),
            )
            .unwrap();
        assert_eq!(
            first,
            LinesReport {
                line1: "Install - step 4/10: Installing Python dependencies".into(),
                line2: None,
            }
        );
        lines.event("pip-install", "Collecting torch>=2.11.0", None);
        let next = lines
            .event("5/10", "", Some("Starting containers…"))
            .unwrap();
        assert_eq!(next.line1, "Install - step 5/10: Starting containers");
        assert_eq!(next.line2, None, "the previous step's detail is gone");
    }

    /// The defect this module closes: an un-numbered tick used to REPLACE
    /// the step's name. It is line 2 now, and line 1 stays.
    #[test]
    fn an_unnumbered_event_is_line_two_under_the_current_step() {
        let mut lines = InstallLines::new();
        lines.event(
            "7c/10",
            "",
            Some("Seeding Weaviate KG (continues in the background)…"),
        );
        let tick = lines
            .event("kg-sync", "knowledge 84/127 nodes", None)
            .unwrap();
        assert_eq!(
            tick.line1,
            "Install - step 7/10: Seeding Weaviate KG (continues in the background)"
        );
        assert_eq!(tick.line2.as_deref(), Some("knowledge 84/127 nodes"));
        let later = lines
            .event("kg-sync", "knowledge 127/127 nodes", None)
            .unwrap();
        assert_eq!(later.line1, tick.line1);
        assert_eq!(later.line2.as_deref(), Some("knowledge 127/127 nodes"));
    }

    #[test]
    fn a_step_without_launcher_wording_is_named_by_its_own_detail() {
        let mut lines = InstallLines::new();
        let report = lines
            .event("2b/10", "Checking the container runtime", None)
            .unwrap();
        assert_eq!(
            report.line1,
            "Install - step 2/10: Checking the container runtime"
        );
    }

    #[test]
    fn an_event_with_nothing_to_show_changes_nothing() {
        let mut lines = InstallLines::new();
        assert_eq!(lines.event("2/10", "", None), None);
        assert_eq!(lines.event("doctor", "", None), None);
        let dump = "x".repeat(DETAIL_MAX_BYTES);
        assert_eq!(lines.event("doctor", &dump, None), None);
        assert_eq!(lines.current(), None);
        lines.event("4/10", "", Some("Installing Python dependencies…"));
        lines.event("pip-install", "Collecting torch", None);
        // A data-dump detail does not wipe the line that was showing.
        assert_eq!(lines.event("pip-install", &dump, None), None);
        assert_eq!(
            lines.current().unwrap().line2.as_deref(),
            Some("Collecting torch")
        );
    }

    #[test]
    fn before_the_first_step_a_detail_is_shown_alone_and_not_kept_as_the_step() {
        let mut lines = InstallLines::new();
        let early = lines
            .event("preflight", "Checking prerequisites", None)
            .unwrap();
        assert_eq!(
            early,
            LinesReport {
                line1: "Checking prerequisites".into(),
                line2: None
            }
        );
        assert_eq!(lines.current(), None);
    }

    #[test]
    fn a_notice_goes_under_the_current_step_or_alone_before_any() {
        let mut lines = InstallLines::new();
        assert_eq!(
            lines.notice("update may be stalled"),
            LinesReport {
                line1: "update may be stalled".into(),
                line2: None
            }
        );
        lines.event("4/10", "", Some("Installing Python dependencies…"));
        let noticed = lines.notice("update may be stalled");
        assert_eq!(
            noticed.line1,
            "Install - step 4/10: Installing Python dependencies"
        );
        assert_eq!(noticed.line2.as_deref(), Some("update may be stalled"));
    }

    #[test]
    fn step_line1_drops_the_trailing_ellipsis_and_the_sub_step_letter() {
        let tag = parse_step_tag("7b/10").unwrap();
        assert_eq!(
            step_line1(
                tag,
                "Configuring the local model server (this can take a minute)…"
            ),
            "Install - step 7/10: Configuring the local model server (this can take a minute)"
        );
        assert_eq!(step_line1(tag, "Done."), "Install - step 7/10: Done");
    }
}
