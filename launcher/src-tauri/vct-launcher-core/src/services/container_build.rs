// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! The ONE home of the local image build for `container_build` modules
//! (v0.2.106) and of the start-path "is the image there?" check.
//!
//! A bundled module's image is built LOCALLY from a directory of the
//! orchestrator checkout (never pulled from a registry, no licence). The
//! build itself ([`container_build`]) is shared by every caller — the
//! installer (`installer_engine` via `commands::bundled_modules::
//! build_and_materialize`) and, since v0.2.106, the module START paths:
//! an image can vanish (a prune) or never exist for the variant a start
//! resolves (a GPU added/removed changes the `-cuda`/`-rocm`/`-cpu`
//! suffix), and pre-v0.2.106 such a start just failed with a `podman run`
//! error nobody could act on. [`ensure_bundled_image`] probes the exact
//! image reference the start would run and rebuilds it through the SAME
//! build function when it is missing — one implementation, two callers,
//! no second copy.
//!
//! This lives in `vct-launcher-core` (not the launcher crate) because the
//! hub's module supervisor starts global containers and needs the same
//! ensure step the launcher's own start path runs.

use std::future::Future;
use std::path::{Component, Path, PathBuf};
use std::process::Stdio;

use tokio::process::Command;

use crate::manifest::{InstallMethod, ModuleManifest};
use crate::process::CommandExt as _;
use crate::services::container_runtime::resolve_image_ref;
use crate::services::cuda_build::{self, CudaBuild};
use crate::services::gpu_mode::GpuMode;

/// What an image build reads: the context directory and the Dockerfile.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BuildInputs {
    pub context_dir: PathBuf,
    pub dockerfile: PathBuf,
}

/// `rel` under `root`, refusing an absolute path or any `..` component — a
/// build input must stay inside the checkout.
fn checkout_relative(
    root: &Path,
    rel: &str,
    what: &str,
    module_id: &str,
) -> Result<PathBuf, String> {
    let rel_path = Path::new(rel);
    if rel_path.is_absolute()
        || rel_path
            .components()
            .any(|c| !matches!(c, Component::Normal(_) | Component::CurDir))
    {
        return Err(format!(
            "module {}: {} {:?} must be a relative path inside the checkout",
            module_id, what, rel
        ));
    }
    Ok(root.join(rel_path))
}

/// The image build inputs: `install.container.build_context` and
/// `install.container.dockerfile` (default `<build_context>/Dockerfile`),
/// both resolved under `root` and both refused outside it. The Dockerfile
/// must exist.
pub fn build_inputs(root: &Path, manifest: &ModuleManifest) -> Result<BuildInputs, String> {
    let container = manifest.install.container.as_ref();
    let rel = container
        .and_then(|c| c.build_context.as_deref())
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .ok_or_else(|| {
            format!(
                "module {}: install.container.build_context is required for container_build",
                manifest.id
            )
        })?;
    let context_dir = checkout_relative(root, rel, "build_context", &manifest.id)?;
    let dockerfile = match container
        .and_then(|c| c.dockerfile.as_deref())
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        Some(df) => checkout_relative(root, df, "dockerfile", &manifest.id)?,
        None => context_dir.join("Dockerfile"),
    };
    if !dockerfile.is_file() {
        return Err(format!(
            "module {}: Dockerfile not found: {}",
            manifest.id,
            dockerfile.display()
        ));
    }
    Ok(BuildInputs {
        context_dir,
        dockerfile,
    })
}

/// The `VARIANT` build argument for a GPU mode — the same three-way split
/// `installer_engine::resolve_variant_tag` uses for the image tag (Metal
/// has no dedicated torch wheel and builds the CPU variant).
pub fn variant_build_arg(gpu_mode: GpuMode) -> &'static str {
    match gpu_mode {
        GpuMode::Cuda => "cuda",
        GpuMode::Rocm => "rocm",
        GpuMode::Cpu | GpuMode::Metal => "cpu",
    }
}

/// The image label that records which CUDA build a `cuda` image is
/// (`cu126` / `cu128`), so a start can tell that the GPU has changed since.
pub const CUDA_BUILD_LABEL: &str = "com.vibecodedtools.cuda_build";

/// What a `cuda` image without [`CUDA_BUILD_LABEL`] is: every image built
/// before v0.2.112.
const UNLABELLED_CUDA_BUILD: &str = "cu126";

/// The two build arguments that pick a module image's PyTorch.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BuildVariant {
    /// `VARIANT`: [`variant_build_arg`].
    pub variant: &'static str,
    /// `CUDA_BUILD`: set for the `cuda` variant only, from
    /// [`cuda_build::ask`].
    pub cuda_build: Option<String>,
}

/// The build variant for `gpu_mode` (`None` = CPU). `gpu` is
/// [`cuda_build::ask`], awaited (so run at all) for [`GpuMode::Cuda`] only.
pub async fn build_variant(
    gpu_mode: Option<GpuMode>,
    gpu: impl Future<Output = Result<CudaBuild, String>>,
) -> Result<BuildVariant, String> {
    let variant = gpu_mode.map_or("cpu", variant_build_arg);
    let cuda_build = match gpu_mode {
        Some(GpuMode::Cuda) => Some(gpu.await?.build),
        _ => None,
    };
    Ok(BuildVariant {
        variant,
        cuda_build,
    })
}

/// Arguments after the engine binary for one image build.
pub fn build_argv(image_ref: &str, variant: &BuildVariant, inputs: &BuildInputs) -> Vec<String> {
    let mut argv = vec![
        "build".to_string(),
        "--build-arg".to_string(),
        format!("VARIANT={}", variant.variant),
    ];
    if let Some(build) = &variant.cuda_build {
        argv.extend([
            "--build-arg".to_string(),
            format!("CUDA_BUILD={build}"),
            "--label".to_string(),
            format!("{CUDA_BUILD_LABEL}={build}"),
        ]);
    }
    argv.extend([
        "--file".to_string(),
        inputs.dockerfile.display().to_string(),
        "--tag".to_string(),
        image_ref.to_string(),
        inputs.context_dir.display().to_string(),
    ]);
    argv
}

/// Build `image_ref` from `inputs` with `runtime` (`podman`/`docker`).
///
/// No timeout: a first build downloads the PyTorch wheel for the variant
/// and can take many minutes on a slow link (shipped timeouts are long by
/// design). A failure returns the tail of the engine's stderr. Callers that
/// can show progress use [`container_build_reporting`]; this is the same
/// build with nobody listening.
pub async fn container_build(
    runtime: &str,
    image_ref: &str,
    variant: &BuildVariant,
    inputs: &BuildInputs,
) -> Result<(), String> {
    container_build_reporting(runtime, image_ref, variant, inputs, &|_| {}).await
}

/// How much of the engine's output a failure quotes (characters).
const STDERR_TAIL_CHARS: usize = 2000;
/// Bytes of recent output kept while the build runs; always more than the
/// tail quoted ([`STDERR_TAIL_CHARS`]), even for 4-byte characters.
const STDERR_WINDOW_BYTES: usize = 4 * STDERR_TAIL_CHARS * 2;
/// Longest command text a progress message carries (characters).
const STEP_TEXT_CHARS: usize = 70;

/// How often a build with no new output reports again. One `pip install`
/// step can print nothing for many minutes; the minutes must still move.
const PROGRESS_TICK: std::time::Duration = std::time::Duration::from_secs(60);

fn shorten(text: &str, max: usize) -> String {
    let text = text.split_whitespace().collect::<Vec<_>>().join(" ");
    if text.chars().count() <= max {
        text
    } else {
        let cut: String = text.chars().take(max).collect();
        format!("{cut}…")
    }
}

/// A `n/m` token with digits on both sides.
fn is_step_count(token: &str) -> bool {
    match token.split_once('/') {
        Some((a, b)) => {
            !a.is_empty()
                && !b.is_empty()
                && a.chars().all(|c| c.is_ascii_digit())
                && b.chars().all(|c| c.is_ascii_digit())
        }
        None => false,
    }
}

/// Where a build is, read from one line of engine output.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum BuildStep {
    /// Step `done` of `total` (of `stage`, in a multi-stage build), running
    /// `command`.
    Step {
        done: u64,
        total: u64,
        stage: Option<String>,
        command: String,
    },
    /// The engine is writing the finished image.
    Export,
}

/// `"5/34"` → `(5, 34)`; a zero total or a count past the total is not a
/// step count.
fn step_count(token: &str) -> Option<(u64, u64)> {
    if !is_step_count(token) {
        return None;
    }
    let (done, total) = token.split_once('/')?;
    let (done, total) = (done.parse::<u64>().ok()?, total.parse::<u64>().ok()?);
    (total > 0 && done <= total).then_some((done, total))
}

/// What one line of build output says about where the build is, or `None`
/// for the many lines that change nothing (download chunks, `DONE`, cache
/// notes). Pure.
///
/// Docker plain: `#12 [runtime 5/34] RUN pip install ...` → step 5 of 34 of
/// stage `runtime`; `#49 exporting layers` → [`BuildStep::Export`].
/// Podman: `STEP 5/12: RUN ...` → step 5 of 12, with a `[1/2] ` stage prefix
/// in a multi-stage build (stage `stage 1/2`), and `COMMIT <tag>` at the end
/// → [`BuildStep::Export`]. Docker's builder without BuildKit:
/// `Step 5/12 : RUN ...`.
pub fn build_progress_step(line: &str) -> Option<BuildStep> {
    let line = line.trim();
    let (stage, unprefixed) = match line.strip_prefix('[').and_then(|r| r.split_once("] ")) {
        Some((stage, rest)) if is_step_count(stage) => (Some(stage), rest),
        _ => (None, line),
    };
    if unprefixed.starts_with("COMMIT ") {
        return Some(BuildStep::Export);
    }
    if let Some(rest) = unprefixed
        .strip_prefix("STEP ")
        .or_else(|| unprefixed.strip_prefix("Step "))
    {
        let (count, text) = rest.split_once(':')?;
        let (done, total) = step_count(count.trim())?;
        return Some(BuildStep::Step {
            done,
            total,
            stage: stage.map(|stage| format!("stage {stage}")),
            command: shorten(text, STEP_TEXT_CHARS),
        });
    }
    let rest = line.strip_prefix('#')?;
    let (id, rest) = rest.split_once(' ')?;
    if id.is_empty() || !id.chars().all(|c| c.is_ascii_digit()) {
        return None;
    }
    let rest = rest.trim_start();
    if rest.starts_with("exporting to image") || rest.starts_with("exporting layers") {
        return Some(BuildStep::Export);
    }
    let inner_and_text = rest.strip_prefix('[')?;
    let (inner, text) = inner_and_text.split_once(']')?;
    let mut tokens: Vec<&str> = inner.split_whitespace().collect();
    let (done, total) = tokens.pop().and_then(step_count)?;
    let command = shorten(text, STEP_TEXT_CHARS);
    if command.is_empty() {
        return None;
    }
    Some(BuildStep::Step {
        done,
        total,
        stage: tokens.first().map(|s| s.to_string()),
        command,
    })
}

/// What the running step just printed, for the engines whose output marks
/// it: Docker plain prefixes a step's own output with the step id and the
/// seconds since the step began (`#12 45.2 Downloading torch-2.11.0`), so
/// `Downloading torch-2.11.0` is what the build is doing right now. `None`
/// for every other line — Podman prints a step's output with no marker, so
/// it cannot be told apart from the engine's own notes and is not guessed.
/// Pure.
pub fn build_progress_detail(line: &str) -> Option<String> {
    let rest = line.trim().strip_prefix('#')?;
    let (id, rest) = rest.split_once(' ')?;
    if id.is_empty() || !id.chars().all(|c| c.is_ascii_digit()) {
        return None;
    }
    let (seconds, text) = rest.trim_start().split_once(' ')?;
    let is_clock = seconds.contains('.')
        && seconds.chars().all(|c| c.is_ascii_digit() || c == '.')
        && seconds.parse::<f64>().is_ok();
    if !is_clock {
        return None;
    }
    // The one cleaner of live output lines (no colour codes, the last
    // redraw frame, no bare progress bar), at the step text's width.
    // `shorten` (the step's command) cuts at the width and adds the `…`.
    crate::line_stream::display_line_within(text, STEP_TEXT_CHARS + 1)
}

/// One build progress report in the launcher's two-line shape: `line1` is
/// the step, `line2` what is happening now, `done` / `total` the step
/// count (a real total: the engine printed it). Elapsed time is NOT in the
/// text — the display computes it from the operation's start.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BuildProgress {
    pub line1: String,
    pub line2: Option<String>,
    pub done: Option<u64>,
    pub total: Option<u64>,
}

/// The report for a build that last reported `step` (`None` before the
/// first step line) and whose running step last printed `live` (see
/// [`build_progress_detail`]; `None` shows the step's command instead).
/// Pure.
pub fn build_progress_message(step: Option<&BuildStep>, live: Option<&str>) -> BuildProgress {
    match step {
        None => BuildProgress {
            line1: "Building image".to_string(),
            line2: None,
            done: None,
            total: None,
        },
        Some(BuildStep::Export) => BuildProgress {
            line1: "Building image - writing the image".to_string(),
            line2: None,
            done: None,
            total: None,
        },
        Some(BuildStep::Step {
            done,
            total,
            stage,
            command,
        }) => BuildProgress {
            line1: match stage {
                Some(stage) => format!("Building image - step {done}/{total} ({stage})"),
                None => format!("Building image - step {done}/{total}"),
            },
            line2: Some(live.unwrap_or(command).to_string()),
            done: Some(*done),
            total: Some(*total),
        },
    }
}

/// How often a step's own output may refresh `line2`. A `pip install`
/// prints hundreds of lines a second; one report every two seconds reads
/// as live without flooding the caller.
pub const LIVE_DETAIL_INTERVAL: std::time::Duration = std::time::Duration::from_secs(2);

/// Where a build is, folded from the engine's output lines: the step it
/// last announced and what that step last printed. Decides which lines
/// become a report; the reading and the timers are the caller's
/// ([`build_with_tick`]). The step's output goes through
/// [`LatestThrottle`](crate::line_stream::LatestThrottle): at most one
/// report per interval, and the newest line held back is reported when the
/// interval has passed ([`on_timer`](Self::on_timer)) or the build ends
/// ([`finish`](Self::finish)) — never dropped. Pure (the clock is passed in).
struct BuildFollower {
    step: Option<BuildStep>,
    /// What the running step last printed (line 2 of the last report).
    detail: Option<String>,
    live: crate::line_stream::LatestThrottle<String>,
}

/// What one engine line did to a [`BuildFollower`].
#[derive(Debug, PartialEq, Eq)]
enum Followed {
    /// The build moved to another step: report it (and log it).
    NewStep,
    /// The running step printed a line that is shown now: report it.
    NewDetail,
    /// Nothing to report (noise, the same step again, or a line held back).
    Nothing,
}

impl BuildFollower {
    fn new(interval: std::time::Duration) -> Self {
        Self {
            step: None,
            detail: None,
            live: crate::line_stream::LatestThrottle::new(interval),
        }
    }

    fn on_line(&mut self, line: &str, now: std::time::Instant) -> Followed {
        if let Some(new_step) = build_progress_step(line) {
            if self.step.as_ref() == Some(&new_step) {
                return Followed::Nothing;
            }
            // A line the previous step still had held back is about a step
            // that is over: the new step shows its command, then its own
            // first line at once.
            self.step = Some(new_step);
            self.detail = None;
            self.live.reset();
            return Followed::NewStep;
        }
        if !matches!(self.step, Some(BuildStep::Step { .. })) {
            return Followed::Nothing;
        }
        let Some(new_detail) = build_progress_detail(line) else {
            return Followed::Nothing;
        };
        let shown = self.live.offer(new_detail, now);
        self.show(shown)
    }

    /// When the held line becomes due (`None`: nothing is held).
    fn next_due(&self) -> Option<std::time::Instant> {
        self.live.next_due()
    }

    /// The timer for [`next_due`](Self::next_due) fired.
    fn on_timer(&mut self, now: std::time::Instant) -> Followed {
        let due = self.live.take_due(now);
        self.show(due)
    }

    /// The engine's output ended: the last held line, if any, is reported.
    fn finish(&mut self) -> Followed {
        let last = self.live.flush();
        self.show(last)
    }

    fn show(&mut self, line: Option<String>) -> Followed {
        match line {
            Some(line) => {
                self.detail = Some(line);
                Followed::NewDetail
            }
            None => Followed::Nothing,
        }
    }

    fn report(&self) -> BuildProgress {
        build_progress_message(self.step.as_ref(), self.detail.as_deref())
    }
}

/// The recent output of one engine stream, bounded: a long build prints tens
/// of thousands of lines.
#[derive(Default)]
struct OutputWindow(String);

impl OutputWindow {
    fn push(&mut self, line: &str) {
        self.0.push_str(line);
        if self.0.len() > 2 * STDERR_WINDOW_BYTES {
            let keep_from = self.0.len() - STDERR_WINDOW_BYTES;
            let cut = (keep_from..self.0.len())
                .find(|&i| self.0.is_char_boundary(i))
                .unwrap_or(self.0.len());
            self.0.drain(..cut);
        }
    }

    fn tail(&self) -> String {
        let start = self.0.chars().count().saturating_sub(STDERR_TAIL_CHARS);
        let tail: String = self.0.chars().skip(start).collect();
        tail.trim().to_string()
    }
}

/// Send every line of `stream` to `tx`, to end of file: a pipe nobody reads
/// would block the engine, and the last lines are the ones a failure needs.
async fn forward_lines(
    stream: Option<impl tokio::io::AsyncRead + Unpin>,
    is_stderr: bool,
    tx: tokio::sync::mpsc::Sender<(bool, String)>,
) {
    let Some(stream) = stream else { return };
    // The one read-until-newline loop (`line_stream::LineReader`); what is
    // this function's own is the channel with back-pressure.
    let mut reader = crate::line_stream::LineReader::new(stream);
    loop {
        match reader.next_line().await {
            Ok(None) => return,
            Ok(Some(raw)) => {
                let line = String::from_utf8_lossy(raw).into_owned();
                if tx.send((is_stderr, line)).await.is_err() {
                    return;
                }
            }
            Err(e) => {
                tracing::warn!(error = %e, "[container_build] reading build output failed");
                return;
            }
        }
    }
}

/// [`container_build`] that also tells `on_progress` where the build is:
/// a [`BuildProgress`] each time the step changes; while the running step
/// prints output the engine marks as its own, at most one every
/// [`LIVE_DETAIL_INTERVAL`] carrying the latest line — a line printed
/// inside the interval is held and reported when the interval has passed,
/// so a long `pip install` shows the download it is waiting on, not the
/// line before it; and the last report again
/// once a minute even when the engine prints nothing, so a listener always
/// hears that the build is still running. Each step change is also
/// logged, so the launcher / hub log records how far a build got.
pub async fn container_build_reporting(
    runtime: &str,
    image_ref: &str,
    variant: &BuildVariant,
    inputs: &BuildInputs,
    on_progress: &(dyn Fn(&BuildProgress) + Send + Sync),
) -> Result<(), String> {
    build_with_tick(
        runtime,
        image_ref,
        variant,
        inputs,
        on_progress,
        PROGRESS_TICK,
    )
    .await
}

/// [`container_build_reporting`] with the tick as a parameter (tests).
async fn build_with_tick(
    runtime: &str,
    image_ref: &str,
    variant: &BuildVariant,
    inputs: &BuildInputs,
    on_progress: &(dyn Fn(&BuildProgress) + Send + Sync),
    tick: std::time::Duration,
) -> Result<(), String> {
    tracing::info!(
        "[container_build] {} build {} (VARIANT={}, CUDA_BUILD={}) from {} ({})",
        runtime,
        image_ref,
        variant.variant,
        variant.cuda_build.as_deref().unwrap_or("-"),
        inputs.context_dir.display(),
        inputs.dockerfile.display()
    );
    // v0.2.111: every failure is LOGGED here (launcher / hub log), not only
    // returned: the caller turns it into a toast and a `last_error` that the
    // next install clears, so a failed build used to leave no trace on disk.
    // The build's argv carries only the image ref, the variant and two paths
    // (no secret), and the output tail is the same text the toast shows.
    //
    // Both streams are read: docker's BuildKit writes its progress to stderr,
    // podman its `STEP` lines to stdout. `BUILDKIT_PROGRESS=plain` asks
    // BuildKit for one line per event; an engine that does not know the
    // variable ignores it, where an unknown `--progress` flag would fail the
    // build (podman, also when it is installed under the name `docker`).
    let mut child = match Command::new(runtime)
        .silent()
        .args(build_argv(image_ref, variant, inputs))
        .env("BUILDKIT_PROGRESS", "plain")
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
    {
        Ok(c) => c,
        Err(e) => {
            let err = format!("spawn {} build: {}", runtime, e);
            tracing::error!(image = %image_ref, error = %err, "[container_build] image build could not start");
            return Err(err);
        }
    };

    let started = std::time::Instant::now();
    on_progress(&build_progress_message(None, None));
    let (tx, mut rx) = tokio::sync::mpsc::channel::<(bool, String)>(256);
    let read_stdout = forward_lines(child.stdout.take(), false, tx.clone());
    let read_stderr = forward_lines(child.stderr.take(), true, tx);
    let mut stdout = OutputWindow::default();
    let mut stderr = OutputWindow::default();
    let follow = async {
        let mut build = BuildFollower::new(LIVE_DETAIL_INTERVAL);
        let mut ticker = tokio::time::interval_at(tokio::time::Instant::now() + tick, tick);
        ticker.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
        loop {
            // Wakes the loop when a held line of the step's output is due.
            let held_due = build.next_due();
            let held = async {
                match held_due {
                    Some(at) => tokio::time::sleep_until(at.into()).await,
                    None => std::future::pending().await,
                }
            };
            let followed = tokio::select! {
                received = rx.recv() => {
                    match received {
                        Some((is_stderr, line)) => {
                            if is_stderr { stderr.push(&line) } else { stdout.push(&line) }
                            build.on_line(&line, std::time::Instant::now())
                        }
                        // Both streams reached end of file: the last line
                        // the step printed is reported before the result.
                        None => {
                            if build.finish() == Followed::NewDetail {
                                on_progress(&build.report());
                            }
                            break;
                        }
                    }
                }
                _ = held => build.on_timer(std::time::Instant::now()),
                // No new line for a whole tick: say again where the build is.
                _ = ticker.tick() => Followed::NewDetail,
            };
            match followed {
                Followed::Nothing => continue,
                Followed::NewStep => {
                    let report = build.report();
                    tracing::info!(
                        image = %image_ref,
                        "[container_build] {}{}",
                        report.line1,
                        report
                            .line2
                            .as_deref()
                            .map(|command| format!(": {command}"))
                            .unwrap_or_default()
                    );
                }
                Followed::NewDetail => {}
            }
            on_progress(&build.report());
        }
    };
    tokio::join!(read_stdout, read_stderr, follow);
    let status = match child.wait().await {
        Ok(s) => s,
        Err(e) => {
            let err = format!("wait for {} build: {}", runtime, e);
            tracing::error!(image = %image_ref, error = %err, "[container_build] image build could not be awaited");
            return Err(err);
        }
    };
    if status.success() {
        tracing::info!(
            image = %image_ref,
            "[container_build] built in {} s",
            started.elapsed().as_secs()
        );
        return Ok(());
    }
    // The engines report a failure on stderr; stdout only when that is empty.
    let mut tail = stderr.tail();
    if tail.is_empty() {
        tail = stdout.tail();
    }
    let code = status.code().unwrap_or(-1);
    tracing::error!(
        image = %image_ref,
        variant = variant.variant,
        exit = code,
        stderr_tail = %tail,
        "[container_build] {} build failed",
        runtime
    );
    Err(format!(
        "{} build of {} failed (exit {}): {}",
        runtime, image_ref, code, tail
    ))
}

/// Is `image_ref` in the local image store? `Err` when the engine did not
/// answer (still starting, stopped, not installed): that says nothing about the
/// image. A failed `image inspect` alone cannot tell the two apart (docker exits
/// 1 for both), so the engine must also answer a listing before the image is
/// called missing; the second inspect covers an engine that came up in between.
pub async fn image_present(runtime: &str, image_ref: &str) -> Result<bool, String> {
    async fn run(runtime: &str, args: &[&str]) -> Result<(), String> {
        let out = Command::new(runtime)
            .silent()
            .args(args)
            .stdin(Stdio::null())
            .output()
            .await
            .map_err(|e| e.to_string())?;
        if out.status.success() {
            return Ok(());
        }
        Err(String::from_utf8_lossy(&out.stderr).trim().to_string())
    }
    let inspect = ["image", "inspect", image_ref];
    if run(runtime, &inspect).await.is_ok() {
        return Ok(true);
    }
    run(runtime, &["images", "-q"]).await.map_err(|e| {
        format!(
            "{runtime} does not answer, so the bundled image {image_ref} could not be checked: {e}"
        )
    })?;
    Ok(run(runtime, &inspect).await.is_ok())
}

/// Which CUDA build the local image `image_ref` is: its [`CUDA_BUILD_LABEL`],
/// or [`UNLABELLED_CUDA_BUILD`] without one. `None` when the engine did not
/// answer.
async fn image_cuda_build(runtime: &str, image_ref: &str) -> Option<String> {
    let format = format!("{{{{index .Config.Labels \"{CUDA_BUILD_LABEL}\"}}}}");
    let out = Command::new(runtime)
        .silent()
        .args(["image", "inspect", "--format", &format, image_ref])
        .stdin(Stdio::null())
        .output()
        .await
        .ok()
        .filter(|o| o.status.success())?;
    let label = String::from_utf8_lossy(&out.stdout).trim().to_string();
    // A missing label prints as an empty line or `<no value>`.
    Some(if label.starts_with("cu") {
        label
    } else {
        UNLABELLED_CUDA_BUILD.to_string()
    })
}

/// Pure: must an image that IS present be rebuilt for this GPU? Only on
/// positive evidence: the GPU was read, the image was read, and they differ.
fn cuda_rebuild_needed(image_build: Option<&str>, gpu: &CudaBuild) -> bool {
    gpu.known && image_build.is_some_and(|b| b != gpu.build)
}

/// The outcome of [`ensure_bundled_image`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum EnsureImageOutcome {
    /// The image the start would run is already in the local store.
    Present,
    /// It was missing (pruned, or never built for this GPU variant), or was
    /// the CUDA build of another GPU, and was rebuilt from the checkout
    /// through the same build the installer uses.
    Rebuilt,
}

/// The start-path guard for `container_build` modules (v0.2.106): probe the
/// EXACT image reference the start resolves (`{install.container.image}:
/// {version}-{variant}`) and rebuild it from the checkout when it is absent,
/// or when it is a `cuda` image of the build another GPU needed (v0.2.112: the
/// GPU was replaced, or the install moved to another machine). If that second
/// rebuild fails, the present image still starts: it runs on the CPU, with a
/// warning, on a GPU it has no kernels for.
/// A no-op for every other install method ([`EnsureImageOutcome`] is only
/// meaningful together with `Ok`).
///
/// The checkout root is resolved the way the installer's build does
/// (`install_root::resolve_current_exe_without_db` — identity-checked walk
/// from this binary), so a hub running from `launcher/dist/` and the
/// launcher resolve the same checkout.
///
/// Callers surface the outcome themselves (log line + audit row); an `Err`
/// propagates to the start's existing failure surface (the module tile's
/// `last_error`, the HTTP error envelope).
///
/// This form has nobody listening to the rebuild. It is what the hub's
/// start paths call: the hub is a separate process with no channel to the
/// launcher's window or to its activity registry, so a rebuild it runs is
/// visible in the hub log only — `container_build_reporting` logs every
/// step change (`[container_build] Building image - step n/m: …`) whoever
/// listens. A start from the launcher uses
/// [`ensure_bundled_image_reporting`].
pub async fn ensure_bundled_image(
    manifest: &ModuleManifest,
    gpu_mode: Option<GpuMode>,
    runtime: &str,
) -> Result<(String, EnsureImageOutcome), String> {
    ensure_bundled_image_reporting(manifest, gpu_mode, runtime, &|_| {}).await
}

/// [`ensure_bundled_image`] that tells `on_progress` where the rebuild is
/// (the same reports as an install's build; nothing is reported when the
/// image is present — there is no build).
pub async fn ensure_bundled_image_reporting(
    manifest: &ModuleManifest,
    gpu_mode: Option<GpuMode>,
    runtime: &str,
    on_progress: &(dyn Fn(&BuildProgress) + Send + Sync),
) -> Result<(String, EnsureImageOutcome), String> {
    if manifest.install.method != InstallMethod::ContainerBuild {
        return Ok((String::new(), EnsureImageOutcome::Present));
    }
    let root = crate::services::install_root::resolve_current_exe_without_db()
        .map_err(|e| format!("cannot locate the orchestrator checkout: {e}"))?
        .path;
    let gpu = cuda_build::ask(&root);
    ensure_bundled_image_in_reporting(&root, manifest, gpu_mode, runtime, gpu, on_progress).await
}

/// [`ensure_bundled_image`] against an explicit checkout root (what the
/// resolver supplies in production; tests pass a tempdir) and an explicit GPU
/// answer (`gpu`: [`cuda_build::ask`] in production).
pub async fn ensure_bundled_image_in(
    root: &Path,
    manifest: &ModuleManifest,
    gpu_mode: Option<GpuMode>,
    runtime: &str,
    gpu: impl Future<Output = Result<CudaBuild, String>>,
) -> Result<(String, EnsureImageOutcome), String> {
    ensure_bundled_image_in_reporting(root, manifest, gpu_mode, runtime, gpu, &|_| {}).await
}

/// [`ensure_bundled_image_in`] with a listener for the rebuild (a missing
/// image, or a `cuda` image of another GPU's build): the ONE body of the
/// start-path guard.
pub async fn ensure_bundled_image_in_reporting(
    root: &Path,
    manifest: &ModuleManifest,
    gpu_mode: Option<GpuMode>,
    runtime: &str,
    gpu: impl Future<Output = Result<CudaBuild, String>>,
    on_progress: &(dyn Fn(&BuildProgress) + Send + Sync),
) -> Result<(String, EnsureImageOutcome), String> {
    if manifest.install.method != InstallMethod::ContainerBuild {
        return Ok((String::new(), EnsureImageOutcome::Present));
    }
    let inputs = build_inputs(root, manifest)?;
    // The SAME image reference every start path runs (one resolver: base tag
    // from version/ref + the GPU-variant suffix), so the built tag and the
    // started tag cannot disagree.
    let image_ref = resolve_image_ref(
        "{install.container.image}:{install.container.tag}",
        manifest,
        gpu_mode,
    )?;
    // One build of an image at a time: a second start waits here and then finds
    // the image the first one built.
    let lock = image_lock(&image_ref);
    let _building = lock.lock().await;
    let present = image_present(runtime, &image_ref).await?;
    if present && gpu_mode != Some(GpuMode::Cuda) {
        return Ok((image_ref, EnsureImageOutcome::Present));
    }
    if present {
        match rebuild_for_this_gpu(gpu, &inputs, &image_ref, runtime, on_progress).await {
            Ok(true) => return Ok((image_ref, EnsureImageOutcome::Rebuilt)),
            Ok(false) => {}
            Err(e) => tracing::warn!(
                module_id = %manifest.id,
                image = %image_ref,
                error = %e,
                "[container_build] could not match the image to this machine's GPU; \
                 starting the image that is there"
            ),
        }
        return Ok((image_ref, EnsureImageOutcome::Present));
    }
    tracing::warn!(
        module_id = %manifest.id,
        image = %image_ref,
        "[container_build] image missing for start (pruned, or built for another \
         GPU variant); rebuilding from {}",
        root.display()
    );
    let rebuilt = async {
        let variant = build_variant(gpu_mode, gpu).await?;
        container_build_reporting(runtime, &image_ref, &variant, &inputs, on_progress).await
    };
    rebuilt.await.map_err(|e| {
        format!("the bundled image {image_ref} is missing and could not be rebuilt: {e}")
    })?;
    Ok((image_ref, EnsureImageOutcome::Rebuilt))
}

/// This process's lock for `image_ref`; a handful of entries at most.
fn image_lock(image_ref: &str) -> std::sync::Arc<tokio::sync::Mutex<()>> {
    use std::collections::HashMap;
    use std::sync::{Arc, Mutex, OnceLock};
    static LOCKS: OnceLock<Mutex<HashMap<String, Arc<tokio::sync::Mutex<()>>>>> = OnceLock::new();
    LOCKS
        .get_or_init(Default::default)
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .entry(image_ref.to_string())
        .or_default()
        .clone()
}

/// Rebuild the present `cuda` image `image_ref` when it is not the build this
/// machine's GPU needs. `Ok(true)` = rebuilt, `Ok(false)` = nothing to do.
async fn rebuild_for_this_gpu(
    gpu: impl Future<Output = Result<CudaBuild, String>>,
    inputs: &BuildInputs,
    image_ref: &str,
    runtime: &str,
    on_progress: &(dyn Fn(&BuildProgress) + Send + Sync),
) -> Result<bool, String> {
    let gpu = gpu.await?;
    let image_build = image_cuda_build(runtime, image_ref).await;
    if !cuda_rebuild_needed(image_build.as_deref(), &gpu) {
        return Ok(false);
    }
    tracing::warn!(
        image = %image_ref,
        "[container_build] the image is the {} build, this machine's GPU needs {}; rebuilding",
        image_build.as_deref().unwrap_or("?"),
        gpu.build
    );
    let variant = BuildVariant {
        variant: variant_build_arg(GpuMode::Cuda),
        cuda_build: Some(gpu.build),
    };
    container_build_reporting(runtime, image_ref, &variant, inputs, on_progress).await?;
    Ok(true)
}

#[cfg(test)]
mod tests {
    use super::*;

    // ─── live output: which of a step's lines are reported, and when ────

    fn follower_at_a_pip_step() -> (BuildFollower, std::time::Instant) {
        let mut build = BuildFollower::new(LIVE_DETAIL_INTERVAL);
        let t0 = std::time::Instant::now();
        assert_eq!(
            build.on_line("#12 [runtime 6/34] RUN pip install torch\n", t0),
            Followed::NewStep
        );
        assert_eq!(
            build.report().line2.as_deref(),
            Some("RUN pip install torch")
        );
        (build, t0)
    }

    /// pip prints `Collecting` and the `Downloading` line milliseconds
    /// apart, then nothing for the whole download: the line shown during
    /// the download must be the Downloading one.
    #[test]
    fn the_line_before_a_long_silence_is_reported_when_its_interval_passes() {
        use std::time::Duration;
        let (mut build, t0) = follower_at_a_pip_step();
        let ms = |n| t0 + Duration::from_millis(n);
        assert_eq!(
            build.on_line("#12 0.412 Collecting torch==2.11.0\n", ms(400)),
            Followed::NewDetail
        );
        assert_eq!(
            build.on_line(
                "#12 0.420   Downloading torch-2.11.0-cp312-none-any.whl (2.4 GB)\n",
                ms(410)
            ),
            Followed::Nothing,
            "inside the interval: held, not reported yet"
        );
        assert_eq!(
            build.report().line2.as_deref(),
            Some("Collecting torch==2.11.0")
        );
        assert_eq!(build.next_due(), Some(ms(400) + LIVE_DETAIL_INTERVAL));
        assert_eq!(build.on_timer(ms(1000)), Followed::Nothing, "too early");
        assert_eq!(build.on_timer(ms(2400)), Followed::NewDetail);
        assert_eq!(
            build.report().line2.as_deref(),
            Some("Downloading torch-2.11.0-cp312-none-any.whl (2.4 GB)")
        );
        // Reported once: nothing is held any more.
        assert_eq!(build.next_due(), None);
        assert_eq!(build.finish(), Followed::Nothing);
    }

    #[test]
    fn the_final_line_of_a_build_is_reported_when_the_output_ends() {
        use std::time::Duration;
        let (mut build, t0) = follower_at_a_pip_step();
        build.on_line("#12 0.4 Collecting torch\n", t0);
        build.on_line(
            "#12 0.5 Successfully installed torch-2.11.0\n",
            t0 + Duration::from_millis(100),
        );
        assert_eq!(build.finish(), Followed::NewDetail);
        assert_eq!(
            build.report().line2.as_deref(),
            Some("Successfully installed torch-2.11.0")
        );
    }

    #[test]
    fn a_new_step_drops_the_held_line_of_the_step_before_it() {
        use std::time::Duration;
        let (mut build, t0) = follower_at_a_pip_step();
        let ms = |n| t0 + Duration::from_millis(n);
        build.on_line("#12 0.4 Collecting torch\n", ms(0));
        build.on_line("#12 0.5 Downloading torch (2.4 GB)\n", ms(10));
        assert_eq!(
            build.on_line("#13 [runtime 7/34] COPY app /app\n", ms(20)),
            Followed::NewStep
        );
        assert_eq!(build.next_due(), None);
        assert_eq!(build.on_timer(ms(5000)), Followed::Nothing);
        assert_eq!(build.report().line2.as_deref(), Some("COPY app /app"));
        // The new step's first line is shown at once, whatever the clock.
        assert_eq!(
            build.on_line("#13 0.1 copying files\n", ms(30)),
            Followed::NewDetail
        );
        // The same step announced again, and noise, report nothing.
        assert_eq!(
            build.on_line("#13 [runtime 7/34] COPY app /app\n", ms(40)),
            Followed::Nothing
        );
        assert_eq!(
            build.on_line("#13 0.2 ━━━━━━━━━━\n", ms(5000)),
            Followed::Nothing
        );
    }

    #[test]
    fn output_before_the_first_step_is_not_a_detail() {
        let mut build = BuildFollower::new(LIVE_DETAIL_INTERVAL);
        let now = std::time::Instant::now();
        assert_eq!(build.on_line("#1 0.1 resolving\n", now), Followed::Nothing);
        assert_eq!(build.report().line2, None);
    }

    #[test]
    fn a_step_output_line_is_cleaned_and_cut_at_the_step_width() {
        assert_eq!(
            build_progress_detail("#12 4.2 \u{1b}[32mDownloading 10%\rDownloading 55%\r")
                .as_deref(),
            Some("Downloading 55%")
        );
        let long = format!(
            "#12 4.2 Installing collected packages: {}",
            "pkg, ".repeat(40)
        );
        let got = build_progress_detail(&long).expect("a line");
        assert_eq!(got.chars().count(), STEP_TEXT_CHARS + 1);
        assert!(got.ends_with('…'));
    }

    // ─── build progress: what a line of engine output says ──────────────

    fn step(done: u64, total: u64, stage: Option<&str>, command: &str) -> BuildStep {
        BuildStep::Step {
            done,
            total,
            stage: stage.map(str::to_string),
            command: command.to_string(),
        }
    }

    #[test]
    fn a_docker_step_line_names_the_step_the_stage_and_the_command() {
        assert_eq!(
            build_progress_step(
                "#32 [runtime 18/34] COPY --chown=app:app claude_mcp_servers/rl_reranker/online_learning.py          /app/rl_reranker/online_learning.py"
            ),
            Some(step(
                18,
                34,
                Some("runtime"),
                "COPY --chown=app:app claude_mcp_servers/rl_reranker/online_learning.py…"
            ))
        );
        assert_eq!(
            build_progress_step("#7 [3/9] RUN pip install torch"),
            Some(step(3, 9, None, "RUN pip install torch"))
        );
    }

    #[test]
    fn the_export_at_the_end_is_reported() {
        assert_eq!(
            build_progress_step("#49 exporting to image"),
            Some(BuildStep::Export)
        );
        assert_eq!(
            build_progress_step("#49 exporting layers 105.2s done"),
            Some(BuildStep::Export)
        );
    }

    #[test]
    fn a_podman_step_line_is_read_too() {
        assert_eq!(
            build_progress_step("STEP 5/12: RUN pip install --no-cache-dir -r requirements.txt"),
            Some(step(
                5,
                12,
                None,
                "RUN pip install --no-cache-dir -r requirements.txt"
            ))
        );
    }

    /// Podman prefixes the stage in a multi-stage build (the reranker's is
    /// one) and ends with `COMMIT`; docker without BuildKit writes `Step`.
    #[test]
    fn the_other_builders_lines_are_read_too() {
        let staged = build_progress_step("[2/2] STEP 5/12: COPY a b");
        assert_eq!(staged, Some(step(5, 12, Some("stage 2/2"), "COPY a b")));
        assert_eq!(
            build_progress_message(staged.as_ref(), None).line1,
            "Building image - step 5/12 (stage 2/2)"
        );
        assert_eq!(
            build_progress_step("[2/2] COMMIT localhost/x:1"),
            Some(BuildStep::Export)
        );
        assert_eq!(
            build_progress_step("COMMIT localhost/x:1"),
            Some(BuildStep::Export)
        );
        assert_eq!(
            build_progress_step("Step 5/12 : RUN x"),
            Some(step(5, 12, None, "RUN x"))
        );
    }

    /// Run a build against a shell script standing in for the engine;
    /// returns the result and every progress report.
    #[cfg(unix)]
    async fn run_script_build(
        body: &str,
        tick: std::time::Duration,
    ) -> (Result<(), String>, Vec<BuildProgress>) {
        let root = checkout_with();
        let engine = script(root.path(), "engine", body);
        let inputs = build_inputs(root.path(), &manifest()).unwrap();
        let seen = std::sync::Mutex::new(Vec::new());
        let result = build_with_tick(
            engine.to_str().unwrap(),
            "img:1",
            &BuildVariant {
                variant: "cpu",
                cuda_build: None,
            },
            &inputs,
            &|m| seen.lock().unwrap().push(m.clone()),
            tick,
        )
        .await;
        (result, seen.into_inner().unwrap())
    }

    /// Podman writes its steps to stdout and the failure to stderr. Both
    /// pipes carry more than a pipe buffer, so one left unread hangs here.
    #[cfg(unix)]
    #[tokio::test]
    async fn stdout_steps_are_reported_and_the_last_stderr_line_reaches_the_user() {
        let (result, seen) = run_script_build(
            "#!/bin/sh\necho '[1/2] STEP 3/9: RUN pip install torch'\n\
             i=0; while [ $i -lt 3000 ]; do\n\
             echo \"out $i ........................................\"\n\
             echo \"err $i ........................................\" >&2\n\
             i=$((i+1)); done\necho 'ERROR: the real reason' >&2\nexit 3\n",
            std::time::Duration::from_secs(60),
        )
        .await;
        let err = result.unwrap_err();
        assert!(
            err.contains("exit 3") && err.ends_with("ERROR: the real reason"),
            "{err}"
        );
        assert!(
            seen.iter()
                .any(|m| m.line1 == "Building image - step 3/9 (stage 1/2)"
                    && m.line2.as_deref() == Some("RUN pip install torch")
                    && (m.done, m.total) == (Some(3), Some(9))),
            "{seen:?}"
        );
    }

    /// One step that prints nothing still reports.
    #[cfg(unix)]
    #[tokio::test]
    async fn a_silent_step_keeps_reporting() {
        let (result, seen) = run_script_build(
            "#!/bin/sh\necho 'STEP 3/9: RUN pip install torch'\nsleep 1\n",
            std::time::Duration::from_millis(100),
        )
        .await;
        result.unwrap();
        let repeats = seen.iter().filter(|m| m.line1.contains("step 3/9")).count();
        assert!(repeats >= 3, "{seen:?}");
    }

    #[test]
    fn lines_that_change_nothing_are_ignored() {
        for line in [
            "#32 DONE 0.0s",
            "#5 sha256:572cebbc2b15 1.05GB / 2.48GB 45.2s",
            "#1 [internal] load build definition from Dockerfile",
            "#12 [runtime 5/34]",
            "Collecting torch==2.5.1",
            "STEP five: RUN x",
            // A count that cannot be a step: no total, or past the total.
            "#7 [3/0] RUN x",
            "#7 [9/3] RUN x",
            "STEP 4/0: RUN x",
            "",
        ] {
            assert_eq!(build_progress_step(line), None, "{line:?}");
        }
    }

    #[test]
    fn a_steps_own_output_is_the_live_detail() {
        assert_eq!(
            build_progress_detail(
                "#12 45.23 Downloading torch-2.11.0-cp312-manylinux.whl (2.4 GB)"
            )
            .as_deref(),
            Some("Downloading torch-2.11.0-cp312-manylinux.whl (2.4 GB)")
        );
        assert_eq!(
            build_progress_detail(
                "#12 301.7 Installing collected packages: transformers, sentence-transformers\n"
            )
            .as_deref(),
            Some("Installing collected packages: transformers, sentence-transformers")
        );
        let long = format!("#3 1.0 {}", "x".repeat(200));
        assert_eq!(
            build_progress_detail(&long).unwrap().chars().count(),
            STEP_TEXT_CHARS + 1,
            "a long line is cut"
        );
    }

    #[test]
    fn engine_notes_are_not_a_steps_output() {
        for line in [
            // No clock after the step id: the engine's own lines.
            "#12 DONE 45.2s",
            "#12 CACHED",
            "#5 sha256:572cebbc2b15 1.05GB / 2.48GB 45.2s",
            "#12 [runtime 5/34] RUN pip install torch",
            "#49 exporting layers 105.2s done",
            "#12 extracting sha256:572cebbc2b15",
            // A clock but nothing to read.
            "#12 45.2 ",
            "#12 45.2    ━━━━━━━━━━━━━━━━",
            // Podman prints a step's output unmarked: not guessed.
            "Collecting torch==2.5.1",
            "--> Using cache 3f2a",
            "STEP 5/12: RUN x",
            "",
        ] {
            assert_eq!(build_progress_detail(line), None, "{line:?}");
        }
    }

    #[test]
    fn the_report_puts_the_step_on_line_one_and_the_work_on_line_two() {
        assert_eq!(
            build_progress_message(None, None),
            BuildProgress {
                line1: "Building image".to_string(),
                line2: None,
                done: None,
                total: None,
            }
        );
        let pip = step(3, 9, None, "RUN pip install torch");
        assert_eq!(
            build_progress_message(Some(&pip), None),
            BuildProgress {
                line1: "Building image - step 3/9".to_string(),
                line2: Some("RUN pip install torch".to_string()),
                done: Some(3),
                total: Some(9),
            }
        );
        // What the step printed replaces its command on line two.
        assert_eq!(
            build_progress_message(Some(&pip), Some("Downloading torch-2.11.0 (2.4 GB)")),
            BuildProgress {
                line1: "Building image - step 3/9".to_string(),
                line2: Some("Downloading torch-2.11.0 (2.4 GB)".to_string()),
                done: Some(3),
                total: Some(9),
            }
        );
        // A multi-stage build names the stage its count belongs to.
        assert_eq!(
            build_progress_message(Some(&step(18, 34, Some("runtime"), "COPY a b")), None).line1,
            "Building image - step 18/34 (runtime)"
        );
    }

    #[test]
    fn the_report_never_carries_elapsed_time_or_an_invented_total() {
        let export = build_progress_message(Some(&BuildStep::Export), Some("ignored"));
        assert_eq!(
            export,
            BuildProgress {
                line1: "Building image - writing the image".to_string(),
                line2: None,
                done: None,
                total: None,
            }
        );
        for report in [
            build_progress_message(None, None),
            export,
            build_progress_message(Some(&step(3, 9, None, "RUN x")), None),
        ] {
            assert!(
                !report.line1.contains("min"),
                "the display adds the minutes, not the build: {report:?}"
            );
        }
    }

    const MANIFEST: &str = r#"{
        "manifest_version": 1,
        "id": "vct-rl-reranker",
        "name": "RL Reranker",
        "version": "0.3.0",
        "description": "x",
        "category": "core",
        "compatibility": { "hosts": ["base"] },
        "license": { "required": false },
        "install": {
            "method": "container_build",
            "container": {
                "image": "localhost/vco-rl-reranker",
                "tag_from_version": true,
                "build_context": ".",
                "dockerfile": "claude_mcp_servers/rl_reranker/Dockerfile"
            },
            "scope": "global"
        },
        "runtime": {
            "type": "service",
            "gpu_image_variants": {
                "cuda": "{version}-cuda",
                "rocm": "{version}-rocm",
                "cpu": "{version}-cpu"
            }
        }
    }"#;

    fn manifest() -> ModuleManifest {
        serde_json::from_str(MANIFEST).expect("fixture manifest parses")
    }

    fn checkout_with() -> tempfile::TempDir {
        let root = tempfile::tempdir().unwrap();
        let df = root
            .path()
            .join("claude_mcp_servers/rl_reranker/Dockerfile");
        std::fs::create_dir_all(df.parent().unwrap()).unwrap();
        std::fs::write(&df, "FROM scratch\n").unwrap();
        root
    }

    #[cfg(unix)]
    fn script(dir: &Path, name: &str, body: &str) -> PathBuf {
        use std::os::unix::fs::PermissionsExt;
        let path = dir.join(name);
        std::fs::write(&path, body).unwrap();
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o755)).unwrap();
        path
    }

    /// A GPU answer, as `cuda_build::ask` gives it.
    async fn gpu(build: &str, known: bool) -> Result<CudaBuild, String> {
        Ok(CudaBuild {
            build: build.to_string(),
            known,
        })
    }

    /// The answer of a mode that must not ask.
    async fn no_gpu_question() -> Result<CudaBuild, String> {
        panic!("asked which CUDA build the GPU needs for a non-CUDA image")
    }

    /// An engine that holds a `cuda` image labelled `label` and records the
    /// argv of every build; its build exits with `build_exit`.
    #[cfg(unix)]
    fn engine_with_cuda_image(dir: &Path, label: &str, build_exit: u8) -> PathBuf {
        script(
            dir,
            "cuda-engine",
            &format!(
                "#!/bin/sh\ncase \"$1\" in image) echo '{label}';; \
                 build) echo \"$*\" >> '{}'; exit {build_exit};; esac\n",
                dir.join("builds.txt").display()
            ),
        )
    }

    #[cfg(unix)]
    async fn ensure_cuda(
        label: &str,
        build_exit: u8,
        answer: impl Future<Output = Result<CudaBuild, String>>,
    ) -> (EnsureImageOutcome, String) {
        let root = checkout_with();
        let engine = engine_with_cuda_image(root.path(), label, build_exit);
        let (_, outcome) = ensure_bundled_image_in(
            root.path(),
            &manifest(),
            Some(GpuMode::Cuda),
            engine.to_str().unwrap(),
            answer,
        )
        .await
        .unwrap();
        let builds = std::fs::read_to_string(root.path().join("builds.txt")).unwrap_or_default();
        (outcome, builds)
    }

    /// The GPU was replaced: the image that is there is another GPU's build.
    /// An image from before v0.2.112 has no label and is the cu126 build.
    #[cfg(unix)]
    #[tokio::test]
    async fn a_cuda_image_of_another_gpu_is_rebuilt_for_this_one() {
        for (label, needed) in [
            ("", "cu128"),
            ("<no value>", "cu128"),
            ("cu126", "cu128"),
            ("cu128", "cu126"),
        ] {
            let (outcome, builds) = ensure_cuda(label, 0, gpu(needed, true)).await;
            assert_eq!(outcome, EnsureImageOutcome::Rebuilt, "{label:?}");
            assert!(
                builds.contains(&format!(
                    "--build-arg VARIANT=cuda --build-arg CUDA_BUILD={needed} \
                     --label com.vibecodedtools.cuda_build={needed}"
                )),
                "{builds}"
            );
        }
    }

    /// The right build, and a GPU that could not be read, build nothing.
    #[cfg(unix)]
    #[tokio::test]
    async fn a_cuda_image_is_kept_without_evidence_against_it() {
        for (label, build, known) in [
            ("", "cu126", true),
            ("cu128", "cu128", true),
            ("cu128", "cu126", false),
        ] {
            let (outcome, builds) = ensure_cuda(label, 0, gpu(build, known)).await;
            assert_eq!(
                (outcome, builds.as_str()),
                (EnsureImageOutcome::Present, "")
            );
        }
    }

    /// Neither a failed rebuild nor a failed question takes away a module
    /// that has an image to run.
    #[cfg(unix)]
    #[tokio::test]
    async fn a_present_image_starts_when_it_cannot_be_matched() {
        let (outcome, builds) = ensure_cuda("cu126", 7, gpu("cu128", true)).await;
        assert_eq!(outcome, EnsureImageOutcome::Present);
        assert!(builds.contains("CUDA_BUILD=cu128"), "{builds}");
        let (outcome, builds) = ensure_cuda("cu126", 0, async { Err("no python".into()) }).await;
        assert_eq!(
            (outcome, builds.as_str()),
            (EnsureImageOutcome::Present, "")
        );
    }

    /// A fake container engine: `image inspect <ref>` answers from a
    /// state file (a line "present" = exit 0); `build ...` appends its
    /// `--tag <ref>` to the same file. Lets the ensure step run its real
    /// argv against a real subprocess with no engine installed.
    fn fake_runtime(dir: &Path, present: bool) -> PathBuf {
        #[cfg(windows)]
        {
            // The `.cmd` twin of the POSIX shim below, same contract. Batch
            // files are written with CRLF (cmd.exe parses LF-only files
            // unreliably around labels and blocks). The script finds its own
            // state file next to itself (`%~dp0`), so no path is embedded in
            // the text; "image inspect" is answered by a marker FILE rather
            // than by grepping the state, and `build` appends its arguments
            // to the state file. The redirect is written BEFORE the command
            // (`>>"%STATE%" echo …`): after it, an argument ending in a digit
            // would stand next to `>>`, which cmd reads as a file-descriptor
            // redirect.
            let state = dir.join("state.txt");
            std::fs::write(&state, if present { "present\n" } else { "" }).unwrap();
            if present {
                std::fs::write(dir.join("state.txt.present"), b"").unwrap();
            }
            let script = dir.join("fake-engine.cmd");
            let body = [
                "@echo off",
                "set \"STATE=%~dp0state.txt\"",
                "if not \"%1 %2\"==\"image inspect\" goto build",
                "if exist \"%STATE%.present\" exit /b 0",
                "exit /b 1",
                ":build",
                "if /i not \"%~1\"==\"build\" exit /b 0",
                ">>\"%STATE%\" echo %*",
                "exit /b 0",
            ]
            .join("\r\n");
            std::fs::write(&script, body).unwrap();
            script
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let state = dir.join("state.txt");
            std::fs::write(&state, if present { "present\n" } else { "" }).unwrap();
            let script = dir.join("fake-engine");
            let body = format!(
                "#!/bin/sh\nSTATE={}\ncase \"$1 $2\" in\n  'image inspect') grep -qx present \
                 \"$STATE\" && exit 0 || exit 1;;\n  build*) echo \"$*\" >> \"$STATE\"; exit 0;;\n\
                 *) exit 0;;\nesac\n",
                state.display()
            );
            std::fs::write(&script, body).unwrap();
            let mut perms = std::fs::metadata(&script).unwrap().permissions();
            perms.set_mode(0o755);
            std::fs::set_permissions(&script, perms).unwrap();
            script
        }
        // Other hosts (neither Windows nor Unix): the tests that need the
        // fake engine are `cfg(any(unix, windows))` below, so this is
        // unreachable. It panics only if a new platform is added without a
        // shim — a compile-time-visible gap, never a silent pass.
        #[cfg(not(any(unix, windows)))]
        {
            let _ = (dir, present);
            panic!("no fake container engine for this platform");
        }
    }

    #[cfg(any(unix, windows))]
    #[tokio::test]
    async fn a_present_image_is_not_rebuilt() {
        let root = checkout_with();
        let bin = fake_runtime(root.path(), true);
        let (image, outcome) = ensure_bundled_image_in(
            root.path(),
            &manifest(),
            Some(GpuMode::Cpu),
            bin.to_str().unwrap(),
            no_gpu_question(),
        )
        .await
        .unwrap();
        assert_eq!(outcome, EnsureImageOutcome::Present);
        assert_eq!(image, "localhost/vco-rl-reranker:0.3.0-cpu");
        // No build ran: the state file still holds only "present".
        assert_eq!(
            std::fs::read_to_string(root.path().join("state.txt")).unwrap(),
            "present\n"
        );
    }

    #[cfg(any(unix, windows))]
    #[tokio::test]
    async fn a_missing_image_is_rebuilt_with_the_installer_build_argv() {
        let root = checkout_with();
        let bin = fake_runtime(root.path(), false);
        let (image, outcome) = ensure_bundled_image_in(
            root.path(),
            &manifest(),
            Some(GpuMode::Cuda),
            bin.to_str().unwrap(),
            gpu("cu128", true),
        )
        .await
        .unwrap();
        assert_eq!(outcome, EnsureImageOutcome::Rebuilt);
        // The exact variant tag this start resolves is the one built.
        assert_eq!(image, "localhost/vco-rl-reranker:0.3.0-cuda");
        // The build the ensure ran IS the installer's build (same argv
        // shape): the recorded `--tag <ref>` pair names the variant ref.
        let state = std::fs::read_to_string(root.path().join("state.txt")).unwrap();
        assert!(
            state.contains("--tag localhost/vco-rl-reranker:0.3.0-cuda"),
            "{state}"
        );
        // ... and the build argument is the one it was told.
        assert!(state.contains("CUDA_BUILD=cu128"), "{state}");
    }

    /// The start-path guard tells its listener about a rebuild and stays
    /// silent when there is none.
    #[cfg(any(unix, windows))]
    #[tokio::test]
    async fn a_rebuild_for_start_is_reported_and_a_present_image_is_not() {
        let reports = std::sync::Mutex::new(Vec::<BuildProgress>::new());
        let listen = |p: &BuildProgress| reports.lock().unwrap().push(p.clone());

        let root = checkout_with();
        let bin = fake_runtime(root.path(), true);
        ensure_bundled_image_in_reporting(
            root.path(),
            &manifest(),
            Some(GpuMode::Cpu),
            bin.to_str().unwrap(),
            no_gpu_question(),
            &listen,
        )
        .await
        .unwrap();
        assert!(reports.lock().unwrap().is_empty(), "no build, no report");

        let root = checkout_with();
        let bin = fake_runtime(root.path(), false);
        let (_, outcome) = ensure_bundled_image_in_reporting(
            root.path(),
            &manifest(),
            Some(GpuMode::Cpu),
            bin.to_str().unwrap(),
            no_gpu_question(),
            &listen,
        )
        .await
        .unwrap();
        assert_eq!(outcome, EnsureImageOutcome::Rebuilt);
        let reports = reports.lock().unwrap();
        assert_eq!(
            reports.first().map(|p| p.line1.as_str()),
            Some("Building image"),
            "the rebuild announces itself before its first step"
        );
    }

    /// v0.2.112: a `cuda` image of another GPU's build is rebuilt at start,
    /// and that rebuild reports like the one of a missing image.
    #[cfg(unix)]
    #[tokio::test]
    async fn a_rebuild_for_another_gpu_is_reported_too() {
        let reports = std::sync::Mutex::new(Vec::<BuildProgress>::new());
        let root = checkout_with();
        let engine = engine_with_cuda_image(root.path(), "cu126", 0);
        let (_, outcome) = ensure_bundled_image_in_reporting(
            root.path(),
            &manifest(),
            Some(GpuMode::Cuda),
            engine.to_str().unwrap(),
            gpu("cu128", true),
            &|p| reports.lock().unwrap().push(p.clone()),
        )
        .await
        .unwrap();
        assert_eq!(outcome, EnsureImageOutcome::Rebuilt);
        assert_eq!(
            reports.lock().unwrap().first().map(|p| p.line1.clone()),
            Some("Building image".to_string())
        );
    }

    ///
    /// v0.2.112: the body used to sit WHOLLY inside `#[cfg(unix)]`, so on
    /// Windows this test ran, asserted nothing and passed. The Windows
    /// branch below runs the same assertions (it could not until the fake
    /// engine stopped being `unimplemented!()` there).
    #[cfg(any(unix, windows))]
    #[tokio::test]
    async fn a_build_failure_fails_the_ensure_loudly() {
        let root = checkout_with();
        // An "engine" whose build always fails.
        #[cfg(windows)]
        {
            let script = root.path().join("failing-engine.cmd");
            let body = [
                "@echo off",
                "if /i not \"%~1\"==\"build\" goto not_build",
                "1>&2 echo boom",
                "exit /b 7",
                ":not_build",
                "if /i \"%~1\"==\"image\" exit /b 1",
                "exit /b 0",
            ]
            .join("\r\n");
            std::fs::write(&script, body).unwrap();
            let capture = crate::test_logs::LogCapture::start();
            let err = ensure_bundled_image_in(
                root.path(),
                &manifest(),
                Some(GpuMode::Cpu),
                script.to_str().unwrap(),
                no_gpu_question(),
            )
            .await
            .unwrap_err();
            assert!(err.contains("failed") && err.contains("boom"), "{err}");
            let lines = capture.lines();
            assert!(
                lines.iter().any(|l| l.contains("build failed")
                    && l.contains("exit=7")
                    && l.contains("stderr_tail=boom")
                    && l.contains("localhost/vco-rl-reranker:0.3.0-cpu")),
                "no log line for the failed build: {lines:#?}"
            );
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let script = root.path().join("failing-engine");
            std::fs::write(
                &script,
                "#!/bin/sh\ncase \"$1\" in build) echo boom >&2; exit 7;; \
                                    image) exit 1;; *) exit 0;; esac\n",
            )
            .unwrap();
            let mut perms = std::fs::metadata(&script).unwrap().permissions();
            perms.set_mode(0o755);
            std::fs::set_permissions(&script, perms).unwrap();
            let capture = crate::test_logs::LogCapture::start();
            let err = ensure_bundled_image_in(
                root.path(),
                &manifest(),
                Some(GpuMode::Cpu),
                script.to_str().unwrap(),
                no_gpu_question(),
            )
            .await
            .unwrap_err();
            assert!(err.contains("failed") && err.contains("boom"), "{err}");
            // v0.2.111: the failure is LOGGED with the failing step and the
            // engine's stderr tail, not only returned to the toast.
            let lines = capture.lines();
            assert!(
                lines.iter().any(|l| l.contains("build failed")
                    && l.contains("exit=7")
                    && l.contains("stderr_tail=boom")
                    && l.contains("localhost/vco-rl-reranker:0.3.0-cpu")),
                "no log line for the failed build: {lines:#?}"
            );
        }
    }

    /// v0.2.111: an engine that cannot even be spawned is logged too.
    #[tokio::test]
    async fn an_engine_that_cannot_start_is_logged() {
        let root = checkout_with();
        let inputs = build_inputs(root.path(), &manifest()).unwrap();
        let cpu = BuildVariant {
            variant: "cpu",
            cuda_build: None,
        };
        let capture = crate::test_logs::LogCapture::start();
        let err = container_build("no-such-engine-v02111", "img:1", &cpu, &inputs)
            .await
            .unwrap_err();
        assert!(err.contains("spawn no-such-engine-v02111 build"), "{err}");
        let lines = capture.lines();
        assert!(
            lines
                .iter()
                .any(|l| l.contains("could not start") && l.contains(&err)),
            "no log line for the unstartable engine: {lines:#?}"
        );
    }

    #[tokio::test]
    async fn non_build_modules_are_a_no_op() {
        let mut m = manifest();
        m.install.method = InstallMethod::ContainerPull;
        // A runtime that does not exist: the no-op path must never spawn it.
        let (image, outcome) = ensure_bundled_image_in(
            Path::new("/nonexistent"),
            &m,
            None,
            "no-such-engine",
            no_gpu_question(),
        )
        .await
        .unwrap();
        assert_eq!(outcome, EnsureImageOutcome::Present);
        assert_eq!(image, "");
    }

    #[tokio::test]
    async fn an_engine_that_cannot_answer_is_not_a_missing_image() {
        assert!(image_present("no-such-engine", "x:y").await.is_err());
    }

    /// An engine still starting at hub boot fails every command. The start is
    /// refused with its own error; no build is attempted.
    #[cfg(any(unix, windows))]
    #[tokio::test]
    async fn a_starting_engine_refuses_the_start_and_builds_nothing() {
        let root = checkout_with();
        let builds = root.path().join("builds.txt");
        #[cfg(unix)]
        let engine = script(
            root.path(),
            "starting-engine",
            &format!(
                "#!/bin/sh\n[ \"$1\" = build ] && echo x >> '{}'\n\
                 echo 'cannot connect to the engine' >&2\nexit 1\n",
                builds.display()
            ),
        );
        #[cfg(windows)]
        let engine = {
            let path = root.path().join("starting-engine.cmd");
            let body = [
                "@echo off",
                "if /i \"%~1\"==\"build\" echo x>\"%~dp0builds.txt\"",
                "1>&2 echo cannot connect to the engine",
                "exit /b 1",
            ]
            .join("\r\n");
            std::fs::write(&path, body).unwrap();
            path
        };
        let err = ensure_bundled_image_in(
            root.path(),
            &manifest(),
            Some(GpuMode::Cpu),
            engine.to_str().unwrap(),
            no_gpu_question(),
        )
        .await
        .unwrap_err();
        assert!(err.contains("cannot connect to the engine"), "{err}");
        assert!(!err.contains("missing"), "{err}");
        assert!(!builds.exists(), "a build was attempted");
    }
}
