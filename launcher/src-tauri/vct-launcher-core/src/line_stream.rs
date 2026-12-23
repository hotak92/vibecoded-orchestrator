// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! Run a child and hand its output to the caller LINE BY LINE while it runs,
//! still returning everything it printed.
//!
//! `Command::output()` answers only when the child exits, so an operation
//! that takes minutes (a compose pull, a model download) shows nothing until
//! it is over. [`output_streaming`] is the same call with one addition: every
//! line of stdout and stderr goes to `on_line` as it is printed.
//!
//! This module is the home of the three pieces every "show a child's output
//! live" path needs; a new path calls these instead of writing its own:
//!
//! * reading — [`LineReader`] is the read-until-newline loop, [`drain_lines`]
//!   reads a pipe to its end through it (reporting each line, keeping the
//!   first bytes), [`output_streaming`] does that for both pipes of a child;
//! * cleaning — [`display_line`] / [`display_line_within`]: one raw output
//!   line as text fit for the second progress line (no ANSI colours, no
//!   carriage-return frames, no bare progress bars or rules, bounded);
//! * throttling — [`LatestThrottle`] lets one value through per interval and
//!   KEEPS the newest one it held back, so the line printed right before a
//!   long silence is still shown; [`LiveLine`] is that throttle wired to a
//!   sink, with the timer that shows a held-back line and the flush at the
//!   end of the stream.
//!
//! Also here: [`ByteProgress`] — a `done/total` byte line with a real total,
//! as text (`393.2 MB / 609.5 MB`) and as the pair the progress bar draws.
//!
//! Not line throttles, and deliberately separate: `activity::Throttle`
//! schedules the registry's snapshot emits (it re-reads the state when the
//! scheduled emit fires, so it holds no value), and the code-graph build's
//! `EmitThrottle` limits counter events whose every report also reaches the
//! registry.

use std::process::{ExitStatus, Stdio};
use std::sync::Mutex;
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
/// `None` when the line carries nothing to show (blank, only control
/// sequences, or only punctuation — a pip progress bar, a rule).
///
/// * ANSI escape sequences (`ESC [ … letter`) are removed — compose and pip
///   colour their output even on a pipe on some hosts;
/// * a line redrawn with carriage returns keeps its LAST frame that says
///   something, which is what a terminal would be showing;
/// * other control characters become spaces, runs of whitespace collapse;
/// * the result is cut at [`DISPLAY_LINE_MAX_CHARS`] with a trailing `…`.
///
/// Pure.
pub fn display_line(raw: &str) -> Option<String> {
    display_line_within(raw, DISPLAY_LINE_MAX_CHARS)
}

/// [`display_line`] cut at `max_chars` characters (the `…` included) instead
/// of [`DISPLAY_LINE_MAX_CHARS`], for a narrower surface. Pure.
pub fn display_line_within(raw: &str, max_chars: usize) -> Option<String> {
    let collapsed = raw
        .trim_end_matches(['\r', '\n'])
        .rsplit('\r')
        .map(plain_text)
        .find(|frame| frame.chars().any(char::is_alphanumeric))?;
    if collapsed.chars().count() <= max_chars {
        return Some(collapsed);
    }
    let mut cut: String = collapsed
        .chars()
        .take(max_chars.saturating_sub(1))
        .collect();
    cut.push('…');
    Some(cut)
}

/// One redraw frame without escape sequences or control characters,
/// whitespace collapsed.
fn plain_text(frame: &str) -> String {
    let mut text = String::with_capacity(frame.len());
    let mut chars = frame.chars().peekable();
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
    text.split_whitespace().collect::<Vec<_>>().join(" ")
}

/// "At most one value every `interval`" that never loses the newest one.
///
/// The first value offered is shown at once. A value offered inside the
/// interval is HELD (replacing an older held one) instead of dropped, and
/// comes out of [`take_due`](Self::take_due) once the interval has passed, or
/// of [`flush`](Self::flush) at the end. Output that prints `Collecting x`
/// and, milliseconds later, `Downloading x (2.4 GB)` followed by minutes of
/// silence therefore ends up showing the second line, not the first.
///
/// The clock is passed in, so every decision is testable without sleeping.
/// Pure.
#[derive(Debug, Clone)]
pub struct LatestThrottle<T> {
    interval: Duration,
    last: Option<Instant>,
    held: Option<T>,
}

impl<T> LatestThrottle<T> {
    pub fn new(interval: Duration) -> Self {
        Self {
            interval,
            last: None,
            held: None,
        }
    }

    fn due(&self, now: Instant) -> bool {
        match self.last {
            Some(last) => now.saturating_duration_since(last) >= self.interval,
            None => true,
        }
    }

    /// A new value at `now`. `Some(value)` = show it now (this starts the
    /// next interval and supersedes anything held); `None` = it is held as
    /// the newest value.
    pub fn offer(&mut self, value: T, now: Instant) -> Option<T> {
        if self.due(now) {
            self.last = Some(now);
            self.held = None;
            Some(value)
        } else {
            self.held = Some(value);
            None
        }
    }

    /// The held value when its interval has passed at `now` (call it from a
    /// timer); showing it starts the next interval.
    pub fn take_due(&mut self, now: Instant) -> Option<T> {
        if self.held.is_some() && self.due(now) {
            self.last = Some(now);
            self.held.take()
        } else {
            None
        }
    }

    /// When the held value becomes due; `None` when nothing is held.
    pub fn next_due(&self) -> Option<Instant> {
        let last = self.last?;
        self.held.as_ref().map(|_| last + self.interval)
    }

    /// The held value, whatever the clock says: the end of the stream.
    pub fn flush(&mut self) -> Option<T> {
        self.held.take()
    }

    /// Forget the held value and the running interval: what it described is
    /// over (a build moved to its next step), and the next value is shown at
    /// once.
    pub fn reset(&mut self) {
        self.last = None;
        self.held = None;
    }
}

/// A [`LatestThrottle`] of output lines wired to the sink that shows them.
///
/// The reader's callback hands lines to [`raw`](Self::raw) (or
/// [`text`](Self::text) for a line the caller cleaned itself); the future
/// that reads the child is wrapped in [`during`](Self::during), which is the
/// timer that shows a held line once its interval has passed and the flush
/// that shows the last line when the stream ends.
pub struct LiveLine<'a> {
    interval: Duration,
    throttle: Mutex<LatestThrottle<String>>,
    show: &'a (dyn Fn(&str) + Send + Sync),
}

impl<'a> LiveLine<'a> {
    pub fn new(interval: Duration, show: &'a (dyn Fn(&str) + Send + Sync)) -> Self {
        Self {
            interval,
            throttle: Mutex::new(LatestThrottle::new(interval)),
            show,
        }
    }

    fn with<R>(&self, f: impl FnOnce(&mut LatestThrottle<String>) -> R) -> R {
        f(&mut self.throttle.lock().unwrap_or_else(|p| p.into_inner()))
    }

    /// The sink runs outside the lock: it may be slow, and it must be free
    /// to print.
    fn emit(&self, line: Option<String>) {
        if let Some(line) = line {
            (self.show)(&line);
        }
    }

    /// One RAW line of output: cleaned by [`display_line`]; a line with
    /// nothing to show changes nothing.
    pub fn raw(&self, raw: &str) {
        if let Some(text) = display_line(raw) {
            self.text(text);
        }
    }

    /// One line that is already display text.
    pub fn text(&self, text: String) {
        let now = Instant::now();
        self.emit(self.with(|t| t.offer(text, now)));
    }

    /// Show the held line, if any, now: the stream ended.
    pub fn flush(&self) {
        self.emit(self.with(LatestThrottle::flush));
    }

    /// Run `work` (the future that reads the child) to its end. While it
    /// runs, a held line is shown as soon as its interval has passed; when it
    /// ends, the last held line is shown before the result is returned.
    /// Dropping the returned future (a timeout) shows nothing more.
    pub async fn during<F: std::future::Future>(&self, work: F) -> F::Output {
        let mut work = std::pin::pin!(work);
        let period = (self.interval / 2).max(Duration::from_millis(10));
        let mut ticker = tokio::time::interval(period);
        ticker.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
        loop {
            tokio::select! {
                out = &mut work => {
                    self.flush();
                    return out;
                }
                _ = ticker.tick() => {
                    let now = Instant::now();
                    self.emit(self.with(|t| t.take_due(now)));
                }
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
    let tagged =
        |stream: Stream| move |line: &str| on_line(stream, line.trim_end_matches(['\r', '\n']));
    let (to_stdout, to_stderr) = (tagged(Stream::Stdout), tagged(Stream::Stderr));
    let (stdout, stderr) = tokio::join!(
        drain_lines(stdout_pipe, &to_stdout, usize::MAX),
        drain_lines(stderr_pipe, &to_stderr, usize::MAX),
    );
    let status = child.wait().await?;
    Ok(StreamedOutput {
        status,
        stdout: String::from_utf8_lossy(&stdout).into_owned(),
        stderr: String::from_utf8_lossy(&stderr).into_owned(),
    })
}

/// The read-until-newline loop over a child's pipe (or any byte stream).
///
/// Lines are split on `\n` as BYTES, so output that is not valid UTF-8 (a
/// Windows path in a warning) cannot stop the read — a reader that stops
/// while the child still writes leaves the child blocked on a full pipe.
pub struct LineReader<R> {
    reader: tokio::io::BufReader<R>,
    buf: Vec<u8>,
}

impl<R: tokio::io::AsyncRead + Unpin> LineReader<R> {
    pub fn new(stream: R) -> Self {
        Self {
            reader: tokio::io::BufReader::new(stream),
            buf: Vec::new(),
        }
    }

    /// The next line as raw bytes, its line ending included. `Ok(None)` is
    /// the end of the stream.
    pub async fn next_line(&mut self) -> std::io::Result<Option<&[u8]>> {
        use tokio::io::AsyncBufReadExt as _;
        self.buf.clear();
        match self.reader.read_until(b'\n', &mut self.buf).await? {
            0 => Ok(None),
            _ => Ok(Some(&self.buf)),
        }
    }
}

/// Read `pipe` to its end, line by line: every line goes to `on_line`
/// (lossily decoded, line ending included) and the first `keep_bytes` bytes
/// are returned (`usize::MAX` keeps everything, `0` nothing). Reading to the
/// end is what keeps the child from blocking on a full pipe; a read error
/// ends the reading like the end of the stream. Bytes that are not UTF-8 are
/// replaced, never an error: a progress line must not fail the operation it
/// reports on.
pub async fn drain_lines<R>(
    pipe: Option<R>,
    on_line: &(dyn Fn(&str) + Send + Sync),
    keep_bytes: usize,
) -> Vec<u8>
where
    R: tokio::io::AsyncRead + Unpin,
{
    let mut kept = Vec::new();
    let Some(pipe) = pipe else {
        return kept;
    };
    let mut reader = LineReader::new(pipe);
    while let Ok(Some(line)) = reader.next_line().await {
        let room = keep_bytes.saturating_sub(kept.len());
        kept.extend_from_slice(&line[..line.len().min(room)]);
        on_line(&String::from_utf8_lossy(line));
    }
    kept
}

#[cfg(test)]
mod tests {
    use super::*;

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
    fn display_line_drops_bars_and_rules_and_skips_them_as_redraw_frames() {
        assert_eq!(display_line("-----------------\n"), None);
        assert_eq!(display_line("   ━━━━━━━━━━━━━━━━━━━━\n"), None);
        assert_eq!(
            display_line("  Downloading torch-2.11.0-cp312-cp312-win_amd64.whl (2.4 GB)\r\n")
                .as_deref(),
            Some("Downloading torch-2.11.0-cp312-cp312-win_amd64.whl (2.4 GB)")
        );
        // The last frame that SAYS something, not a trailing bar.
        assert_eq!(
            display_line("Downloading 55%\r━━━━━━━━\r").as_deref(),
            Some("Downloading 55%")
        );
    }

    #[test]
    fn display_line_within_cuts_at_the_given_width() {
        let shown = display_line_within(&"x".repeat(200), 70).unwrap();
        assert_eq!(shown.chars().count(), 70);
        assert!(shown.ends_with('…'));
        assert_eq!(display_line_within("short", 70).as_deref(), Some("short"));
    }

    #[test]
    fn the_throttle_shows_the_first_value_and_one_per_interval() {
        let mut t = LatestThrottle::new(Duration::from_secs(2));
        let t0 = Instant::now();
        assert_eq!(t.offer("a", t0), Some("a"));
        assert_eq!(t.offer("b", t0 + Duration::from_millis(1999)), None);
        assert_eq!(t.offer("c", t0 + Duration::from_secs(2)), Some("c"));
        // "b" was superseded by a newer value that was shown: nothing is held.
        assert_eq!(t.flush(), None);
        assert_eq!(t.next_due(), None);
    }

    /// pip on a pipe: `Collecting torch` and, milliseconds later, the
    /// `Downloading` line, then silence for the whole download. The line the
    /// user must see during the silence is the Downloading one.
    #[test]
    fn the_line_before_a_long_silence_is_held_and_shown_when_due() {
        let mut t = LatestThrottle::new(Duration::from_secs(2));
        let t0 = Instant::now();
        assert_eq!(t.offer("Collecting torch", t0), Some("Collecting torch"));
        let downloading = "Downloading torch-2.11.0.whl (2.4 GB)";
        assert_eq!(t.offer(downloading, t0 + Duration::from_millis(5)), None);
        // Not yet: the interval of the shown line is still running.
        assert_eq!(t.take_due(t0 + Duration::from_millis(1500)), None);
        assert_eq!(t.next_due(), Some(t0 + Duration::from_secs(2)));
        // The timer fires after the interval: the held line comes out, once.
        assert_eq!(t.take_due(t0 + Duration::from_secs(2)), Some(downloading));
        assert_eq!(t.take_due(t0 + Duration::from_secs(60)), None);
        // Showing it started a new interval.
        assert_eq!(t.offer("next", t0 + Duration::from_secs(3)), None);
        assert_eq!(t.offer("later", t0 + Duration::from_secs(4)), Some("later"));
    }

    #[test]
    fn only_the_newest_held_value_survives_and_flush_returns_it() {
        let mut t = LatestThrottle::new(Duration::from_secs(2));
        let t0 = Instant::now();
        assert_eq!(t.offer(1, t0), Some(1));
        assert_eq!(t.offer(2, t0 + Duration::from_millis(10)), None);
        assert_eq!(t.offer(3, t0 + Duration::from_millis(20)), None);
        assert_eq!(t.flush(), Some(3));
        assert_eq!(t.flush(), None);
    }

    #[test]
    fn reset_forgets_the_held_value_and_shows_the_next_one_at_once() {
        let mut t = LatestThrottle::new(Duration::from_secs(2));
        let t0 = Instant::now();
        assert_eq!(t.offer("old step", t0), Some("old step"));
        assert_eq!(
            t.offer("old step, more", t0 + Duration::from_millis(10)),
            None
        );
        t.reset();
        assert_eq!(t.flush(), None);
        assert_eq!(
            t.offer("new step", t0 + Duration::from_millis(20)),
            Some("new step")
        );
    }

    fn collected() -> (
        Mutex<Vec<String>>,
        impl Fn(&Mutex<Vec<String>>) -> Vec<String>,
    ) {
        (Mutex::new(Vec::new()), |m: &Mutex<Vec<String>>| {
            m.lock().unwrap().clone()
        })
    }

    /// The same pip case end to end, on the real timer: the held line is
    /// shown WHILE the reader is still waiting for the child, not only at
    /// the end.
    #[tokio::test]
    async fn live_line_shows_the_held_line_during_the_silence() {
        let (shown, read) = collected();
        let push = |line: &str| shown.lock().unwrap().push(line.to_string());
        let live = LiveLine::new(Duration::from_millis(60), &push);
        let during_silence = live
            .during(async {
                live.raw("Collecting torch==2.11.0\n");
                live.raw("  Downloading torch-2.11.0-cp312-none-any.whl (2.4 GB)\r\n");
                assert_eq!(read(&shown), ["Collecting torch==2.11.0"]);
                tokio::time::sleep(Duration::from_millis(400)).await;
                read(&shown)
            })
            .await;
        let expected = [
            "Collecting torch==2.11.0",
            "Downloading torch-2.11.0-cp312-none-any.whl (2.4 GB)",
        ];
        assert_eq!(during_silence, expected);
        // Shown once: the end-of-stream flush has nothing left to repeat.
        assert_eq!(read(&shown), expected);
    }

    /// A stream that ends inside the interval: the final line is still shown.
    #[tokio::test]
    async fn live_line_always_shows_the_final_line_when_the_stream_ends() {
        let (shown, read) = collected();
        let push = |line: &str| shown.lock().unwrap().push(line.to_string());
        let live = LiveLine::new(Duration::from_secs(3600), &push);
        live.during(async {
            live.raw("step one\n");
            live.raw("step two\n");
            live.raw("Successfully installed torch-2.11.0\n");
        })
        .await;
        assert_eq!(
            read(&shown),
            ["step one", "Successfully installed torch-2.11.0"]
        );
    }

    #[tokio::test]
    async fn drain_lines_reports_every_line_and_keeps_the_first_bytes() {
        let data: &[u8] = b"one\ntwo\r\nthree";
        let seen = Mutex::new(Vec::<String>::new());
        let push = |line: &str| seen.lock().unwrap().push(line.to_string());
        let kept = drain_lines(Some(data), &push, 12).await;
        assert_eq!(*seen.lock().unwrap(), vec!["one\n", "two\r\n", "three"]);
        // Every line was read, the first 12 bytes kept.
        assert_eq!(kept, b"one\ntwo\r\nthr");
        assert_eq!(drain_lines(Some(data), &|_| {}, usize::MAX).await, data);
        let count = Mutex::new(0);
        let kept = drain_lines(Some(data), &|_| *count.lock().unwrap() += 1, 0).await;
        assert!(kept.is_empty());
        assert_eq!(*count.lock().unwrap(), 3);
        assert!(drain_lines(None::<&[u8]>, &|_| {}, 12).await.is_empty());
    }

    #[tokio::test]
    async fn line_reader_survives_bytes_that_are_not_utf8() {
        let data: &[u8] = b"ok\n\xff\xfe bad\nlast";
        let mut reader = LineReader::new(data);
        let mut lines = Vec::new();
        while let Ok(Some(line)) = reader.next_line().await {
            lines.push(line.to_vec());
        }
        assert_eq!(lines, [&b"ok\n"[..], &b"\xff\xfe bad\n"[..], &b"last"[..]]);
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
