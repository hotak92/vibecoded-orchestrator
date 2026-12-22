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

use std::path::{Component, Path, PathBuf};
use std::process::Stdio;

use tokio::process::Command;

use crate::manifest::{InstallMethod, ModuleManifest};
use crate::process::CommandExt as _;
use crate::services::container_runtime::resolve_image_ref;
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

/// Arguments after the engine binary for one image build.
pub fn build_argv(image_ref: &str, variant: &str, inputs: &BuildInputs) -> Vec<String> {
    vec![
        "build".to_string(),
        "--build-arg".to_string(),
        format!("VARIANT={}", variant),
        "--file".to_string(),
        inputs.dockerfile.display().to_string(),
        "--tag".to_string(),
        image_ref.to_string(),
        inputs.context_dir.display().to_string(),
    ]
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
    variant: &str,
    inputs: &BuildInputs,
) -> Result<(), String> {
    container_build_reporting(runtime, image_ref, variant, inputs, &|_| {}).await
}

/// How much of the engine's stderr a failure quotes (characters).
const STDERR_TAIL_CHARS: usize = 2000;
/// Bytes of recent stderr kept while the build runs; always more than the
/// tail quoted ([`STDERR_TAIL_CHARS`]), even for 4-byte characters.
const STDERR_WINDOW_BYTES: usize = 4 * STDERR_TAIL_CHARS * 2;
/// Longest command text a progress message carries (characters).
const STEP_TEXT_CHARS: usize = 70;

/// Engine flags that make its progress readable line by line. Docker
/// (BuildKit) draws a terminal UI by default and, with no terminal, may
/// print nothing useful until a step ends; `--progress=plain` prints one
/// line per event. Podman's default output is already line-based and its
/// `build` has no such flag.
fn progress_argv(runtime: &str) -> Vec<String> {
    // Split on both separators by hand: a Windows path must read the same
    // on every host (the unit test runs on Linux CI too).
    let file = runtime.rsplit(['/', '\\']).next().unwrap_or(runtime);
    let name = file.to_ascii_lowercase();
    let name = name.strip_suffix(".exe").unwrap_or(&name);
    if name == "docker" {
        vec!["--progress=plain".to_string()]
    } else {
        Vec::new()
    }
}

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
/// Podman: `STEP 5/12: RUN ...` → step 5 of 12.
pub fn build_progress_step(line: &str) -> Option<BuildStep> {
    let line = line.trim();
    if let Some(rest) = line.strip_prefix("STEP ") {
        let (count, text) = rest.split_once(':')?;
        let (done, total) = step_count(count.trim())?;
        return Some(BuildStep::Step {
            done,
            total,
            stage: None,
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
    live_output_line(text)
}

/// One line of a child process's output as line 2 of the two-line progress
/// display: whitespace collapsed, cut to a readable length. `None` for a
/// line that says nothing — empty, or only punctuation (a pip progress bar,
/// a rule). A carriage return redraws the line in place, so the last
/// redraw is the text. Pure; the ONE filter for every command whose output
/// is shown live (an image build's step, a module's setup command).
pub fn live_output_line(text: &str) -> Option<String> {
    let text = text
        .rsplit('\r')
        .find(|part| part.chars().any(|c| c.is_alphanumeric()))?;
    Some(shorten(text, STEP_TEXT_CHARS))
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

/// Read a child's pipe to its end, line by line: every line goes to
/// `on_line` (lossily decoded, line ending included) and the first
/// `keep_bytes` bytes are returned (`usize::MAX` keeps everything, `0`
/// nothing). Reading to the end is what keeps the child from blocking on a
/// full pipe; a read error ends the reading like the end of the stream.
/// The ONE line reader for commands whose output is shown live while it is
/// also kept for the error message (an image pull, a module's setup
/// command).
pub async fn drain_lines<R>(
    pipe: Option<R>,
    on_line: &(dyn Fn(&str) + Send + Sync),
    keep_bytes: usize,
) -> Vec<u8>
where
    R: tokio::io::AsyncRead + Unpin,
{
    use tokio::io::AsyncBufReadExt as _;
    let mut kept = Vec::new();
    let Some(pipe) = pipe else {
        return kept;
    };
    let mut reader = tokio::io::BufReader::new(pipe);
    let mut buf = Vec::new();
    loop {
        buf.clear();
        match reader.read_until(b'\n', &mut buf).await {
            Ok(0) | Err(_) => break,
            Ok(_) => {}
        }
        let room = keep_bytes.saturating_sub(kept.len());
        kept.extend_from_slice(&buf[..buf.len().min(room)]);
        on_line(&String::from_utf8_lossy(&buf));
    }
    kept
}

/// How often a step's own output may refresh `line2`. A `pip install`
/// prints hundreds of lines a second; one report every two seconds reads
/// as live without flooding the caller.
pub const LIVE_DETAIL_INTERVAL: std::time::Duration = std::time::Duration::from_secs(2);

/// Lets one live-output report through every [`LIVE_DETAIL_INTERVAL`]: ask
/// [`due`](Self::due) before building a report, [`mark`](Self::mark) when
/// one was sent, [`reset`](Self::reset) when the step changes (its first
/// line is shown at once). Lines in between are dropped — the next report
/// carries whatever the command prints then.
#[derive(Debug, Default)]
pub struct LiveThrottle {
    last: Option<std::time::Instant>,
}

impl LiveThrottle {
    pub fn new() -> Self {
        Self::default()
    }

    /// True when a report may go out now (none sent yet, or the last one
    /// is at least `interval` old).
    pub fn due_after(&self, interval: std::time::Duration) -> bool {
        self.last.map(|at| at.elapsed() >= interval).unwrap_or(true)
    }

    pub fn due(&self) -> bool {
        self.due_after(LIVE_DETAIL_INTERVAL)
    }

    pub fn mark(&mut self) {
        self.last = Some(std::time::Instant::now());
    }

    pub fn reset(&mut self) {
        self.last = None;
    }
}

/// [`container_build`] that also tells `on_progress` where the build is:
/// a [`BuildProgress`] each time the step changes and, while the running
/// step prints output the engine marks as its own, at most one every
/// [`LIVE_DETAIL_INTERVAL`] carrying the latest line — so a long
/// `pip install` shows what it is downloading. Each step change is also
/// logged, so the launcher / hub log records how far a build got.
pub async fn container_build_reporting(
    runtime: &str,
    image_ref: &str,
    variant: &str,
    inputs: &BuildInputs,
    on_progress: &(dyn Fn(&BuildProgress) + Send + Sync),
) -> Result<(), String> {
    use tokio::io::AsyncBufReadExt as _;

    tracing::info!(
        "[container_build] {} build {} (VARIANT={}) from {} ({})",
        runtime,
        image_ref,
        variant,
        inputs.context_dir.display(),
        inputs.dockerfile.display()
    );
    let mut argv = build_argv(image_ref, variant, inputs);
    for (i, flag) in progress_argv(runtime).into_iter().enumerate() {
        argv.insert(1 + i, flag);
    }
    // v0.2.111: every failure is LOGGED here (launcher / hub log), not only
    // returned: the caller turns it into a toast and a `last_error` that the
    // next install clears, so a failed build used to leave no trace on disk.
    // The build's argv carries only the image ref, the variant and two paths
    // (no secret), and the stderr tail is the same text the toast shows.
    let mut child = match Command::new(runtime)
        .silent()
        .args(&argv)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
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
    // Keep a bounded window of stderr for the failure message: a long
    // build prints tens of thousands of lines.
    let mut window = String::new();
    let mut step: Option<BuildStep> = None;
    let mut live = LiveThrottle::new();
    if let Some(stderr) = child.stderr.take() {
        let mut reader = tokio::io::BufReader::new(stderr);
        let mut buf = Vec::new();
        loop {
            buf.clear();
            match reader.read_until(b'\n', &mut buf).await {
                Ok(0) => break,
                Ok(_) => {}
                Err(e) => {
                    tracing::warn!(image = %image_ref, error = %e, "[container_build] reading build output failed");
                    break;
                }
            }
            let line = String::from_utf8_lossy(&buf);
            window.push_str(&line);
            if window.len() > 2 * STDERR_WINDOW_BYTES {
                let keep_from = window.len() - STDERR_WINDOW_BYTES;
                let cut = (keep_from..window.len())
                    .find(|&i| window.is_char_boundary(i))
                    .unwrap_or(window.len());
                window.drain(..cut);
            }
            if let Some(new_step) = build_progress_step(&line) {
                if step.as_ref() != Some(&new_step) {
                    let report = build_progress_message(Some(&new_step), None);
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
                    step = Some(new_step);
                    live.reset();
                    on_progress(&report);
                }
            } else if matches!(step, Some(BuildStep::Step { .. })) {
                // Lines between two reports are dropped: the next report
                // carries whatever the step prints then.
                if live.due() {
                    if let Some(detail) = build_progress_detail(&line) {
                        live.mark();
                        on_progress(&build_progress_message(step.as_ref(), Some(&detail)));
                    }
                }
            }
        }
    }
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
    let tail: String = {
        let chars: Vec<char> = window.chars().collect();
        let start = chars.len().saturating_sub(STDERR_TAIL_CHARS);
        chars[start..].iter().collect()
    };
    let code = status.code().unwrap_or(-1);
    tracing::error!(
        image = %image_ref,
        variant,
        exit = code,
        stderr_tail = %tail.trim(),
        "[container_build] {} build failed",
        runtime
    );
    Err(format!(
        "{} build of {} failed (exit {}): {}",
        runtime,
        image_ref,
        code,
        tail.trim()
    ))
}

/// True iff `image_ref` exists in the local image store. Never raises: an
/// engine that cannot even answer `image inspect` counts as "not present"
/// (the caller's build/run will surface the real engine error).
pub async fn image_present(runtime: &str, image_ref: &str) -> bool {
    let status = Command::new(runtime)
        .silent()
        .args(["image", "inspect", image_ref])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .await;
    matches!(status, Ok(s) if s.success())
}

/// The outcome of [`ensure_bundled_image`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum EnsureImageOutcome {
    /// The image the start would run is already in the local store.
    Present,
    /// It was missing (pruned, or built for another GPU variant) and was
    /// rebuilt from the checkout through the same build the installer uses.
    Rebuilt,
}

/// The start-path guard for `container_build` modules (v0.2.106): probe the
/// EXACT image reference the start resolves (`{install.container.image}:
/// {version}-{variant}`) and rebuild it from the checkout when it is absent.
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
        .map_err(|e| {
            format!(
                "module {}: cannot locate the orchestrator checkout: {}",
                manifest.id, e
            )
        })?
        .path;
    ensure_bundled_image_in_reporting(&root, manifest, gpu_mode, runtime, on_progress).await
}

/// [`ensure_bundled_image`] against an explicit checkout root (what the
/// resolver supplies in production; tests pass a tempdir).
pub async fn ensure_bundled_image_in(
    root: &Path,
    manifest: &ModuleManifest,
    gpu_mode: Option<GpuMode>,
    runtime: &str,
) -> Result<(String, EnsureImageOutcome), String> {
    ensure_bundled_image_in_reporting(root, manifest, gpu_mode, runtime, &|_| {}).await
}

/// [`ensure_bundled_image_in`] with a listener for the rebuild: the ONE
/// body of the start-path guard.
pub async fn ensure_bundled_image_in_reporting(
    root: &Path,
    manifest: &ModuleManifest,
    gpu_mode: Option<GpuMode>,
    runtime: &str,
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
    if image_present(runtime, &image_ref).await {
        return Ok((image_ref, EnsureImageOutcome::Present));
    }
    tracing::warn!(
        module_id = %manifest.id,
        image = %image_ref,
        "[container_build] image missing for start (pruned, or built for another \
         GPU variant); rebuilding from {}",
        root.display()
    );
    let variant = match gpu_mode {
        Some(g) => variant_build_arg(g),
        None => "cpu",
    };
    container_build_reporting(runtime, &image_ref, variant, &inputs, on_progress).await?;
    Ok((image_ref, EnsureImageOutcome::Rebuilt))
}

#[cfg(test)]
mod tests {
    use super::*;

    // ─── live output: which lines are worth showing ─────────────────────

    #[test]
    fn live_output_line_keeps_real_pip_lines_and_drops_noise() {
        assert_eq!(
            live_output_line("Collecting torch==2.11.0\n").as_deref(),
            Some("Collecting torch==2.11.0")
        );
        assert_eq!(
            live_output_line("  Downloading torch-2.11.0-cp312-cp312-win_amd64.whl (2.4 GB)\r\n")
                .as_deref(),
            Some("Downloading torch-2.11.0-cp312-cp312-win_amd64.whl (2.4 GB)")
        );
        // Empty, whitespace, a rule, a progress bar: nothing to show.
        assert_eq!(live_output_line(""), None);
        assert_eq!(live_output_line("   \n"), None);
        assert_eq!(live_output_line("-----------------\n"), None);
        assert_eq!(live_output_line("   ━━━━━━━━━━━━━━━━━━━━\n"), None);
    }

    #[test]
    fn live_output_line_takes_the_last_redraw_and_cuts_long_lines() {
        // A carriage return redraws the line; the last redraw with text wins.
        assert_eq!(
            live_output_line("Downloading 10%\rDownloading 55%\r").as_deref(),
            Some("Downloading 55%")
        );
        let long = format!("Installing collected packages: {}", "pkg, ".repeat(40));
        let got = live_output_line(&long).expect("a line");
        assert_eq!(got.chars().count(), STEP_TEXT_CHARS + 1);
        assert!(got.ends_with('…'));
    }

    #[tokio::test]
    async fn drain_lines_reports_every_line_and_keeps_the_first_bytes() {
        let data: &[u8] = b"line one\nline two\nlast, no newline";
        let seen = std::sync::Mutex::new(Vec::<String>::new());
        let push = |line: &str| seen.lock().unwrap().push(line.trim_end().to_string());
        let kept = drain_lines(Some(data), &push, 12).await;
        assert_eq!(kept, b"line one\nlin", "the first 12 bytes, no more");
        assert_eq!(
            *seen.lock().unwrap(),
            vec!["line one", "line two", "last, no newline"]
        );
        // Keeping everything, and keeping nothing (still read to the end).
        assert_eq!(drain_lines(Some(data), &|_| {}, usize::MAX).await, data);
        let count = std::sync::Mutex::new(0usize);
        let kept = drain_lines(Some(data), &|_| *count.lock().unwrap() += 1, 0).await;
        assert!(kept.is_empty());
        assert_eq!(*count.lock().unwrap(), 3);
        // A child without that pipe: nothing to read.
        assert!(drain_lines(None::<&[u8]>, &|_| {}, 12).await.is_empty());
    }

    #[test]
    fn live_throttle_lets_the_first_report_through_then_waits() {
        let mut t = LiveThrottle::new();
        assert!(t.due(), "nothing sent yet");
        t.mark();
        assert!(!t.due(), "a report just went out");
        assert!(
            t.due_after(std::time::Duration::ZERO),
            "the interval is what holds it back"
        );
        t.reset();
        assert!(t.due(), "a new step shows its first line at once");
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

    #[test]
    fn only_docker_gets_the_plain_progress_flag() {
        assert_eq!(
            progress_argv("docker"),
            vec!["--progress=plain".to_string()]
        );
        assert_eq!(
            progress_argv(r"C:\Program Files\Docker\Docker\resources\bin\docker.exe"),
            vec!["--progress=plain".to_string()]
        );
        assert!(progress_argv("podman").is_empty());
        assert!(progress_argv("/usr/bin/podman").is_empty());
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

    /// A fake container engine: `image inspect <ref>` answers from a
    /// state file (a line "present" = exit 0); `build ...` appends its
    /// `--tag <ref>` to the same file. Lets the ensure step run its real
    /// argv against a real subprocess with no engine installed.
    fn fake_runtime(dir: &Path, present: bool) -> PathBuf {
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let state = dir.join("state.txt");
            std::fs::write(&state, if present { "present\n" } else { "" }).unwrap();
            let script = dir.join("fake-engine");
            let body = format!(
                "#!/bin/sh\nSTATE={}\ncase \"$1 $2\" in\n  'image inspect') grep -qx present \
                 \"$STATE\" && exit 0 || exit 1;;\n  build*) echo \"$6 $7\" >> \"$STATE\"; exit 0;;\n\
                 *) exit 0;;\nesac\n",
                state.display()
            );
            std::fs::write(&script, body).unwrap();
            let mut perms = std::fs::metadata(&script).unwrap().permissions();
            perms.set_mode(0o755);
            std::fs::set_permissions(&script, perms).unwrap();
            script
        }
        #[cfg(not(unix))]
        {
            let _ = (dir, present);
            unimplemented!("fake engine test is unix-only; covered by CI's linux runner")
        }
    }

    #[tokio::test]
    async fn a_present_image_is_not_rebuilt() {
        let root = checkout_with();
        let bin = fake_runtime(root.path(), true);
        let (image, outcome) = ensure_bundled_image_in(
            root.path(),
            &manifest(),
            Some(GpuMode::Cpu),
            bin.to_str().unwrap(),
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

    #[tokio::test]
    async fn a_missing_image_is_rebuilt_with_the_installer_build_argv() {
        let root = checkout_with();
        let bin = fake_runtime(root.path(), false);
        let (image, outcome) = ensure_bundled_image_in(
            root.path(),
            &manifest(),
            Some(GpuMode::Cuda),
            bin.to_str().unwrap(),
        )
        .await
        .unwrap();
        assert_eq!(outcome, EnsureImageOutcome::Rebuilt);
        // The exact variant tag this start resolves is the one built.
        assert_eq!(image, "localhost/vco-rl-reranker:0.3.0-cuda");
        // The build the ensure ran IS the installer's build (same argv
        // shape): the recorded `--tag <ref>` pair names the variant ref.
        let state = std::fs::read_to_string(root.path().join("state.txt")).unwrap();
        assert_eq!(state.trim(), "--tag localhost/vco-rl-reranker:0.3.0-cuda");
    }

    /// The start-path guard tells its listener about a rebuild and stays
    /// silent when there is none. Unix-only (the fake engine is a shell
    /// script), like the two tests above it.
    #[cfg(unix)]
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

    #[tokio::test]
    async fn a_build_failure_fails_the_ensure_loudly() {
        let root = checkout_with();
        // An "engine" whose build always fails.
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
        let capture = crate::test_logs::LogCapture::start();
        let err = container_build("no-such-engine-v02111", "img:1", "cpu", &inputs)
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
        let (image, outcome) =
            ensure_bundled_image_in(Path::new("/nonexistent"), &m, None, "no-such-engine")
                .await
                .unwrap();
        assert_eq!(outcome, EnsureImageOutcome::Present);
        assert_eq!(image, "");
    }

    #[tokio::test]
    async fn image_present_is_false_when_the_engine_cannot_answer() {
        // A binary that does not exist cannot report success: the probe
        // counts as "not present" instead of raising (the caller's build
        // or run surfaces the real engine error).
        assert!(!image_present("no-such-engine", "x:y").await);
    }
}
