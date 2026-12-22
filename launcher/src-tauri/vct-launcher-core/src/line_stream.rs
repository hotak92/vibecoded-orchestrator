// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! Run a child and hand its output to the caller LINE BY LINE while it runs,
//! still returning everything it printed.
//!
//! `Command::output()` answers only when the child exits, so an operation
//! that takes minutes (a compose pull, a model download) shows nothing until
//! it is over. [`output_streaming`] is the same call with one addition: every
//! line of stdout and stderr goes to `on_line` as it is printed. The pieces
//! the callers share live here too, all pure:
//!
//! * [`display_line`] — one raw output line as text fit for the second
//!   progress line (no ANSI colours, no carriage-return frames, bounded);
//! * [`Throttle`] — "at most one report every N", for output that prints
//!   hundreds of lines a second;
//! * [`ByteProgress`] — a `done/total` byte line with a real total, as text
//!   (`393.2 MB / 609.5 MB`) and as the pair the progress bar draws.

use std::process::{ExitStatus, Stdio};
use std::time::{Duration, Instant};

/// What a finished streamed child produced: `Command::output()`'s shape with
/// the two streams already decoded (lossy UTF-8).
#[derive(Debug)]
pub struct StreamedOutput {
    pub status: ExitStatus,
    pub stdout: String,
    pub stderr: String,
}

/// Which of the child's streams a line came from.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Stream {
    Stdout,
    Stderr,
}

/// Longest text [`display_line`] returns, in characters. A progress line is
/// one row of a banner or a tray panel, not a log.
pub const DISPLAY_LINE_MAX_CHARS: usize = 160;

/// One raw output line as the text to show on the second progress line, or
/// `None` when the line carries nothing to show (blank, or only control
/// sequences).
///
/// * ANSI escape sequences (`ESC [ … letter`) are removed — compose and pip
///   colour their output even on a pipe on some hosts;
/// * a line redrawn with carriage returns keeps its LAST frame, which is what
///   a terminal would be showing;
/// * other control characters become spaces, runs of whitespace collapse;
/// * the result is cut at [`DISPLAY_LINE_MAX_CHARS`] with a trailing `…`.
///
/// Pure.
pub fn display_line(raw: &str) -> Option<String> {
    let last_frame = raw
        .trim_end_matches(['\r', '\n'])
        .rsplit('\r')
        .find(|frame| !frame.trim().is_empty())?;
    let mut text = String::with_capacity(last_frame.len());
    let mut chars = last_frame.chars().peekable();
    while let Some(c) = chars.next() {
        if c == '\u{1b}' {
            // CSI: ESC [ parameters… final byte in @..~ . Anything else after
            // ESC is a two-character sequence.
            if chars.peek() == Some(&'[') {
                chars.next();
                for follow in chars.by_ref() {
                    if ('@'..='~').contains(&follow) {
                        break;
                    }
                }
            } else {
                chars.next();
            }
            continue;
        }
        text.push(if c.is_control() { ' ' } else { c });
    }
    let collapsed = text.split_whitespace().collect::<Vec<_>>().join(" ");
    if collapsed.is_empty() {
        return None;
    }
    if collapsed.chars().count() <= DISPLAY_LINE_MAX_CHARS {
        return Some(collapsed);
    }
    let mut cut: String = collapsed.chars().take(DISPLAY_LINE_MAX_CHARS - 1).collect();
    cut.push('…');
    Some(cut)
}

/// "At most one report every `interval`": the first call is always due.
/// The clock is passed in, so the decision is testable without sleeping.
#[derive(Debug, Clone)]
pub struct Throttle {
    interval: Duration,
    last: Option<Instant>,
}

impl Throttle {
    pub fn new(interval: Duration) -> Self {
        Self {
            interval,
            last: None,
        }
    }

    /// Whether a report is due at `now`; a `true` answer starts the next
    /// interval.
    pub fn due(&mut self, now: Instant) -> bool {
        match self.last {
            Some(last) if now.saturating_duration_since(last) < self.interval => false,
            _ => {
                self.last = Some(now);
                true
            }
        }
    }
}

/// A byte counter with a REAL total, for the progress bar and its text.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ByteProgress {
    pub done: u64,
    pub total: u64,
}

impl ByteProgress {
    /// `None` without a real total (`0`): no total, no bar. `done` is capped
    /// at `total` — a copy's destination can momentarily measure larger than
    /// its source (block rounding), and a bar never shows more than all.
    pub fn new(done: u64, total: u64) -> Option<Self> {
        (total > 0).then_some(Self {
            done: done.min(total),
            total,
        })
    }

    /// `393.2 MB / 609.5 MB` — both sides through the one byte-size
    /// rendering ([`crate::units::human_bytes`]).
    pub fn label(&self) -> String {
        format!(
            "{} / {}",
            crate::units::human_bytes(self.done),
            crate::units::human_bytes(self.total)
        )
    }
}

/// `Command::output()` that also calls `on_line` for every line of stdout
/// and stderr as the child prints it (raw text, line terminator removed).
///
/// Both pipes are read concurrently on the caller's task — a child that
/// fills one pipe while the other is being read would otherwise block
/// forever — and everything is still collected, so the caller classifies the
/// exit exactly as it did with `output()`. stdin is closed. An `Err` is a
/// spawn or wait failure; a non-zero exit is an `Ok` with that status.
pub async fn output_streaming(
    cmd: &mut tokio::process::Command,
    on_line: &(dyn Fn(Stream, &str) + Send + Sync),
) -> std::io::Result<StreamedOutput> {
    cmd.stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let mut child = cmd.spawn()?;
    let stdout_pipe = child.stdout.take();
    let stderr_pipe = child.stderr.take();
    let (stdout, stderr) = tokio::join!(
        drain_lines(stdout_pipe, Stream::Stdout, on_line),
        drain_lines(stderr_pipe, Stream::Stderr, on_line),
    );
    let status = child.wait().await?;
    Ok(StreamedOutput {
        status,
        stdout,
        stderr,
    })
}

/// Read `pipe` to EOF, reporting each line and returning the whole text.
/// Bytes that are not UTF-8 are replaced, never an error: a progress line
/// must not fail the operation it reports on.
async fn drain_lines<R>(
    pipe: Option<R>,
    stream: Stream,
    on_line: &(dyn Fn(Stream, &str) + Send + Sync),
) -> String
where
    R: tokio::io::AsyncRead + Unpin,
{
    use tokio::io::AsyncBufReadExt as _;
    let mut all = String::new();
    let Some(pipe) = pipe else {
        return all;
    };
    let mut reader = tokio::io::BufReader::new(pipe);
    let mut buf = Vec::new();
    loop {
        buf.clear();
        match reader.read_until(b'\n', &mut buf).await {
            Ok(0) | Err(_) => break,
            Ok(_) => {}
        }
        let line = String::from_utf8_lossy(&buf);
        all.push_str(&line);
        on_line(stream, line.trim_end_matches(['\r', '\n']));
    }
    all
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Mutex;

    #[test]
    fn display_line_strips_colours_and_keeps_the_last_redrawn_frame() {
        assert_eq!(
            display_line("\u{1b}[32m ✔ Container vct-weaviate  Started\u{1b}[0m\r\n").as_deref(),
            Some("✔ Container vct-weaviate Started")
        );
        assert_eq!(
            display_line("4b1c2d: Downloading 10%\r4b1c2d: Downloading 80%\r").as_deref(),
            Some("4b1c2d: Downloading 80%")
        );
        assert_eq!(display_line("a\tb\u{7}c").as_deref(), Some("a b c"));
    }

    #[test]
    fn display_line_drops_lines_with_nothing_to_show() {
        assert_eq!(display_line(""), None);
        assert_eq!(display_line("   \r\n"), None);
        assert_eq!(display_line("\u{1b}[2K\u{1b}[1A"), None);
    }

    #[test]
    fn display_line_is_bounded_on_a_char_boundary() {
        let long = "è".repeat(DISPLAY_LINE_MAX_CHARS * 2);
        let shown = display_line(&long).unwrap();
        assert_eq!(shown.chars().count(), DISPLAY_LINE_MAX_CHARS);
        assert!(shown.ends_with('…'));
        let exact = "x".repeat(DISPLAY_LINE_MAX_CHARS);
        assert_eq!(display_line(&exact).as_deref(), Some(exact.as_str()));
    }

    #[test]
    fn throttle_lets_the_first_report_through_then_one_per_interval() {
        let mut throttle = Throttle::new(Duration::from_secs(2));
        let t0 = Instant::now();
        assert!(throttle.due(t0));
        assert!(!throttle.due(t0 + Duration::from_millis(1999)));
        assert!(throttle.due(t0 + Duration::from_secs(2)));
        assert!(!throttle.due(t0 + Duration::from_secs(3)));
        assert!(throttle.due(t0 + Duration::from_secs(4)));
    }

    #[test]
    fn byte_progress_needs_a_real_total_and_never_exceeds_it() {
        assert_eq!(ByteProgress::new(10, 0), None);
        assert_eq!(
            ByteProgress::new(700, 639),
            Some(ByteProgress {
                done: 639,
                total: 639
            })
        );
    }

    #[test]
    fn byte_progress_label_shows_done_and_total_in_the_shared_rendering() {
        let p = ByteProgress::new(412_300_000, 639_150_592).unwrap();
        assert_eq!(p.label(), "393.2 MB / 609.5 MB");
        let gb = ByteProgress::new(1_288_490_189, 5_153_960_755).unwrap();
        assert_eq!(gb.label(), "1.2 GB / 4.8 GB");
    }

    /// A child that prints to both streams and exits non-zero: every line is
    /// reported while it runs, and the whole output and the status come back.
    #[tokio::test]
    async fn output_streaming_reports_each_line_and_returns_everything() {
        use crate::process::CommandExt as _;
        let mut cmd = if cfg!(windows) {
            let mut c = tokio::process::Command::new("cmd").silent();
            c.args(["/C", "echo one& echo two& echo oops 1>&2& exit /b 3"]);
            c
        } else {
            let mut c = tokio::process::Command::new("sh").silent();
            c.args(["-c", "echo one; echo two; echo oops >&2; exit 3"]);
            c
        };
        let seen: Mutex<Vec<(Stream, String)>> = Mutex::new(Vec::new());
        let out = output_streaming(&mut cmd, &|stream, line| {
            seen.lock().unwrap().push((stream, line.trim().to_string()));
        })
        .await
        .expect("spawn");
        assert_eq!(out.status.code(), Some(3));
        let stdout_lines: Vec<&str> = out.stdout.lines().map(str::trim).collect();
        assert_eq!(stdout_lines, ["one", "two"]);
        assert_eq!(out.stderr.trim(), "oops");
        let seen = seen.into_inner().unwrap();
        let from = |wanted: Stream| -> Vec<String> {
            seen.iter()
                .filter(|(s, _)| *s == wanted)
                .map(|(_, l)| l.clone())
                .collect()
        };
        assert_eq!(from(Stream::Stdout), ["one", "two"]);
        assert_eq!(from(Stream::Stderr), ["oops"]);
    }

    #[tokio::test]
    async fn output_streaming_reports_a_spawn_failure_as_an_error() {
        let mut cmd = tokio::process::Command::new("vco-no-such-binary-for-line-stream-test");
        assert!(output_streaming(&mut cmd, &|_, _| {}).await.is_err());
    }
}
