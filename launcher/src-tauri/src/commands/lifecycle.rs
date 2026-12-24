use serde::{Deserialize, Serialize};
use std::path::PathBuf;
use tauri::{command, AppHandle, Emitter, State};

use crate::db::Db;
use crate::services::runtime::{
    detect_runtime, detect_runtime_detailed, require_runtime, RuntimeDetection, RuntimeInfo,
};
use vct_launcher_core::db::service_endpoints::{EndpointBackend, EndpointMode, ServiceEndpointRow};
use vct_launcher_core::process::CommandExt as _;
use vct_launcher_core::services::container_ownership::{
    guarded_up, installer_compose_project, ownership, read_identity, stop_by_name, ContainerRunner,
    ContainerState, Ownership, RuntimeRunner, UpReply, UpRequest,
};
use vct_launcher_core::services::service_endpoints::{
    adopted_autostart_container, awaits_choice, compose_managed_services, is_compose_managed,
    lifecycle_container, machine_row_from_disk, machine_rows_from_disk, zombie_action,
    zombie_action_given, CoreService, ZombieAction,
};
use vct_launcher_core::services::service_status::{health_url, service_state};

/// The services snapshot — ONE wire shape shared with the hub's
/// `/services/status` (`vct_launcher_core::services::service_status`).
pub use vct_launcher_core::services::service_status::{
    ServiceRuntimeState, ServicesRuntimeSnapshot,
};

// ---------------------------------------------------------------------------
// Shared-container lifecycle (Podman/Docker compose + adopted containers).
//
// v0.2.97 (service endpoints SSOT): every decision in this file comes from
// the launcher.db `service_endpoints` rows (one per core service, written
// ONLY by `vco_lib.service_endpoints`):
//
//   * `vco_managed`       — VCO's compose owns the container. Compose is
//                           invoked with an EXPLICIT service list naming
//                           only these (never a bare `up -d` / `stop` /
//                           `restart`), so no command here can create a
//                           compose copy of someone else's service
//                           (plan invariant I1).
//   * `adopted_container` — someone else's container. Start/Stop/Restart
//                           drive `<runtime> start|stop|restart <name>` BY
//                           NAME; nothing here ever removes or recreates it.
//   * `adopted_external`  — a URL (native process, remote host). VCO has no
//                           lifecycle over it; the buttons say so.
//
// The v0.2.7 container picker and the `services.toml` adoption state are
// retired: which container a service is, is the row's `container_name`, and
// changing it is a Python verb (`adopt`, `use-vco-copy`, `hand-to-vco`) the
// Services page calls through `vco_lib_bridge` — Rust never writes a row.
//
// Consumers: auto-start on launcher boot (lib.rs), the tray, the Services
// page, the quit dialog's "Quit and stop services" (`services_stop_all`),
// and the launcher's services watcher.
// ---------------------------------------------------------------------------

/// HTTP probe with 2s timeout. Returns true on a 2xx; a redirect is never
/// followed (`vct_launcher_core::services::probe_http`: an answer from another endpoint is not this one's).
async fn probe_url(url: &str) -> bool {
    let client = match vct_launcher_core::services::loopback_http::client_for(
        url,
        std::time::Duration::from_secs(2),
    ) {
        Ok(c) => c,
        Err(_) => return false,
    };
    // v0.2.111 NETX: the local model server's listing carries its key.
    let Ok(request) = vct_launcher_core::services::probe_http::get(&client, url) else {
        return false;
    };
    matches!(request.send().await, Ok(r) if vct_launcher_core::services::probe_http::answered(r.status()))
}

/// PR-15 G2 (v0.2.11): detect zombie containers (Podman state-DB desync —
/// `podman ps` says "Up X minutes" but the main PID is dead).
///
/// The facts are gathered here and judged by [`container_is_zombie`]; the
/// remote question is asked last, only for a PID that is not on this host.
/// Soft-fail: any subprocess error returns `false`.
async fn detect_container_zombie(
    runtime: vct_launcher_core::services::runtime::ContainerRuntime,
    runtime_binary: &std::path::Path,
    container_name: &str,
) -> bool {
    async fn ask(binary: &std::path::Path, args: &[&str]) -> Option<String> {
        let out = tokio::time::timeout(
            std::time::Duration::from_secs(3),
            tokio::process::Command::new(binary)
                .silent()
                .args(args)
                .output(),
        )
        .await;
        match out {
            Ok(Ok(out)) if out.status.success() => {
                Some(String::from_utf8_lossy(&out.stdout).trim().to_string())
            }
            _ => None,
        }
    }
    if !(cfg!(target_os = "linux") && runtime.binary() == "podman") {
        return false;
    }
    let Some(pid) = ask(
        runtime_binary,
        &["inspect", "--format", "{{.State.Pid}}", container_name],
    )
    .await
    .and_then(|p| p.parse::<u32>().ok()) else {
        return false;
    };
    let on_this_host = std::path::PathBuf::from(format!("/proc/{pid}")).exists();
    if pid == 0 || on_this_host {
        return false;
    }
    let remote = ask(
        runtime_binary,
        &["info", "--format", "{{.Host.ServiceIsRemote}}"],
    )
    .await;
    let mut engine_is_here = remote.as_deref() == Some("false");
    if !engine_is_here {
        let named = ask(
            runtime_binary,
            &["info", "--format", "{{.Host.Hostname}} {{.Host.Kernel}}"],
        )
        .await;
        let read = |p: &str| std::fs::read_to_string(p).unwrap_or_default();
        engine_is_here = engine_names_this_host(
            named.as_deref(),
            read("/proc/sys/kernel/hostname").trim(),
            read("/proc/sys/kernel/osrelease").trim(),
        );
        if engine_is_here {
            let record = ask(
                runtime_binary,
                &["inspect", "--format", "{{.ConmonPidFile}}", container_name],
            )
            .await;
            engine_is_here = engine_keeps_the_pid_here(record.as_deref(), pid);
        }
    }
    container_is_zombie(pid, on_this_host, engine_is_here)
}

/// The engine names this host's own hostname and kernel: how an old podman
/// (which does not know `ServiceIsRemote`) or one reached through its socket
/// (which says "true") shows it runs right here. Never under WSL, where a
/// podman machine shares both. MUST MATCH `vco_engine_is_this_host` in
/// `templates/hooks/_lib/container-pid.sh`. Pure.
fn engine_names_this_host(named: Option<&str>, hostname: &str, kernel: &str) -> bool {
    !hostname.is_empty()
        && !kernel.is_empty()
        && !kernel.to_ascii_lowercase().contains("microsoft")
        && named == Some(format!("{hostname} {kernel}").as_str())
}

/// The engine's own record of the container is on this host's disk: `pidfile`,
/// beside the `conmon.pid` the engine names, holding this very PID. Two hosts
/// cloned from one image share hostname and kernel, not this. Unsure = no.
/// MUST MATCH `vco_engine_is_this_host` in `templates/hooks/_lib/container-pid.sh`.
fn engine_keeps_the_pid_here(conmon_pidfile: Option<&str>, pid: u32) -> bool {
    conmon_pidfile
        .map(std::path::Path::new)
        .filter(|p| p.is_absolute())
        .and_then(|p| std::fs::read_to_string(p.with_file_name("pidfile")).ok())
        .is_some_and(|text| text.trim() == pid.to_string())
}

/// A container (podman on Linux, the caller's gate) is dead only on positive
/// proof: a main PID that is not in this host's `/proc`, and an engine that
/// runs on this host. A PID from a podman machine or a remote engine belongs to another
/// kernel. MUST MATCH `templates/hooks/_lib/container-pid.{sh,ps1}`, except
/// PID 0: the caller here has not asked whether the container is running, and
/// a stopped one reports 0. Pure.
fn container_is_zombie(pid: u32, pid_on_this_host: bool, engine_is_here: bool) -> bool {
    pid > 0 && !pid_on_this_host && engine_is_here
}

/// Is Weaviate already answering where this machine reaches it? A
/// false-negative guard for runtime detection: a launcher spawned with a
/// stripped PATH can fail to find podman/docker while the services run.
async fn services_already_running() -> bool {
    let row = machine_row_from_disk(CoreService::Weaviate);
    probe_url(&health_url(CoreService::Weaviate, row.as_ref())).await
}

/// Resolve the compose directory — `<repo_root>/infrastructure`.
fn compose_dir() -> Result<PathBuf, String> {
    let root = crate::commands::installer::find_local_repo_root()?;
    Ok(root.join("infrastructure"))
}

/// PR-15 G3 (v0.2.11): the `launch-claude-mcp-stack` wrapper shipped with
/// the install. PREFERRED for composing: it owns the CDI-readiness wait (the
/// `vco_code_embed` GPU boot race), runtime.txt resolution, daemon-access
/// validation and (v0.2.100) the data-identity guard before its compose.
/// `None` when not shipped (the caller uses the guarded verb).
fn find_stack_wrapper() -> Option<PathBuf> {
    let root = crate::commands::installer::find_local_repo_root().ok()?;
    let script_name = if cfg!(target_os = "windows") {
        "launch-claude-mcp-stack.ps1"
    } else {
        "launch-claude-mcp-stack.sh"
    };
    let candidate = root.join("scripts").join(script_name);
    candidate.is_file().then_some(candidate)
}

/// Env var carrying the explicit compose service list to the wrapper
/// (space-separated). MUST MATCH the wrapper's reader and
/// `vct-hub/src/infra_watchdog.rs::ENV_COMPOSE_SERVICES`. An empty list
/// means "nothing to do", so this file never calls the wrapper with one.
pub const ENV_COMPOSE_SERVICES: &str = "VCO_COMPOSE_SERVICES";

/// `launch-claude-mcp-stack`'s exit status for "the data-identity guard
/// refused some service(s) — nothing removed; the cleared ones were
/// composed". MUST MATCH `scripts/launch-claude-mcp-stack.{sh,ps1}` (exit 6 /
/// `return 6`) and the boot unit's `SuccessExitStatus`
/// (`templates/systemd/claude-mcp-containers.service.template`).
pub(crate) const WRAPPER_GUARD_REFUSED_EXIT: i32 = 6;

/// How one wrapper run ended (W4R-10).
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum WrapperRun {
    /// Composed everything it was asked to.
    Composed,
    /// The wrapper's own guard refused `refused` (named from its log line);
    /// the rest were composed. Final: the refusal is already evaluated and
    /// ledgered — running the guarded verb again would evaluate it twice.
    GuardRefused {
        refused: Vec<String>,
        output: String,
    },
    /// Anything else (spawn failure, compose failure, the guard could not
    /// run): the caller may fall back to the guarded verb.
    Failed(String),
}

/// Classify a finished wrapper run. Pure.
pub(crate) fn classify_wrapper_exit(
    subcommand: &str,
    code: Option<i32>,
    status_text: &str,
    stdout: &str,
    stderr: &str,
) -> WrapperRun {
    match code {
        Some(0) => WrapperRun::Composed,
        Some(WRAPPER_GUARD_REFUSED_EXIT) => {
            // Both wrappers log `the data-identity guard refused: <names> (left …`.
            let refused = stdout
                .lines()
                .chain(stderr.lines())
                .find_map(|l| l.split_once("the data-identity guard refused:"))
                .map(|(_, rest)| {
                    rest.split(" (")
                        .next()
                        .unwrap_or("")
                        .split_whitespace()
                        .map(str::to_string)
                        .collect()
                })
                .unwrap_or_default();
            WrapperRun::GuardRefused {
                refused,
                output: stdout.trim().to_string(),
            }
        }
        _ => WrapperRun::Failed(format!(
            "launch-claude-mcp-stack {} failed (status {}): {}",
            subcommand,
            status_text,
            stderr.trim()
        )),
    }
}

/// Run the wrapper for `services` (never empty — the caller checks).
///
/// Cross-OS: `bash <script> <subcommand>` on Linux/macOS (no reliance on the
/// exec bit); `powershell -NoProfile -ExecutionPolicy Bypass -File <script>
/// <subcommand>` on Windows (matches the Scheduled Task template).
///
/// `live` receives every line the wrapper prints (stdout and stderr) WHILE
/// it runs — a first start pulls images for minutes — and the whole output
/// is still classified at the end.
async fn run_stack_wrapper(subcommand: &str, services: &[&str], live: LiveLines<'_>) -> WrapperRun {
    let Some(wrapper) = find_stack_wrapper() else {
        return WrapperRun::Failed(
            "launch-claude-mcp-stack wrapper not found at <install>/scripts/".to_string(),
        );
    };
    let mut cmd = if cfg!(target_os = "windows") {
        let Some(path) = wrapper.to_str() else {
            return WrapperRun::Failed("non-UTF8 wrapper path".to_string());
        };
        let mut c = tokio::process::Command::new("powershell").silent();
        c.args([
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            path,
            subcommand,
        ]);
        c
    } else {
        let mut c = tokio::process::Command::new("bash").silent();
        c.arg(&wrapper).arg(subcommand);
        c
    };
    cmd.env(ENV_COMPOSE_SERVICES, services.join(" "));
    if let Ok(root) = crate::commands::installer::find_local_repo_root() {
        cmd.current_dir(root);
    }
    match vct_launcher_core::line_stream::output_streaming(&mut cmd, &|_, line| live(line)).await {
        Err(e) => WrapperRun::Failed(format!("spawn launch-claude-mcp-stack wrapper: {}", e)),
        Ok(output) => classify_wrapper_exit(
            subcommand,
            output.status.code(),
            &output.status.to_string(),
            &output.stdout,
            &output.stderr,
        ),
    }
}

/// Where the start wrapper's live output goes: one call per line it prints.
type LiveLines<'a> = &'a (dyn Fn(&str) + Send + Sync);

/// The sink of the single-service verbs (Start / Restart of ONE service,
/// zombie cleanup): they have no progress surface of their own, so their
/// wrapper output is only classified at the end, as before.
fn no_live_lines(_line: &str) {}

/// The activity id of "start the services" — one for the boot auto-start
/// and the Services page's "Start all", which do the same thing.
pub(crate) const SERVICES_START_ACTIVITY_ID: &str = "services:start";

/// Line 1 of the services start: the step, with the runtime that runs it.
/// Pure.
pub(crate) fn services_start_line1(runtime_display_name: &str) -> String {
    format!("Starting VCT services via {}", runtime_display_name)
}

/// How often the wrapper's output may refresh line 2. A compose pull prints
/// a line per layer event; two reports a second read as live.
const START_LIVE_INTERVAL: std::time::Duration = std::time::Duration::from_millis(500);

/// Reports one "start the services" run to its two readers: the
/// `vct-services-lifecycle` event the Services page listens to (phases
/// `starting`, `output` — one per shown line of the wrapper —, then
/// `started` / `start_failed`) and the activity registry (tray, panel).
struct StartReporter<'a> {
    app: &'a AppHandle,
    line1: String,
    /// The run's activity: dropped without [`StartReporter::finish`] (the
    /// start was cancelled, or panicked) it ends as interrupted. When a
    /// start is already being shown (the boot auto-start and "Start all"
    /// share the id) this guard owns nothing and ends nothing.
    job: vct_launcher_core::activity::ActivityGuard,
}

impl<'a> StartReporter<'a> {
    fn begin(app: &'a AppHandle, runtime_display_name: &str) -> Self {
        use vct_launcher_core::activity::{ActivityGuard, ActivitySpec, Progress};
        let line1 = services_start_line1(runtime_display_name);
        let job = ActivityGuard::start(ActivitySpec::new(
            SERVICES_START_ACTIVITY_ID,
            "services_start",
            "VCT services",
            "Starting services",
        ));
        job.progress(Progress::step(&line1));
        let reporter = Self { app, line1, job };
        reporter.phase("starting", reporter.line1.clone());
        reporter
    }

    fn phase(&self, phase: &str, message: String) {
        let _ = self.app.emit(
            EVT_LIFECYCLE_PROGRESS,
            LifecycleProgress {
                phase: phase.into(),
                message,
            },
        );
    }

    /// One line of the wrapper's output, already cleaned and throttled
    /// (`line_stream::LiveLine`): shown as line 2.
    fn show(&self, text: &str) {
        self.job
            .progress(vct_launcher_core::activity::Progress::step(&self.line1).detail(text));
        self.phase("output", text.to_string());
    }

    fn finish(self, result: &Result<(), String>) {
        match result {
            Ok(()) => self.phase("started", "Services up.".into()),
            Err(e) => self.phase("start_failed", e.clone()),
        }
        self.job.finish(result);
    }
}

/// `Err` naming what the WRAPPER's own guard refused (W4R-10).
fn wrapper_refusal_error(refused: &[String], output: &str) -> Result<(), String> {
    let names = if refused.is_empty() {
        "some service(s)".to_string()
    } else {
        refused.join(", ")
    };
    Err(format!(
        "not started — the data-identity guard refused {} (nothing was removed): {}",
        names, output
    ))
}

/// The runtime as a [`ContainerRunner`] (the ownership module's reads,
/// by-name verbs and verified post-conditions).
fn runner_for(info: &RuntimeInfo) -> RuntimeRunner {
    RuntimeRunner {
        binary: info.binary_path.clone(),
        runtime: info.runtime.binary().to_string(),
    }
}

/// The services "Start all" brings up through compose: the compose-managed
/// ones (`vco_managed` + enabled, or no row). Never an adopted service (I1).
fn start_all_compose_services(
    rows: &[(CoreService, Option<ServiceEndpointRow>)],
) -> Vec<&'static str> {
    compose_managed_services(rows)
}

/// The guarded-verb request for bringing `services` up (v0.2.100 WP-06):
/// `recreate` = zombies removed only after their data guard passed;
/// `guard_only` when the wrapper composes afterwards. Pure.
fn start_request<'a>(
    infra: &'a std::path::Path,
    runtime: &'a str,
    services: &'a [&'a str],
    recreate: &'a [&'a str],
    build: bool,
    guard_only: bool,
) -> UpRequest<'a> {
    UpRequest {
        services,
        recreate,
        guard_only,
        build,
        compose_dir: infra,
        runtime: Some(runtime),
    }
}

/// Bring `services` up through the GUARDED path only (v0.2.100 WP-06, AD-4:
/// every compose the launcher runs is cleared by the data-identity guard of
/// `python -m vco_lib.service_lifecycle up` first — a refused service is
/// never removed or composed):
///   * wrapper preferred and no zombie to remove → the wrapper (GPU overlay,
///     CDI wait), which runs the guard itself before composing;
///   * wrapper preferred with `recreate` → the verb guards and removes the
///     cleared zombies (`--guard-only`), then the wrapper composes them;
///   * otherwise (or when the wrapper fails) → the verb guards AND composes.
/// An empty list does nothing.
async fn start_managed_guarded(
    info: &RuntimeInfo,
    services: &[&str],
    recreate: &[&str],
    build: bool,
    prefer_wrapper: bool,
    live: LiveLines<'_>,
) -> Result<(), String> {
    if services.is_empty() {
        return Ok(());
    }
    let root = crate::commands::installer::find_local_repo_root()?;
    let infra = root.join("infrastructure");
    let python = vct_launcher_core::services::compose_args::rule_python()?;
    let runtime = info.runtime.binary();
    let wrapper = prefer_wrapper && find_stack_wrapper().is_some();
    if wrapper && recreate.is_empty() {
        match run_stack_wrapper("start", services, live).await {
            WrapperRun::Composed => return Ok(()),
            // The wrapper's guard already decided (and ledgered) the refusal:
            // no second guarded pass over the same services (W4R-10).
            WrapperRun::GuardRefused { refused, output } => return wrapper_refusal_error(&refused, &output),
            WrapperRun::Failed(e) => tracing::warn!(
                "[lifecycle] launch-claude-mcp-stack start failed, retrying through the guarded verb: {}",
                e
            ),
        }
    } else if wrapper {
        let reply = guarded_up(
            &python,
            &root,
            &start_request(&infra, runtime, services, recreate, build, true),
        )
        .await?;
        let cleared: Vec<&str> = reply.cleared.iter().map(String::as_str).collect();
        if !cleared.is_empty() {
            match run_stack_wrapper("start", &cleared, live).await {
                WrapperRun::Composed => {}
                WrapperRun::GuardRefused { refused, output } => {
                    return wrapper_refusal_error(&refused, &output)
                }
                WrapperRun::Failed(e) => return Err(e),
            }
        }
        return refusal_error(&reply);
    }
    let reply = guarded_up(
        &python,
        &root,
        &start_request(&infra, runtime, services, recreate, build, false),
    )
    .await?;
    if reply.code == Some(1) {
        return Err(format!("compose up failed: {}", reply.output.trim()));
    }
    refusal_error(&reply)
}

/// `Err` naming the services the data guard refused (their containers were
/// left exactly as they were), else `Ok`.
fn refusal_error(reply: &UpReply) -> Result<(), String> {
    if reply.refused.is_empty() {
        return Ok(());
    }
    Err(format!(
        "not started — the data-identity guard refused {} (nothing was removed): {}",
        reply.refused.join(", "),
        reply.output.trim()
    ))
}

/// Tri-state presence (L2-F09): `inspect` failing for any reason other than
/// the runtime's exact "no such container" is NOT "missing".
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum Presence {
    Exists,
    Missing,
    Unknown(String),
}

/// Presence of `name`, from [`read_identity`] (a podman storage-only
/// leftover counts as existing: the name is taken).
pub(crate) async fn container_presence<R: ContainerRunner>(runner: &R, name: &str) -> Presence {
    match read_identity(runner, name).await.state {
        ContainerState::Missing => Presence::Missing,
        ContainerState::Unknown(why) => Presence::Unknown(why),
        _ => Presence::Exists,
    }
}

/// Grace period handed to `stop --time` (then the runtime kills).
const STOP_GRACE_SECS: u32 = 30;

/// Stop ONE container and prove it (L2-F09): a missing one is nothing to
/// stop; an unreadable one is an error, never a silent success; after `stop
/// --time` the state is read back — still running (or unreadable) is an
/// error. Never removes anything.
pub(crate) async fn stop_verified<R: ContainerRunner>(
    runner: &R,
    container: &str,
) -> Result<(), String> {
    match read_identity(runner, container).await.state {
        ContainerState::Missing => return Ok(()),
        ContainerState::Stopped(_) => return Ok(()),
        ContainerState::Unknown(why) => {
            return Err(format!("{container}: state unreadable ({why})"))
        }
        ContainerState::StorageOnly => {
            return Err(format!(
                "{container}: only the runtime's storage holds this name (a failed unmount left it)"
            ))
        }
        ContainerState::Running | ContainerState::Paused | ContainerState::Transitioning(_) => {}
    }
    stop_by_name(runner, container, STOP_GRACE_SECS)
        .await
        .map_err(|e| format!("{container}: {e}"))?;
    match read_identity(runner, container).await.state {
        ContainerState::Stopped(_) | ContainerState::Missing => Ok(()),
        other => Err(format!(
            "{container}: still {other:?} after `stop --time {STOP_GRACE_SECS}`"
        )),
    }
}

/// Quit-and-stop's loop (L2-F09): the pause markers for EVERY service first
/// (so the hub never races a half-done stop), then every container is
/// stopped and verified — one failure never skips the rest. Returns the
/// failures (`"<container>: why"`).
pub(crate) async fn stop_all_verified<R: ContainerRunner>(
    runner: &R,
    targets: &[(&'static str, String)],
) -> Vec<String> {
    let names: Vec<&str> = targets.iter().map(|(svc, _)| *svc).collect();
    set_pause_markers(&names, true);
    let mut failures = Vec::new();
    for (_svc, container) in targets {
        if let Err(e) = stop_verified(runner, container).await {
            failures.push(e);
        }
    }
    failures
}

/// The `services_stop_incomplete` entry text for `failures` (pure). The
/// command it prints is non-destructive — `stop` and a listing, never `rm`.
pub(crate) fn stop_incomplete_entry(
    runtime_bin: &str,
    containers: &[String],
    failures: &[String],
) -> (String, String) {
    let detected = format!(
        "Quit-and-stop could not verify these containers stopped: {}",
        failures.join("; ")
    );
    let command =
        format!(
        "Stop them by name and check nothing is left behind: `{rt} stop --time {g} {names}` then \
         `{rt} ps -a{ext}`. VCO does not remove them; the watchdog stays paused for them until you \
         start the services again.",
        rt = runtime_bin,
        g = STOP_GRACE_SECS,
        names = containers.join(" "),
        ext = if runtime_bin == "podman" { " --external" } else { "" },
    );
    (detected, command)
}

/// W4R-04: the by-name lifecycle actions — quit-and-stop, a single service's
/// stop / restart, a zombie's `start` when the container is not provably
/// VCO's — act on the ROW's container name; the container's own compose
/// labels are NOT consulted to decide (the user asked for exactly this
/// container; none of these removes or re-creates anything). The label
/// verdict (AD-5's predicate, the watchdog's rule) is read and LOGGED once
/// per action so a foreign-labelled container stopped or restarted by name
/// is visible in the log. Returns `(warn, line)`: `warn` for a container the
/// labels do not prove VCO's. Pure.
pub(crate) fn label_verdict_line(action: &str, container: &str, own: &Ownership) -> (bool, String) {
    let tail = match own {
        Ownership::Owned => "its compose labels say it is VCO's".to_string(),
        Ownership::Foreign { why } => format!("its compose labels say it is NOT VCO's: it {why}"),
        Ownership::Unknown { why } => format!("its ownership could not be read ({why})"),
    };
    (
        !matches!(own, Ownership::Owned),
        format!("{action} {container} by the row's name (labels not consulted to decide); {tail}"),
    )
}

/// Read `container`'s label verdict and log it for `action` (see
/// [`label_verdict_line`]). Returns the verdict. Best-effort: an unreadable
/// container is logged as such, never an error.
async fn log_label_verdict<R: ContainerRunner>(
    runner: &R,
    row: Option<&ServiceEndpointRow>,
    action: &str,
    container: &str,
) -> Ownership {
    let identity = read_identity(runner, container).await;
    let installer_project = compose_dir()
        .ok()
        .and_then(|d| installer_compose_project(&d));
    let own = ownership(row, &identity, installer_project.as_deref());
    let (warn, line) = label_verdict_line(action, container, &own);
    if warn {
        tracing::warn!("[lifecycle] {}", line);
    } else {
        tracing::info!("[lifecycle] {}", line);
    }
    own
}

/// Keep `services_stop_incomplete` true (paired-resolution: this function is
/// the site its registry row names) — written when a stop could not be
/// verified, resolved when a quit-and-stop verified every stop or the
/// services were deliberately started again. Best-effort.
///
/// The record spawns a bounded Python payload (W4R-05 / F-W4-05: the bridge's
/// `DEFERRAL_PAYLOAD_TIMEOUT`), on the blocking pool — the quit path awaits
/// this and must never be parked behind a hung interpreter.
async fn record_stop_outcome(runtime_bin: &str, containers: &[String], failures: &[String]) {
    let (runtime_bin, containers, failures) = (
        runtime_bin.to_string(),
        containers.to_vec(),
        failures.to_vec(),
    );
    if let Err(e) = tokio::task::spawn_blocking(move || {
        record_stop_outcome_blocking(&runtime_bin, &containers, &failures)
    })
    .await
    {
        tracing::warn!(
            "[lifecycle] services_stop_incomplete record task failed: {}",
            e
        );
    }
}

fn record_stop_outcome_blocking(runtime_bin: &str, containers: &[String], failures: &[String]) {
    let Ok(root) = crate::commands::installer::find_local_repo_root() else {
        return;
    };
    let result = if failures.is_empty() {
        crate::services::deferral::resolve_deferral_conditions(
            &root,
            &root,
            &["services_stop_incomplete"],
        )
    } else {
        let (detected, command) = stop_incomplete_entry(runtime_bin, containers, failures);
        crate::services::deferral::emit_deferral_entry(
            &root,
            &root,
            &crate::services::deferral::DeferralEntryFields {
                condition_id: "services_stop_incomplete",
                title: "Some VCO containers could not be verified stopped",
                detected: &detected,
                why_deferred: "Quit-and-stop never removes a container; a stop that did not take \
                               effect (for example a failed unmount) is reported instead.",
                command_to_apply: &command,
                severity: "warning",
            },
        )
    };
    if let Err(e) = result {
        tracing::warn!(
            "[lifecycle] services_stop_incomplete record not updated: {}",
            e
        );
    }
}

/// Stop or restart ONE compose-managed service BY ITS CONTAINER NAME — no
/// compose invocation for a stop. A restart of a container that does not
/// exist yet creates it (guarded). A stop of a missing container is a no-op;
/// an unreadable one is an error. By the row's name: the container's labels
/// are not consulted to decide, only logged ([`label_verdict_line`], W4R-04).
async fn stop_or_restart_managed(
    info: &RuntimeInfo,
    service: CoreService,
    action: &str,
) -> Result<(), String> {
    let row = machine_row_from_disk(service);
    let container = lifecycle_container(service, row.as_ref()).unwrap_or_else(|| {
        vct_launcher_core::services::service_endpoints::canonical_container_name(service)
            .to_string()
    });
    validate_container_name(&container)?;
    let runner = runner_for(info);
    if action == "stop" {
        log_label_verdict(&runner, row.as_ref(), action, &container).await;
        return stop_verified(&runner, &container).await;
    }
    match container_presence(&runner, &container).await {
        Presence::Exists => {
            log_label_verdict(&runner, row.as_ref(), action, &container).await;
            control_container(info, &container, action).await
        }
        Presence::Missing if action == "restart" => {
            start_managed_guarded(
                info,
                &[service.name()],
                &[],
                service == CoreService::CodeEmbed,
                false,
                &no_live_lines,
            )
            .await
        }
        Presence::Missing => Ok(()),
        Presence::Unknown(why) => Err(format!("{container}: state unreadable ({why})")),
    }
}

/// What a lifecycle verb does for one service, decided from its row. Pure,
/// so the routing is testable without a runtime.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum LifecycleRoute {
    /// VCO's compose, for this service only.
    Compose { service: &'static str },
    /// The adopted container, by name (never removed, never recreated).
    Container { name: String },
    /// The hub-supervised native child, through the hub's existing service route.
    Native,
    /// An adopted URL (or an adopted container with no name): VCO has no
    /// lifecycle over it.
    NoLifecycle { reason: String },
}

pub(crate) fn lifecycle_route(
    service: CoreService,
    row: Option<&ServiceEndpointRow>,
) -> LifecycleRoute {
    if is_compose_managed(row) {
        return LifecycleRoute::Compose {
            service: service.name(),
        };
    }
    if service == CoreService::LocalModels
        && row.is_some_and(|r| r.mode != EndpointMode::VcoManaged)
    {
        return LifecycleRoute::NoLifecycle {
            reason:
                "a legacy adopted local_models row names a foreign Ollama; VCO leaves it alone \
                     and `python install.py --update` records VCO's own local model server"
                    .into(),
        };
    }
    match row.map(|r| r.mode) {
        Some(EndpointMode::AdoptedContainer) => match lifecycle_container(service, row) {
            Some(name) => LifecycleRoute::Container { name },
            None => LifecycleRoute::NoLifecycle {
                reason: format!(
                    "the adopted {} container has no recorded name",
                    service.name()
                ),
            },
        },
        Some(EndpointMode::VcoManaged) if awaits_choice(service, row) => {
            LifecycleRoute::NoLifecycle {
                reason: format!(
                    "where {} runs is waiting for your choice — use Choose… on the Services page \
                 (use the instance VCO found, or run VCO's own copy)",
                    service.name()
                ),
            }
        }
        Some(EndpointMode::VcoManaged)
            if row.is_some_and(|r| r.enabled && r.backend == EndpointBackend::Native) =>
        {
            LifecycleRoute::Native
        }
        Some(EndpointMode::VcoManaged) => LifecycleRoute::NoLifecycle {
            reason: format!("{} is disabled on this machine", service.name()),
        },
        _ => LifecycleRoute::NoLifecycle {
            reason: format!(
                "{} is an external endpoint ({}); VCO does not start or stop it",
                service.name(),
                row.map(
                    |r| vct_launcher_core::services::service_endpoints::render_url(
                        service,
                        Some(r)
                    )
                )
                .unwrap_or_default()
            ),
        },
    }
}

/// Where zombie recovery goes, decided from the row (R7a F3): `rm` +
/// compose ONLY for a VCO-managed row ([`ZombieAction::Recreate`]); a
/// container VCO does not positively own — an adopted one, or one whose
/// service has NO row yet (ownership unknown) — is at most started BY NAME.
/// MUST MATCH `vco_lib.service_lifecycle.zombie_action` (the parity table's
/// `expect_on_zombie`). Pure.
pub(crate) fn zombie_route(
    service: CoreService,
    row: Option<&ServiceEndpointRow>,
) -> LifecycleRoute {
    if service == CoreService::LocalModels
        && row.is_some_and(|r| r.mode != EndpointMode::VcoManaged)
    {
        return lifecycle_route(service, row);
    }
    if matches!(lifecycle_route(service, row), LifecycleRoute::Native) {
        return LifecycleRoute::NoLifecycle {
            reason: "a native local_models process has no container zombie state; use its \
                     Services Start, Stop or Restart action instead"
                .into(),
        };
    }
    match zombie_action(row) {
        ZombieAction::Recreate => LifecycleRoute::Compose {
            service: service.name(),
        },
        ZombieAction::Start => match lifecycle_container(service, row) {
            Some(name) => LifecycleRoute::Container { name },
            None => lifecycle_route(service, row),
        },
        ZombieAction::Ignore => match lifecycle_route(service, row) {
            // Never reached for a recreate-eligible row; kept total.
            LifecycleRoute::Compose { .. } => LifecycleRoute::NoLifecycle {
                reason: format!("{} is not VCO-managed on this machine", service.name()),
            },
            other => other,
        },
    }
}

/// Probe the three core services on their rows' endpoints.
#[command]
pub async fn services_status() -> Result<ServicesRuntimeSnapshot, String> {
    let rows = machine_rows_from_disk();
    let endpoints_missing = rows.iter().any(|(_, r)| r.is_none());
    let mut services: Vec<ServiceRuntimeState> = rows
        .into_iter()
        .map(|(svc, row)| service_state(svc, row))
        .collect();

    let probes = futures::future::join_all(services.iter().map(|s| probe_url(&s.url))).await;
    let runtime_info = detect_runtime().await;

    for (state, running) in services.iter_mut().zip(probes) {
        state.running = running;
        // Zombie detection needs a named container, a runtime, and a failed
        // probe. It is read-only; recovery (below) is mode-gated.
        if !running && state.mode != Some(EndpointMode::AdoptedExternal) {
            if let (Some(cn), Some(ri)) = (state.container_name.as_ref(), runtime_info.as_ref()) {
                state.zombie = detect_container_zombie(ri.runtime, &ri.binary_path, cn).await;
            }
        }
    }

    Ok(ServicesRuntimeSnapshot {
        services,
        runtime: runtime_info
            .as_ref()
            .map(|r| r.runtime.binary().to_string()),
        needs_podman_machine_start: runtime_info
            .as_ref()
            .map(|r| r.needs_machine_start)
            .unwrap_or(false),
        endpoints_missing,
        degraded: false,
    })
}

/// PR-15 G2 (v0.2.11) + v0.2.97: recover a stuck (zombie) service.
///
/// Row-gated (plan §4b, [`zombie_route`]):
///   * `vco_managed` AND (v0.2.100 AD-5) the container's own labels say it
///     is VCO's — removed only after the data-identity guard of
///     `service_lifecycle up --recreate` passed, then THIS service is brought
///     back up (the wrapper — CDI-wait preserved — else the guarded verb).
///     A container whose labels name another project (or cannot be read)
///     is only started BY THE ROW'S NAME, never removed — the labels gate
///     the removal, not the start; the verdict is logged (W4R-04).
///   * `adopted_container`, or NO row yet (ownership unknown) — NEVER
///     removed: a `rm` would let compose recreate the service on VCO's
///     default (empty) data volume. VCO only tries `<runtime> start <name>`;
///     if that cannot clear the stale state, the error says why.
///   * `adopted_external` — nothing to recover.
#[command]
pub async fn recover_zombie(name: String) -> Result<(), String> {
    let service = CoreService::from_name(validate_service_name(&name)?).ok_or("unknown service")?;
    let info = require_runtime()
        .await
        .map_err(|why| format!("{why} (cannot recover a stuck container without it)"))?;
    let row = machine_row_from_disk(service);
    match zombie_route(service, row.as_ref()) {
        LifecycleRoute::Compose { service: svc } => {
            let container = lifecycle_container(service, row.as_ref()).unwrap_or_else(|| {
                vct_launcher_core::services::service_endpoints::canonical_container_name(service)
                    .to_string()
            });
            validate_container_name(&container)?;
            // v0.2.100 (WP-06, AD-5): the row allows a recreate; the
            // container's OWN labels decide whether it is VCO's to remove.
            let runner = runner_for(&info);
            let identity = read_identity(&runner, &container).await;
            let installer_project = compose_dir()
                .ok()
                .and_then(|d| installer_compose_project(&d));
            let own = ownership(row.as_ref(), &identity, installer_project.as_deref());
            match zombie_action_given(row.as_ref(), &own) {
                // Removed ONLY after its data guard passed, then re-created.
                ZombieAction::Recreate => {
                    start_managed_guarded(&info, &[svc], &[svc], false, true, &no_live_lines).await
                }
                _ => {
                    // By name (W4R-04): logged with the verdict that kept
                    // it from a recreate.
                    let (warn, line) =
                        label_verdict_line("start (zombie recovery)", &container, &own);
                    if warn {
                        tracing::warn!("[lifecycle] {}", line);
                    } else {
                        tracing::info!("[lifecycle] {}", line);
                    }
                    control_container(&info, &container, "start")
                        .await
                        .map_err(|e| {
                            let why = match &own {
                                Ownership::Foreign { why } | Ownership::Unknown { why } => {
                                    why.clone()
                                }
                                Ownership::Owned => String::new(),
                            };
                            format!(
                        "{} (VCO does not remove {}: it {} — clear it with whoever created it, \
                         keeping its data mount)",
                        e, container, why
                    )
                        })
                }
            }
        }
        LifecycleRoute::Container { name: container } => {
            let unowned = row.is_none();
            control_container(&info, &container, "start")
                .await
                .map_err(|e| {
                    if unowned {
                        format!(
                        "{} (no service_endpoints row records who owns {} yet, so VCO does not \
                         remove it — `python install.py --update` records the rows; until then \
                         clear it with whoever created it, keeping its data mount)",
                        e, container
                    )
                    } else {
                        format!(
                            "{} (VCO never removes an adopted container: if it stays stuck, \
                         its owner has to clear it, e.g. `{} rm -f {}` then recreate it \
                         with the same data)",
                            e,
                            info.runtime.binary(),
                            container
                        )
                    }
                })
        }
        LifecycleRoute::Native => Err(structured_err(
            ERR_KIND_NO_LIFECYCLE,
            "a native local_models process has no container zombie state; use Restart instead",
        )),
        LifecycleRoute::NoLifecycle { reason } => {
            Err(structured_err(ERR_KIND_NO_LIFECYCLE, reason))
        }
    }
}

/// Bring up what VCO runs: the compose-managed services (one explicit list)
/// and the adopted containers whose rows ask to be started by name.
/// Idempotent. While it runs, the start wrapper's output is reported line by
/// line ([`StartReporter`]): the `vct-services-lifecycle` event and the
/// activity registry.
#[command]
pub async fn services_start_all(app: AppHandle) -> Result<(), String> {
    let info = require_runtime().await?;
    start_all_reporting(&app, &info).await
}

/// [`start_all`] with its progress reported from the first line to the
/// outcome — the one path of the "Start all" button and the boot auto-start.
async fn start_all_reporting(app: &AppHandle, info: &RuntimeInfo) -> Result<(), String> {
    let reporter = StartReporter::begin(app, info.runtime.display_name());
    // At most one line per interval; a line printed inside it is held and
    // shown when it has passed, and the last one when the wrapper ends.
    let show = |text: &str| reporter.show(text);
    let live = vct_launcher_core::line_stream::LiveLine::new(START_LIVE_INTERVAL, &show);
    let result = live.during(start_all(info, &|line| live.raw(line))).await;
    reporter.finish(&result);
    result
}

async fn start_all(info: &RuntimeInfo, live: LiveLines<'_>) -> Result<(), String> {
    let rows = machine_rows_from_disk();
    let managed = start_all_compose_services(&rows);

    // BLOCKER-1 (v0.2.62): a deliberate START re-enables watchdog
    // supervision for the managed services.
    set_pause_markers(&managed, false);

    let mut errors: Vec<String> = Vec::new();
    if let Err(e) = start_managed_guarded(info, &managed, &[], false, true, live).await {
        errors.push(e);
    }
    for (_, row) in &rows {
        if let Some(name) = adopted_autostart_container(row.as_ref()) {
            if let Err(e) = control_container(info, name, "start").await {
                errors.push(e);
            }
        }
    }
    if errors.is_empty() {
        // The services were deliberately started again: a pending "could
        // not verify the stop" record no longer describes the machine.
        record_stop_outcome(info.runtime.binary(), &[], &[]).await;
        Ok(())
    } else {
        Err(errors.join("; "))
    }
}

/// Stop VCO's compose-managed services WITHOUT removing anything. Adopted
/// ROWS (an adopted container or URL) belong to someone else and keep
/// running. Used by Quit-confirmation's "Quit and stop services".
///
/// By the row's name (W4R-04): every `vco_managed` row's container is
/// stopped whatever its compose labels say — a container another project
/// created under a VCO-managed row's name is stopped too (and the watchdog,
/// paused for it, leaves it stopped). The label verdict is logged per
/// container, so such a stop is visible in the log; nothing is removed.
///
/// v0.2.100 (WP-06, L2-F09): the watchdog pause markers are written FIRST
/// for every service (intent before action, so the hub never restarts a
/// half-stopped stack), then EVERY container is stopped with `stop --time`
/// and verified — one failure no longer aborts the rest. Anything not
/// verified stopped is reported as `services_stop_incomplete` with a
/// non-destructive command, and returned as the error.
#[command]
pub async fn services_stop_all() -> Result<(), String> {
    let info = require_runtime().await?;
    let rows = machine_rows_from_disk();
    let targets: Vec<(&'static str, String)> = compose_managed_services(&rows)
        .into_iter()
        .filter_map(|name| {
            let service = CoreService::from_name(name)?;
            let row = rows
                .iter()
                .find(|(s, _)| *s == service)
                .and_then(|(_, r)| r.clone());
            let container = lifecycle_container(service, row.as_ref())?;
            validate_container_name(&container).ok()?;
            Some((service.name(), container))
        })
        .collect();
    let runner = runner_for(&info);
    for (svc, container) in &targets {
        let row = CoreService::from_name(svc)
            .and_then(|service| rows.iter().find(|(s, _)| *s == service))
            .and_then(|(_, r)| r.as_ref());
        log_label_verdict(&runner, row, "stop (quit)", container).await;
    }
    let failures = stop_all_verified(&runner, &targets).await;
    let containers: Vec<String> = targets.iter().map(|(_, c)| c.clone()).collect();
    record_stop_outcome(info.runtime.binary(), &containers, &failures).await;
    if failures.is_empty() {
        Ok(())
    } else {
        Err(format!(
            "not every service could be verified stopped: {}",
            failures.join("; ")
        ))
    }
}

/// Restart VCO's compose-managed services — each by its container name (a
/// missing one is created through the `up` rule).
#[command]
pub async fn services_restart_all() -> Result<(), String> {
    let info = require_runtime().await?;
    let managed = compose_managed_services(&machine_rows_from_disk());
    set_pause_markers(&managed, false);
    let mut errors: Vec<String> = Vec::new();
    for name in &managed {
        let service = CoreService::from_name(name).ok_or("unknown service")?;
        if let Err(e) = stop_or_restart_managed(&info, service, "restart").await {
            errors.push(e);
        }
    }
    if errors.is_empty() {
        Ok(())
    } else {
        Err(errors.join("; "))
    }
}

/// BLOCKER-1 helper: create (`pause = true`) or remove the hub-watchdog pause
/// marker for each of `services` — callers pass compose-managed services
/// only (the watchdog supervises nothing else). Soft-fail: a filesystem error
/// is logged, never blocks the button.
fn set_pause_markers(services: &[&str], pause: bool) {
    for name in services {
        let res = if pause {
            vct_launcher_core::services::watchdog_pause::create_pause_marker(name)
        } else {
            vct_launcher_core::services::watchdog_pause::remove_pause_marker(name)
        };
        if let Err(e) = res {
            tracing::warn!(
                "[lifecycle] watchdog pause-marker {} for '{}' soft-failed: {}",
                if pause { "create" } else { "remove" },
                name,
                e
            );
        }
    }
}

/// The pause marker for ONE service, only when it is compose-managed.
fn set_pause_marker_for_service(name: &str, pause: bool) {
    let Some(service) = CoreService::from_name(name) else {
        return;
    };
    if is_compose_managed(machine_row_from_disk(service).as_ref()) {
        set_pause_markers(&[service.name()], pause);
    }
}

/// Start a single service. See [`lifecycle_route`].
#[command]
pub async fn service_start(name: String) -> Result<(), String> {
    let name = validate_service_name(&name)?;
    route_service_action(name, "start").await?;
    set_pause_marker_for_service(name, false);
    Ok(())
}

/// Stop a single service.
#[command]
pub async fn service_stop(name: String) -> Result<(), String> {
    let name = validate_service_name(&name)?;
    route_service_action(name, "stop").await?;
    set_pause_marker_for_service(name, true);
    Ok(())
}

/// Restart a single service — the USER action (Services page Restart
/// button). An explicit user restart resumes watchdog supervision: the
/// pause marker is removed.
#[command]
pub async fn service_restart(name: String) -> Result<(), String> {
    service_restart_with_origin(&name, RestartOrigin::User).await
}

/// Restart a single service WITHOUT touching the watchdog pause marker —
/// the AUTOMATIC path (the launcher's services watcher self-healing
/// restart). v0.2.106 rule: an automatic restart must never clear the
/// user's "stopped on purpose" signal; only an explicit user action
/// (Start / Restart from the GUI or CLI) clears it.
pub(crate) async fn service_restart_automatic(name: String) -> Result<(), String> {
    service_restart_with_origin(&name, RestartOrigin::Automatic).await
}

/// Who asked for a restart — the ONLY input that decides the pause-marker
/// side effect (see [`restart_clears_pause_marker`]).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum RestartOrigin {
    /// An explicit user action (GUI button / registered command).
    User,
    /// An automatic restarter (the services watcher).
    Automatic,
}

/// PURE: does a restart from `origin` clear the watchdog pause marker?
/// Only [`RestartOrigin::User`] does — the watcher's automatic restart
/// leaves the marker exactly as it is. One home for the v0.2.106 split so
/// tests can pin it without a container runtime.
pub(crate) fn restart_clears_pause_marker(origin: RestartOrigin) -> bool {
    matches!(origin, RestartOrigin::User)
}

/// The hub, not the launcher watcher, owns every automatic native restart.
/// Pure so the pause-marker race is pinned without a running hub.
pub(crate) fn restart_delegated_to_native_hub(
    service: CoreService,
    row: Option<&ServiceEndpointRow>,
    origin: RestartOrigin,
) -> bool {
    origin == RestartOrigin::Automatic
        && matches!(lifecycle_route(service, row), LifecycleRoute::Native)
}

/// Shared routing for both restart paths (user command + watcher). The
/// action is identical; ONLY the pause-marker side effect differs.
async fn service_restart_with_origin(name: &str, origin: RestartOrigin) -> Result<(), String> {
    let name = validate_service_name(name)?;
    let service = CoreService::from_name(name).ok_or("unknown service")?;
    if restart_delegated_to_native_hub(service, machine_row_from_disk(service).as_ref(), origin) {
        // The hub's native supervisor is the ONE automatic restarter. Do not
        // race it from the launcher watcher or let this path clear a pause
        // marker written after the watcher's paused check.
        return Ok(());
    }
    route_service_action(name, "restart").await?;
    if restart_clears_pause_marker(origin) {
        set_pause_marker_for_service(name, false);
    }
    Ok(())
}

type NativePostFuture =
    std::pin::Pin<Box<dyn std::future::Future<Output = Result<serde_json::Value, String>> + Send>>;

/// Native route with the HTTP boundary injected for behavioral wiring tests.
async fn native_service_action_with_post<F>(
    service: CoreService,
    action: &str,
    post: F,
) -> Result<(), String>
where
    F: FnOnce(String, serde_json::Value, std::time::Duration) -> NativePostFuture + Send,
{
    let path = format!("/services/{}/{action}", service.name());
    post(
        path,
        serde_json::json!({}),
        vct_launcher_core::services::native_lifecycle_timing::ACTION_CLIENT_TIMEOUT,
    )
    .await
    .map(|_| ())
    .map_err(|e| format!("native local model server {action} request failed: {e}"))
}

/// Dispatch a single-service action by the service's row. Native lifecycle
/// needs no container runtime; every container branch still requires it.
async fn route_service_action(name: &str, action: &str) -> Result<(), String> {
    let service = CoreService::from_name(name).ok_or("unknown service")?;
    match lifecycle_route(service, machine_row_from_disk(service).as_ref()) {
        LifecycleRoute::Native => {
            native_service_action_with_post(service, action, |path, body, timeout| {
                Box::pin(async move {
                    crate::commands::hub_proxy::hub_post_with_timeout(&path, &body, timeout).await
                })
            })
            .await
        }
        LifecycleRoute::Compose { service: svc } => {
            let info = require_runtime().await?;
            if action == "start" {
                start_managed_guarded(
                    &info,
                    &[svc],
                    &[],
                    svc == "code_embed",
                    false,
                    &no_live_lines,
                )
                .await
            } else {
                stop_or_restart_managed(&info, service, action).await
            }
        }
        LifecycleRoute::Container { name: container } => {
            let info = require_runtime().await?;
            control_container(&info, &container, action).await
        }
        LifecycleRoute::NoLifecycle { reason } => {
            Err(structured_err(ERR_KIND_NO_LIFECYCLE, reason))
        }
    }
}

/// Drive `<runtime> start|stop|restart <container>` directly — the only
/// thing VCO ever does to an adopted container.
pub(crate) async fn control_container(
    info: &RuntimeInfo,
    container: &str,
    action: &str,
) -> Result<(), String> {
    if !matches!(action, "start" | "stop" | "restart") {
        return Err(format!(
            "invalid action '{}' (expected start | stop | restart)",
            action
        ));
    }
    validate_container_name(container)?;
    let presence = container_presence(&runner_for(info), container).await;
    if let Presence::Unknown(why) = &presence {
        return Err(format!("{container}: state unreadable ({why})"));
    }
    if presence == Presence::Missing {
        return Err(structured_err(
            ERR_KIND_CONTAINER_MISSING,
            format!(
                "container '{}' no longer exists; use Change… on the Services page to \
                 pick where this service runs now",
                container
            ),
        ));
    }
    let argv = build_control_argv(info.runtime.binary(), action, container);
    let mut cmd = tokio::process::Command::new(&info.binary_path).silent();
    for a in argv.iter().skip(1) {
        cmd.arg(a);
    }
    let output = cmd
        .output()
        .await
        .map_err(|e| format!("spawn {} {}: {}", info.runtime.binary(), action, e))?;
    if !output.status.success() {
        return Err(format!(
            "{} {} {} failed (status {}): {}",
            info.runtime.binary(),
            action,
            container,
            output.status,
            String::from_utf8_lossy(&output.stderr).trim()
        ));
    }
    Ok(())
}

/// Pure argv builder for [`control_container`]: `[runtime_bin, action,
/// container]`.
pub(crate) fn build_control_argv(runtime_bin: &str, action: &str, container: &str) -> Vec<String> {
    vec![
        runtime_bin.to_string(),
        action.to_string(),
        container.to_string(),
    ]
}

/// Structured error prefixes. The frontend matches on the prefix (up to
/// the first `:`); keep them stable.
pub const ERR_KIND_CONTAINER_MISSING: &str = "container_missing";
/// v0.2.97: the service's row gives VCO no lifecycle over it.
pub const ERR_KIND_NO_LIFECYCLE: &str = "no_lifecycle";

/// `"<kind>: <human message>"`.
pub(crate) fn structured_err(kind: &str, msg: impl AsRef<str>) -> String {
    format!("{}: {}", kind, msg.as_ref())
}

/// Only the three canonical services are valid targets — no arbitrary
/// string reaches `compose <verb> <name>`.
/// The canonical service key for `name`, or why it is refused. The
/// pre-v0.2.111 key `ollama` is accepted as an input alias
/// ([`CoreService::from_input`]); every caller acts on the returned key.
fn validate_service_name(name: &str) -> Result<&'static str, String> {
    CoreService::from_input(name)
        .map(CoreService::name)
        .ok_or_else(|| {
            format!(
                "unknown service '{}'; expected weaviate | local_models | code_embed",
                name
            )
        })
}

/// A container name as runtimes accept it (`[A-Za-z0-9][A-Za-z0-9_.-]*`,
/// ≤ 128) — a name from the DB or the frontend never reaches argv otherwise.
pub(crate) fn validate_container_name(name: &str) -> Result<(), String> {
    let ok = !name.is_empty()
        && name.len() <= 128
        && name.as_bytes()[0].is_ascii_alphanumeric()
        && name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'-'));
    if ok {
        Ok(())
    } else {
        Err(format!("refusing unsafe container name {:?}", name))
    }
}

// ---------------------------------------------------------------------------
// Where a service runs — the Python verbs (the rows' ONE writer)
// ---------------------------------------------------------------------------

/// A Services-page / adoption-dialog decision. Validated in Rust before it
/// becomes argv for `python -m vco_lib.service_endpoints`.
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case", tag = "action")]
pub enum EndpointAction {
    /// Use an existing container (by name) or URL for this service. Leaving
    /// a Weaviate that holds VCO data for one that holds none needs
    /// `accept_empty_kg` (plan I6).
    Adopt {
        service: String,
        #[serde(default)]
        container: Option<String>,
        #[serde(default)]
        url: Option<String>,
        #[serde(default)]
        accept_empty_kg: bool,
    },
    /// Run VCO's own copy (optionally on a given port). Leaving a Weaviate
    /// that holds VCO data needs `accept_empty_kg` (plan I6).
    UseVcoCopy {
        service: String,
        #[serde(default)]
        port: Option<u16>,
        #[serde(default)]
        accept_empty_kg: bool,
    },
    /// "Let VCO manage this container" — the opt-in ownership transfer of
    /// an adopted Weaviate container, with mount verification and rollback
    /// (owner ruling Q2). The page shows the data mount first. A foreign
    /// Ollama is never handed over.
    HandToVco { service: String },
    /// "Move to another port…" (R7b F22) — re-create one of VCO's OWN
    /// (`vco_managed`) services on another host port with the SAME data
    /// mount, checked before and after, rolled back on failure
    /// (`vco_lib.service_reconcile.move_endpoint`). Weaviate may name its
    /// gRPC port too (absent = keep its offset). An adopted service is never
    /// moved by VCO — the page offers no move for one, and the verb refuses.
    Move {
        service: String,
        port: u16,
        #[serde(default)]
        grpc_port: Option<u16>,
    },
}

/// The lowest port a service may be moved or pinned to — the privileged
/// range is refused (`use-vco-copy --port` and `move --port` alike). The FE
/// mirror is `MIN_MOVE_PORT` in `lib/api/service-endpoint-move.ts`.
pub const MIN_SERVICE_PORT: u16 = 1024;

/// The argv (after `-m vco_lib.service_endpoints`, before the bridge's
/// `--root <root>`) for `action`, or why it is refused. Pure. MUST MATCH the
/// parser in `vco_lib/service_endpoints.py::_build_arg_parser` (`adopt`,
/// `use-vco-copy`, `hand-to-vco`, `move`) — the ONE builder of a
/// service-endpoint verb argv — pinned by `endpoint_action_argv_shapes`
/// and, against the real parser, by `endpoint_action_argv_is_accepted_by_the_python_parser`.
pub(crate) fn endpoint_action_argv(action: &EndpointAction) -> Result<Vec<String>, String> {
    let adoptable = |s: &str| -> Result<&'static str, String> {
        let s = validate_service_name(s)?;
        if s == "code_embed" {
            return Err("code_embed is always VCO's own service; it cannot be adopted".into());
        }
        if s == "local_models" {
            return Err(
                "local_models cannot be adopted or handed over: a foreign Ollama is left alone"
                    .into(),
            );
        }
        Ok(s)
    };
    let mut argv: Vec<String> = Vec::new();
    match action {
        EndpointAction::Adopt {
            service,
            container,
            url,
            accept_empty_kg,
        } => {
            let service = adoptable(service)?;
            argv.extend(["adopt".into(), "--service".into(), service.to_string()]);
            match (container.as_deref(), url.as_deref()) {
                (Some(c), None) => {
                    validate_container_name(c)?;
                    argv.extend(["--container".into(), c.to_string()]);
                }
                (None, Some(u)) => {
                    validate_endpoint_url(u)?;
                    argv.extend(["--url".into(), u.to_string()]);
                }
                _ => return Err("adopt needs exactly one of a container name or a URL".into()),
            }
            if *accept_empty_kg {
                argv.push("--accept-empty-kg".into());
            }
        }
        EndpointAction::UseVcoCopy {
            service,
            port,
            accept_empty_kg,
        } => {
            let service = validate_service_name(service)?;
            argv.extend([
                "use-vco-copy".into(),
                "--service".into(),
                service.to_string(),
            ]);
            if let Some(p) = port {
                unprivileged("port", *p)?;
                argv.extend(["--port".into(), p.to_string()]);
            }
            if *accept_empty_kg {
                argv.push("--accept-empty-kg".into());
            }
        }
        EndpointAction::HandToVco { service } => {
            let service = adoptable(service)?;
            // The GUI showed the data mount and the user confirmed it.
            argv.extend([
                "hand-to-vco".into(),
                "--service".into(),
                service.to_string(),
            ]);
        }
        EndpointAction::Move {
            service,
            port,
            grpc_port,
        } => {
            let service = validate_service_name(service)?;
            unprivileged("port", *port)?;
            argv.extend([
                "move".into(),
                "--service".into(),
                service.to_string(),
                "--port".into(),
                port.to_string(),
            ]);
            if let Some(g) = grpc_port {
                if service != "weaviate" {
                    return Err(format!(
                        "only Weaviate has a gRPC port; {} has none",
                        service
                    ));
                }
                unprivileged("gRPC port", *g)?;
                if g == port {
                    return Err("the gRPC port must differ from the HTTP port".into());
                }
                argv.extend(["--grpc-port".into(), g.to_string()]);
            }
        }
    }
    Ok(argv)
}

fn unprivileged(what: &str, port: u16) -> Result<(), String> {
    if port < MIN_SERVICE_PORT {
        return Err(format!(
            "{} {} is privileged; pick {}–65535",
            what, port, MIN_SERVICE_PORT
        ));
    }
    Ok(())
}

/// An adopted URL: `http(s)://…`, no whitespace, bounded.
fn validate_endpoint_url(url: &str) -> Result<(), String> {
    let ok = (url.starts_with("http://") || url.starts_with("https://"))
        && url.len() <= 512
        && !url.chars().any(|c| c.is_whitespace() || c.is_control());
    if ok {
        Ok(())
    } else {
        Err(format!(
            "refusing endpoint URL {:?} (expected http(s)://host:port)",
            url
        ))
    }
}

/// Candidate endpoints for every service (or one): containers, native
/// processes, upstream-default ports — with VCO-data fingerprints and the
/// compatibility verdict. The ONE detector is Python
/// (`vco_lib/service_detection.py`).
#[command]
pub async fn services_endpoint_candidates(
    db: State<'_, Db>,
    service: Option<String>,
) -> Result<serde_json::Value, String> {
    let service = match service.as_deref() {
        Some(s) => Some(validate_service_name(s)?.to_string()),
        None => None,
    };
    let root = crate::services::vco_lib_bridge::resolve_orchestrator_root(&db);
    tokio::task::spawn_blocking(move || {
        crate::services::vco_lib_bridge::service_endpoint_candidates(
            root.as_deref(),
            service.as_deref(),
        )
    })
    .await
    .map_err(|e| format!("candidate detection task failed: {}", e))?
}

/// Change where a service runs — through the Python verb, the rows' one
/// writer (which also re-projects every project and refreshes the MCP
/// registration, and resolves the matching UPDATE_DEFERRED entry).
#[command]
pub async fn services_endpoint_action(
    db: State<'_, Db>,
    action: EndpointAction,
) -> Result<serde_json::Value, String> {
    let argv = endpoint_action_argv(&action)?;
    let root = crate::services::vco_lib_bridge::resolve_orchestrator_root(&db);
    tokio::task::spawn_blocking(move || {
        crate::services::vco_lib_bridge::service_endpoint_verb(root.as_deref(), &argv)
    })
    .await
    .map_err(|e| format!("service endpoint task failed: {}", e))?
}

// ---------------------------------------------------------------------------
// Auto-start on launcher boot
// ---------------------------------------------------------------------------

/// Frontend event names.
pub const EVT_EXTERNAL_DETECTED: &str = "vct-external-services-detected";
pub const EVT_LIFECYCLE_PROGRESS: &str = "vct-services-lifecycle";
/// Emitted when neither Podman nor Docker is detected at launcher boot.
pub const EVT_NO_CONTAINER_RUNTIME: &str = "vct-no-container-runtime";

#[derive(Debug, Clone, Serialize)]
pub struct LifecycleProgress {
    /// `"detecting_runtime"` | `"runtime_missing"` | `"awaiting_choice"` |
    /// `"starting"` | `"output"` | `"started"` | `"start_failed"`.
    /// `output` carries one line the start wrapper printed (line 2 of the
    /// progress display); it comes only between `starting` and the outcome.
    pub phase: String,
    pub message: String,
}

/// The services whose endpoint is waiting for the user's choice
/// ([`awaits_choice`]: no row yet, or the Weaviate confirmation-pending row
/// — owner ruling Q1: a third-party Weaviate is never adopted silently). Local
/// models never join that question: a foreign Ollama is left alone. Pure.
pub(crate) fn pending_choices(
    rows: &[(CoreService, Option<ServiceEndpointRow>)],
) -> Vec<&'static str> {
    rows.iter()
        .filter(|(svc, row)| awaits_choice(*svc, row.as_ref()))
        .map(|(svc, _)| svc.name())
        .collect()
}

/// The `vct-external-services-detected` payload: which services wait for a
/// choice, every service's row, and the Python detector's report.
pub(crate) fn choice_event_payload(
    pending: &[&str],
    rows: &[(CoreService, Option<ServiceEndpointRow>)],
    detection: serde_json::Value,
) -> serde_json::Value {
    let rows: serde_json::Map<String, serde_json::Value> = rows
        .iter()
        .map(|(svc, row)| {
            (
                svc.name().to_string(),
                serde_json::to_value(row).unwrap_or_default(),
            )
        })
        .collect();
    serde_json::json!({ "pending": pending, "rows": rows, "detection": detection })
}

/// What the boot path says when there is no runtime to drive (v0.2.97 R11
/// L6), and whether it also offers the "install a container runtime"
/// dialog. R12 M4: the dialog opens when NOTHING is installed at all
/// (the verdict's `installed` is empty), PIN OR NOT — a pin naming a
/// runtime this machine does not have is exactly what that dialog is
/// for. A refused pin with a runtime installed (down, or the data sits
/// under the pinned one) still suppresses the dialog: the refusal names
/// the pin, why the stale record was not switched and what to do, and an
/// "install a runtime" dialog would contradict it. R12-bis P3-2/P3-3:
/// a runtime installed WITHOUT compose suppresses it too (the refusal
/// carries the verdict's `reason` explaining the compose gap), and so
/// does a BROKEN INSTALL (`verdict_failed`: the error carries its own
/// remedy; `installed` is unknown there, not "none"). Pure.
pub(crate) fn boot_without_runtime(detection: &RuntimeDetection) -> (String, bool) {
    (
        detection.no_runtime_message(),
        !detection.verdict_failed && (detection.refusal.is_none() || detection.installed.is_none()),
    )
}

/// Auto-start the shared services on launcher boot (background task).
///
///   1. Detect the runtime. Missing → emit `runtime_missing` (unless
///      Weaviate already answers), return.
///   2. When a service's endpoint waits for a choice ([`pending_choices`]),
///      run the Python detector and hand both to the adoption dialog
///      (`vct-external-services-detected`); NOTHING is started — starting
///      VCO's own copy now could duplicate the very service the user is
///      being asked about.
///   3. Else start whatever VCO runs that is down (`services_start_all`).
pub async fn auto_start_on_boot(app: AppHandle) {
    let emit = |phase: &str, message: String| {
        let _ = app.emit(
            EVT_LIFECYCLE_PROGRESS,
            LifecycleProgress {
                phase: phase.into(),
                message,
            },
        );
    };
    emit("detecting_runtime", "Detecting container runtime…".into());

    let detection = detect_runtime_detailed().await;
    let info = match detection.info.clone() {
        Some(i) => i,
        None => {
            if services_already_running().await {
                tracing::info!(
                    "[lifecycle] runtime detection returned None but Weaviate is reachable — \
                     suppressing vct-no-container-runtime modal"
                );
                emit("started", "Services already running.".into());
                return;
            }
            let (message, offer_install) = boot_without_runtime(&detection);
            emit("runtime_missing", message);
            if !offer_install {
                // R11 L6: a REFUSED pin is not "no runtime": the message above
                // names the pin, why the stale record was not switched and
                // what to do — the "install a runtime" dialog would contradict
                // it. R12-bis P3-2/P3-3: the same holds for a runtime without
                // compose (the message explains the compose gap) and for a
                // broken install (the message IS the loud error + remedy).
                return;
            }
            let os = if cfg!(target_os = "linux") {
                "linux"
            } else if cfg!(target_os = "macos") {
                "macos"
            } else if cfg!(target_os = "windows") {
                "windows"
            } else {
                "unknown"
            };
            let _ = app.emit(EVT_NO_CONTAINER_RUNTIME, serde_json::json!({ "os": os }));
            return;
        }
    };

    if info.needs_machine_start {
        emit(
            "runtime_missing",
            "Podman is installed but no machine is running. Run `podman machine start` and re-detect.".into(),
        );
        return;
    }

    let rows = machine_rows_from_disk();
    let pending = pending_choices(&rows);
    if !pending.is_empty() {
        let root = {
            use tauri::Manager as _;
            app.try_state::<Db>()
                .and_then(|db| crate::services::vco_lib_bridge::resolve_orchestrator_root(&db))
        };
        let detection = tokio::task::spawn_blocking(move || {
            crate::services::vco_lib_bridge::service_endpoint_candidates(root.as_deref(), None)
        })
        .await
        .map_err(|e| e.to_string())
        .and_then(|r| r)
        .unwrap_or_else(|e| {
            // The dialog still asks (it can offer VCO's own copy); it says
            // detection failed instead of listing candidates.
            tracing::warn!(
                "[lifecycle] service endpoint detection failed at boot: {}",
                e
            );
            serde_json::json!({ "error": e })
        });
        let _ = app.emit(
            EVT_EXTERNAL_DETECTED,
            choice_event_payload(&pending, &rows, detection),
        );
        emit(
            "awaiting_choice",
            format!("Waiting for your choice for: {}.", pending.join(", ")),
        );
        return;
    }

    let snapshot = match services_status().await {
        Ok(s) => s,
        Err(e) => {
            emit("start_failed", format!("status probe failed: {}", e));
            return;
        }
    };
    let any_down = snapshot
        .services
        .iter()
        .zip(rows.iter())
        .any(|(s, (_, row))| {
            !s.running
                && (is_compose_managed(row.as_ref())
                    || adopted_autostart_container(row.as_ref()).is_some())
        });
    if !any_down {
        emit("started", "Services already running.".into());
        return;
    }
    // Emits `starting`, one `output` per shown line of the wrapper, then
    // `started` / `start_failed`.
    let _ = start_all_reporting(&app, &info).await;
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

#[cfg(test)]
mod services_lifecycle_tests {
    use super::*;

    /// Line 1 of the services start is the STEP alone: the runtime's name,
    /// no trailing ellipsis (the display draws its own spinner) and no time.
    #[test]
    fn the_start_step_names_the_runtime_and_nothing_else() {
        assert_eq!(
            services_start_line1("Docker"),
            "Starting VCT services via Docker"
        );
    }

    /// A PID is judged only when the engine runs on this very host: a podman
    /// machine or remote engine reports PIDs of another kernel.
    #[test]
    fn a_container_is_a_zombie_only_with_proof_from_a_local_engine() {
        assert!(container_is_zombie(4242, false, true));
        assert!(!container_is_zombie(4242, false, false), "remote or silent");
        assert!(!container_is_zombie(4242, true, true), "alive");
        assert!(!container_is_zombie(0, false, true), "stopped");
    }

    #[test]
    fn an_engine_that_names_this_host_is_local_except_under_wsl() {
        let here = |named, kernel| engine_names_this_host(named, "box", kernel);
        assert!(here(Some("box 6.8.0-1"), "6.8.0-1"));
        assert!(
            !here(Some("localhost.localdomain 6.8.0-1"), "6.8.0-1"),
            "a machine"
        );
        assert!(
            !here(Some("box 6.9.7-200.fc40"), "6.8.0-1"),
            "another kernel"
        );
        assert!(!here(None, "6.8.0-1"), "engine silent");
        let wsl = "5.15.167.4-microsoft-standard-WSL2";
        assert!(
            !here(Some(format!("box {wsl}").as_str()), wsl),
            "WSL shares both"
        );
        assert!(!engine_names_this_host(Some(" "), "", ""), "nothing read");
    }

    #[test]
    fn a_cloned_host_has_no_record_of_the_other_ones_container() {
        let dir = tempfile::tempdir().unwrap();
        let conmon = dir.path().join("conmon.pid");
        let named = conmon.to_str();
        assert!(!engine_keeps_the_pid_here(named, 4242), "no record");
        std::fs::write(dir.path().join("pidfile"), "4242\n").unwrap();
        assert!(engine_keeps_the_pid_here(named, 4242));
        assert!(!engine_keeps_the_pid_here(named, 77), "another container");
        assert!(!engine_keeps_the_pid_here(None, 4242), "engine silent");
        assert!(!engine_keeps_the_pid_here(Some(""), 4242), "field unknown");
    }

    /// R11 L6: the start path says a refused pin was refused and WHY —
    /// never "No container runtime found" — and does not offer to install
    /// a runtime; with no pin at all it still says "no runtime" and offers.
    #[test]
    fn the_start_path_says_a_pin_was_refused_and_why() {
        let refused = RuntimeDetection {
            info: None,
            not_switched: Some("podman holds none of VCO's data".into()),
            refusal: Some(
                "The container runtime is pinned to docker by /i/state/install/runtime.txt, and \
                 docker is not installed (not switched: podman holds none of VCO's data)."
                    .into(),
            ),
            // The verdict's `installed`: podman IS installed here (it is the
            // repin target the refusal names), so the install dialog must
            // NOT open.
            installed: Some("podman".into()),
            verdict_failed: false,
        };
        let (message, offer_install) = boot_without_runtime(&refused);
        assert!(message.contains("pinned to docker"), "{message}");
        assert!(
            message.contains("(not switched: podman holds none of VCO's data)"),
            "{message}"
        );
        assert!(!message.contains("No container runtime found"), "{message}");
        assert!(!offer_install, "a refused pin is not an absent runtime");
        let (message, offer_install) = boot_without_runtime(&RuntimeDetection::default());
        assert!(
            message.starts_with("No container runtime found"),
            "{message}"
        );
        assert!(offer_install);
    }

    /// R12 M4: under ANY pin, when the verdict says NO container runtime is
    /// installed at all (`installed` empty), the boot path opens the install
    /// dialog — the pin names a runtime this machine simply does not have,
    /// which is exactly what that dialog is for. A pin that refuses while a
    /// runtime IS installed keeps suppressing it (see the test above).
    #[test]
    fn the_boot_path_offers_the_install_dialog_when_nothing_is_installed_even_under_a_pin() {
        let refused_nothing_installed = RuntimeDetection {
            info: None,
            not_switched: None,
            refusal: Some(
                "The container runtime is pinned to docker by \
                 VCT_CONTAINER_RUNTIME, and docker is not installed."
                    .into(),
            ),
            installed: None,
            verdict_failed: false,
        };
        let (message, offer_install) = boot_without_runtime(&refused_nothing_installed);
        assert!(message.contains("pinned to docker"), "{message}");
        assert!(
            offer_install,
            "no runtime installed at all: the install dialog must open, pin or not"
        );
    }

    /// R12-bis P3-2 (act + leave-alone): a runtime that is installed and
    /// answers but has NO compose anywhere — the detection carries the
    /// verdict's `reason` as the refusal (it explains the compose gap)
    /// and `installed` names the runtime, so the boot path says the
    /// reason, never "No container runtime found", and does NOT open the
    /// install dialog (a runtime IS installed).
    #[test]
    fn a_runtime_without_compose_names_the_reason_and_keeps_the_dialog_closed() {
        let resolved_no_compose = RuntimeDetection {
            info: None,
            not_switched: None,
            refusal: Some(
                "podman is installed and answering, but no compose is available \
                 (neither `podman compose` nor podman-compose)."
                    .into(),
            ),
            installed: Some("podman".into()),
            verdict_failed: false,
        };
        let (message, offer_install) = boot_without_runtime(&resolved_no_compose);
        assert!(message.contains("no compose is available"), "{message}");
        assert!(
            !message.contains("No container runtime found"),
            "an installed, answering runtime is not 'no container runtime found': {message}"
        );
        assert!(!offer_install, "compose missing ≠ runtime missing");
    }

    /// R12-bis P3-3 (act + leave-alone): a broken install (the ONE verdict
    /// could not run — missing/broken Python) shows its loud error, with
    /// its remedy, and NEVER the "install a container runtime" download
    /// dialog (`installed` is UNKNOWN there, not "none"); a machine with
    /// genuinely nothing installed still gets the dialog.
    #[test]
    fn a_broken_install_shows_its_error_not_the_runtime_download_dialog() {
        let broken = RuntimeDetection {
            info: None,
            not_switched: None,
            refusal: Some(
                "broken install: no Python environment with VCO's dependencies \
                 found — reinstall VCO to repair it."
                    .into(),
            ),
            installed: None,
            verdict_failed: true,
        };
        let (message, offer_install) = boot_without_runtime(&broken);
        assert!(message.contains("broken install"), "{message}");
        assert!(
            !offer_install,
            "a broken install must show its own remedy, never the runtime download dialog"
        );
        // Leave-alone: the SAME shape with the verdict intact (nothing
        // installed, no pin) still opens the dialog.
        let (message, offer_install) = boot_without_runtime(&RuntimeDetection::default());
        assert!(
            message.starts_with("No container runtime found"),
            "{message}"
        );
        assert!(
            offer_install,
            "genuinely nothing installed must still offer the dialog"
        );
    }

    fn row(service: &str, mode: EndpointMode, port: u16) -> ServiceEndpointRow {
        let mut r = ServiceEndpointRow::new(service, mode, "localhost", port);
        if service == "weaviate" {
            r.grpc_port = Some(50052);
        }
        r
    }

    /// SE-4 × SE-3 (v0.2.100: through the guarded verb): with Weaviate and
    /// Ollama adopted, "Start all" asks the verb for code_embed ALONE — the
    /// verb's argv rule (`--no-deps`, `--profile gpu`) is pinned on the
    /// Python side. Red if an adopted service reaches the request.
    #[test]
    fn start_all_requests_only_the_managed_services_through_the_guarded_verb() {
        let mut w = row("weaviate", EndpointMode::AdoptedContainer, 8081);
        w.container_name = Some("their_weaviate".into());
        let rows = vec![
            (CoreService::Weaviate, Some(w)),
            (
                CoreService::LocalModels,
                Some(row("local_models", EndpointMode::AdoptedExternal, 11434)),
            ),
            (
                CoreService::CodeEmbed,
                Some(row("code_embed", EndpointMode::VcoManaged, 11440)),
            ),
        ];
        let services = start_all_compose_services(&rows);
        assert_eq!(services, vec!["code_embed"]);
        let infra = std::path::Path::new("/opt/vco/infrastructure");
        let argv = vct_launcher_core::services::container_ownership::guarded_up_args(
            &start_request(infra, "podman", &services, &[], false, false),
        );
        assert_eq!(&argv[..3], &["-m", "vco_lib.service_lifecycle", "up"]);
        let at = argv.iter().position(|a| a == "--services").unwrap();
        assert_eq!(argv[at + 1], "code_embed");
        // A zombie recovery removes only after the guard, then the wrapper composes.
        let argv =
            vct_launcher_core::services::container_ownership::guarded_up_args(&start_request(
                infra,
                "podman",
                &["local_models"],
                &["local_models"],
                false,
                true,
            ));
        assert!(argv.windows(2).any(|w| w == ["--recreate", "local_models"]));
        assert!(argv.iter().any(|a| a == "--guard-only"));
    }

    // ----- v0.2.100 W4R-10: wrapper exit 6 is the guard's refusal -----

    #[test]
    fn wrapper_exit_6_is_the_guards_refusal_and_names_the_services() {
        let out = "2026-10-01T00:00:00Z [launch-claude-mcp-stack] the data-identity guard refused: local_models code_embed (left exactly as it is; see UPDATE_DEFERRED.md)\n";
        match classify_wrapper_exit("start", Some(6), "exit status: 6", out, "") {
            WrapperRun::GuardRefused { refused, .. } => {
                assert_eq!(refused, vec!["local_models", "code_embed"])
            }
            other => panic!("exit 6 must be the refusal, got {other:?}"),
        }
        let err = wrapper_refusal_error(&["local_models".into()], "x").unwrap_err();
        assert!(
            err.contains("refused local_models") && err.contains("nothing was removed"),
            "{err}"
        );
    }

    #[test]
    fn other_wrapper_exits_are_not_a_refusal() {
        assert_eq!(
            classify_wrapper_exit("start", Some(0), "exit status: 0", "", ""),
            WrapperRun::Composed
        );
        for code in [Some(1), Some(5), Some(125), None] {
            assert!(
                matches!(classify_wrapper_exit("start", code, "x", "", "boom"), WrapperRun::Failed(ref e) if e.contains("boom")),
                "{code:?}"
            );
        }
    }

    /// The constant, the wrappers and the boot unit agree on exit 6.
    #[test]
    fn exit_6_is_the_same_number_everywhere() {
        let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
        let sh = std::fs::read_to_string(root.join("scripts/launch-claude-mcp-stack.sh")).unwrap();
        let ps1 =
            std::fs::read_to_string(root.join("scripts/launch-claude-mcp-stack.ps1")).unwrap();
        let unit = std::fs::read_to_string(
            root.join("templates/systemd/claude-mcp-containers.service.template"),
        )
        .unwrap();
        assert_eq!(WRAPPER_GUARD_REFUSED_EXIT, 6);
        assert!(sh.contains("exit 6"));
        assert!(ps1.contains("return 6"));
        let success = unit
            .lines()
            .find(|l| l.starts_with("SuccessExitStatus="))
            .expect("unit success set");
        assert!(success.split(['=', ' ']).any(|t| t == "6"), "{success}");
    }

    // ----- v0.2.100 W4R-04: by-name actions log the label verdict -----

    #[test]
    fn the_label_verdict_line_names_the_by_name_rule_and_warns_unless_owned() {
        let (warn, line) = label_verdict_line("stop (quit)", "vco_local_models", &Ownership::Owned);
        assert!(!warn);
        assert!(
            line.contains("by the row's name") && line.contains("labels not consulted"),
            "{line}"
        );
        let foreign = Ownership::Foreign {
            why: "was created by compose project 'other', not by project 'infrastructure'".into(),
        };
        let (warn, line) = label_verdict_line("restart", "vco_local_models", &foreign);
        assert!(warn, "a foreign-labelled by-name action must be a warning");
        assert!(
            line.contains("NOT VCO's") && line.contains("'other'"),
            "{line}"
        );
        let (warn, line) = label_verdict_line(
            "stop",
            "x",
            &Ownership::Unknown {
                why: "daemon down".into(),
            },
        );
        assert!(warn && line.contains("daemon down"), "{line}");
    }

    /// The verdict comes from the container's OWN labels (AD-5 predicate):
    /// a row naming project `infrastructure` and a container carrying
    /// `other` is foreign; the same container under `infrastructure` is owned.
    #[tokio::test]
    async fn log_label_verdict_reads_the_containers_own_labels() {
        let mut r = row("local_models", EndpointMode::VcoManaged, 11435);
        r.compose_project = Some("infrastructure".into());
        let fake = FakeRunner::new("podman");
        fake.on(
            "inspect",
            ok(&inspect_line(
                "running",
                r#"{"com.docker.compose.project":"other"}"#,
            )),
        );
        let own = log_label_verdict(&fake, Some(&r), "stop", "vco_local_models").await;
        assert!(matches!(own, Ownership::Foreign { .. }), "{own:?}");
        let fake = FakeRunner::new("podman");
        fake.on(
            "inspect",
            ok(&inspect_line(
                "running",
                r#"{"com.docker.compose.project":"infrastructure"}"#,
            )),
        );
        let own = log_label_verdict(&fake, Some(&r), "stop", "vco_local_models").await;
        assert_eq!(own, Ownership::Owned);
    }

    // ----- v0.2.100 WP-06 (L2-F09): quit-and-stop -----

    use vct_launcher_core::services::container_ownership::fake::{
        fail, inspect_line, ok, FakeRunner,
    };

    /// A failing FIRST stop still leaves every pause marker written (before
    /// any stop ran) and every other container stopped and verified.
    #[tokio::test]
    #[serial_test::serial]
    async fn a_failing_first_stop_still_marks_everything_and_stops_the_rest() {
        let _g = vct_launcher_core::test_env::state_dir_guard();
        let r = FakeRunner::new("podman");
        // weaviate: running → stop fails (the unmount error);
        // ollama: running → stop ok → exited; code_embed: running → stop ok → exited.
        r.on("inspect", ok(&inspect_line("running", "null")));
        r.on("inspect", ok(&inspect_line("running", "null")));
        r.on("inspect", ok(&inspect_line("exited", "null")));
        r.on("inspect", ok(&inspect_line("running", "null")));
        r.on("inspect", ok(&inspect_line("exited", "null")));
        r.on("stop", fail("Error: unmounting /var/lib/containers/storage/overlay/x/merged: device or resource busy"));
        r.on("stop", ok(""));
        let targets = vec![
            ("weaviate", "vco_weaviate".to_string()),
            ("local_models", "vco_local_models".to_string()),
            ("code_embed", "vco_code_embed".to_string()),
        ];
        let failures = stop_all_verified(&r, &targets).await;
        use vct_launcher_core::services::watchdog_pause::is_service_paused;
        assert!(
            ["weaviate", "local_models", "code_embed"]
                .iter()
                .all(|s| is_service_paused(s)),
            "every marker written"
        );
        assert_eq!(failures.len(), 1, "{failures:?}");
        assert!(failures[0].starts_with("vco_weaviate"), "{failures:?}");
        let stops: Vec<Vec<String>> = r
            .calls
            .borrow()
            .iter()
            .filter(|c| c[0] == "stop")
            .cloned()
            .collect();
        assert_eq!(stops.len(), 3, "every container got its stop: {stops:?}");
        assert!(
            stops.iter().all(|c| c[1] == "--time"),
            "bounded stop: {stops:?}"
        );
        assert!(
            !r.verbs().iter().any(|v| v == "rm"),
            "quit-and-stop never removes"
        );
    }

    /// A stop that "succeeds" but leaves the container running is reported;
    /// an unreadable state is an error, never a silent success.
    #[tokio::test]
    async fn a_stop_is_verified_and_unreadable_is_not_success() {
        let r = FakeRunner::new("podman");
        r.on("inspect", ok(&inspect_line("running", "null")));
        r.on("stop", ok(""));
        assert!(stop_verified(&r, "vco_local_models")
            .await
            .unwrap_err()
            .contains("still"));
        let r = FakeRunner::new("docker");
        r.on("inspect", fail("Cannot connect to the Docker daemon"));
        assert!(stop_verified(&r, "vco_local_models")
            .await
            .unwrap_err()
            .contains("unreadable"));
        assert!(!r.verbs().iter().any(|v| v == "stop"));
        let r = FakeRunner::new("docker");
        r.on(
            "inspect",
            fail("Error: No such container: vco_local_models"),
        );
        assert!(
            stop_verified(&r, "vco_local_models").await.is_ok(),
            "nothing to stop"
        );
        let r = FakeRunner::new("docker");
        r.on("inspect", fail("boom"));
        assert_eq!(
            container_presence(&r, "x").await,
            Presence::Unknown("inspect x failed: boom".into())
        );
    }

    #[test]
    fn the_stop_incomplete_command_is_non_destructive() {
        let (detected, command) = stop_incomplete_entry(
            "podman",
            &["vco_weaviate".into()],
            &["vco_weaviate: still Running".into()],
        );
        assert!(detected.contains("vco_weaviate"));
        assert!(command.contains("podman stop --time 30 vco_weaviate"));
        assert!(command.contains("ps -a --external"));
        assert!(!command.contains(" rm"), "{command}");
    }

    /// The single-service router: VCO's own → compose; an adopted container
    /// → by name; an adopted URL → no lifecycle. Red if the router stops
    /// consulting the row (e.g. always composing).
    #[test]
    fn lifecycle_route_follows_the_row() {
        assert_eq!(
            lifecycle_route(
                CoreService::CodeEmbed,
                Some(&row("code_embed", EndpointMode::VcoManaged, 11440))
            ),
            LifecycleRoute::Compose {
                service: "code_embed"
            }
        );
        assert_eq!(
            lifecycle_route(CoreService::LocalModels, None),
            LifecycleRoute::Compose {
                service: "local_models"
            }
        );
        let mut w = row("weaviate", EndpointMode::AdoptedContainer, 8081);
        w.container_name = Some("their_weaviate".into());
        assert_eq!(
            lifecycle_route(CoreService::Weaviate, Some(&w)),
            LifecycleRoute::Container {
                name: "their_weaviate".into()
            }
        );
        let mut legacy_ollama = row("local_models", EndpointMode::AdoptedContainer, 11435);
        legacy_ollama.container_name = Some("their_ollama".into());
        assert!(matches!(
            lifecycle_route(CoreService::LocalModels, Some(&legacy_ollama)),
            LifecycleRoute::NoLifecycle { .. }
        ));
        assert!(matches!(
            lifecycle_route(
                CoreService::LocalModels,
                Some(&row("local_models", EndpointMode::AdoptedExternal, 11434))
            ),
            LifecycleRoute::NoLifecycle { .. }
        ));
        let mut disabled = row("code_embed", EndpointMode::VcoManaged, 11440);
        disabled.enabled = false;
        assert!(matches!(
            lifecycle_route(CoreService::CodeEmbed, Some(&disabled)),
            LifecycleRoute::NoLifecycle { .. }
        ));
    }

    /// PN-1 L1: an enabled native local_models row is a hub-supervised
    /// process with real lifecycle, never routed to compose or a container
    /// (not even its stale historical name). Zombie recovery stays N/A.
    #[test]
    fn an_enabled_native_row_has_hub_lifecycle_and_no_container_zombie() {
        let mut native = row("local_models", EndpointMode::VcoManaged, 11435);
        native.backend = EndpointBackend::Native;
        native.container_name = Some("vco_ollama".into());
        assert_eq!(
            lifecycle_route(CoreService::LocalModels, Some(&native)),
            LifecycleRoute::Native
        );
        let LifecycleRoute::NoLifecycle { reason } =
            zombie_route(CoreService::LocalModels, Some(&native))
        else {
            panic!("a native row has no container zombie recovery");
        };
        assert!(reason.contains("native local_models process"), "{reason}");
        assert!(reason.contains("Start, Stop or Restart"), "{reason}");
        assert!(!reason.contains("disabled"), "{reason}");
        // A disabled native row is still reported as disabled.
        native.enabled = false;
        let LifecycleRoute::NoLifecycle { reason } =
            lifecycle_route(CoreService::LocalModels, Some(&native))
        else {
            panic!("a disabled native row has no lifecycle");
        };
        assert!(reason.contains("disabled"), "{reason}");
    }

    /// Native lifecycle goes through the hub's existing service route; it is
    /// not rejected as a container with no lifecycle.
    #[test]
    fn an_enabled_native_row_routes_to_the_hub() {
        let mut native = row("local_models", EndpointMode::VcoManaged, 11435);
        native.backend = EndpointBackend::Native;
        let route = lifecycle_route(CoreService::LocalModels, Some(&native));
        assert!(
            !matches!(route, LifecycleRoute::NoLifecycle { .. }),
            "an enabled native row must have real Start/Stop/Restart: {route:?}"
        );
    }

    #[tokio::test]
    async fn native_route_posts_to_the_hub_with_the_shared_action_timeout() {
        use std::sync::{Arc, Mutex};
        let seen = Arc::new(Mutex::new(Vec::new()));
        let captured = seen.clone();
        native_service_action_with_post(
            CoreService::LocalModels,
            "stop",
            move |path, body, timeout| {
                captured.lock().unwrap().push((path, body, timeout));
                Box::pin(async { Ok(serde_json::json!({"running": false})) })
            },
        )
        .await
        .unwrap();
        let seen = seen.lock().unwrap();
        assert_eq!(seen.len(), 1);
        assert_eq!(seen[0].0, "/services/local_models/stop");
        assert_eq!(seen[0].1, serde_json::json!({}));
        assert_eq!(
            seen[0].2,
            vct_launcher_core::services::native_lifecycle_timing::ACTION_CLIENT_TIMEOUT
        );
    }

    #[tokio::test]
    async fn native_route_does_not_claim_a_timeout_means_the_hub_is_down() {
        let why = native_service_action_with_post(
            CoreService::LocalModels,
            "restart",
            |_path, _body, _timeout| {
                Box::pin(async {
                    Err("hub POST exceeded 40.5s; the hub may still complete the action".into())
                })
            },
        )
        .await
        .unwrap_err();
        assert!(why.contains("restart request failed"), "{why}");
        assert!(why.contains("may still complete"), "{why}");
        assert!(!why.contains("must be running"), "{why}");
    }

    /// R7a F3: zombie recovery re-creates ONLY a VCO-managed row. A service
    /// with NO row (ownership unknown: `service_registry_unavailable`, the
    /// window before the root update) is started by name, never `rm`'d — red
    /// if the route falls back to "no row = VCO's own stack = compose".
    #[test]
    fn zombie_recovery_never_recreates_a_service_without_a_row() {
        assert_eq!(
            zombie_route(CoreService::LocalModels, None),
            LifecycleRoute::Container {
                name: "vco_local_models".into()
            }
        );
        assert_eq!(
            zombie_route(
                CoreService::Weaviate,
                Some(&row("weaviate", EndpointMode::VcoManaged, 8081))
            ),
            LifecycleRoute::Compose {
                service: "weaviate"
            }
        );
        let mut w = row("weaviate", EndpointMode::AdoptedContainer, 8081);
        w.container_name = Some("their_weaviate".into());
        assert_eq!(
            zombie_route(CoreService::Weaviate, Some(&w)),
            LifecycleRoute::Container {
                name: "their_weaviate".into()
            }
        );
        let mut parked = row("weaviate", EndpointMode::VcoManaged, 8082);
        parked.enabled = false;
        assert!(matches!(
            zombie_route(CoreService::Weaviate, Some(&parked)),
            LifecycleRoute::NoLifecycle { .. }
        ));
        let mut legacy_ollama = row("local_models", EndpointMode::AdoptedContainer, 11435);
        legacy_ollama.container_name = Some("their_ollama".into());
        assert!(matches!(
            zombie_route(CoreService::LocalModels, Some(&legacy_ollama)),
            LifecycleRoute::NoLifecycle { .. }
        ));
        assert!(matches!(
            zombie_route(
                CoreService::LocalModels,
                Some(&row("local_models", EndpointMode::AdoptedExternal, 11434))
            ),
            LifecycleRoute::NoLifecycle { .. }
        ));
    }

    /// Owner ruling Q1: the Weaviate "waiting for your choice" row
    /// (`vco_managed`, disabled) is never started — not by "Start all", not
    /// by its own Start button (no lifecycle), not by boot. Red if the gate
    /// ignores `enabled`.
    #[test]
    fn the_waiting_weaviate_row_is_never_started() {
        let mut w = row("weaviate", EndpointMode::VcoManaged, 8081);
        w.enabled = false;
        let rows = vec![
            (CoreService::Weaviate, Some(w.clone())),
            (
                CoreService::LocalModels,
                Some(row("local_models", EndpointMode::VcoManaged, 11435)),
            ),
            (
                CoreService::CodeEmbed,
                Some(row("code_embed", EndpointMode::VcoManaged, 11440)),
            ),
        ];
        assert_eq!(
            start_all_compose_services(&rows),
            vec!["local_models", "code_embed"]
        );
        assert!(matches!(
            lifecycle_route(CoreService::Weaviate, Some(&w)),
            LifecycleRoute::NoLifecycle { .. }
        ));
        assert_eq!(pending_choices(&rows), vec!["weaviate"]);
    }

    #[test]
    fn validate_service_name_accepts_canonical_and_rejects_the_rest() {
        for ok in ["weaviate", "local_models", "code_embed"] {
            assert_eq!(validate_service_name(ok), Ok(ok));
        }
        // M3 (v0.2.111): the pre-rename key is an input alias, mapped.
        assert_eq!(validate_service_name("ollama"), Ok("local_models"));
        for bad in [
            "postgres",
            "",
            "weaviate; rm -rf /",
            "../etc/passwd",
            "ollama_claude",
            "vco_ollama",
            "Ollama",
        ] {
            assert!(validate_service_name(bad).is_err(), "{bad}");
        }
    }

    /// M3: a ledger command written before the update (`--service ollama`)
    /// reaches the Python verbs under the current key.
    #[test]
    fn endpoint_action_argv_maps_the_old_service_key() {
        let argv = endpoint_action_argv(&EndpointAction::UseVcoCopy {
            service: "ollama".into(),
            port: None,
            accept_empty_kg: true,
        })
        .unwrap();
        assert_eq!(argv[..3], ["use-vco-copy", "--service", "local_models"]);
        let argv = endpoint_action_argv(&EndpointAction::Move {
            service: "ollama".into(),
            port: 11500,
            grpc_port: None,
        })
        .unwrap();
        assert_eq!(argv[..3], ["move", "--service", "local_models"]);
        assert!(endpoint_action_argv(&EndpointAction::Move {
            service: "ollamaa".into(),
            port: 11500,
            grpc_port: None
        })
        .is_err());
    }

    #[test]
    fn validate_container_name_refuses_injection() {
        for ok in ["vco_weaviate", "their-ollama.1", "a"] {
            assert!(validate_container_name(ok).is_ok(), "{ok}");
        }
        for bad in ["", "-x", "; rm -rf /", "a b", "a/b", "$(id)"] {
            assert!(validate_container_name(bad).is_err(), "{bad}");
        }
    }

    #[tokio::test]
    async fn recover_zombie_rejects_unknown_service_names() {
        assert!(recover_zombie("; rm -rf /".to_string()).await.is_err());
        assert!(recover_zombie(String::new()).await.is_err());
    }

    /// The service states come from the rows: port, health URL (the row's
    /// HOST — a remote Ollama is probed where it is), mode, container.
    #[test]
    fn service_states_follow_the_rows() {
        let _g = vct_launcher_core::test_env::state_dir_guard();
        let db = crate::db::Db::open().unwrap();
        db.service_endpoint_seed_for_tests(&ServiceEndpointRow::new(
            "local_models",
            EndpointMode::AdoptedExternal,
            "gpu.lan",
            11434,
        ))
        .unwrap();
        let states: Vec<ServiceRuntimeState> = machine_rows_from_disk()
            .into_iter()
            .map(|(s, r)| service_state(s, r))
            .collect();
        let ollama = states.iter().find(|s| s.name == "local_models").unwrap();
        assert_eq!(ollama.url, "http://gpu.lan:11434/v1/models");
        assert!(ollama.externally_managed);
        // No row on this harness state dir → the sentinel, never 8081.
        let weaviate = states.iter().find(|s| s.name == "weaviate").unwrap();
        assert_eq!(weaviate.url, "http://127.0.0.1:9/v1/meta");
    }

    #[tokio::test]
    async fn services_already_running_probe_is_the_sentinel_in_a_harness() {
        let _g = vct_launcher_core::test_env::state_dir_guard();
        // The harness guard points the probe at 127.0.0.1:9 — it can only
        // be false, and it never reaches a real local Weaviate.
        assert!(!services_already_running().await);
    }

    #[test]
    fn build_control_argv_shape_is_fixed() {
        assert_eq!(
            build_control_argv("podman", "start", "their_weaviate"),
            vec!["podman", "start", "their_weaviate"]
        );
    }

    #[test]
    fn structured_error_kinds_are_stable() {
        assert!(structured_err(ERR_KIND_CONTAINER_MISSING, "x").starts_with("container_missing:"));
        assert!(structured_err(ERR_KIND_NO_LIFECYCLE, "x").starts_with("no_lifecycle:"));
    }

    // ---- the Python verbs' argv --------------------------------------

    #[test]
    fn endpoint_action_argv_shapes() {
        for (action, want) in argv_cases() {
            assert_eq!(endpoint_action_argv(&action).unwrap(), want, "{:?}", action);
        }
    }

    fn argv_cases() -> Vec<(EndpointAction, Vec<&'static str>)> {
        vec![
            (
                EndpointAction::Adopt {
                    service: "weaviate".into(),
                    container: Some("their_weaviate".into()),
                    url: None,
                    accept_empty_kg: false,
                },
                vec![
                    "adopt",
                    "--service",
                    "weaviate",
                    "--container",
                    "their_weaviate",
                ],
            ),
            (
                EndpointAction::Adopt {
                    service: "weaviate".into(),
                    container: Some("w".into()),
                    url: None,
                    accept_empty_kg: true,
                },
                vec![
                    "adopt",
                    "--service",
                    "weaviate",
                    "--container",
                    "w",
                    "--accept-empty-kg",
                ],
            ),
            (
                EndpointAction::UseVcoCopy {
                    service: "weaviate".into(),
                    port: Some(18081),
                    accept_empty_kg: true,
                },
                vec![
                    "use-vco-copy",
                    "--service",
                    "weaviate",
                    "--port",
                    "18081",
                    "--accept-empty-kg",
                ],
            ),
            (
                EndpointAction::Move {
                    service: "code_embed".into(),
                    port: 11441,
                    grpc_port: None,
                },
                vec!["move", "--service", "code_embed", "--port", "11441"],
            ),
            (
                EndpointAction::Move {
                    service: "weaviate".into(),
                    port: 8091,
                    grpc_port: Some(50062),
                },
                vec![
                    "move",
                    "--service",
                    "weaviate",
                    "--port",
                    "8091",
                    "--grpc-port",
                    "50062",
                ],
            ),
            (
                EndpointAction::Move {
                    service: "local_models".into(),
                    port: 65535,
                    grpc_port: None,
                },
                vec!["move", "--service", "local_models", "--port", "65535"],
            ),
            (
                EndpointAction::Move {
                    service: "local_models".into(),
                    port: MIN_SERVICE_PORT,
                    grpc_port: None,
                },
                vec!["move", "--service", "local_models", "--port", "1024"],
            ),
        ]
    }

    /// Every argv the GUI can send is ACCEPTED by the real Python parser
    /// (`_build_arg_parser().parse_args`, plus the bridge's `--root`) — the
    /// Rust side cannot drift from the verbs' flags unseen.
    #[test]
    fn endpoint_action_argv_is_accepted_by_the_python_parser() {
        let _g = vct_launcher_core::test_env::state_dir_guard();
        let python = vct_launcher_core::python_resolve::resolve_python_for_vco_lib_or("python3");
        let root = crate::services::vco_lib_bridge::test_checkout_root();
        for (action, _) in argv_cases() {
            let mut argv: Vec<String> = endpoint_action_argv(&action).unwrap();
            argv.extend(["--root".to_string(), root.display().to_string()]);
            let out = std::process::Command::new(&python)
                .arg("-c")
                .arg("import sys, vco_lib.service_endpoints as se; se._build_arg_parser().parse_args(sys.argv[1:])")
                .args(&argv)
                .current_dir(&root)
                .output()
                .expect("run python");
            assert!(
                out.status.success(),
                "{:?} rejected: {}",
                argv,
                String::from_utf8_lossy(&out.stderr)
            );
        }
    }

    #[test]
    fn endpoint_action_argv_refusals() {
        let refused = [
            EndpointAction::Adopt {
                service: "code_embed".into(),
                container: Some("x".into()),
                url: None,
                accept_empty_kg: false,
            },
            EndpointAction::Adopt {
                service: "local_models".into(),
                container: None,
                url: Some("http://localhost:11434".into()),
                accept_empty_kg: false,
            },
            EndpointAction::Adopt {
                service: "local_models".into(),
                container: Some("their_ollama".into()),
                url: None,
                accept_empty_kg: false,
            },
            EndpointAction::Adopt {
                service: "weaviate".into(),
                container: None,
                url: None,
                accept_empty_kg: false,
            },
            EndpointAction::Adopt {
                service: "weaviate".into(),
                container: Some("a".into()),
                url: Some("http://x:1".into()),
                accept_empty_kg: false,
            },
            EndpointAction::Adopt {
                service: "weaviate".into(),
                container: Some("$(id)".into()),
                url: None,
                accept_empty_kg: false,
            },
            EndpointAction::Adopt {
                service: "local_models".into(),
                container: None,
                url: Some("file:///etc/passwd".into()),
                accept_empty_kg: false,
            },
            EndpointAction::Adopt {
                service: "local_models".into(),
                container: None,
                url: Some("http://a b".into()),
                accept_empty_kg: false,
            },
            EndpointAction::UseVcoCopy {
                service: "weaviate".into(),
                port: Some(80),
                accept_empty_kg: false,
            },
            EndpointAction::UseVcoCopy {
                service: "postgres".into(),
                port: None,
                accept_empty_kg: false,
            },
            EndpointAction::HandToVco {
                service: "code_embed".into(),
            },
            EndpointAction::HandToVco {
                service: "local_models".into(),
            },
            EndpointAction::Move {
                service: "postgres".into(),
                port: 9000,
                grpc_port: None,
            },
            EndpointAction::Move {
                service: "weaviate; id".into(),
                port: 9000,
                grpc_port: None,
            },
            EndpointAction::Move {
                service: "local_models".into(),
                port: 80,
                grpc_port: None,
            },
            EndpointAction::Move {
                service: "local_models".into(),
                port: 1023,
                grpc_port: None,
            },
            EndpointAction::Move {
                service: "local_models".into(),
                port: 12000,
                grpc_port: Some(12001),
            },
            EndpointAction::Move {
                service: "weaviate".into(),
                port: 8091,
                grpc_port: Some(80),
            },
            EndpointAction::Move {
                service: "weaviate".into(),
                port: 8091,
                grpc_port: Some(8091),
            },
        ];
        for a in refused {
            assert!(endpoint_action_argv(&a).is_err(), "{:?}", a);
        }
    }

    /// The FE sends `{ action: "adopt", service, container }` — the tagged
    /// shape the Tauri command deserializes.
    #[test]
    fn endpoint_action_wire_shape() {
        let a: EndpointAction = serde_json::from_value(
            serde_json::json!({"action": "use_vco_copy", "service": "weaviate"}),
        )
        .unwrap();
        assert_eq!(
            a,
            EndpointAction::UseVcoCopy {
                service: "weaviate".into(),
                port: None,
                accept_empty_kg: false
            }
        );
        // `moveService` in `lib/api/service-endpoint-move.ts` sends this shape.
        let m: EndpointAction = serde_json::from_value(
            serde_json::json!({"action": "move", "service": "weaviate", "port": 8091, "grpc_port": 50062}),
        )
        .unwrap();
        assert_eq!(
            m,
            EndpointAction::Move {
                service: "weaviate".into(),
                port: 8091,
                grpc_port: Some(50062)
            }
        );
        let m: EndpointAction = serde_json::from_value(
            serde_json::json!({"action": "move", "service": "local_models", "port": 12000, "grpc_port": null}),
        )
        .unwrap();
        assert_eq!(
            m,
            EndpointAction::Move {
                service: "local_models".into(),
                port: 12000,
                grpc_port: None
            }
        );
    }

    // ---- boot ----------------------------------------------------------

    /// Boot asks only about undecided endpoints: a missing row, or the
    /// Weaviate confirmation-pending row. A foreign model server (never
    /// adopted since v0.2.111), a VCO-data Weaviate adopted as ours, and a CPU host's disabled
    /// code-embed are not questions. Red if the gate stops reading the rows.
    #[test]
    fn boot_asks_only_when_an_endpoint_is_undecided() {
        let code_embed = row("code_embed", EndpointMode::VcoManaged, 11440);
        let rows = |w: Option<ServiceEndpointRow>,
                    o: Option<ServiceEndpointRow>,
                    c: Option<ServiceEndpointRow>| {
            vec![
                (CoreService::Weaviate, w),
                (CoreService::LocalModels, o),
                (CoreService::CodeEmbed, c),
            ]
        };
        let mut pending_w = row("weaviate", EndpointMode::VcoManaged, 8081);
        pending_w.enabled = false;
        assert_eq!(
            pending_choices(&rows(
                Some(pending_w),
                Some(row("local_models", EndpointMode::AdoptedExternal, 11434)),
                Some(code_embed.clone())
            )),
            vec!["weaviate"]
        );
        let mut ours = row("weaviate", EndpointMode::AdoptedContainer, 8081);
        ours.container_name = Some("vco_weaviate".into());
        let mut cpu = code_embed.clone();
        cpu.enabled = false;
        assert!(pending_choices(&rows(
            Some(ours.clone()),
            Some(row("local_models", EndpointMode::AdoptedExternal, 11434)),
            Some(cpu)
        ))
        .is_empty());
        assert_eq!(
            pending_choices(&rows(Some(ours), None, Some(code_embed))),
            vec!["local_models"]
        );
    }

    #[test]
    fn the_choice_event_carries_pending_rows_and_detection() {
        let rows = vec![
            (CoreService::Weaviate, None),
            (
                CoreService::LocalModels,
                Some(row("local_models", EndpointMode::AdoptedExternal, 11434)),
            ),
        ];
        let p = choice_event_payload(
            &["weaviate"],
            &rows,
            serde_json::json!({"schema": 1, "candidates": {}}),
        );
        assert_eq!(p["pending"], serde_json::json!(["weaviate"]));
        assert!(p["rows"]["weaviate"].is_null());
        assert_eq!(p["rows"]["local_models"]["mode"], "adopted_external");
        assert_eq!(p["detection"]["schema"], 1);
    }

    // ---- v0.2.62 BLOCKER-1: watchdog pause-marker PRODUCER -------------

    use vct_launcher_core::services::watchdog_pause::is_service_paused;

    /// A VCO-managed service (no row = VCO's own) gets a marker on stop and
    /// loses it on start.
    #[test]
    #[serial_test::serial]
    fn pause_marker_produced_for_a_managed_service_and_cleared_on_start() {
        let _g = vct_launcher_core::test_env::state_dir_guard();
        assert!(!is_service_paused("weaviate"));
        set_pause_marker_for_service("weaviate", true);
        assert!(is_service_paused("weaviate"));
        set_pause_marker_for_service("weaviate", false);
        assert!(!is_service_paused("weaviate"));
    }

    /// An adopted service is never supervised, so it gets no marker.
    #[test]
    #[serial_test::serial]
    fn pause_marker_not_produced_for_an_adopted_service() {
        let _g = vct_launcher_core::test_env::state_dir_guard();
        let db = crate::db::Db::open().unwrap();
        db.service_endpoint_seed_for_tests(&row(
            "local_models",
            EndpointMode::AdoptedExternal,
            11434,
        ))
        .unwrap();
        set_pause_marker_for_service("local_models", true);
        assert!(!is_service_paused("local_models"));
    }

    /// H1 (v0.2.111): the launcher's Stop of the local model server writes
    /// the marker FILE every reader looks at — the launcher watcher, and the
    /// `watchdog-paused/<name>` path the hub and the Python `ollama_paused`
    /// read (name from the shared fixture) — and a Start removes a marker
    /// left there before the update.
    #[test]
    #[serial_test::serial]
    fn local_models_stop_writes_the_marker_every_reader_reads() {
        use vct_launcher_core::services::service_status::service_state;
        use vct_launcher_core::services::watchdog_pause::pause_dir;
        let _g = vct_launcher_core::test_env::state_dir_guard();
        let fixture = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../../tests/fixtures/pause_marker_names.json");
        let json: serde_json::Value =
            serde_json::from_str(&std::fs::read_to_string(fixture).unwrap()).unwrap();
        let file = json["markers"]["local_models"]
            .as_str()
            .unwrap()
            .to_string();
        let svc = service_state(CoreService::LocalModels, None);
        assert!(crate::services::watcher::watcher_may_restart(&svc));

        set_pause_marker_for_service("local_models", true);
        assert!(
            pause_dir().join(&file).is_file(),
            "the file the hub and Python read"
        );
        assert!(
            !crate::services::watcher::watcher_may_restart(&svc),
            "the watcher sees the stop"
        );

        set_pause_marker_for_service("local_models", false);
        assert!(!pause_dir().join(&file).exists());

        std::fs::write(pause_dir().join(&file), b"").unwrap();
        assert!(
            !crate::services::watcher::watcher_may_restart(&svc),
            "a pre-update marker still pauses"
        );
        set_pause_marker_for_service("local_models", false);
        assert!(
            !pause_dir().join(&file).exists(),
            "a Start clears the pre-update marker"
        );
    }

    #[test]
    #[serial_test::serial]
    fn pause_markers_round_trip() {
        let _g = vct_launcher_core::test_env::state_dir_guard();
        let all = ["weaviate", "local_models", "code_embed"];
        set_pause_markers(&all, true);
        assert!(all.iter().all(|s| is_service_paused(s)));
        set_pause_markers(&all, false);
        assert!(all.iter().all(|s| !is_service_paused(s)));
    }

    /// v0.2.106: an AUTOMATIC restart must never clear a pause marker —
    /// the watcher's restart path performs no marker write at all, so the
    /// marker the user's Stop created survives it untouched.
    #[test]
    #[serial_test::serial]
    fn automatic_restart_path_never_clears_a_pause_marker() {
        use vct_launcher_core::services::watchdog_pause::create_pause_marker;
        let _g = vct_launcher_core::test_env::state_dir_guard();
        create_pause_marker("weaviate").expect("create marker");
        assert!(
            !restart_clears_pause_marker(RestartOrigin::Automatic),
            "the automatic (watcher) restart must not clear the pause marker"
        );
        // The automatic path's ONLY marker handling is "none": the marker
        // the user's Stop created is still there.
        assert!(is_service_paused("weaviate"));
    }

    #[test]
    fn automatic_native_restart_is_delegated_to_the_hub_only() {
        let mut native = row("local_models", EndpointMode::VcoManaged, 11435);
        native.backend = EndpointBackend::Native;
        assert!(restart_delegated_to_native_hub(
            CoreService::LocalModels,
            Some(&native),
            RestartOrigin::Automatic,
        ));
        assert!(!restart_delegated_to_native_hub(
            CoreService::LocalModels,
            Some(&native),
            RestartOrigin::User,
        ));
        let container = row("weaviate", EndpointMode::VcoManaged, 8081);
        assert!(!restart_delegated_to_native_hub(
            CoreService::Weaviate,
            Some(&container),
            RestartOrigin::Automatic,
        ));
    }

    /// v0.2.106: only an explicit user restart clears the marker — and the
    /// clearing the user path performs is the existing producer helper.
    #[test]
    #[serial_test::serial]
    fn user_restart_path_clears_the_pause_marker() {
        use vct_launcher_core::services::watchdog_pause::create_pause_marker;
        let _g = vct_launcher_core::test_env::state_dir_guard();
        create_pause_marker("weaviate").expect("create marker");
        assert!(restart_clears_pause_marker(RestartOrigin::User));
        set_pause_marker_for_service("weaviate", false);
        assert!(!is_service_paused("weaviate"));
    }

    #[test]
    fn watcher_classifies_transitions_correctly() {
        use crate::services::watcher::{classify_transition, WatcherTransition};
        assert!(matches!(
            classify_transition(Some(true), true),
            WatcherTransition::Stable
        ));
        assert!(matches!(
            classify_transition(Some(false), false),
            WatcherTransition::Stable
        ));
        assert!(matches!(
            classify_transition(Some(true), false),
            WatcherTransition::Stopped
        ));
        assert!(matches!(
            classify_transition(Some(false), true),
            WatcherTransition::Recovered
        ));
        assert!(matches!(
            classify_transition(None, false),
            WatcherTransition::ColdStart
        ));
        assert!(matches!(
            classify_transition(None, true),
            WatcherTransition::Stable
        ));
    }
}
