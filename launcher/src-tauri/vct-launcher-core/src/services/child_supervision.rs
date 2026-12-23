// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! The supervised-child core: pid file, `/health`, ONE respawn (v0.2.111 PN-5).
//!
//! Lifted out of the launcher's `commands/model_gateway.rs`, where it was
//! written for the model gateway the GUI starts, so the hub's native local
//! model server supervisor (`vct-hub/src/local_models_native.rs`) uses the
//! SAME rules instead of a second copy — the hub crate cannot import the
//! launcher crate, so the shared home is this core crate. Both callers keep
//! their own spawn recipe and their own log lines; what lives here is the
//! decision logic they must not disagree on:
//!
//! * a held child is reaped when it exits and its death time recorded
//!   ([`poll`]);
//! * a dead child is restarted ONCE, and only after [`RESPAWN_BACKOFF`]
//!   measured across polls, never slept through ([`supervise_with`]);
//! * a restart or stop acts only on the child this process HOLDS — never on
//!   a pid read from a file ([`restart_held_child_with`], [`take`]);
//! * a pid file is classified honestly, including the stale case
//!   ([`probe_pid_file`]);
//! * a loopback `/health` read distinguishes "nothing listening" from "could
//!   not tell" ([`health_status`]).
//!
//! The functions take the slot (`Mutex<Option<Supervised>>`) rather than a
//! wrapper type so each caller keeps its own registry type (the launcher's
//! `GatewaySupervisor` is Tauri state) while sharing every rule.

use std::path::Path;
use std::process::Child;
use std::sync::Mutex;
use std::time::{Duration, Instant};

use crate::process::pid_is_alive;

/// How long a supervised child that died must stay dead before it is
/// restarted. Not a sleep: the wait is measured across status polls, so no
/// caller thread blocks on it. It exists so a child that dies during startup
/// (a port taken in the same instant, a state dir on a mount that is still
/// appearing) is retried once the cause has had a moment to clear.
pub const RESPAWN_BACKOFF: Duration = Duration::from_secs(2);

/// Respawns allowed per supervising process session. ONE, deliberately: a
/// single restart covers the transient death, and anything that dies twice is
/// a real fault the user must see rather than a loop this process hides.
pub const MAX_RESPAWNS: u8 = 1;

/// A child THIS process started, and what is needed to bring it back.
pub struct Supervised {
    /// `None` once the child has exited and been reaped.
    pub child: Option<Child>,
    /// The port it was started on. A respawn MUST land on the same one: every
    /// client that already resolved the port names it, so a restart somewhere
    /// else is a server nobody can find.
    pub port: u16,
    /// When the child was found dead — the clock for [`RESPAWN_BACKOFF`].
    pub dead_since: Option<Instant>,
    pub respawns: u8,
}

impl Supervised {
    /// A freshly started child on `port`, with the whole respawn budget.
    pub fn new(child: Child, port: u16) -> Self {
        Supervised {
            child: Some(child),
            port,
            dead_since: None,
            respawns: 0,
        }
    }

    /// A start on `port` that failed before any child existed: recorded as a
    /// death NOW, so the one respawn (after the backoff) is all that follows
    /// — a spawn that keeps failing is bounded like a child that keeps dying.
    pub fn failed_start(port: u16) -> Self {
        Supervised {
            child: None,
            port,
            dead_since: Some(Instant::now()),
            respawns: 0,
        }
    }
}

/// Reap an exited child so a long-lived supervisor does not accumulate a
/// zombie, and report whether a live supervised child remains.
pub fn poll(slot: &Mutex<Option<Supervised>>) -> Option<u32> {
    let mut guard = slot.lock().ok()?;
    let entry = guard.as_mut()?;
    let child = entry.child.as_mut()?;
    match child.try_wait() {
        Ok(Some(_)) => {
            entry.child = None;
            entry.dead_since = Some(Instant::now());
            None
        }
        Ok(None) => Some(child.id()),
        Err(_) => Some(child.id()),
    }
}

/// What one [`supervise_with`] call found or did.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Supervision {
    /// Nothing is held (never started, or stopped).
    Empty,
    /// A live child is held.
    Alive(u32),
    /// The child is dead and the backoff has not elapsed yet (or its death
    /// has not been observed by [`poll`] yet).
    NotDue,
    /// The child is dead and its respawn budget is spent.
    BudgetSpent,
    /// The child was dead; it has been started again.
    Respawned { pid: u32, port: u16 },
    /// The child was dead and the restart failed. The budget is now spent.
    RespawnFailed { port: u16, error: String },
}

impl Supervision {
    /// The live pid after this call, if any.
    pub fn pid(&self) -> Option<u32> {
        match self {
            Supervision::Alive(pid) | Supervision::Respawned { pid, .. } => Some(*pid),
            _ => None,
        }
    }
}

/// [`poll`], plus ONE restart (through `spawn`, on the same port) of a held
/// child that died at least [`RESPAWN_BACKOFF`] ago.
pub fn supervise_with<F>(slot: &Mutex<Option<Supervised>>, spawn: F) -> Supervision
where
    F: FnOnce(u16) -> Result<Child, String>,
{
    supervise_with_backoff(slot, RESPAWN_BACKOFF, spawn)
}

/// [`supervise_with`] with the backoff passed in — for tests that cannot
/// spend the production backoff on every case.
pub fn supervise_with_backoff<F>(
    slot: &Mutex<Option<Supervised>>,
    backoff: Duration,
    spawn: F,
) -> Supervision
where
    F: FnOnce(u16) -> Result<Child, String>,
{
    if let Some(pid) = poll(slot) {
        return Supervision::Alive(pid);
    }
    let Ok(mut guard) = slot.lock() else {
        return Supervision::Empty;
    };
    let Some(entry) = guard.as_mut() else {
        return Supervision::Empty;
    };
    if entry.child.is_some() {
        // `poll` could not decide (a lock race); the next call will.
        return Supervision::NotDue;
    }
    if entry.respawns >= MAX_RESPAWNS {
        return Supervision::BudgetSpent;
    }
    match entry.dead_since {
        Some(at) if at.elapsed() >= backoff => {}
        // Either it has not been dead long enough, or we never saw it die
        // (an entry with no clock is one `poll` has not reaped yet).
        _ => return Supervision::NotDue,
    }
    let port = entry.port;
    match spawn(port) {
        Ok(child) => {
            let pid = child.id();
            entry.child = Some(child);
            entry.dead_since = None;
            entry.respawns += 1;
            Supervision::Respawned { pid, port }
        }
        Err(error) => {
            entry.respawns = MAX_RESPAWNS;
            Supervision::RespawnFailed { port, error }
        }
    }
}

/// Restart the child this process HOLDS, on the same port. `Ok(None)` when no
/// live child is held, or when the held child is not `expected_pid` (the child
/// a caller's decision was made about may have been replaced meanwhile, and the
/// replacement is left alone). The comparison happens under the SAME lock the
/// stop happens under, so nothing can swap the child between the two.
pub fn restart_held_child_with<F>(
    slot: &Mutex<Option<Supervised>>,
    expected_pid: u32,
    spawn: F,
) -> Result<Option<(u32, u16)>, String>
where
    F: FnOnce(u16) -> Result<Child, String>,
{
    if poll(slot).is_none() {
        return Ok(None);
    }
    let mut guard = slot
        .lock()
        .map_err(|_| "the child supervisor lock is poisoned".to_string())?;
    let Some(entry) = guard.as_mut() else {
        return Ok(None);
    };
    if entry.child.as_ref().map(|c| c.id()) != Some(expected_pid) {
        return Ok(None);
    }
    let Some(mut child) = entry.child.take() else {
        return Ok(None);
    };
    // An already-exited child makes `kill` fail harmlessly; `wait` reaps.
    let _ = child.kill();
    let _ = child.wait();
    let port = entry.port;
    match spawn(port) {
        Ok(new_child) => {
            let pid = new_child.id();
            entry.child = Some(new_child);
            entry.dead_since = None;
            Ok(Some((pid, port)))
        }
        Err(e) => {
            // Stopped but not restarted. Record the death so the single
            // respawn gets its chance, rather than the entry claiming a child
            // that no longer exists.
            entry.dead_since = Some(Instant::now());
            Err(e)
        }
    }
}

/// EMPTY the slot and report the live pid it was holding (`None` when the
/// child had already died). A stop is also a cancellation of any pending
/// respawn: `poll` alone reaps a dead child but leaves the ENTRY, and the next
/// supervise call would bring back what was just stopped.
pub fn take(slot: &Mutex<Option<Supervised>>) -> (Option<Supervised>, Option<u32>) {
    let taken = slot.lock().ok().and_then(|mut g| g.take());
    let pid = taken
        .as_ref()
        .and_then(|entry| entry.child.as_ref().map(|child| child.id()));
    (taken, pid)
}

// ─── Pid file ─────────────────────────────────────────────────────────────

/// What a pid file says, plus the one state neither "running" nor "stopped"
/// describes honestly.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ProcessState {
    Running,
    /// Pid file present, the process it names is gone: it crashed or was
    /// killed without removing its own file.
    StalePidFile,
    NotRunning,
}

impl ProcessState {
    pub fn as_str(self) -> &'static str {
        match self {
            ProcessState::Running => "running",
            ProcessState::StalePidFile => "stale_pid_file",
            ProcessState::NotRunning => "not_running",
        }
    }
}

/// The pid on the FIRST line of a pid file: a bare number, or a JSON object's
/// `pid` field (the hub's native-server record). `None` when neither parses.
pub fn read_pid(raw: &str) -> Option<u32> {
    let first = raw.lines().next()?.trim();
    if let Ok(pid) = first.parse::<u32>() {
        return Some(pid);
    }
    serde_json::from_str::<serde_json::Value>(raw.trim())
        .ok()?
        .get("pid")?
        .as_u64()
        .and_then(|p| u32::try_from(p).ok())
}

/// Read the pid file at `path` and classify. Never fails; an unreadable or
/// unparseable file is `NotRunning` (its writer overwrites it on its next
/// start).
pub fn probe_pid_file(path: &Path) -> (ProcessState, Option<u32>) {
    let Ok(raw) = std::fs::read_to_string(path) else {
        return (ProcessState::NotRunning, None);
    };
    let Some(pid) = read_pid(&raw) else {
        return (ProcessState::NotRunning, None);
    };
    if pid_is_alive(pid) {
        (ProcessState::Running, Some(pid))
    } else {
        (ProcessState::StalePidFile, Some(pid))
    }
}

// ─── /health ──────────────────────────────────────────────────────────────

/// One loopback `GET /health`, read synchronously.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum HealthReading {
    /// The connection was REFUSED: authoritatively nothing listening.
    Refused,
    /// Something answered with this HTTP status.
    Status(u16),
    /// Timeout, or an answer that was not HTTP. "Could not tell" — never
    /// collapsed into "down".
    Unreadable,
}

impl HealthReading {
    /// A 2xx answer.
    pub fn healthy(self) -> bool {
        matches!(self, HealthReading::Status(s) if (200..300).contains(&s))
    }
}

/// `GET http://127.0.0.1:<port>/health`, bounded by `timeout` per step. A
/// blocking read with no HTTP client behind it, so a caller on a plain thread
/// (or inside `spawn_blocking`) needs no runtime. Only the status line is read.
///
/// A failed connect is read by [`health_after_connect`], asked about the
/// address probed here (`127.0.0.1`): on Windows a CLOSED loopback port is
/// refused only after about two seconds, past any probe budget, so a plain
/// timeout used to read `Unreadable` there. The loopback bind settles it.
pub fn health_status(port: u16, timeout: Duration) -> HealthReading {
    use std::io::{Read, Write};
    use std::net::{Ipv4Addr, SocketAddr, TcpStream};

    let addr = SocketAddr::from((Ipv4Addr::LOCALHOST, port));
    let connect = TcpStream::connect_timeout(&addr, timeout);
    let mut stream = match health_after_connect(
        connect,
        "127.0.0.1",
        BindAuthority::for_host_on_this_os("127.0.0.1"),
        |address| single_address_binds(address, port),
    ) {
        Ok(s) => s,
        Err(reading) => return reading,
    };
    let _ = stream.set_read_timeout(Some(timeout));
    let _ = stream.set_write_timeout(Some(timeout));
    let request =
        format!("GET /health HTTP/1.0\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n");
    if stream.write_all(request.as_bytes()).is_err() {
        return HealthReading::Unreadable;
    }
    let mut head = Vec::with_capacity(64);
    let mut buf = [0u8; 64];
    while !head.contains(&b'\n') && head.len() < 1024 {
        match stream.read(&mut buf) {
            Ok(0) => break,
            Ok(n) => head.extend_from_slice(&buf[..n]),
            Err(_) => return HealthReading::Unreadable,
        }
    }
    parse_status_line(&head).map_or(HealthReading::Unreadable, HealthReading::Status)
}

/// What a failed connect to a `/health` endpoint means, with the connect
/// outcome, the authority, the server's host and the bind probe injected —
/// the `/health` twin of [`occupied_after_connect`], on the SAME
/// [`BindAuthority`] rule. `binds` answers for ONE address; which addresses
/// a free verdict must ask is the authority's answer
/// ([`BindAuthority::free_verdict_binds`]), never the caller's.
///
/// `Ok(stream)` hands the connected stream back for the HTTP read. Otherwise:
///
/// * a REFUSED connect is [`HealthReading::Refused`] on every OS — the stack
///   said so;
/// * a TIMEOUT (or any other connect error) is `Refused` only where the bind
///   is AUTHORITATIVE on this OS (every authority but
///   [`BindAuthority::TimeoutIsOccupied`]) AND a listener can bind EVERY
///   address the authority requires for `host` right now: nothing holds
///   them. Anywhere else — a required bind that fails (something holds the
///   port without accepting), a bind with no authority (macOS/BSD), an
///   address that cannot be probed — it stays `Unreadable`.
///
/// The one asymmetry with [`occupied_after_connect`] is a decision, kept:
/// there a refusal is still followed by the binds; here it is final. On
/// Linux a socket that is bound without listening refuses exactly like a
/// closed port, so a `/health` read can say `Refused` where the occupied
/// check proves the port taken. What bounds it: a caller that acts on the
/// reading goes through the starter's own free check, whose bind half
/// fails there — one refused attempt, never a second daemon.
pub fn health_after_connect<T>(
    connect: std::io::Result<T>,
    host: &str,
    authority: BindAuthority,
    binds: impl FnMut(&str) -> bool,
) -> Result<T, HealthReading> {
    match connect {
        Ok(stream) => Ok(stream),
        Err(e) => match (e.kind(), authority) {
            (std::io::ErrorKind::ConnectionRefused, _) => Err(HealthReading::Refused),
            (_, BindAuthority::TimeoutIsOccupied) => Err(HealthReading::Unreadable),
            (_, authority) => Err(if authority.all_bind(host, binds) {
                HealthReading::Refused
            } else {
                HealthReading::Unreadable
            }),
        },
    }
}

/// The status code of an `HTTP/1.x NNN …` status line.
///
/// The one raw-socket status-line reader: the `/health` probes above and the
/// hub's shutdown request (`vct_hub::stop_request`, v0.2.112) both read a
/// loopback answer with it, so the two cannot drift on what counts as a
/// status line.
pub fn parse_status_line(head: &[u8]) -> Option<u16> {
    let text = String::from_utf8_lossy(head);
    let line = text.lines().next()?;
    let mut parts = line.split_whitespace();
    if !parts.next()?.starts_with("HTTP/") {
        return None;
    }
    parts.next()?.parse::<u16>().ok()
}

/// Can a listener BIND `127.0.0.1:<port>` right now?
///
/// The question that predicts whether a server about to be spawned comes up,
/// and the only one that sees a port held by something that is listening but
/// not accepting. The listener is dropped immediately, so this leaves nothing
/// behind. The ONE home of this probe: the launcher's model-gateway port check,
/// [`port_occupied`] and [`health_status`] (the hub's native local model
/// server) and the hub's gateway watchdog all call it.
pub fn port_binds(port: u16) -> bool {
    address_binds("127.0.0.1", port)
}

/// Can a server that binds `(host, port)` come up — can a listener bind,
/// right now, EVERY address a free verdict must bind for that `host`
/// ([`BindAuthority::free_verdict_binds`])?
///
/// `host` is an IP literal — the `--host` the server about to be spawned
/// will bind, never a name to resolve — so the probe stays on this machine.
/// A value that is not an IP literal does not bind (`false`): an address that
/// cannot be probed cannot be called free. On Windows a server that does not
/// bind loopback (the wildcard address in practice) must bind loopback BESIDE
/// its own address: a wildcard bind there says nothing about a loopback
/// listener, because the two coexist. Each listener is dropped before the
/// next is tried, so this leaves nothing behind.
pub fn address_binds(host: &str, port: u16) -> bool {
    BindAuthority::for_host_on_this_os(host)
        .all_bind(host, |address| single_address_binds(address, port))
}

/// Can a listener bind the ONE address `(host, port)` right now? The
/// primitive [`address_binds`] asks once per required address; the rule of
/// WHICH addresses to ask lives in [`BindAuthority`], not here.
pub fn single_address_binds(host: &str, port: u16) -> bool {
    use std::net::{IpAddr, SocketAddr, TcpListener};
    host.parse::<IpAddr>()
        .ok()
        .and_then(|ip| TcpListener::bind(SocketAddr::new(ip, port)).ok())
        .is_some()
}

/// What the probes of [`port_occupied`] each prove, per (OS, the host the
/// server will bind) — and, through [`BindAuthority::free_verdict_binds`],
/// WHICH addresses a "free" verdict must be able to bind. That is the whole
/// difference between the OSes: `TcpListener::bind` sets `SO_REUSEADDR` on
/// every non-Windows target and nothing on Windows, and Windows lets a
/// WILDCARD bind coexist with a socket bound to one specific address on the
/// same port (Linux does not; measured on Windows 11, build 26300).
///
/// The rule table — what must bind for a "free" verdict, by (OS, server
/// host):
///
/// * **Linux, any host** — the server's own address. A wildcard bind
///   collides with any listener on the port, wildcard or specific, so one
///   question covers both.
/// * **Windows, wildcard host** — BOTH the wildcard address AND
///   `127.0.0.1`. A loopback listener that still accepts is "occupied"
///   already, through the accepted-connect branch; the loopback bind covers
///   a loopback socket that is bound but not accepting (on Windows that
///   connect is refused only after about two seconds, past any probe
///   budget) — the case where the hub would otherwise spawn a server that
///   never becomes healthy on loopback, the address the hub probes and
///   VCO's own clients use. A listener on ANOTHER interface's address alone
///   (`<LAN-IP>:<port>`) leaves the port FREE: it coexists with the
///   wildcard server there, so the server does come up and serves loopback
///   and every other address except that one interface, which the other
///   listener keeps.
/// * **Windows, loopback host** — the loopback address, after a refusal and a
///   timeout alike; the bind cannot coexist with another socket on the same
///   address.
/// * **macOS/BSD, any host** — the server's own address after a refusal,
///   and nothing settles a timeout.
///
/// NO "free" verdict without the binds, on any OS: a refused connect only
/// says that nothing ACCEPTS on `127.0.0.1`. A socket that is bound but not
/// listening refuses exactly the same way (a plain RST on Linux; a timeout
/// on Windows) while holding the address the server needs, so
/// [`occupied_after_connect`] asks the binds after a refusal too.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BindAuthority {
    /// Linux or Windows, server on loopback. The bind decides and is
    /// AUTHORITATIVE after a refusal and a timeout alike: two sockets cannot
    /// bind the same specific address and port on either OS. It is still
    /// asked after a refusal, because a socket that is bound without
    /// listening refuses the connect and holds the address.
    LoopbackBindDecides,
    /// Linux, server on a wildcard (or any non-loopback) address. A refusal
    /// only clears loopback: another process may listen on one interface's
    /// address alone, which the server's wildcard bind would collide with.
    /// The bind is AUTHORITATIVE and decides after a refusal and a timeout
    /// alike: Linux does not relax wildcard-versus-specific, so the server's
    /// own address is the one question and succeeds only when no listener
    /// holds the port.
    BindDecides,
    /// Windows, server on a wildcard (or any non-loopback) address. The
    /// server's own address AND `127.0.0.1` must both bind: Windows lets a
    /// wildcard bind coexist with a specific-address socket, so the wildcard
    /// bind alone says nothing about a loopback listener. The binds are
    /// AUTHORITATIVE after a refusal and a timeout alike (no reuse option is
    /// set, and nothing holds either address without failing its bind).
    HostAndLoopbackBind,
    /// macOS and BSD. There `SO_REUSEADDR` ALSO relaxes the wildcard-versus-
    /// specific check (the reasoning in the launcher's `model_gateway.rs`):
    /// a bind succeeds while a listener holds the port on the OTHER kind of
    /// address — a loopback listener under a wildcard bind, a wildcard
    /// listener that stopped accepting under a loopback bind. The bind is
    /// therefore NOT authoritative: after a refusal it still decides (the
    /// gateway's "answers AND binds"), but a TIMED-OUT connect stays
    /// "occupied", whatever the bind says.
    TimeoutIsOccupied,
}

impl BindAuthority {
    /// The addresses a FREE verdict must be able to bind for a server that
    /// will bind `host` (its `--host`): the host itself, and — where the OS
    /// lets the server's address coexist with a loopback socket
    /// ([`BindAuthority::HostAndLoopbackBind`]) — `127.0.0.1` beside it.
    /// The ONE home of that question; [`address_binds`], [`port_occupied`]
    /// and [`health_status`] all ask exactly these and no other addresses.
    pub fn free_verdict_binds<'a>(self, host: &'a str) -> impl Iterator<Item = &'a str> {
        let also_loopback = matches!(self, Self::HostAndLoopbackBind).then_some(LOOPBACK);
        std::iter::once(host).chain(also_loopback)
    }

    /// Can a listener bind every address [`Self::free_verdict_binds`] names
    /// for `host`? `binds` answers for one address; asked in order, and
    /// short-circuits on the first that fails.
    pub fn all_bind(self, host: &str, mut binds: impl FnMut(&str) -> bool) -> bool {
        self.free_verdict_binds(host).all(|address| binds(address))
    }

    /// The authority of a bind for a server that will bind `host` (its
    /// `--host`), on the OS this binary runs on. Public for the hub's gateway
    /// watchdog, which asks the same of the model gateway's bind address.
    pub fn for_host_on_this_os(host: &str) -> Self {
        if cfg!(any(
            target_os = "macos",
            target_os = "freebsd",
            target_os = "netbsd",
            target_os = "openbsd",
            target_os = "dragonfly"
        )) {
            return Self::TimeoutIsOccupied;
        }
        match host.parse::<std::net::IpAddr>() {
            Ok(ip) if ip.is_loopback() => Self::LoopbackBindDecides,
            _ if cfg!(windows) => Self::HostAndLoopbackBind,
            _ => Self::BindDecides,
        }
    }
}

/// The loopback address a Windows wildcard server must bind beside its own
/// ([`BindAuthority::HostAndLoopbackBind`]) — the address the hub probes
/// and VCO's own clients use.
const LOOPBACK: &str = "127.0.0.1";

/// Is the port a server binding `(host, port)` needs already taken?
///
/// The server about to be spawned binds `host` — the descriptor's `--host`:
/// loopback on Linux, the wildcard address on Windows and macOS — so the
/// probe asks about THAT address, never a fixed loopback one. Two probes:
///
/// * a connect to `127.0.0.1:<port>` (bounded by `timeout`) that is ACCEPTED
///   is `true`: something answers, whatever the server would bind;
/// * otherwise the binds [`BindAuthority::free_verdict_binds`] requires for
///   `(host, port)` decide, with the weight [`BindAuthority`] gives them per
///   (OS, host) — the server's own address on Linux and macOS, the wildcard
///   address AND loopback on Windows, where the two coexist and a wildcard
///   bind alone would clear a loopback listener that is bound but not
///   accepting. No outcome frees the port without those binds — not even a
///   refusal, which a socket that is bound without listening gives just the
///   same. On macOS/BSD an ambiguous timeout stays "occupied".
///
/// Why a bind at all: on Windows a connect to a CLOSED loopback port is
/// refused only after the stack's SYN retries, about two seconds (measured
/// 2049 ms), longer than the supervisor's probe budget. Reading that timeout
/// as "occupied" kept a free port from ever being started on, and reading it
/// as "free" started a second server beside a listener on another address.
/// A bind answers at once, and asked about every address the server needs it
/// says whether that server can come up.
pub fn port_occupied(port: u16, host: &str, timeout: Duration) -> bool {
    use std::net::{Ipv4Addr, SocketAddr, TcpStream};
    let addr = SocketAddr::from((Ipv4Addr::LOCALHOST, port));
    let connect = TcpStream::connect_timeout(&addr, timeout).map(drop);
    occupied_after_connect(
        connect,
        host,
        BindAuthority::for_host_on_this_os(host),
        |address| single_address_binds(address, port),
    )
}

/// The decision of [`port_occupied`], with the connect outcome, the
/// authority, the server's host and the bind probe injected so every branch
/// is unit-testable without a slow-refusing OS, a second interface or
/// Windows. `binds` answers for ONE address; which addresses a free verdict
/// must ask is [`BindAuthority::free_verdict_binds`]'s answer for `host`,
/// never the caller's.
pub(crate) fn occupied_after_connect(
    connect: std::io::Result<()>,
    host: &str,
    authority: BindAuthority,
    binds: impl FnMut(&str) -> bool,
) -> bool {
    match connect {
        Ok(()) => true,
        // A refusal is NOT a free verdict by itself: a socket that is bound
        // but not listening refuses the connect (a plain RST on Linux) and
        // holds the address. The binds are asked on every outcome; where the
        // refusal was immediate they are immediate too.
        Err(e) if e.kind() == std::io::ErrorKind::ConnectionRefused => {
            !authority.all_bind(host, binds)
        }
        Err(_) => match authority {
            BindAuthority::LoopbackBindDecides
            | BindAuthority::BindDecides
            | BindAuthority::HostAndLoopbackBind => !authority.all_bind(host, binds),
            BindAuthority::TimeoutIsOccupied => true,
        },
    }
}

// ─── Detached spawn and tree stop ─────────────────────────────────────────

/// Detach `cmd` from the supervisor's console the way a supervised child must
/// be: no console window on Windows (`CREATE_NO_WINDOW`, the `.silent()`
/// marker), its own process group on POSIX (a terminal signal to the
/// supervisor's group does not reach it, and [`stop_child_tree`] can signal
/// the child together with anything it started).
pub fn detach(cmd: std::process::Command) -> std::process::Command {
    use crate::process::CommandExt as _;
    #[allow(unused_mut)]
    let mut cmd = cmd.silent();
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt as _;
        cmd.process_group(0);
    }
    cmd
}

#[cfg(unix)]
fn own_detached_group(pid: u32) -> bool {
    if pid <= 1 || pid > i32::MAX as u32 || pid == std::process::id() {
        return false;
    }
    // SAFETY: both calls query process-group membership only. A held,
    // unreaped leader's pid cannot have been recycled; an adopted leader is
    // accepted only after its start token was proved by the caller.
    unsafe {
        libc::getpgid(pid as libc::pid_t) == pid as libc::pid_t
            && libc::getpgrp() != pid as libc::pid_t
    }
}

#[cfg(unix)]
fn group_alive(pid: u32) -> bool {
    // SAFETY: signal 0 is an existence probe of the one group id. EPERM means
    // members exist but cannot be signalled; only ESRCH proves it empty.
    (unsafe { libc::kill(-(pid as libc::pid_t), 0) == 0 })
        || std::io::Error::last_os_error().raw_os_error() != Some(libc::ESRCH)
}

#[cfg(unix)]
#[derive(Clone)]
struct GroupMember {
    pid: u32,
    start_token: Option<String>,
    parent_pid: Option<u32>,
    exe: Option<std::path::PathBuf>,
}

#[cfg(unix)]
fn group_members(pid: u32) -> Vec<GroupMember> {
    use sysinfo::{ProcessesToUpdate, System};
    let mut sys = System::new();
    sys.refresh_processes(ProcessesToUpdate::All, true);
    sys.processes()
        .iter()
        .filter_map(|(p, process)| {
            let member_pid = p.as_u32();
            // SAFETY: query only; membership is re-proved before every kill.
            (unsafe { libc::getpgid(member_pid as libc::pid_t) } == pid as libc::pid_t).then(|| {
                GroupMember {
                    pid: member_pid,
                    start_token: crate::process::process_start_token(member_pid),
                    parent_pid: process.parent().map(|parent| parent.as_u32()),
                    exe: crate::process::process_exe(member_pid),
                }
            })
        })
        .collect()
}

/// Extend the pre-SIGTERM snapshot with a late member only when (a) its CURRENT
/// parent chain reaches a token-matching known member, or (b) a shell has already
/// reparented it but its executable is the same as a token-matching known member's.
/// Every accepted member has a readable start token. A different executable with
/// no observable ancestry is left alone and the stop reports false. The held-child
/// poll calls this BEFORE reaping its leader whenever that ancestry is available.
#[cfg(unix)]
fn extend_proven_members(known: &[GroupMember], current: Vec<GroupMember>) -> Vec<GroupMember> {
    use crate::process::{start_token_verdict, StartTokenVerdict};
    let mut proven: Vec<GroupMember> = current
        .iter()
        .filter(|candidate| {
            candidate.start_token.is_some()
                && known.iter().any(|old| {
                    old.pid == candidate.pid
                        && old.start_token.is_some()
                        && start_token_verdict(
                            old.start_token.as_deref(),
                            candidate.start_token.as_deref(),
                        ) == StartTokenVerdict::Same
                })
        })
        .cloned()
        .collect();
    if proven.is_empty() {
        return proven;
    }
    loop {
        let mut changed = false;
        for candidate in &current {
            if candidate.start_token.is_none()
                || proven.iter().any(|member| member.pid == candidate.pid)
            {
                continue;
            }
            let ancestry = candidate
                .parent_pid
                .is_some_and(|parent| proven.iter().any(|member| member.pid == parent));
            let same_image = candidate.exe.is_some()
                && known
                    .iter()
                    .any(|member| member.start_token.is_some() && member.exe == candidate.exe);
            if ancestry || same_image {
                proven.push(candidate.clone());
                changed = true;
            }
        }
        if !changed {
            return proven;
        }
    }
}

#[cfg(unix)]
fn refresh_proven_members(pid: u32, known: &[GroupMember]) -> Vec<GroupMember> {
    extend_proven_members(known, group_members(pid))
}

#[cfg(unix)]
fn proven_group_alive(pid: u32, members: &[GroupMember]) -> bool {
    members.iter().any(|member| {
        // SAFETY: query only. A member pid recycled into another group fails;
        // one recycled inside the group must also retain its exact start token.
        (unsafe { libc::getpgid(member.pid as libc::pid_t) == pid as libc::pid_t })
            && crate::process::process_cmdline(member.pid).is_some()
            && crate::process::start_token_verdict(
                member.start_token.as_deref(),
                crate::process::process_start_token(member.pid).as_deref(),
            ) == crate::process::StartTokenVerdict::Same
    })
}

#[cfg(unix)]
fn adopted_group_alive(pid: u32, members: &[GroupMember]) -> bool {
    if proven_group_alive(pid, members) {
        return true;
    }
    // An adopted zombie cannot be reaped by this supervisor. Re-read the
    // CURRENT group: a descendant forked after the initial snapshot is live
    // evidence and must never be reported stopped. A non-empty current list
    // whose entries are all zombies is gone; an unreadable/empty list while
    // kill(-pgid, 0) says alive remains uncertainty, never success.
    let current = group_members(pid);
    if current.is_empty() {
        return group_alive(pid);
    }
    current
        .iter()
        .any(|member| crate::process::process_cmdline(member.pid).is_some())
}

#[cfg(unix)]
fn signal_group(pid: u32, signal: libc::c_int) {
    // SAFETY: the caller proved this is the detached child's own group, never
    // the supervisor's. Negative pid selects that process group only.
    unsafe {
        libc::kill(-(pid as libc::pid_t), signal);
    }
}

/// Stop a process adopted by pid + start token, together with its group.
/// Every initial action requires an EXACT token match and the same own-group
/// guards as a held child. No name or port is used.
pub fn stop_adopted_tree(pid: u32, start_token: &str, grace: Duration) -> bool {
    use crate::process::{process_start_token, start_token_verdict, StartTokenVerdict};
    if start_token_verdict(Some(start_token), process_start_token(pid).as_deref())
        != StartTokenVerdict::Same
    {
        return !pid_is_alive(pid);
    }
    #[cfg(unix)]
    {
        if !own_detached_group(pid) {
            return false;
        }
        let mut members = group_members(pid);
        signal_group(pid, libc::SIGTERM);
        let deadline = Instant::now() + grace;
        while Instant::now() < deadline {
            members = refresh_proven_members(pid, &members);
            if !adopted_group_alive(pid, &members) {
                return true;
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        members = refresh_proven_members(pid, &members);
        if adopted_group_alive(pid, &members) {
            if !proven_group_alive(pid, &members) {
                return false;
            }
            signal_group(pid, libc::SIGKILL);
        }
        let deadline = Instant::now() + crate::services::native_lifecycle_timing::STOP_CONFIRM;
        while Instant::now() < deadline {
            if !adopted_group_alive(pid, &members) {
                return true;
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        !adopted_group_alive(pid, &members)
    }
    #[cfg(windows)]
    {
        use crate::process::CommandExt as _;
        // Bounded like every other run under the supervisor lock
        // (`process::output_bounded`): an unbounded `status()` here was one
        // more wait the lifecycle timeouts could not account for.
        let mut cmd = std::process::Command::new("taskkill").silent();
        cmd.args(["/PID", &pid.to_string(), "/T", "/F"]);
        let _ = crate::process::output_bounded(
            &mut cmd,
            None,
            crate::services::native_lifecycle_timing::TASKKILL_BUDGET,
        );
        let deadline = Instant::now() + grace;
        while pid_is_alive(pid) && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(50));
        }
        !pid_is_alive(pid)
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = grace;
        false
    }
}

/// Stop a HELD child together with the processes it started, and reap it.
///
/// POSIX: the child leads its own process group ([`detach`]). SIGTERM is sent
/// BEFORE the first reaping attempt, including when the leader is already a
/// zombie. The wait then covers the WHOLE group, not just the leader; members
/// left after `grace` receive SIGKILL and success is returned only once the
/// group is empty. Windows: `taskkill /T /F` on the held pid (the handle we
/// hold keeps the pid from being reused), then the handle's own kill.
pub fn stop_child_tree(child: &mut Child, grace: Duration) -> bool {
    let pid = child.id();
    #[cfg(unix)]
    {
        if !own_detached_group(pid) {
            return false;
        }
        // Do not move this after try_wait: an already-exited leader can still
        // have live descendants in the group, and reaping first would strand
        // them. The unreaped leader also pins the group id for this signal.
        let mut members = group_members(pid);
        signal_group(pid, libc::SIGTERM);
        let deadline = Instant::now() + grace;
        loop {
            members = refresh_proven_members(pid, &members);
            let _ = child.try_wait();
            if !group_alive(pid) {
                return child.wait().is_ok();
            }
            if Instant::now() >= deadline {
                break;
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        members = refresh_proven_members(pid, &members);
        if group_alive(pid) {
            if !proven_group_alive(pid, &members) {
                let _ = child.wait();
                return false;
            }
            // The leader may have been reaped above; SIGKILL is permitted
            // only while a token-matching snapshot member still proves THIS
            // process group. Never signal a bare, possibly recycled pgid.
            signal_group(pid, libc::SIGKILL);
        }
        let deadline = Instant::now() + crate::services::native_lifecycle_timing::STOP_CONFIRM;
        loop {
            let _ = child.try_wait();
            if !group_alive(pid) {
                return child.wait().is_ok();
            }
            if Instant::now() >= deadline {
                return false;
            }
            std::thread::sleep(Duration::from_millis(50));
        }
    }
    #[cfg(windows)]
    {
        use crate::process::CommandExt as _;
        let _ = grace;
        // Bounded like every other run under the supervisor lock. The reap
        // below is the one wait in a tree stop that has no bound of its own:
        // it is a TERM in the lifecycle timeouts
        // (`native_lifecycle_timing::KILL_REAP_MS`), not a covered step.
        let mut cmd = std::process::Command::new("taskkill").silent();
        cmd.args(["/PID", &pid.to_string(), "/T", "/F"]);
        let _ = crate::process::output_bounded(
            &mut cmd,
            None,
            crate::services::native_lifecycle_timing::TASKKILL_BUDGET,
        );
    }
    #[cfg(windows)]
    {
        let _ = child.kill();
        return child.wait().is_ok();
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = grace;
        let _ = child.kill();
        child.wait().is_ok()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::process::Command;

    fn slot() -> Mutex<Option<Supervised>> {
        Mutex::new(None)
    }

    #[test]
    fn an_empty_slot_never_spawns() {
        let s = slot();
        let out = supervise_with(&s, |_| panic!("must not spawn"));
        assert_eq!(out, Supervision::Empty);
    }

    #[test]
    fn a_failed_start_is_one_death_with_the_whole_budget_left() {
        let s = slot();
        *s.lock().unwrap() = Some(Supervised::failed_start(4242));
        let entry = s.lock().unwrap();
        let e = entry.as_ref().unwrap();
        assert!(e.child.is_none());
        assert!(e.dead_since.is_some());
        assert_eq!(e.respawns, 0);
    }

    #[test]
    fn a_spawn_failure_spends_the_budget() {
        let s = slot();
        *s.lock().unwrap() = Some(Supervised {
            child: None,
            port: 1,
            dead_since: Some(Instant::now() - Duration::from_secs(60)),
            respawns: 0,
        });
        let out = supervise_with(&s, |_| Err("nope".to_string()));
        assert_eq!(
            out,
            Supervision::RespawnFailed {
                port: 1,
                error: "nope".to_string()
            }
        );
        assert_eq!(
            supervise_with(&s, |_| panic!("must not spawn")),
            Supervision::BudgetSpent
        );
    }

    #[cfg(unix)]
    #[test]
    fn a_dead_child_is_respawned_once_after_the_backoff() {
        let s = slot();
        let first = Command::new("true").spawn().expect("spawn true");
        *s.lock().unwrap() = Some(Supervised::new(first, 7));
        // Let it exit, then observe the death.
        std::thread::sleep(Duration::from_millis(200));
        assert_eq!(poll(&s), None);
        let out = supervise_with_backoff(&s, Duration::ZERO, |port| {
            assert_eq!(port, 7, "respawned on the SAME port");
            Command::new("true").spawn().map_err(|e| e.to_string())
        });
        assert!(matches!(out, Supervision::Respawned { port: 7, .. }));
        std::thread::sleep(Duration::from_millis(200));
        assert_eq!(poll(&s), None);
        assert_eq!(
            supervise_with_backoff(&s, Duration::ZERO, |_| panic!("second respawn")),
            Supervision::BudgetSpent
        );
    }

    #[test]
    fn pid_files_read_bare_and_json_shapes() {
        assert_eq!(read_pid("1234\n"), Some(1234));
        assert_eq!(
            read_pid("{\"pid\": 77, \"start_token\": \"proc:1\"}"),
            Some(77)
        );
        assert_eq!(read_pid("garbage"), None);
        assert_eq!(read_pid(""), None);
    }

    #[test]
    fn a_missing_pid_file_is_not_running() {
        let dir = tempfile::tempdir().unwrap();
        assert_eq!(
            probe_pid_file(&dir.path().join("x.pid")),
            (ProcessState::NotRunning, None)
        );
    }

    #[test]
    fn the_status_line_parser_reads_the_code_only() {
        assert_eq!(parse_status_line(b"HTTP/1.1 503 Loading\r\n"), Some(503));
        assert_eq!(parse_status_line(b"HTTP/1.0 200 OK\r\n"), Some(200));
        assert_eq!(parse_status_line(b"SSH-2.0-OpenSSH\r\n"), None);
    }

    #[test]
    fn a_closed_port_reads_as_refused_and_free() {
        let port = {
            let l = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
            l.local_addr().unwrap().port()
        };
        assert_eq!(
            health_status(port, Duration::from_millis(500)),
            HealthReading::Refused
        );
        assert!(!port_occupied(
            port,
            "127.0.0.1",
            Duration::from_millis(500)
        ));
    }

    fn timed_out() -> std::io::Result<()> {
        Err(std::io::Error::from(std::io::ErrorKind::TimedOut))
    }

    fn refused() -> std::io::Result<()> {
        Err(std::io::Error::from(std::io::ErrorKind::ConnectionRefused))
    }

    use BindAuthority::{BindDecides, HostAndLoopbackBind, LoopbackBindDecides, TimeoutIsOccupied};

    const WILDCARD: &str = "0.0.0.0";
    const LOOPBACK: &str = "127.0.0.1";

    /// One injected bind probe: answers per `answers` and records every
    /// address it was asked about.
    fn probe(
        answers: fn(&str) -> bool,
    ) -> (
        std::rc::Rc<std::cell::RefCell<Vec<String>>>,
        impl FnMut(&str) -> bool,
    ) {
        let asked = std::rc::Rc::new(std::cell::RefCell::new(Vec::new()));
        let record = std::rc::Rc::clone(&asked);
        let probe = move |address: &str| {
            record.borrow_mut().push(address.to_string());
            answers(address)
        };
        (asked, probe)
    }

    fn asked(log: &std::rc::Rc<std::cell::RefCell<Vec<String>>>) -> Vec<String> {
        log.borrow().clone()
    }

    fn wildcard_binds(address: &str) -> bool {
        address == WILDCARD
    }

    fn loopback_binds(address: &str) -> bool {
        address == LOOPBACK
    }

    fn everything_binds(_: &str) -> bool {
        true
    }

    fn nothing_binds(_: &str) -> bool {
        false
    }

    fn never(_: &str) -> bool {
        panic!("the bind probe must not run")
    }

    // ----- which addresses a free verdict must bind (the rule's one home) ---

    #[test]
    fn the_authority_follows_the_os_and_the_servers_own_address() {
        // The descriptor's two addresses on this OS; the other OSes are the
        // injected cases below.
        let loopback = BindAuthority::for_host_on_this_os(LOOPBACK);
        let wildcard = BindAuthority::for_host_on_this_os(WILDCARD);
        if cfg!(any(
            target_os = "macos",
            target_os = "freebsd",
            target_os = "netbsd",
            target_os = "openbsd",
            target_os = "dragonfly"
        )) {
            assert_eq!((loopback, wildcard), (TimeoutIsOccupied, TimeoutIsOccupied));
        } else if cfg!(windows) {
            // A wildcard bind coexists with a loopback socket there, so a
            // wildcard server must bind loopback beside its own address.
            assert_eq!(loopback, LoopbackBindDecides);
            assert_eq!(wildcard, HostAndLoopbackBind);
        } else {
            assert_eq!(loopback, LoopbackBindDecides);
            assert_eq!(wildcard, BindDecides);
        }
        // IPv6 loopback is loopback; a name is no address to probe.
        assert_eq!(BindAuthority::for_host_on_this_os("::1"), loopback);
        assert_eq!(BindAuthority::for_host_on_this_os("localhost"), wildcard);
    }

    #[test]
    fn a_free_verdict_binds_the_host_and_loopback_only_for_a_windows_wildcard_server() {
        let both: Vec<&str> = HostAndLoopbackBind.free_verdict_binds(WILDCARD).collect();
        assert_eq!(both, vec![WILDCARD, LOOPBACK]);
        for authority in [LoopbackBindDecides, BindDecides, TimeoutIsOccupied] {
            let one: Vec<&str> = authority.free_verdict_binds(WILDCARD).collect();
            assert_eq!(one, vec![WILDCARD], "one address on {authority:?}");
        }
    }

    #[test]
    fn all_bind_asks_every_required_address_and_stops_at_the_first_failure() {
        let (log, p) = probe(everything_binds);
        assert!(HostAndLoopbackBind.all_bind(WILDCARD, p));
        assert_eq!(asked(&log), vec![WILDCARD, LOOPBACK]);

        let (log, p) = probe(loopback_binds);
        assert!(!HostAndLoopbackBind.all_bind(WILDCARD, p));
        assert_eq!(
            asked(&log),
            vec![WILDCARD],
            "loopback is not asked once the host fails"
        );

        let (log, p) = probe(wildcard_binds);
        assert!(!HostAndLoopbackBind.all_bind(WILDCARD, p));
        assert_eq!(asked(&log), vec![WILDCARD, LOOPBACK]);

        let (log, p) = probe(nothing_binds);
        assert!(!BindDecides.all_bind(WILDCARD, p));
        assert_eq!(asked(&log), vec![WILDCARD]);
    }

    // ----- port_occupied: the Windows wildcard server ----------------------

    #[test]
    fn a_windows_wildcard_server_is_occupied_when_loopback_does_not_bind() {
        // Windows: a loopback socket holds the port without accepting. The
        // connect is refused only after ~2 s (a timeout for the probe) or
        // not at all, and the WILDCARD bind succeeds beside it — so the
        // loopback bind must be asked, and refuses.
        let (log, p) = probe(wildcard_binds);
        assert!(occupied_after_connect(
            timed_out(),
            WILDCARD,
            HostAndLoopbackBind,
            p
        ));
        assert_eq!(asked(&log), vec![WILDCARD, LOOPBACK]);
        let (log, p) = probe(wildcard_binds);
        assert!(occupied_after_connect(
            refused(),
            WILDCARD,
            HostAndLoopbackBind,
            p
        ));
        assert_eq!(asked(&log), vec![WILDCARD, LOOPBACK]);
        // A loopback listener that still accepts is occupied without a bind.
        assert!(occupied_after_connect(
            Ok(()),
            WILDCARD,
            HostAndLoopbackBind,
            never
        ));
    }

    #[test]
    fn a_windows_wildcard_server_is_occupied_when_its_own_address_does_not_bind() {
        let (log, p) = probe(loopback_binds);
        assert!(occupied_after_connect(
            timed_out(),
            WILDCARD,
            HostAndLoopbackBind,
            p
        ));
        assert_eq!(
            asked(&log),
            vec![WILDCARD],
            "loopback is not asked once the wildcard fails"
        );
        let (log, p) = probe(nothing_binds);
        assert!(occupied_after_connect(
            refused(),
            WILDCARD,
            HostAndLoopbackBind,
            p
        ));
        assert_eq!(asked(&log), vec![WILDCARD]);
    }

    #[test]
    fn a_windows_wildcard_server_is_free_when_the_wildcard_and_loopback_both_bind() {
        // Windows, closed port: the connect times out inside the probe; on a
        // fast refusal it is refused. Nothing holds either address.
        let (log, p) = probe(everything_binds);
        assert!(!occupied_after_connect(
            timed_out(),
            WILDCARD,
            HostAndLoopbackBind,
            p
        ));
        assert_eq!(asked(&log), vec![WILDCARD, LOOPBACK]);
        let (log, p) = probe(everything_binds);
        assert!(!occupied_after_connect(
            refused(),
            WILDCARD,
            HostAndLoopbackBind,
            p
        ));
        assert_eq!(asked(&log), vec![WILDCARD, LOOPBACK]);
    }

    // Windows: a process listens on <LAN-IP>:<port> only. It coexists with
    // the server's wildcard bind, so that bind succeeds, and loopback is
    // free: the server comes up and serves loopback (the address the hub
    // probes and VCO's clients use) and every other address but that one
    // interface. No test of its own: the two injected answers ARE that case
    // (`a_windows_wildcard_server_is_free_when_the_wildcard_and_loopback_both_bind`)
    // and the probe never names the other interface, so a test could only
    // repeat the same inputs. `BindAuthority`'s rule table states the fact.

    // ----- Linux and macOS: unchanged ---------------------------------------

    #[test]
    fn a_linux_wildcard_server_asks_its_own_address_only() {
        // Linux: a wildcard bind collides with any listener on the port, so
        // the one question covers a loopback listener too.
        let (log, p) = probe(everything_binds);
        assert!(!occupied_after_connect(
            timed_out(),
            WILDCARD,
            BindDecides,
            p
        ));
        assert_eq!(asked(&log), vec![WILDCARD]);
        // A probe that binds the wildcard and refuses loopback still frees
        // the Linux server: loopback is never asked there.
        let (log, p) = probe(wildcard_binds);
        assert!(!occupied_after_connect(
            timed_out(),
            WILDCARD,
            BindDecides,
            p
        ));
        assert_eq!(
            asked(&log),
            vec![WILDCARD],
            "loopback is never asked on Linux"
        );

        // Linux: a process listens on <LAN-IP>:<port> only. Loopback is
        // neither answered nor refused inside the probe budget, and the OLD
        // loopback bind would succeed; the server's own wildcard bind fails.
        let (log, p) = probe(nothing_binds);
        assert!(occupied_after_connect(
            timed_out(),
            WILDCARD,
            BindDecides,
            p
        ));
        assert_eq!(asked(&log), vec![WILDCARD]);
        // A refusal that does arrive inside the budget clears loopback only:
        // the wildcard bind is still asked and still refuses.
        assert!(occupied_after_connect(
            refused(),
            WILDCARD,
            BindDecides,
            nothing_binds
        ));
    }

    #[test]
    fn a_linux_server_on_loopback_is_decided_by_loopback_alone() {
        let (log, p) = probe(everything_binds);
        assert!(!occupied_after_connect(
            timed_out(),
            LOOPBACK,
            LoopbackBindDecides,
            p
        ));
        assert_eq!(asked(&log), vec![LOOPBACK]);
        assert!(occupied_after_connect(
            timed_out(),
            LOOPBACK,
            LoopbackBindDecides,
            nothing_binds
        ));
        // A refusal is not free by itself: a socket bound without listening
        // refuses the same way and holds the address. The bind is asked.
        let (log, p) = probe(everything_binds);
        assert!(!occupied_after_connect(
            refused(),
            LOOPBACK,
            LoopbackBindDecides,
            p
        ));
        assert_eq!(asked(&log), vec![LOOPBACK]);
        let (log, p) = probe(nothing_binds);
        assert!(occupied_after_connect(
            refused(),
            LOOPBACK,
            LoopbackBindDecides,
            p
        ));
        assert_eq!(asked(&log), vec![LOOPBACK]);
    }

    #[test]
    fn no_authority_frees_a_port_on_a_refusal_without_the_binds() {
        // Every (OS, host) asks its own addresses after a refusal too.
        for authority in [
            LoopbackBindDecides,
            BindDecides,
            HostAndLoopbackBind,
            TimeoutIsOccupied,
        ] {
            assert!(
                occupied_after_connect(refused(), WILDCARD, authority, nothing_binds),
                "{authority:?}: a refusal with a bind that fails is occupied"
            );
            assert!(
                !occupied_after_connect(refused(), WILDCARD, authority, everything_binds),
                "{authority:?}: a refusal with every required bind is free"
            );
        }
    }

    #[test]
    fn a_wildcard_listener_that_stopped_accepting_reads_occupied_on_macos() {
        // macOS/BSD: SO_REUSEADDR lets the probe's wildcard bind succeed
        // while the stuck wildcard listener holds the port, so neither probe
        // can clear it; an ambiguous timeout stays occupied whatever the bind.
        let (log, p) = probe(everything_binds);
        assert!(occupied_after_connect(
            timed_out(),
            WILDCARD,
            TimeoutIsOccupied,
            p
        ));
        assert_eq!(
            asked(&log),
            Vec::<String>::new(),
            "a timeout is never settled by a bind on macOS/BSD"
        );
        assert!(occupied_after_connect(
            timed_out(),
            WILDCARD,
            TimeoutIsOccupied,
            nothing_binds
        ));
        // A refusal there leaves the bind to decide, as the gateway's check does.
        assert!(occupied_after_connect(
            refused(),
            WILDCARD,
            TimeoutIsOccupied,
            nothing_binds
        ));
        assert!(!occupied_after_connect(
            refused(),
            WILDCARD,
            TimeoutIsOccupied,
            everything_binds
        ));
    }

    #[test]
    fn an_accepted_connect_never_asks_the_bind_probe() {
        for authority in [
            LoopbackBindDecides,
            BindDecides,
            HostAndLoopbackBind,
            TimeoutIsOccupied,
        ] {
            assert!(occupied_after_connect(Ok(()), WILDCARD, authority, never));
        }
    }

    // ----- health_status: the /health twin, on the same rule ---------------

    #[test]
    fn a_connect_timeout_on_a_port_that_binds_reads_refused() {
        // Windows: a closed loopback port is refused after ~2 s, past the
        // probe budget, so the connect times out. The bind is authoritative
        // on Linux and Windows and succeeds: nothing listens.
        for authority in [LoopbackBindDecides, BindDecides, HostAndLoopbackBind] {
            assert_eq!(
                health_after_connect::<()>(timed_out(), LOOPBACK, authority, everything_binds),
                Err(HealthReading::Refused)
            );
        }
        // The Windows wildcard server's closed port: both its addresses bind.
        assert_eq!(
            health_after_connect::<()>(
                timed_out(),
                WILDCARD,
                HostAndLoopbackBind,
                everything_binds
            ),
            Err(HealthReading::Refused)
        );
    }

    #[test]
    fn a_connect_timeout_on_a_port_that_does_not_bind_stays_unreadable() {
        // Something holds the port without accepting: "could not tell".
        for authority in [
            LoopbackBindDecides,
            BindDecides,
            HostAndLoopbackBind,
            TimeoutIsOccupied,
        ] {
            assert_eq!(
                health_after_connect::<()>(timed_out(), WILDCARD, authority, nothing_binds),
                Err(HealthReading::Unreadable)
            );
        }
        // ... a loopback socket under a Windows wildcard server included: the
        // wildcard bind succeeds, the loopback one refuses.
        assert_eq!(
            health_after_connect::<()>(timed_out(), WILDCARD, HostAndLoopbackBind, wildcard_binds),
            Err(HealthReading::Unreadable)
        );
    }

    #[test]
    fn a_connect_timeout_never_reads_refused_where_the_bind_has_no_authority() {
        // macOS/BSD: the probe's bind succeeds under a stuck listener, so a
        // timeout proves nothing whatever the bind says.
        assert_eq!(
            health_after_connect::<()>(timed_out(), WILDCARD, TimeoutIsOccupied, everything_binds),
            Err(HealthReading::Unreadable)
        );
    }

    #[test]
    fn a_refused_connect_is_refused_on_every_os_and_never_asks_the_bind() {
        for authority in [
            LoopbackBindDecides,
            BindDecides,
            HostAndLoopbackBind,
            TimeoutIsOccupied,
        ] {
            assert_eq!(
                health_after_connect::<()>(refused(), WILDCARD, authority, never),
                Err(HealthReading::Refused)
            );
        }
    }

    #[test]
    fn a_connected_stream_is_handed_back_for_the_http_read() {
        let stream = health_after_connect::<u8>(Ok(7), LOOPBACK, LoopbackBindDecides, never);
        assert_eq!(stream, Ok(7));
    }

    /// May a TIMED-OUT connect read "free" on this OS, per the rule table
    /// ([`BindAuthority`])? Everywhere but macOS/BSD, where the bind has no
    /// authority under a stuck listener and a timeout is occupied by design.
    fn a_timeout_may_read_free(host: &str) -> bool {
        !matches!(BindAuthority::for_host_on_this_os(host), TimeoutIsOccupied)
    }

    #[test]
    fn a_live_listener_is_occupied_and_does_not_bind() {
        let l = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = l.local_addr().unwrap().port();
        assert!(!port_binds(port));
        assert!(port_occupied(port, "127.0.0.1", Duration::from_millis(500)));
        // Asked about the wildcard address the server binds on Windows and
        // macOS, the listener is seen on every OS: the connect is accepted.
        assert!(port_occupied(port, "0.0.0.0", Duration::from_millis(500)));
        // The wildcard BIND beside that loopback listener follows the rule
        // table. Linux: a wildcard bind collides with any listener. Windows:
        // the verdict also binds loopback, which the listener holds. Both
        // refuse it. macOS/BSD lets it succeed — `SO_REUSEADDR` relaxes
        // wildcard-versus-specific there — which is exactly why a timeout
        // stays "occupied" on that OS and no bind is asserted.
        if !matches!(
            BindAuthority::for_host_on_this_os("0.0.0.0"),
            TimeoutIsOccupied
        ) {
            assert!(!address_binds("0.0.0.0", port));
        }
    }

    #[test]
    fn an_address_that_is_not_an_ip_literal_is_never_called_free() {
        let port = {
            let l = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
            l.local_addr().unwrap().port()
        };
        assert!(!address_binds("localhost", port));
        assert!(port_occupied(port, "localhost", Duration::from_millis(1)));
    }

    #[test]
    fn a_closed_port_is_free_even_when_the_refusal_is_slower_than_the_probe() {
        let port = {
            let l = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
            l.local_addr().unwrap().port()
        };
        // 1 ms: shorter than any OS's refusal, so on Windows this exercises
        // the timeout branch the old rule read as "occupied". Linux and
        // Windows must read free. macOS/BSD may read occupied: there a
        // timed-out connect is occupied by design (`TimeoutIsOccupied`), and
        // a 1 ms connect can time out on a loaded machine.
        for host in ["127.0.0.1", "0.0.0.0"] {
            if a_timeout_may_read_free(host) {
                assert!(!port_occupied(port, host, Duration::from_millis(1)));
            }
        }
        assert!(address_binds("0.0.0.0", port));
        // The same expectation, derived from the rule table instead of the
        // OS: on a port nothing holds, a timed-out connect reads free exactly
        // where the bind is authoritative — asked with the real binds.
        for host in ["127.0.0.1", "0.0.0.0"] {
            assert_eq!(
                occupied_after_connect(
                    timed_out(),
                    host,
                    BindAuthority::for_host_on_this_os(host),
                    |address| single_address_binds(address, port)
                ),
                !a_timeout_may_read_free(host),
                "{host}: the real-socket expectation above must follow the rule table"
            );
        }
    }

    #[cfg(unix)]
    #[test]
    fn a_socket_bound_without_listening_is_occupied() {
        // `bind()` without `listen()`: the port is held, and the connect is
        // refused exactly as it is for a closed port. A refusal read as
        // "free" by itself started a server on an address it could not bind;
        // the binds settle it.
        use std::net::{Ipv4Addr, SocketAddr, TcpStream};
        use std::os::unix::io::FromRawFd as _;
        let fd = unsafe { libc::socket(libc::AF_INET, libc::SOCK_STREAM, 0) };
        assert!(fd >= 0, "socket()");
        // Built field by field: `libc::sockaddr_in` has one more member
        // (`sin_len`) on macOS/BSD than on Linux.
        let mut addr: libc::sockaddr_in = unsafe { std::mem::zeroed() };
        addr.sin_family = libc::AF_INET as libc::sa_family_t;
        addr.sin_port = 0u16.to_be();
        addr.sin_addr.s_addr = u32::from(Ipv4Addr::LOCALHOST).to_be();
        let bound = unsafe {
            libc::bind(
                fd,
                &addr as *const libc::sockaddr_in as *const libc::sockaddr,
                std::mem::size_of::<libc::sockaddr_in>() as libc::socklen_t,
            )
        };
        assert_eq!(bound, 0, "bind()");
        let mut got: libc::sockaddr_in = unsafe { std::mem::zeroed() };
        let mut len = std::mem::size_of::<libc::sockaddr_in>() as libc::socklen_t;
        let rc = unsafe {
            libc::getsockname(
                fd,
                &mut got as *mut libc::sockaddr_in as *mut libc::sockaddr,
                &mut len,
            )
        };
        assert_eq!(rc, 0, "getsockname()");
        let port = u16::from_be(got.sin_port);
        // Closes the socket — and with it the port — when dropped.
        let holder = unsafe { std::os::unix::io::OwnedFd::from_raw_fd(fd) };

        let probe = Duration::from_millis(500);
        let connect =
            TcpStream::connect_timeout(&SocketAddr::from((Ipv4Addr::LOCALHOST, port)), probe);
        let kind = connect.err().map(|e| e.kind());
        if cfg!(target_os = "linux") {
            // Linux answers a bound, non-listening socket with a plain RST.
            assert_eq!(kind, Some(std::io::ErrorKind::ConnectionRefused));
        }
        assert!(!port_binds(port), "the bound socket holds the address");
        assert!(
            port_occupied(port, "127.0.0.1", probe),
            "bound without listening ({kind:?}): occupied, never free"
        );

        drop(holder);
        assert!(!port_occupied(port, "127.0.0.1", probe), "released: free");
    }

    #[test]
    fn a_listener_answering_http_is_read() {
        use std::io::{Read, Write};
        let l = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = l.local_addr().unwrap().port();
        let server = std::thread::spawn(move || {
            let (mut s, _) = l.accept().unwrap();
            let mut buf = [0u8; 256];
            let _ = s.read(&mut buf);
            s.write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                .unwrap();
        });
        assert_eq!(
            health_status(port, Duration::from_secs(2)),
            HealthReading::Status(200)
        );
        server.join().unwrap();
    }

    #[cfg(unix)]
    #[test]
    fn stopping_a_tree_ends_the_child_and_what_it_started() {
        // `sh` starts a grandchild `sleep`, then waits on it. The tree stop
        // must end both — the grandchild is in the child's process group.
        let dir = tempfile::tempdir().unwrap();
        let marker = dir.path().join("grandchild.pid");
        let script = format!("sleep 30 & echo $! > '{}'; wait", marker.display());
        let mut child = detach({
            let mut c = Command::new("sh");
            c.arg("-c").arg(script);
            c
        })
        .spawn()
        .expect("spawn sh");
        let _cleanup = GroupKillOnDrop(child.id());
        let deadline = Instant::now() + Duration::from_secs(5);
        while !marker.exists() && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(50));
        }
        let grandchild: u32 = std::fs::read_to_string(&marker)
            .unwrap()
            .trim()
            .parse()
            .unwrap();
        assert!(pid_is_alive(grandchild));
        assert!(stop_child_tree(&mut child, Duration::from_secs(2)));
        let deadline = Instant::now() + Duration::from_secs(5);
        while pid_is_alive(grandchild) && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(50));
        }
        assert!(
            !pid_is_alive(grandchild),
            "the grandchild in the held child's group was stopped too"
        );
    }

    #[cfg(unix)]
    struct GroupKillOnDrop(u32);

    #[cfg(unix)]
    impl Drop for GroupKillOnDrop {
        fn drop(&mut self) {
            // Every process in this group was spawned by this test. This is
            // the failure-path backstop; the fixed stop has already emptied it.
            if group_alive(self.0) && own_detached_group(self.0) {
                unsafe {
                    libc::kill(-(self.0 as libc::pid_t), libc::SIGKILL);
                }
            }
        }
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn stopping_an_already_exited_leader_still_stops_its_descendant() {
        let dir = tempfile::tempdir().unwrap();
        let marker = dir.path().join("grandchild.pid");
        let script = format!("sleep 30 & echo $! > '{}'; exit 0", marker.display());
        let mut child = detach({
            let mut c = Command::new("sh");
            c.arg("-c").arg(script);
            c
        })
        .spawn()
        .expect("spawn sh");
        let _cleanup = GroupKillOnDrop(child.id());
        let deadline = Instant::now() + Duration::from_secs(5);
        let mut leader_zombie = false;
        while Instant::now() < deadline {
            leader_zombie = std::fs::read_to_string(format!("/proc/{}/stat", child.id()))
                .ok()
                .and_then(|raw| raw.rsplit_once(')').map(|(_, tail)| tail.to_string()))
                .and_then(|tail| tail.split_whitespace().next().map(str::to_string))
                .as_deref()
                == Some("Z");
            if marker.exists() && leader_zombie {
                break;
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        assert!(leader_zombie, "the leader exited WITHOUT being reaped");
        let grandchild: u32 = std::fs::read_to_string(&marker)
            .unwrap()
            .trim()
            .parse()
            .unwrap();
        assert!(pid_is_alive(grandchild));
        assert!(stop_child_tree(&mut child, Duration::from_millis(500)));
        let deadline = Instant::now() + Duration::from_secs(5);
        while pid_is_alive(grandchild) && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(50));
        }
        assert!(!pid_is_alive(grandchild));
    }

    #[cfg(unix)]
    #[test]
    fn a_descendant_ignoring_sigterm_is_escalated_and_the_group_is_empty() {
        let dir = tempfile::tempdir().unwrap();
        let marker = dir.path().join("stubborn.pid");
        let script = format!(
            "sh -c 'trap \"\" TERM; echo $$ > \"{}\"; while :; do sleep 1; done' & wait",
            marker.display()
        );
        let mut child = detach({
            let mut c = Command::new("sh");
            c.arg("-c").arg(script);
            c
        })
        .spawn()
        .expect("spawn sh");
        let _cleanup = GroupKillOnDrop(child.id());
        let deadline = Instant::now() + Duration::from_secs(5);
        while !marker.exists() && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(50));
        }
        let descendant: u32 = std::fs::read_to_string(&marker)
            .unwrap()
            .trim()
            .parse()
            .unwrap();
        assert!(pid_is_alive(descendant));
        assert!(stop_child_tree(&mut child, Duration::from_millis(300)));
        let deadline = Instant::now() + Duration::from_secs(5);
        while pid_is_alive(descendant) && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(50));
        }
        assert!(!pid_is_alive(descendant));
    }

    #[cfg(unix)]
    #[test]
    fn a_descendant_forked_by_the_term_handler_is_escalated() {
        let dir = tempfile::tempdir().unwrap();
        let late_marker = dir.path().join("late.pid");
        let ready_marker = dir.path().join("ready");
        let script = dir.path().join("fork-on-term.sh");
        // Keep the token-matching leader alive in `wait`: this test proves
        // escalation of a LATE child, not the deliberately-refused case of an
        // ancestorless same-image process. The exited-leader case is separate.
        std::fs::write(
            &script,
            r#"late_marker="$1"
trap "sh -c 'trap \"\" TERM; echo \$\$ > \"\$1\"; while :; do sleep 1; done' sh \"$late_marker\" & wait" TERM
echo ready > "$2"
while :; do sleep 1; done
"#,
        )
        .unwrap();
        let mut child = detach({
            let mut c = Command::new("sh");
            c.arg(&script).arg(&late_marker).arg(&ready_marker);
            c
        })
        .spawn()
        .unwrap();
        let _cleanup = GroupKillOnDrop(child.id());
        let deadline = Instant::now() + Duration::from_secs(5);
        while !ready_marker.exists() && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(20));
        }
        assert!(ready_marker.exists(), "the TERM handler was installed");
        assert!(stop_child_tree(&mut child, Duration::from_millis(300)));
        let late: u32 = std::fs::read_to_string(&late_marker)
            .expect("the TERM handler forked after the initial snapshot")
            .trim()
            .parse()
            .unwrap();
        let deadline = Instant::now() + Duration::from_secs(5);
        while pid_is_alive(late) && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(50));
        }
        assert!(
            !pid_is_alive(late),
            "the late-forked descendant was stopped"
        );
    }

    #[cfg(unix)]
    #[test]
    fn adopted_stop_refuses_a_reused_token_without_signalling_the_process() {
        let mut child = detach({
            let mut c = Command::new("sleep");
            c.arg("30");
            c
        })
        .spawn()
        .unwrap();
        let pid = child.id();
        assert!(!stop_adopted_tree(
            pid,
            "proc:not-this-process",
            Duration::ZERO
        ));
        assert!(pid_is_alive(pid));
        assert!(stop_child_tree(&mut child, Duration::from_millis(100)));
    }

    #[cfg(unix)]
    #[test]
    fn a_process_outside_its_own_group_is_left_alone_by_both_stop_paths() {
        let mut adopted = Command::new("sleep").arg("30").spawn().unwrap();
        let adopted_pid = adopted.id();
        let token = crate::process::process_start_token(adopted_pid).unwrap();
        assert!(!stop_adopted_tree(adopted_pid, &token, Duration::ZERO));
        assert!(pid_is_alive(adopted_pid));
        let _ = adopted.kill();
        let _ = adopted.wait();

        let mut held = Command::new("sleep").arg("30").spawn().unwrap();
        let held_pid = held.id();
        assert!(!stop_child_tree(&mut held, Duration::ZERO));
        assert!(pid_is_alive(held_pid));
        let _ = held.kill();
        let _ = held.wait();
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn a_lone_zombie_is_reaped_before_the_group_emptiness_decision() {
        let mut child = detach(Command::new("true")).spawn().unwrap();
        let deadline = Instant::now() + Duration::from_secs(5);
        let mut zombie = false;
        while Instant::now() < deadline {
            zombie = std::fs::read_to_string(format!("/proc/{}/stat", child.id()))
                .ok()
                .and_then(|raw| raw.rsplit_once(')').map(|(_, tail)| tail.to_string()))
                .and_then(|tail| tail.split_whitespace().next().map(str::to_string))
                .as_deref()
                == Some("Z");
            if zombie {
                break;
            }
            std::thread::sleep(Duration::from_millis(20));
        }
        assert!(zombie);
        let started = Instant::now();
        assert!(stop_child_tree(&mut child, Duration::from_secs(5)));
        assert!(
            started.elapsed() < Duration::from_secs(1),
            "try_wait must precede group_alive"
        );
    }

    #[cfg(unix)]
    #[test]
    fn a_late_member_without_a_current_token_matching_ancestor_is_not_proven() {
        let known = [GroupMember {
            pid: 100,
            start_token: Some("proc:1".into()),
            parent_pid: None,
            exe: Some("/bin/server".into()),
        }];
        let current = vec![
            GroupMember {
                pid: 100,
                start_token: Some("proc:reused".into()),
                parent_pid: None,
                exe: Some("/bin/server".into()),
            },
            GroupMember {
                pid: 101,
                start_token: Some("proc:2".into()),
                parent_pid: None,
                exe: Some("/bin/server".into()),
            },
        ];
        assert!(extend_proven_members(&known, current).is_empty());
    }

    #[cfg(unix)]
    #[test]
    fn a_current_parent_chain_proves_a_late_member_with_another_executable() {
        let known = [GroupMember {
            pid: 100,
            start_token: Some("proc:1".into()),
            parent_pid: None,
            exe: Some("/bin/server".into()),
        }];
        let current = vec![
            known[0].clone(),
            GroupMember {
                pid: 101,
                start_token: Some("proc:2".into()),
                parent_pid: Some(100),
                exe: Some("/bin/worker".into()),
            },
        ];
        let proven = extend_proven_members(&known, current);
        assert!(proven.iter().any(|member| member.pid == 101));
    }

    #[cfg(unix)]
    #[test]
    fn an_unproven_live_group_is_never_escalated() {
        let my_group = unsafe { libc::getpgrp() } as u32;
        assert!(group_alive(my_group));
        assert!(!proven_group_alive(my_group, &[]));
    }
}
