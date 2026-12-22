// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! Tests for `local_models_native` — the shared fake `llama-server`
//! (`tests/common/fake_llama_server.py`, standalone mode) stands in for the
//! binary behind a copied interpreter inside the scratch runtime root, so the
//! descriptor path is also the LIVE executable identity. Every process
//! signalled here was spawned by the test or by the supervisor under test; no
//! environment variable is mutated (the host is a fake; the one test that runs
//! the production preset delegate points it at a fixture by path), so no env
//! lock is taken.

use super::*;
use std::io::{Read, Write};
use std::net::TcpStream;
use vct_launcher_core::process::pid_is_alive;

struct FakeHost {
    row: Option<ServiceEndpointRow>,
    paused: bool,
    auto_restart: bool,
    paths: NativePaths,
    log: PathBuf,
    emits: Vec<String>,
    resolves: usize,
    /// How many times the supervisor asked for `models.ini` before a spawn.
    preset_writes: usize,
    /// How many times the supervisor asked for the launch paths.
    paths_resolutions: usize,
    /// When set, `write_preset` fails with this text.
    preset_error: Option<String>,
    /// When set, `write_preset` is the PRODUCTION delegate (`HubHost`'s),
    /// writing through `cli` instead of only counting the calls.
    production_preset: Option<HubHost>,
}

impl NativeHost for FakeHost {
    fn write_preset(&mut self) -> Result<(), String> {
        if let Some(e) = &self.preset_error {
            return Err(e.clone());
        }
        if let Some(hub) = &mut self.production_preset {
            self.preset_writes += 1;
            return hub.write_preset();
        }
        self.preset_writes += 1;
        Ok(())
    }
    fn row(&self) -> Option<ServiceEndpointRow> {
        self.row.clone()
    }
    fn auto_restart_enabled(&self) -> bool {
        self.auto_restart
    }
    fn paused(&self) -> bool {
        self.paused
    }
    fn set_paused(&mut self, paused: bool) -> Result<(), String> {
        self.paused = paused;
        Ok(())
    }
    fn paths(&mut self) -> Result<NativePaths, String> {
        self.paths_resolutions += 1;
        Ok(self.paths.clone())
    }
    fn log_path(&self) -> PathBuf {
        self.log.clone()
    }
    fn emit_unsupervised(&mut self, detected: &str) -> Result<(), String> {
        self.emits.push(detected.to_string());
        Ok(())
    }
    fn resolve_unsupervised(&mut self) -> Result<(), String> {
        self.resolves += 1;
        Ok(())
    }
}

fn row(backend: EndpointBackend, mode: EndpointMode, port: u16) -> ServiceEndpointRow {
    let mut r = ServiceEndpointRow::new("local_models", mode, "127.0.0.1", port);
    r.backend = backend;
    r
}

fn free_port() -> u16 {
    use std::sync::atomic::{AtomicU16, Ordering};
    static NEXT: AtomicU16 = AtomicU16::new(20000);
    // bind(:0) + release lets two parallel tests receive the SAME ephemeral
    // port. Allocate distinct numbers first, then bind-check each candidate.
    for _ in 0..40000 {
        let candidate = NEXT.fetch_add(1, Ordering::Relaxed);
        let port = if candidate < 20000 { 20000 } else { candidate };
        if let Ok(listener) = std::net::TcpListener::bind(("127.0.0.1", port)) {
            return listener.local_addr().unwrap().port();
        }
    }
    panic!("no unique local test port available")
}

fn python3() -> Option<PathBuf> {
    vct_launcher_core::paths::which_on_path("python3")
}

/// The ONE fake `llama-server` (`tests/common/fake_llama_server.py`, run in
/// its standalone mode): `/health` answers, `GET /test/exit` ends the process.
fn fake_server_script() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../../tests/common/fake_llama_server.py")
        .canonicalize()
        .expect("tests/common/fake_llama_server.py")
}

struct Fixture {
    _dir: tempfile::TempDir,
    root: PathBuf,
    host: FakeHost,
    port: u16,
    exe: PathBuf,
}

/// Install an interpreter without leaving a destination WRITE fd in this
/// test process. A forked sibling inheriting that fd makes exec fail ETXTBSY.
fn install_interpreter(source: &Path, destination: &Path) {
    if std::fs::hard_link(source, destination).is_ok() {
        return;
    }
    let status = Command::new(source)
        .args([
            "-c",
            "import shutil,sys; shutil.copyfile(sys.argv[1],sys.argv[2])",
        ])
        .arg(source)
        .arg(destination)
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .expect("run the separate interpreter-copy process");
    assert!(
        status.success(),
        "copy {} to {}",
        source.display(),
        destination.display()
    );
}

/// A runtime root with the fake server as its `llama-server`, and a valid
/// `launch.json` for it. `None` when no `python3` is on PATH.
fn fixture() -> Option<Fixture> {
    // Hosted runners expose python3 as a relative symlink. Hard-linking that
    // symlink would leave llama-server pointing at a sibling that does not
    // exist in the scratch bin directory; canonicalize so the fixture always
    // installs the real interpreter image whose identity the orphan test pins.
    let python = python3()?.canonicalize().ok()?;
    let dir = tempfile::tempdir().unwrap();
    let root = dir.path().to_path_buf();
    let runtime = root.join("local-models-runtime");
    let bin = runtime.join("cpu");
    std::fs::create_dir_all(&bin).unwrap();
    let exe = bin.join("llama-server");
    // A copied interpreter is a real executable image at the descriptor path.
    // That lets the orphan test prove the LIVE exe identity, not merely a
    // shell wrapper whose /proc/<pid>/exe would name /usr/bin/python.
    install_interpreter(&python, &exe);
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&exe, std::fs::Permissions::from_mode(0o755)).unwrap();
    }
    let port = free_port();
    let paths = NativePaths {
        launch: root.join("local-models").join("launch.json"),
        runtime_root: runtime,
        pid_file: root.join("state").join("local-models.pid"),
        api_key: root.join("local-models.key"),
    };
    let f = Fixture {
        host: FakeHost {
            row: Some(row(EndpointBackend::Native, EndpointMode::VcoManaged, port)),
            paused: false,
            auto_restart: true,
            paths,
            log: root.join("logs").join(LOG_BASENAME),
            emits: Vec::new(),
            resolves: 0,
            preset_writes: 0,
            paths_resolutions: 0,
            preset_error: None,
            production_preset: None,
        },
        _dir: dir,
        root,
        port,
        exe,
    };
    write_launch(&f, &f.exe.to_string_lossy());
    Some(f)
}

fn write_launch(f: &Fixture, exe: &str) {
    // v0.2.111 NETX: the server is key-gated like the real descriptor
    // (`--api-key-file`); the supervisor's `/health` liveness must still
    // answer — the fake gates every other route, as b13043 does.
    let key_file = f.root.join("local-models.key");
    std::fs::write(&key_file, "netx-native-test-key-0123456789abcdefghijk\n").unwrap(); // vco-secret-scan: test-placeholder
    let body = serde_json::json!({
        "exe": exe,
        "argv": [fake_server_script().to_string_lossy(),
                 "--host", "127.0.0.1", "--port", f.port.to_string(),
                 "--api-key-file", key_file.to_string_lossy()],
        "env": {"FAKE_LLAMA_ENV_PROBE": f.root.join("env-probe").to_string_lossy()},
        "cwd": "",
        "port": f.port,
    });
    write_raw_launch(f, &body.to_string());
}

fn write_raw_launch(f: &Fixture, body: &str) {
    let p = &f.host.paths.launch;
    std::fs::create_dir_all(p.parent().unwrap()).unwrap();
    std::fs::write(p, body).unwrap();
}

fn wait_until(secs: u64, mut f: impl FnMut() -> bool) -> bool {
    let deadline = Instant::now() + Duration::from_secs(secs);
    while Instant::now() < deadline {
        if f() {
            return true;
        }
        std::thread::sleep(Duration::from_millis(50));
    }
    f()
}

fn healthy(port: u16) -> bool {
    cs::health_status(port, Duration::from_millis(500)).healthy()
}

fn refused(port: u16) -> bool {
    cs::health_status(port, Duration::from_millis(500)) == HealthReading::Refused
}

/// Tell the fake server to exit, and wait until the supervisor sees it dead.
fn crash(sup: &Sup, port: u16) {
    if let Ok(mut s) = TcpStream::connect(("127.0.0.1", port)) {
        let _ = s.write_all(b"GET /test/exit HTTP/1.0\r\n\r\n");
        let mut sink = Vec::new();
        let _ = s.read_to_end(&mut sink);
    }
    assert!(
        wait_until(10, || sup.held_pid().is_none()),
        "the fake server exited"
    );
}

/// The supervisor under test; dropping it stops what it holds, so a failing
/// assertion never leaves a fake server running.
struct Sup(NativeSupervisor);

impl std::ops::Deref for Sup {
    type Target = NativeSupervisor;
    fn deref(&self) -> &NativeSupervisor {
        &self.0
    }
}

impl std::ops::DerefMut for Sup {
    fn deref_mut(&mut self) -> &mut NativeSupervisor {
        &mut self.0
    }
}

impl Drop for Sup {
    fn drop(&mut self) {
        self.0.close();
    }
}

fn sup() -> Sup {
    Sup(NativeSupervisor::with_backoff(Duration::from_millis(200)))
}

/// A process the TEST spawned; ended when dropped (also on a panic).
struct Owned(Child);

impl Owned {
    fn id(&self) -> u32 {
        self.0.id()
    }
}

impl Drop for Owned {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

/// A process the TEST owns, serving on `port` (the "foreign" server).
fn foreign_server(f: &Fixture) -> Owned {
    let child = Owned(
        Command::new(&f.exe)
            .arg(fake_server_script())
            .args(["--port", &f.port.to_string()])
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .expect("spawn foreign fake server"),
    );
    assert!(wait_until(10, || healthy(f.port)), "foreign server up");
    child
}

fn end(child: Owned) {
    drop(child);
}

#[cfg(unix)]
#[test]
fn it_starts_once_and_serves() {
    let Some(mut f) = fixture() else { return };
    let mut s = sup();
    let pid = match s.tick(&mut f.host) {
        Tick::Started(pid) => pid,
        other => panic!("expected a start, got {other:?}"),
    };
    assert!(
        wait_until(10, || healthy(f.port)),
        "the server answers /health"
    );
    assert_eq!(
        s.tick(&mut f.host),
        Tick::Alive(pid),
        "a live child is not started twice"
    );
    assert_eq!(s.tick(&mut f.host), Tick::Alive(pid));
    // The descriptor's env override reached the child (it wrote its pid there).
    let probe = std::fs::read_to_string(f.root.join("env-probe")).expect("env override applied");
    assert_eq!(
        probe.trim(),
        pid.to_string(),
        "the wrapper exec'd: the held pid serves"
    );
    // The pid file names the held child with its start token.
    let rec: serde_json::Value =
        serde_json::from_str(&std::fs::read_to_string(&f.host.paths.pid_file).unwrap()).unwrap();
    assert_eq!(rec["pid"].as_u64(), Some(pid as u64));
    assert_eq!(
        rec["start_token"].as_str(),
        process_start_token(pid).as_deref()
    );
    assert!(f.host.log.exists(), "output goes to the log file");
    assert_eq!(s.close(), Some(pid));
    assert!(wait_until(10, || refused(f.port)));
    assert!(
        !f.host.paths.pid_file.exists(),
        "the pid file is removed with the child"
    );
    assert_eq!(
        s.tick(&mut f.host),
        Tick::Closed,
        "nothing starts after shutdown"
    );
}

#[cfg(unix)]
#[test]
fn it_respawns_once_then_writes_the_deferral_and_stops_respawning() {
    let Some(mut f) = fixture() else { return };
    let mut s = sup();
    let first = match s.tick(&mut f.host) {
        Tick::Started(pid) => pid,
        other => panic!("expected a start, got {other:?}"),
    };
    assert!(wait_until(10, || healthy(f.port)));
    crash(&s, f.port);
    std::thread::sleep(Duration::from_millis(300));
    let second = match s.tick(&mut f.host) {
        Tick::Respawned(pid) => pid,
        other => panic!("expected the one respawn, got {other:?}"),
    };
    assert_ne!(second, first);
    assert!(
        wait_until(10, || healthy(f.port)),
        "the respawned server answers"
    );
    assert!(
        f.host.emits.is_empty(),
        "no deferral while the budget lasts"
    );
    crash(&s, f.port);
    std::thread::sleep(Duration::from_millis(300));
    assert_eq!(s.tick(&mut f.host), Tick::GaveUp);
    assert_eq!(f.host.emits.len(), 1, "the deferral is written once");
    assert!(
        f.host.emits[0].contains(&f.host.log.display().to_string()),
        "the deferral names the server's log"
    );
    std::thread::sleep(Duration::from_millis(300));
    assert_eq!(s.tick(&mut f.host), Tick::GaveUp);
    assert_eq!(s.tick(&mut f.host), Tick::GaveUp);
    assert_eq!(f.host.emits.len(), 1, "and not again");
    assert!(
        refused(f.port),
        "nothing was started after the second death"
    );
    assert!(s.held_pid().is_none());

    // An explicit Restart is a fresh supervision session: it starts a new
    // child and rearms SAME-session deferral resolution once that child is
    // healthy (M1/L4).
    let restarted = s.user_action(&mut f.host, "restart").expect("user restart");
    let third = restarted.pid.expect("fresh child pid");
    assert_ne!(third, second);
    assert!(restarted.running);
    assert!(wait_until(10, || healthy(f.port)));
    assert_eq!(s.tick(&mut f.host), Tick::Alive(third));
    assert_eq!(
        f.host.resolves, 1,
        "a user-driven healthy start clears the row in the session that wrote it"
    );
}

#[cfg(unix)]
#[test]
fn paused_means_no_respawn() {
    let Some(mut f) = fixture() else { return };
    let mut s = sup();
    assert!(matches!(s.tick(&mut f.host), Tick::Started(_)));
    assert!(wait_until(10, || healthy(f.port)));
    crash(&s, f.port);
    f.host.paused = true;
    std::thread::sleep(Duration::from_millis(300));
    for _ in 0..3 {
        assert_eq!(s.tick(&mut f.host), Tick::Paused);
    }
    assert!(refused(f.port), "a paused server is not restarted");
    assert!(s.held_pid().is_none());
    assert!(f.host.emits.is_empty());
}

#[cfg(unix)]
#[test]
fn pausing_a_running_server_stops_the_held_child() {
    let Some(mut f) = fixture() else { return };
    let mut s = sup();
    let pid = match s.tick(&mut f.host) {
        Tick::Started(pid) => pid,
        other => panic!("expected a start, got {other:?}"),
    };
    assert!(wait_until(10, || healthy(f.port)));
    f.host.paused = true;
    assert_eq!(s.tick(&mut f.host), Tick::Paused);
    assert!(wait_until(10, || refused(f.port)));
    assert!(!pid_is_alive(pid) || s.held_pid().is_none());
}

#[cfg(unix)]
#[test]
fn stop_ends_only_the_held_child() {
    let Some(mut f) = fixture() else { return };
    // A process the test owns, alive beside the supervised one.
    let bystander = Owned(
        Command::new("sleep")
            .arg("30")
            .spawn()
            .expect("spawn sleep"),
    );
    let bystander_pid = bystander.id();
    let mut s = sup();
    let pid = match s.tick(&mut f.host) {
        Tick::Started(pid) => pid,
        other => panic!("expected a start, got {other:?}"),
    };
    assert!(wait_until(10, || healthy(f.port)));
    assert_eq!(s.stop_held(), Some(pid));
    assert!(
        wait_until(10, || refused(f.port)),
        "the held server is gone"
    );
    assert!(
        pid_is_alive(bystander_pid),
        "a process this hub did not start is left alone"
    );
    assert!(!f.host.paths.pid_file.exists());
    assert_eq!(s.stop_held(), None, "nothing held, nothing stopped");
    end(bystander);
}

#[cfg(unix)]
#[test]
fn an_unverified_held_token_uses_the_handle_only_and_reports_no_tree_success() {
    let Some(mut f) = fixture() else { return };
    let mut s = sup();
    let _pid = match s.tick(&mut f.host) {
        Tick::Started(pid) => pid,
        other => panic!("expected a start, got {other:?}"),
    };
    assert!(wait_until(10, || healthy(f.port)));
    s.held.as_mut().unwrap().start_token = Some("proc:not-the-recorded-process".into());
    let why = s.stop_held_checked().unwrap_err();
    assert!(why.contains("could not be confirmed empty"), "{why}");
    assert!(
        wait_until(10, || refused(f.port)),
        "the Child handle itself is stopped"
    );
    assert!(s.held_pid().is_none());
    assert!(
        f.host.paths.pid_file.exists(),
        "the uncertain record is kept for diagnosis"
    );
}

#[cfg(unix)]
#[test]
fn a_foreign_server_on_the_port_is_neither_adopted_nor_stopped() {
    let Some(mut f) = fixture() else { return };
    let foreign = foreign_server(&f);
    let foreign_pid = foreign.id();
    let mut s = sup();
    assert_eq!(s.tick(&mut f.host), Tick::PortTaken(f.port));
    assert_eq!(s.tick(&mut f.host), Tick::PortTaken(f.port));
    assert!(s.held_pid().is_none(), "nothing adopted");
    assert_eq!(s.stop_held(), None, "stop has nothing to stop");
    assert_eq!(s.close(), None);
    assert!(
        pid_is_alive(foreign_pid),
        "the foreign server keeps running"
    );
    assert!(healthy(f.port));
    assert!(!f.host.paths.pid_file.exists(), "no pid file claims it");
    end(foreign);
}

#[cfg(unix)]
#[test]
fn user_actions_stop_start_and_restart_only_the_held_child() {
    let Some(mut f) = fixture() else { return };
    let mut s = sup();
    let first = match s.tick(&mut f.host) {
        Tick::Started(pid) => pid,
        other => panic!("expected a start, got {other:?}"),
    };
    assert!(wait_until(10, || healthy(f.port)));

    let stopped = s.user_action(&mut f.host, "stop").expect("user stop");
    assert!(!stopped.running);
    assert!(f.host.paused, "Stop leaves the shared pause marker set");
    assert!(wait_until(10, || refused(f.port)));

    let started = s.user_action(&mut f.host, "start").expect("user start");
    assert!(started.running);
    assert!(!f.host.paused, "Start clears the shared pause marker");
    assert_ne!(started.pid, Some(first));
    assert!(wait_until(10, || healthy(f.port)));

    let restarted = s.user_action(&mut f.host, "restart").expect("user restart");
    assert!(restarted.running);
    assert!(!f.host.paused, "Restart leaves supervision enabled");
    assert_ne!(restarted.pid, started.pid, "the child itself is replaced");
    assert!(wait_until(10, || healthy(f.port)));
}

/// v0.2.112 (fix wave C): once the hub's shutdown trigger is set, an
/// explicit Start or Restart is refused through the route's own gate
/// (`run_user_action`) and the held child is left exactly as it is — the
/// refusal neither stops nor starts anything. A Stop is still served, and
/// the shutdown sequence (`close`) still stops the held child.
#[cfg(unix)]
#[test]
fn after_the_shutdown_trigger_no_native_action_starts_and_close_stops_the_child() {
    let Some(mut f) = fixture() else { return };
    let mut s = sup();
    let first = match s.tick(&mut f.host) {
        Tick::Started(pid) => pid,
        other => panic!("expected a start, got {other:?}"),
    };
    assert!(wait_until(10, || healthy(f.port)));

    // Before the trigger the same gate lets a Restart through.
    assert!(run_user_action(&mut s, &mut f.host, "restart", &|| false).is_ok());
    let held = s.held_pid().expect("a child is held after the restart");
    assert_ne!(held, first);
    assert!(wait_until(10, || healthy(f.port)));

    let shutting_down = || true;
    for action in ["start", "restart"] {
        assert_eq!(
            run_user_action(&mut s, &mut f.host, action, &shutting_down),
            Err(ServiceActionError::ShuttingDown),
            "{action} is refused once the trigger is set"
        );
    }
    assert_eq!(s.held_pid(), Some(held), "the refusal touched nothing");
    assert!(pid_is_alive(held));
    assert_eq!(f.host.preset_writes, 2, "nothing was written for a new start");

    // A Stop starts nothing: still served.
    let stopped = run_user_action(&mut s, &mut f.host, "stop", &shutting_down)
        .expect("a Stop is still served while shutting down");
    assert!(!stopped.running);
    assert!(wait_until(10, || refused(f.port)));

    // The shutdown sequence: a child the hub holds is stopped by `close`.
    let started = run_user_action(&mut s, &mut f.host, "start", &|| false).expect("start again");
    let held = started.pid.expect("a child is held again");
    assert!(wait_until(10, || healthy(f.port)));
    assert_eq!(s.close(), Some(held), "shutdown stops the held child");
    assert!(wait_until(10, || refused(f.port)));
    assert!(!pid_is_alive(held));
    assert_eq!(s.tick(&mut f.host), Tick::Closed, "nothing starts any more");
    assert_eq!(
        run_user_action(&mut s, &mut f.host, "start", &|| false).unwrap_err(),
        ServiceActionError::Failed("the native local model server supervisor is shut down".into())
    );
}

/// The supervisor loop reads the shutdown gate under the supervisor lock: a
/// tick queued behind an in-flight action when the trigger is set starts
/// nothing once it gets the lock.
#[test]
fn a_tick_queued_behind_an_action_starts_nothing_after_the_shutdown_trigger() {
    use std::sync::atomic::{AtomicBool, Ordering};
    let supervisor = Mutex::new(NativeSupervisor::default());
    let (triggered, gate_read) = (AtomicBool::new(false), AtomicBool::new(false));
    let host = || FakeHost {
        row: None,
        paused: false,
        auto_restart: true,
        paths: NativePaths {
            launch: PathBuf::new(),
            runtime_root: PathBuf::new(),
            pid_file: PathBuf::new(),
            api_key: PathBuf::new(),
        },
        log: PathBuf::new(),
        emits: vec![],
        resolves: 0,
        preset_writes: 0,
        paths_resolutions: 0,
        preset_error: None,
        production_preset: None,
    };
    let gate = || {
        gate_read.store(true, Ordering::SeqCst);
        triggered.load(Ordering::SeqCst)
    };
    // The gate open: the tick runs.
    assert_eq!(gated_tick(&supervisor, &mut host(), &gate), Tick::Inactive);
    gate_read.store(false, Ordering::SeqCst);

    std::thread::scope(|scope| {
        let in_flight = supervisor.lock().unwrap();
        let queued = scope.spawn(|| gated_tick(&supervisor, &mut host(), &gate));
        std::thread::sleep(Duration::from_millis(300));
        let read_early = gate_read.load(Ordering::SeqCst);
        triggered.store(true, Ordering::SeqCst);
        drop(in_flight);
        assert_eq!(queued.join().unwrap(), Tick::Closed);
        assert!(!read_early, "the gate was read before the lock was held");
    });
}

#[cfg(unix)]
#[test]
fn user_stop_and_start_leave_a_foreign_listener_alone() {
    let Some(mut f) = fixture() else { return };
    let foreign = foreign_server(&f);
    let foreign_pid = foreign.id();
    let mut s = sup();

    let stopped = s
        .user_action(&mut f.host, "stop")
        .expect("pause with no child");
    assert!(!stopped.running);
    assert!(f.host.paused);
    assert!(pid_is_alive(foreign_pid));

    // N1: the explicit retry clears replace_gave_up, then reaches the same
    // unproven-listener leave-alone arm rather than trusting the old flag.
    s.replace_gave_up = true;
    let why = s.user_action(&mut f.host, "start").unwrap_err();
    assert!(why.contains("port"), "{why}");
    assert!(pid_is_alive(foreign_pid), "no stop/start signal reached it");
    assert!(healthy(f.port));
    end(foreign);
}

#[cfg(unix)]
#[test]
fn start_recovers_after_a_restart_whose_stop_was_unconfirmed() {
    let Some(mut f) = fixture() else { return };
    let mut s = sup();
    assert!(matches!(s.tick(&mut f.host), Tick::Started(_)));
    assert!(wait_until(10, || healthy(f.port)));
    s.held.as_mut().unwrap().start_token = Some("proc:not-the-recorded-process".into());

    let why = s.user_action(&mut f.host, "restart").unwrap_err();
    assert!(why.contains("could not be confirmed"), "{why}");
    assert!(
        f.host.paused,
        "the failed Restart remains deliberately paused"
    );

    let started = s.user_action(&mut f.host, "start").expect("Start recovers");
    assert!(started.running);
    assert!(!f.host.paused);
    assert!(wait_until(10, || healthy(f.port)));
}

#[cfg(unix)]
#[test]
fn user_start_retries_the_proven_previous_runtime_replacement() {
    let Some(mut f) = fixture() else { return };
    let old_exe = f
        .host
        .paths
        .runtime_root
        .join("cpu")
        .join("old-llama-server");
    install_interpreter(&f.exe, &old_exe);
    let orphan = orphan_server_with_group(&f, &old_exe, &f.host.paths.api_key, u32::MAX, false);
    let mut s = sup();
    assert_eq!(s.tick(&mut f.host), Tick::PortTaken(f.port));
    assert_eq!(s.tick(&mut f.host), Tick::GaveUp);
    drop(orphan);
    assert!(wait_until(10, || refused(f.port)));

    // A later explicit Start retries the same identity-proven replacement,
    // rather than returning the bare automatic GaveUp state forever.
    let retry = orphan_server(&f, &old_exe, &f.host.paths.api_key, u32::MAX);
    let old_pid = retry.pid;
    let started = s
        .user_action(&mut f.host, "start")
        .expect("user replacement retry");
    assert!(started.running);
    assert_ne!(started.pid, Some(old_pid));
    assert!(wait_until(10, || healthy(f.port)));
    assert!(wait_until(10, || !pid_is_alive(old_pid)
        || process_cmdline(old_pid).is_none()));
    drop(retry);
}

#[cfg(unix)]
#[test]
fn user_stop_with_a_stale_adopted_token_leaves_the_process_and_entry() {
    let Some(mut f) = fixture() else { return };
    let foreign = foreign_server(&f);
    let foreign_pid = foreign.id();
    let mut s = sup();
    s.adopted = Some(Held {
        pid: foreign_pid,
        start_token: Some("proc:not-the-adopted-process".into()),
        pid_file: f.host.paths.pid_file.clone(),
        port: f.port,
    });

    let why = s.user_action(&mut f.host, "stop").unwrap_err();
    assert!(why.contains("could not be confirmed stopped"), "{why}");
    assert!(f.host.paused);
    assert!(
        pid_is_alive(foreign_pid),
        "no signal without an exact token"
    );
    assert_eq!(s.adopted.as_ref().map(|h| h.pid), Some(foreign_pid));
    end(foreign);
}

#[cfg(unix)]
#[test]
fn user_retry_reports_an_unconfirmed_proven_orphan_stop() {
    let Some(mut f) = fixture() else { return };
    let old_exe = f
        .host
        .paths
        .runtime_root
        .join("cpu")
        .join("old-llama-server");
    install_interpreter(&f.exe, &old_exe);
    let orphan = orphan_server_with_group(&f, &old_exe, &f.host.paths.api_key, u32::MAX, false);
    let old_pid = orphan.pid;
    let mut s = sup();
    assert_eq!(s.tick(&mut f.host), Tick::PortTaken(f.port));

    let why = s.user_action(&mut f.host, "start").unwrap_err();
    assert!(why.contains("could not be confirmed stopped"), "{why}");
    assert!(why.contains(&old_pid.to_string()), "{why}");
    assert!(pid_is_alive(old_pid));
    drop(orphan);
}

#[cfg(unix)]
#[test]
fn a_current_hub_pid_record_names_the_exact_recovery_command() {
    let Some(mut f) = fixture() else { return };
    // N6: stand-in for a descendant that kept the port after an unconfirmed
    // held-child stop. The pid record still names THIS live hub, so the orphan
    // adopter must refuse it and the user needs an actionable, safe remedy.
    let descendant = foreign_server(&f);
    let descendant_pid = descendant.id();
    let record = serde_json::json!({
        "pid": descendant_pid,
        "start_token": process_start_token(descendant_pid),
        "exe": f.exe.to_string_lossy(),
        "port": f.port,
        "hub_pid": std::process::id(),
    });
    std::fs::create_dir_all(f.host.paths.pid_file.parent().unwrap()).unwrap();
    std::fs::write(&f.host.paths.pid_file, record.to_string()).unwrap();
    let mut s = sup();

    let why = s.user_action(&mut f.host, "start").unwrap_err();
    assert!(why.contains("recording hub"), "{why}");
    assert!(
        why.contains(
            "python -m vco_lib.service_endpoints move --service local_models --port <free-port>"
        ),
        "{why}"
    );
    assert!(
        pid_is_alive(descendant_pid),
        "the unproven listener is untouched"
    );
    end(descendant);
}

#[cfg(unix)]
struct PidCleanup {
    pid: u32,
    token: String,
}

#[cfg(unix)]
impl Drop for PidCleanup {
    fn drop(&mut self) {
        let _ = vct_launcher_core::process::terminate_verified(
            self.pid,
            &self.token,
            Duration::from_millis(100),
        );
    }
}

#[cfg(unix)]
fn orphan_server(f: &Fixture, exe: &Path, key_file: &Path, hub_pid: u32) -> PidCleanup {
    orphan_server_with_group(f, exe, key_file, hub_pid, true)
}

#[cfg(unix)]
fn orphan_server_with_group(
    f: &Fixture,
    exe: &Path,
    key_file: &Path,
    hub_pid: u32,
    detached: bool,
) -> PidCleanup {
    let mut cmd = Command::new(exe);
    cmd.arg(fake_server_script())
        .args(["--host", "127.0.0.1", "--port", &f.port.to_string()])
        .arg("--api-key-file")
        .arg(key_file)
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    let child = (if detached { cs::detach(cmd) } else { cmd })
        .spawn()
        .expect("spawn orphan fake server");
    assert!(wait_until(10, || healthy(f.port)), "orphan server up");
    let pid = child.id();
    let token = process_start_token(pid).unwrap();
    let body = serde_json::json!({
        "pid": pid,
        "start_token": token,
        "exe": exe.to_string_lossy(),
        "port": f.port,
        "hub_pid": hub_pid,
    });
    std::fs::create_dir_all(f.host.paths.pid_file.parent().unwrap()).unwrap();
    std::fs::write(&f.host.paths.pid_file, body.to_string()).unwrap();
    // A real orphan's parent is the dead hub, so init/launchd reaps it the
    // moment it is stopped. Here the parent is THIS test process: dropping the
    // handle would leave a stopped orphan as an unreaped zombie, which macOS
    // does not report as gone, so a confirmed stop could never be shown there.
    // Reap it the way the OS reaps a real orphan.
    std::thread::spawn(move || {
        let mut child = child;
        let _ = child.wait();
    });
    PidCleanup { pid, token }
}

#[cfg(unix)]
#[test]
fn an_orphan_whose_live_argv_has_the_wrong_key_is_left_alone_and_reported() {
    let Some(mut f) = fixture() else { return };
    let wrong_key = f.root.join("wrong.key");
    std::fs::write(&wrong_key, "w".repeat(43)).unwrap();
    let orphan = orphan_server(&f, &f.exe, &wrong_key, u32::MAX);
    let orphan_pid = orphan.pid;
    let mut s = sup();
    assert_eq!(s.tick(&mut f.host), Tick::PortTaken(f.port));
    assert!(s.held_pid().is_none());
    assert!(pid_is_alive(orphan_pid));
    assert_eq!(f.host.emits.len(), 1);
    drop(orphan);
}

#[cfg(unix)]
#[test]
fn a_previous_runtime_orphan_is_stopped_and_replaced_by_the_current_descriptor() {
    let Some(mut f) = fixture() else { return };
    let old_exe = f
        .host
        .paths
        .runtime_root
        .join("cpu")
        .join("old-llama-server");
    install_interpreter(&f.exe, &old_exe);
    let orphan = orphan_server(&f, &old_exe, &f.host.paths.api_key, u32::MAX);
    let old_pid = orphan.pid;
    std::fs::remove_file(&old_exe).unwrap(); // the update's deleted running image
    let mut s = sup();
    let new_pid = match s.tick(&mut f.host) {
        Tick::Started(pid) => pid,
        other => panic!(
            "expected stale-orphan replacement, got {other:?}; reports: {:?}",
            f.host.emits
        ),
    };
    assert_ne!(new_pid, old_pid);
    assert!(wait_until(10, || healthy(f.port)));
    assert!(wait_until(10, || !pid_is_alive(old_pid)
        || process_cmdline(old_pid).is_none()));
    drop(orphan);
}

/// A runtime root reached through a symlink (`/var` on macOS, a linked home
/// or state dir): the record is spelled through the link, the root arrives
/// canonicalised. The raw comparison never matched, so a previous runtime's
/// orphan read as a stranger's server and the port stayed taken.
#[cfg(unix)]
#[test]
fn a_recorded_exe_is_judged_against_the_root_in_the_same_resolved_form() {
    use std::os::unix::fs::symlink;
    let tmp = tempfile::tempdir().unwrap();
    let real = tmp.path().join("real");
    std::fs::create_dir_all(real.join("runtime").join("cpu")).unwrap();
    let server = real.join("runtime").join("cpu").join("llama-server");
    std::fs::write(&server, "x").unwrap();
    let outside = tmp.path().join("outside");
    std::fs::write(&outside, "x").unwrap();
    symlink(&real, tmp.path().join("link")).unwrap();
    let root = dunce::canonicalize(real.join("runtime")).unwrap();
    let through_the_link = tmp
        .path()
        .join("link")
        .join("runtime")
        .join("cpu")
        .join("llama-server");
    assert!(
        !lexical_runtime_member(&through_the_link, &root),
        "the raw comparison this test replaces did not match"
    );
    assert!(recorded_exe_inside_runtime_root(&through_the_link, &root));

    // The leaf is never resolved: an executable that is a symlink INSIDE the
    // root stays a member (the stale-MCP rule: canonicalise the parent only).
    let linked_leaf = real.join("runtime").join("cpu").join("linked-server");
    symlink(&outside, &linked_leaf).unwrap();
    assert!(recorded_exe_inside_runtime_root(&linked_leaf, &root));

    assert!(!recorded_exe_inside_runtime_root(&outside, &root));
    assert!(!recorded_exe_inside_runtime_root(
        std::path::Path::new("runtime/cpu/llama-server"),
        &root
    ));
    assert!(!recorded_exe_inside_runtime_root(
        &real
            .join("runtime")
            .join("cpu")
            .join("..")
            .join("other")
            .join("x"),
        &root
    ));
}

#[cfg(unix)]
#[test]
#[cfg_attr(
    target_os = "macos",
    ignore = "macOS framework Python re-executes itself into Python.app, so the live executable is never the fixture's llama-server path and identity-proven adoption cannot be shown with this fixture; covered on Linux and by the real llama-server binary"
)]
fn a_hub_pid_reused_by_an_unrelated_process_does_not_block_re_adoption() {
    let Some(mut f) = fixture() else { return };
    let mut reused = Owned(Command::new("sleep").arg("30").spawn().unwrap());
    let orphan = orphan_server(&f, &f.exe, &f.host.paths.api_key, reused.id());
    let orphan_pid = orphan.pid;
    let mut s = sup();
    assert_eq!(s.tick(&mut f.host), Tick::Alive(orphan_pid));
    assert!(
        pid_is_alive(reused.id()),
        "the unrelated pid-reuse witness is untouched"
    );
    assert_eq!(s.close(), Some(orphan_pid));
    drop(orphan);
    let _ = reused.0.kill();
    let _ = reused.0.wait();
}

#[cfg(unix)]
#[test]
fn a_live_recording_hub_is_never_treated_as_dead_or_reused() {
    let Some(mut f) = fixture() else { return };
    let orphan = orphan_server(&f, &f.exe, &f.host.paths.api_key, std::process::id());
    let orphan_pid = orphan.pid;
    let mut s = sup();
    assert_eq!(s.tick(&mut f.host), Tick::PortTaken(f.port));
    assert!(s.held_pid().is_none());
    assert!(pid_is_alive(orphan_pid));
    assert_eq!(f.host.emits.len(), 1);
    drop(orphan);
}

#[test]
fn same_exe_live_hub_witness() {
    if std::env::var_os("PN7_TEST_SAME_EXE_WITNESS").is_some() {
        std::thread::sleep(Duration::from_secs(30));
    }
}

#[cfg(unix)]
#[test]
fn another_live_pid_of_the_same_hub_executable_blocks_re_adoption() {
    let Some(mut f) = fixture() else { return };
    let recording_hub = Owned(
        Command::new(std::env::current_exe().unwrap())
            .args([
                "--exact",
                "local_models_native::tests::same_exe_live_hub_witness",
                "--test-threads=1",
            ])
            .env("PN7_TEST_SAME_EXE_WITNESS", "1")
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .unwrap(),
    );
    let orphan = orphan_server(&f, &f.exe, &f.host.paths.api_key, recording_hub.id());
    let orphan_pid = orphan.pid;
    let mut s = sup();
    assert_eq!(s.tick(&mut f.host), Tick::PortTaken(f.port));
    assert!(s.held_pid().is_none());
    assert!(
        pid_is_alive(recording_hub.id()),
        "the live recording hub is untouched"
    );
    assert!(pid_is_alive(orphan_pid), "its server is left alone");
    assert_eq!(f.host.emits.len(), 1);
    drop(orphan);
}

#[cfg(unix)]
#[test]
fn an_unconfirmed_replace_stop_is_reported_and_never_retried_in_a_loop() {
    let Some(mut f) = fixture() else { return };
    let old_exe = f
        .host
        .paths
        .runtime_root
        .join("cpu")
        .join("old-llama-server");
    install_interpreter(&f.exe, &old_exe);
    // Identity proof succeeds, but stop_adopted_tree refuses a process outside
    // its own group. This drives the REAL "could not be confirmed stopped" arm.
    let orphan = orphan_server_with_group(&f, &old_exe, &f.host.paths.api_key, u32::MAX, false);
    let old_pid = orphan.pid;
    let mut s = sup();
    assert_eq!(s.tick(&mut f.host), Tick::PortTaken(f.port));
    assert!(f.host.emits[0].contains("could not be confirmed stopped"));
    assert!(pid_is_alive(old_pid));
    assert!(s.held_pid().is_none());
    assert_eq!(
        s.tick(&mut f.host),
        Tick::GaveUp,
        "one bounded Replace attempt"
    );
    assert_eq!(s.tick(&mut f.host), Tick::GaveUp);
    assert_eq!(f.host.emits.len(), 1);
    assert!(
        pid_is_alive(old_pid),
        "the unconfirmed process was never signalled"
    );
    drop(orphan);
    assert!(
        wait_until(10, || refused(f.port)),
        "the orphan eventually exits"
    );
    let new_pid = match s.tick(&mut f.host) {
        Tick::Started(pid) => pid,
        other => panic!("a freed port self-heals, got {other:?}"),
    };
    assert_ne!(new_pid, old_pid);
    assert!(wait_until(10, || healthy(f.port)));
}

#[cfg(unix)]
#[test]
#[cfg_attr(
    target_os = "macos",
    ignore = "macOS framework Python re-executes itself into Python.app, so the live executable is never the fixture's llama-server path and identity-proven adoption cannot be shown with this fixture; covered on Linux and by the real llama-server binary"
)]
fn a_dead_hubs_identity_proven_orphan_is_readopted_then_pause_stops_it() {
    let Some(mut f) = fixture() else { return };
    let mut first_hub = NativeSupervisor::with_backoff(Duration::from_millis(200));
    let pid = match first_hub.tick(&mut f.host) {
        Tick::Started(pid) => pid,
        other => panic!("expected a start, got {other:?}"),
    };
    assert!(wait_until(10, || healthy(f.port)));
    let token = process_start_token(pid).unwrap();
    // Dropping the supervisor drops only the Child HANDLE, not the process:
    // this is the hub-crash shape. The test backstop owns cleanup on red.
    drop(first_hub);
    let _cleanup = PidCleanup { pid, token };
    let mut record: serde_json::Value =
        serde_json::from_str(&std::fs::read_to_string(&f.host.paths.pid_file).unwrap()).unwrap();
    record["hub_pid"] = serde_json::Value::from(u32::MAX);
    std::fs::write(&f.host.paths.pid_file, record.to_string()).unwrap();

    let mut second_hub = sup();
    assert_eq!(second_hub.tick(&mut f.host), Tick::Alive(pid));
    assert_eq!(second_hub.held_pid(), Some(pid));
    assert!(
        healthy(f.port),
        "re-adoption did not replace the healthy server"
    );
    f.host.paused = true;
    assert_eq!(second_hub.tick(&mut f.host), Tick::Paused);
    assert!(
        wait_until(10, || refused(f.port)),
        "pause stopped the orphan too"
    );
}

#[cfg(unix)]
#[test]
fn a_launch_row_port_mismatch_is_refused_and_reported() {
    let Some(mut f) = fixture() else { return };
    f.host.row = Some(row(
        EndpointBackend::Native,
        EndpointMode::VcoManaged,
        free_port(),
    ));
    let mut s = sup();
    match s.tick(&mut f.host) {
        Tick::Refused(why) => assert!(why.contains("port"), "{why}"),
        other => panic!("expected a mismatch refusal, got {other:?}"),
    }
    assert!(s.held_pid().is_none());
    assert_eq!(f.host.emits.len(), 1);
    assert!(refused(f.port));
}

#[cfg(unix)]
#[test]
fn a_row_port_change_stops_the_held_child_and_refuses_the_mismatch() {
    let Some(mut f) = fixture() else { return };
    let mut s = sup();
    let pid = match s.tick(&mut f.host) {
        Tick::Started(pid) => pid,
        other => panic!("expected a start, got {other:?}"),
    };
    assert!(wait_until(10, || healthy(f.port)));
    f.host.row = Some(row(
        EndpointBackend::Native,
        EndpointMode::VcoManaged,
        free_port(),
    ));
    match s.tick(&mut f.host) {
        Tick::Refused(why) => assert!(why.contains("port"), "{why}"),
        other => panic!("expected a mismatch refusal, got {other:?}"),
    }
    assert!(
        wait_until(10, || refused(f.port)),
        "only the held child was stopped"
    );
    assert!(!pid_is_alive(pid) || s.held_pid().is_none());
    assert_eq!(f.host.emits.len(), 1);
}

#[cfg(unix)]
#[test]
fn a_wide_bind_descriptor_without_its_key_flag_is_refused() {
    let Some(mut f) = fixture() else { return };
    let mut body: serde_json::Value =
        serde_json::from_str(&std::fs::read_to_string(&f.host.paths.launch).unwrap()).unwrap();
    body["argv"] = serde_json::json!(["--host", "0.0.0.0", "--port", f.port.to_string()]);
    write_raw_launch(&f, &body.to_string());
    let mut s = sup();
    match s.tick(&mut f.host) {
        Tick::Refused(why) => assert!(why.contains("--api-key-file"), "{why}"),
        other => panic!("expected a key-flag refusal, got {other:?}"),
    }
    assert!(s.held_pid().is_none());
    assert_eq!(
        f.host.emits.len(),
        1,
        "a refused descriptor is ledgered too"
    );
    assert!(refused(f.port));
}

#[cfg(unix)]
#[test]
fn a_descriptor_without_exactly_one_host_and_port_is_refused_at_load() {
    let Some(f) = fixture() else { return };
    let original: serde_json::Value =
        serde_json::from_str(&std::fs::read_to_string(&f.host.paths.launch).unwrap()).unwrap();
    for flag in ["--host", "--port"] {
        for case in ["missing", "duplicate", "valueless", "empty"] {
            let mut body = original.clone();
            let mut args = body["argv"].as_array().unwrap().clone();
            let at = args.iter().position(|arg| arg == flag).unwrap();
            match case {
                "missing" => {
                    args.drain(at..at + 2);
                }
                "duplicate" => {
                    let value = args[at + 1].clone();
                    args.push(serde_json::Value::from(flag));
                    args.push(value);
                }
                "valueless" => {
                    args.truncate(at + 1);
                }
                "empty" => args[at + 1] = serde_json::Value::from(""),
                _ => unreachable!(),
            }
            body["argv"] = serde_json::Value::Array(args);
            write_raw_launch(&f, &body.to_string());
            let error =
                load_launch(&f.host.paths).expect_err("a descriptor gap is refused before spawn");
            assert!(error.contains(flag), "{flag} {case}: {error}");
            assert!(error.contains("descriptor"), "{flag} {case}: {error}");
        }
    }
}

#[test]
fn rotation_bounds_the_previous_log_as_well_as_the_new_one() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join(LOG_BASENAME);
    std::fs::write(&log, vec![b'x'; LOG_CAP_BYTES as usize + 1024]).unwrap();
    let _open = open_log_for_spawn(&log).unwrap();
    let old = PathBuf::from(format!("{}.1", log.display()));
    assert!(std::fs::metadata(&old).unwrap().len() <= LOG_CAP_BYTES);
    assert!(std::fs::metadata(&log).unwrap().len() <= LOG_CAP_BYTES);
}

#[cfg(unix)]
#[test]
fn a_child_crashing_before_an_alive_tick_has_its_log_bounded() {
    let Some(mut f) = fixture() else { return };
    let crash = f.host.paths.runtime_root.join("cpu").join("crash-server");
    std::fs::write(
        &crash,
        format!(
            "#!/bin/sh\nhead -c {} /dev/zero\nexit 3\n",
            LOG_CAP_BYTES + 1024
        ),
    )
    .unwrap();
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&crash, std::fs::Permissions::from_mode(0o755)).unwrap();
    }
    let mut body: serde_json::Value =
        serde_json::from_str(&std::fs::read_to_string(&f.host.paths.launch).unwrap()).unwrap();
    body["exe"] = serde_json::Value::from(crash.to_string_lossy().to_string());
    write_raw_launch(&f, &body.to_string());
    let mut s = Sup(NativeSupervisor::with_backoff(Duration::from_secs(60)));
    assert!(matches!(s.tick(&mut f.host), Tick::Started(_)));
    assert!(
        wait_until(10, || s.held_pid().is_none()),
        "the noisy child exited"
    );
    assert_eq!(s.tick(&mut f.host), Tick::NotDue);
    assert!(std::fs::metadata(&f.host.log).unwrap().len() <= LOG_CAP_BYTES);
}

#[cfg(unix)]
#[test]
fn every_spawn_writes_the_preset_first() {
    let Some(mut f) = fixture() else { return };
    let mut s = sup();
    assert!(matches!(s.tick(&mut f.host), Tick::Started(_)));
    assert_eq!(
        f.host.preset_writes, 1,
        "models.ini is written before the first start"
    );
    assert!(wait_until(10, || healthy(f.port)));
    crash(&s, f.port);
    std::thread::sleep(Duration::from_millis(300));
    assert!(matches!(s.tick(&mut f.host), Tick::Respawned(_)));
    assert_eq!(f.host.preset_writes, 2, "and again before the respawn");
}

#[cfg(unix)]
#[test]
fn an_explicit_start_resolves_the_paths_once() {
    // `native_lifecycle_timing::PATHS_RUNS_PER_RESTART` counts one
    // `launch paths` run for the explicit start: a user Restart asks its
    // host for the paths exactly once, and a Start over a running server
    // (already serving) does not resolve at all.
    let Some(mut f) = fixture() else { return };
    let mut s = sup();
    assert!(matches!(s.tick(&mut f.host), Tick::Started(_)));
    assert_eq!(f.host.paths_resolutions, 1, "the first start resolves once");
    assert!(wait_until(10, || healthy(f.port)));
    assert!(s.user_action(&mut f.host, "restart").unwrap().running);
    assert_eq!(f.host.paths_resolutions, 2, "the restart resolves once");
    assert!(s.user_action(&mut f.host, "start").unwrap().running);
    assert_eq!(
        f.host.paths_resolutions, 2,
        "a running server is not re-resolved"
    );
}

#[cfg(unix)]
#[test]
fn the_launch_carries_the_host_the_server_binds() {
    // The port probe asks about THIS address: loopback on Linux, the
    // wildcard address on Windows and macOS (`native_host` in the Python
    // descriptor writer).
    let Some(f) = fixture() else { return };
    assert_eq!(load_launch(&f.host.paths).unwrap().host, "127.0.0.1");

    let key_file = f.root.join("local-models.key");
    write_raw_launch(
        &f,
        &serde_json::json!({
            "exe": f.exe.to_string_lossy(),
            "argv": [fake_server_script().to_string_lossy(),
                     "--host", "0.0.0.0", "--port", f.port.to_string(),
                     "--api-key-file", key_file.to_string_lossy()],
            "env": {},
            "cwd": "",
            "port": f.port,
        })
        .to_string(),
    );
    assert_eq!(load_launch(&f.host.paths).unwrap().host, "0.0.0.0");
}

#[cfg(unix)]
#[test]
fn the_production_preset_write_puts_models_ini_on_disk_before_every_spawn() {
    use vct_launcher_core::db::Db;
    use vct_launcher_core::services::local_models_key::LaunchCli;

    let Some(mut f) = fixture() else { return };
    // The production delegate (`HubHost::write_preset`), pointed at a
    // stand-in for `python -m vco_lib.local_model_server.launch` that writes
    // the real file under the fixture's clone.
    let cli = install_fake_preset_cli(&f.root);
    let db = Db::open_in_memory().expect("in-memory db");
    f.host.production_preset = Some(HubHost::with_preset_cli(
        LauncherDbHandle(Arc::new(db)),
        LaunchCli::new(&f.root, &cli),
    ));
    let preset = f.root.join("local-models").join("models.ini");
    assert!(!preset.exists());
    let body = || std::fs::read_to_string(&preset).unwrap().trim().to_string();

    let mut s = sup();
    assert!(matches!(s.tick(&mut f.host), Tick::Started(_)));
    assert_eq!(f.host.preset_writes, 1);
    assert_eq!(
        body(),
        "models.ini write #1",
        "the file the descriptor's --models-preset names is on disk"
    );
    assert!(wait_until(10, || healthy(f.port)));

    crash(&s, f.port);
    std::thread::sleep(Duration::from_millis(300));
    // The probe file the first server wrote at startup: gone, so a preset
    // written AFTER the respawn would be caught by the stand-in.
    std::fs::remove_file(f.root.join("env-probe")).unwrap();
    assert!(matches!(s.tick(&mut f.host), Tick::Respawned(_)));
    assert_eq!(f.host.preset_writes, 2);
    assert_eq!(
        body(),
        "models.ini write #2",
        "rewritten before the respawn"
    );
    assert_eq!(
        std::fs::read_to_string(f.root.join("preset-cli-calls")).unwrap(),
        // One call per spawn, each with the argv the Python CLI takes.
        "-m vco_lib.local_model_server.launch preset --json\n\
         -m vco_lib.local_model_server.launch preset --json\n"
    );
}

/// A stand-in for `python -m vco_lib.local_model_server.launch`, written as
/// an executable script under `root` (the clone the bridge runs it in). For
/// `preset --json` it writes `models.ini` the way the real CLI does, and it
/// REFUSES when a server of this fixture was already spawned (the fake
/// server's `FAKE_LLAMA_ENV_PROBE` file exists): a preset written after its
/// spawn fails the start instead of passing the test.
#[cfg(unix)]
fn install_fake_preset_cli(root: &Path) -> PathBuf {
    use std::os::unix::fs::PermissionsExt;
    let path = root.join("fake-launch-cli");
    std::fs::write(
        &path,
        "#!/bin/sh
\
         printf '%s\n' \"$*\" >> preset-cli-calls
\
         if [ \"$*\" != '-m vco_lib.local_model_server.launch preset --json' ]; then
\
             printf '{\"ok\":false,\"error\":\"unexpected argv: %s\"}\n' \"$*\"
\
             exit 2
\
         fi
\
         if [ -e env-probe ]; then
\
             printf '{\"ok\":false,\"error\":\"the server was spawned before its preset was written\"}\n'
\
             exit 1
\
         fi
\
         mkdir -p local-models
\
         echo \"models.ini write #$(wc -l < preset-cli-calls | tr -d ' ')\" > local-models/models.ini
\
         printf '{\"ok\":true,\"preset\":\"%s/local-models/models.ini\"}\n' \"$PWD\"
",
    )
    .unwrap();
    std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o755)).unwrap();
    path
}

#[cfg(unix)]
#[test]
fn a_preset_that_cannot_be_written_starts_nothing() {
    let Some(mut f) = fixture() else { return };
    f.host.preset_error = Some("disk full".to_string());
    let mut s = sup();
    match s.tick(&mut f.host) {
        Tick::Refused(why) => assert!(why.contains("disk full"), "{why}"),
        other => panic!("expected a refusal, got {other:?}"),
    }
    assert!(s.held_pid().is_none());
    assert!(refused(f.port), "no server without its preset");
    assert_eq!(f.host.emits.len(), 1, "the refusal is reported");
    assert!(
        f.host.emits[0].contains("models.ini"),
        "{}",
        f.host.emits[0]
    );
}

#[cfg(unix)]
#[test]
fn a_missing_launch_descriptor_starts_nothing() {
    let Some(mut f) = fixture() else { return };
    std::fs::remove_file(&f.host.paths.launch).unwrap();
    let mut s = sup();
    match s.tick(&mut f.host) {
        Tick::Refused(why) => assert!(why.contains("no launch descriptor"), "{why}"),
        other => panic!("expected a refusal, got {other:?}"),
    }
    assert!(s.held_pid().is_none());
    assert!(refused(f.port));
}

#[cfg(unix)]
#[test]
fn a_malformed_launch_descriptor_starts_nothing() {
    let Some(mut f) = fixture() else { return };
    let exe = f.exe.to_string_lossy().to_string();
    let bodies = [
        "{not json".to_string(),
        serde_json::json!({"exe": exe, "argv": [], "env": {}, "cwd": ""}).to_string(),
        serde_json::json!({"exe": exe, "argv": "--port 1", "env": {}, "cwd": "", "port": f.port})
            .to_string(),
        serde_json::json!({"exe": exe, "argv": [], "env": {}, "cwd": "", "port": 0}).to_string(),
        serde_json::json!({"exe": "llama-server", "argv": [], "env": {}, "cwd": "", "port": f.port})
            .to_string(),
        serde_json::json!({"exe": exe, "argv": [], "env": {"A=B": "x"}, "cwd": "", "port": f.port})
            .to_string(),
    ];
    for body in bodies {
        write_raw_launch(&f, &body);
        let mut s = sup();
        assert!(
            matches!(s.tick(&mut f.host), Tick::Refused(_)),
            "refused: {body}"
        );
        assert!(s.held_pid().is_none());
    }
    assert!(refused(f.port));
}

#[cfg(unix)]
#[test]
fn an_exe_outside_the_runtime_root_starts_nothing() {
    let Some(mut f) = fixture() else { return };
    // A real, runnable file — just not one VCO placed.
    let outside = f.root.join("elsewhere").join("llama-server");
    std::fs::create_dir_all(outside.parent().unwrap()).unwrap();
    install_interpreter(&f.exe, &outside);
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&outside, std::fs::Permissions::from_mode(0o755)).unwrap();
    }
    write_launch(&f, &outside.to_string_lossy());
    let mut s = sup();
    match s.tick(&mut f.host) {
        Tick::Refused(why) => assert!(why.contains("outside the VCO runtime root"), "{why}"),
        other => panic!("expected a refusal, got {other:?}"),
    }
    // A link INSIDE the root that resolves outside it is outside too.
    let link = f.host.paths.runtime_root.join("cpu").join("linked-server");
    std::os::unix::fs::symlink(&outside, &link).unwrap();
    write_launch(&f, &link.to_string_lossy());
    assert!(matches!(s.tick(&mut f.host), Tick::Refused(_)));
    // A runtime-root path that climbs out with `..` too.
    let climb = f
        .host
        .paths
        .runtime_root
        .join("..")
        .join("elsewhere")
        .join("llama-server");
    write_launch(&f, &climb.to_string_lossy());
    assert!(matches!(s.tick(&mut f.host), Tick::Refused(_)));
    assert!(s.held_pid().is_none());
    assert!(refused(f.port));
}

#[cfg(unix)]
#[test]
fn a_container_row_keeps_the_loop_inactive() {
    let Some(mut f) = fixture() else { return };
    let mut s = sup();
    for r in [
        None,
        Some(row(
            EndpointBackend::Container,
            EndpointMode::VcoManaged,
            f.port,
        )),
        Some(row(
            EndpointBackend::Native,
            EndpointMode::AdoptedExternal,
            f.port,
        )),
        Some({
            let mut r = row(EndpointBackend::Native, EndpointMode::VcoManaged, f.port);
            r.enabled = false;
            r
        }),
    ] {
        f.host.row = r;
        assert_eq!(s.tick(&mut f.host), Tick::Inactive);
    }
    assert!(s.held_pid().is_none());
    assert!(refused(f.port), "nothing was spawned");
}

#[cfg(unix)]
#[test]
fn a_row_that_stops_being_native_stops_the_held_child() {
    let Some(mut f) = fixture() else { return };
    let mut s = sup();
    let pid = match s.tick(&mut f.host) {
        Tick::Started(pid) => pid,
        other => panic!("expected a start, got {other:?}"),
    };
    assert!(wait_until(10, || healthy(f.port)));
    f.host.row = Some(row(
        EndpointBackend::Container,
        EndpointMode::VcoManaged,
        f.port,
    ));
    assert_eq!(s.tick(&mut f.host), Tick::Stopped(Some(pid)));
    assert!(wait_until(10, || refused(f.port)));
    assert_eq!(s.tick(&mut f.host), Tick::Inactive);
}

#[cfg(unix)]
#[test]
fn auto_restart_off_means_no_respawn() {
    let Some(mut f) = fixture() else { return };
    let mut s = sup();
    assert!(matches!(s.tick(&mut f.host), Tick::Started(_)));
    assert!(wait_until(10, || healthy(f.port)));
    crash(&s, f.port);
    f.host.auto_restart = false;
    std::thread::sleep(Duration::from_millis(300));
    assert_eq!(s.tick(&mut f.host), Tick::NotRestarting);
    assert!(refused(f.port));
}

#[cfg(unix)]
#[test]
fn a_spawn_that_fails_is_bounded_like_a_death() {
    let Some(mut f) = fixture() else { return };
    // Present, inside the root, but not executable: the spawn itself fails.
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&f.exe, std::fs::Permissions::from_mode(0o644)).unwrap();
    }
    let mut s = sup();
    assert!(matches!(s.tick(&mut f.host), Tick::StartFailed(_)));
    std::thread::sleep(Duration::from_millis(300));
    assert_eq!(
        s.tick(&mut f.host),
        Tick::GaveUp,
        "one retry, which fails too"
    );
    assert_eq!(f.host.emits.len(), 1);
    std::thread::sleep(Duration::from_millis(300));
    assert_eq!(s.tick(&mut f.host), Tick::GaveUp);
    assert_eq!(f.host.emits.len(), 1);
}

#[test]
fn the_paths_reply_is_parsed_strictly() {
    let ok = parse_paths_reply(
        r#"{"ok": true, "launch": "/v/local-models/launch.json",
            "runtime_root": "/v/local-models-runtime", "pid_file": "/v/state/local-models.pid",
            "api_key": "/v/keys/local-models.key"}"#, // vco-secret-scan: test-placeholder
    )
    .unwrap();
    assert_eq!(ok.launch, PathBuf::from("/v/local-models/launch.json"));
    assert_eq!(ok.runtime_root, PathBuf::from("/v/local-models-runtime"));
    assert_eq!(ok.pid_file, PathBuf::from("/v/state/local-models.pid"));
    assert_eq!(ok.api_key, PathBuf::from("/v/keys/local-models.key"));
    assert!(parse_paths_reply("not json").is_err());
    assert!(parse_paths_reply(r#"{"ok": false}"#).is_err());
    assert!(parse_paths_reply(r#"{"ok": true, "launch": "/x"}"#).is_err());
}

/// The reply shape comes from the Python home itself, not a re-typed copy.
#[test]
fn the_python_paths_command_answers_the_shape_parsed_here() {
    let repo = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../..");
    // The interpreter the production bridge itself spawns
    // (`local_models_key::LaunchCli`: `resolve_python_for_vco_lib`, the venv's
    // `Scripts\\python.exe` on Windows). NEVER a bare `python3` from PATH as
    // a fallback: on a fresh Windows 11 that is the Microsoft Store alias
    // stub, which prints its own message and fails the test.
    let Some(python) = vct_launcher_core::python_resolve::resolve_python_for_vco_lib() else {
        // [vct-print-contract] this test's own output, read by the person who
        // runs `cargo test -- --nocapture`: the skip must say so there is no
        // interpreter to ask, never pass as if the shape had been checked.
        println!(
            "SKIP: the_python_paths_command_answers_the_shape_parsed_here — no VCO interpreter \
             resolves in this environment (no VCT_VENV, no install root venv); \
             nothing was spawned."
        );
        return;
    };
    let state = tempfile::tempdir().unwrap();
    let out = Command::new(python)
        .args(["-m", "vco_lib.local_model_server.launch", "paths", "--json"])
        .current_dir(&repo)
        // Child-only env: the test process's own environment is untouched.
        .env("VCT_STATE_DIR", state.path())
        .output()
        .expect("run python");
    assert!(
        out.status.success(),
        "{}",
        String::from_utf8_lossy(&out.stderr)
    );
    let p = parse_paths_reply(&String::from_utf8_lossy(&out.stdout)).unwrap();
    assert_eq!(p.runtime_root, state.path().join("local-models-runtime"));
    assert_eq!(
        p.pid_file,
        state.path().join("state").join("local-models.pid")
    );
    assert_eq!(
        p.launch,
        state.path().join("local-models").join("launch.json")
    );
    assert_eq!(
        p.api_key,
        state.path().join("keys").join("local-models.key")
    );
}

#[test]
fn only_a_managed_native_row_is_supervised() {
    assert!(is_native_managed(Some(&row(
        EndpointBackend::Native,
        EndpointMode::VcoManaged,
        1
    ))));
    assert!(!is_native_managed(Some(&row(
        EndpointBackend::Container,
        EndpointMode::VcoManaged,
        1
    ))));
    assert!(!is_native_managed(Some(&row(
        EndpointBackend::Native,
        EndpointMode::AdoptedContainer,
        1
    ))));
    assert!(!is_native_managed(None));
}

#[cfg(unix)]
#[test]
fn a_healthy_child_clears_the_unsupervised_row_once_per_session() {
    let Some(mut f) = fixture() else { return };
    let mut s = sup();
    let pid = match s.tick(&mut f.host) {
        Tick::Started(pid) => pid,
        other => panic!("expected a start, got {other:?}"),
    };
    assert_eq!(f.host.resolves, 0, "a start alone is no evidence");
    assert!(wait_until(10, || healthy(f.port)));
    assert_eq!(s.tick(&mut f.host), Tick::Alive(pid));
    assert_eq!(
        f.host.resolves, 1,
        "the first healthy answer clears the row"
    );
    assert_eq!(s.tick(&mut f.host), Tick::Alive(pid));
    assert_eq!(s.tick(&mut f.host), Tick::Alive(pid));
    assert_eq!(f.host.resolves, 1, "once per hub session");
}

#[cfg(unix)]
#[test]
fn a_child_that_does_not_answer_health_clears_nothing() {
    let Some(mut f) = fixture() else { return };
    // The child runs but listens elsewhere: /health on the descriptor's port
    // is refused, so there is no positive evidence.
    let elsewhere = free_port();
    let body = serde_json::json!({
        "exe": f.exe.to_string_lossy(),
        "argv": [fake_server_script().to_string_lossy(),
                 "--host", "127.0.0.1", "--port", elsewhere.to_string(),
                 "--api-key-file", f.host.paths.api_key.to_string_lossy()],
        "env": {},
        "cwd": "",
        "port": f.port,
    });
    write_raw_launch(&f, &body.to_string());
    let mut s = sup();
    let pid = match s.tick(&mut f.host) {
        Tick::Started(pid) => pid,
        other => panic!("expected a start, got {other:?}"),
    };
    assert!(wait_until(10, || healthy(elsewhere)), "the child is up");
    for _ in 0..3 {
        assert_eq!(s.tick(&mut f.host), Tick::Alive(pid));
    }
    assert_eq!(f.host.resolves, 0, "no /health answer, no clear");
}
