// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! Where this machine's model gateway lives — the ONE Rust answer (v0.2.95).
//!
//! Three Rust call-sites need it and used to hold three copies: the launcher's
//! Services card (`commands::model_gateway`), the hub's gateway supervisor
//! (`vct_hub::gateway_watchdog`), and the hub's `/services/status` skeleton
//! (`vct_hub::lifecycle_api`, which simply hard-coded `11436`). The last one
//! is what a third copy costs: a machine whose gateway fell back off the
//! documented port had `/services/status` reporting a health URL nothing
//! served, while the card beside it was correct.
//!
//! So the constants and the resolution live here, in the crate both binaries
//! already depend on, and the two former mirrors are now `use` statements.
//!
//! ## Why this is still a (C)-tier mirror of PYTHON, and what pins it
//!
//! The daemon owns these names: `claude_mcp_servers/model_router/config.py`
//! declares `DEFAULT_PORT`, `_PORT_BASENAME`, `LAST_PORT_BASENAME` and reads
//! `VCT_MODEL_GATEWAY_PORT`, and `model_router/server.py` answers `/health`
//! with `SERVICE_NAME`. Under the repo's A>B>C rule the (A) leg — ask the
//! Python resolver — is refused HERE for a specific reason: the hub's
//! supervisor ticks on a timer and its whole design property is that a healthy
//! machine spawns NO subprocess, and the launcher re-reads this on every
//! 5-second status poll, where shelling out would make the card that reports
//! "the gateway is not installed" depend on the gateway package importing.
//! The (B) leg needs a config file neither side has.
//!
//! The obligation that comes with (C) is the parity test at the bottom of this
//! file, which READS the Python source and fails when a literal moves. It is
//! the only such test now: before v0.2.95 the hub's copy pinned itself against
//! the launcher's copy AND against Python, which made a three-way agreement
//! that had to be maintained in three places. One Rust home, one pin.

use std::net::ToSocketAddrs as _;
use std::path::{Path, PathBuf};

use crate::paths::vct_root_dir;

/// The gateway's documented default port.
/// MUST MATCH `model_router.config.DEFAULT_PORT`.
pub const DEFAULT_GATEWAY_PORT: u16 = 11436;

/// Env pin, read first and honoured absolutely — a pinned port is a statement
/// about where this machine's gateway lives.
/// MUST MATCH the variable `model_router.config.explicit_port` reads.
pub const PORT_ENV: &str = "VCT_MODEL_GATEWAY_PORT";

/// Written by the daemon after its successful bind and NEVER deleted: it
/// answers "where did this gateway last run?", not "is it running?" —
/// readers resolve liveness by probing `/health`.
/// MUST MATCH `model_router.config._PORT_BASENAME`.
pub const PORT_BASENAME: &str = "model-gateway.port";

/// The daemon's recorded bind host: its OWN effective `resolve_host()` (the
/// name or literal it bound), written beside the port file at the same
/// moment and, like it, never deleted. The ONE place the daemon's effective
/// host exists: no boot registration carries `VCT_MODEL_GATEWAY_HOST` (the
/// daemon inherits the environment of whatever started it), so a reader
/// that assumes its own environment equals the daemon's can probe an
/// address the gateway does not serve.
/// MUST MATCH `model_router.config._HOST_BASENAME`.
pub const HOST_BASENAME: &str = "model-gateway.host";

/// The address the daemon BINDS when nothing pins one. A literal, never a
/// name: the probes ask the OS about this exact address.
/// MUST MATCH `model_router.config.DEFAULT_HOST`.
pub const DEFAULT_HOST: &str = "127.0.0.1";

/// The daemon's bind-address override. The daemon refuses anything but a
/// host that resolves to loopback addresses ONLY (`localhost` and `::1` are
/// accepted beside `127.0.0.1`).
/// MUST MATCH the variable `model_router.config.resolve_host` reads.
pub const HOST_ENV: &str = "VCT_MODEL_GATEWAY_HOST";

/// The launcher's record of the port it last STARTED a gateway on. Never
/// deleted, so a stopped gateway that had fallen off the default port stays
/// findable — the daemon unlinks its own port file on a clean exit, and
/// without this record the next resolution answers with the shipped default,
/// which on the reporter's machine is a legacy container (review R2-2).
/// MUST MATCH `model_router.config.LAST_PORT_BASENAME` and
/// `vco_lib.vscode_settings.LAST_PORT_BASENAME`.
pub const LAST_PORT_BASENAME: &str = "model-gateway.last-port";

/// `/health`'s `service` value. A port answering with anything else is NOT a
/// gateway, however plausible.
/// MUST MATCH `model_router.config.SERVICE_NAME`.
pub const GATEWAY_SERVICE: &str = "vct-model-gateway";

/// The running daemon's port file.
pub fn port_path() -> PathBuf {
    vct_root_dir().join(PORT_BASENAME)
}

/// The daemon's recorded host. Beside the port file by design: same
/// directory, same question ("where did it last run?"), one other field.
pub fn host_path() -> PathBuf {
    vct_root_dir().join(HOST_BASENAME)
}

/// The launcher's last-started-port record. Beside the port file by design:
/// same directory, different question.
pub fn last_port_path() -> PathBuf {
    vct_root_dir().join(LAST_PORT_BASENAME)
}

/// First line of `path` as a port, or `None`.
///
/// Absent, unreadable, unparseable and out-of-range all answer the same way —
/// "no evidence here" — because these files are read on a timer and on every
/// status poll: a damaged one must fall through to the next source rather than
/// error, blank the card, or resolve to something nonsensical.
pub fn read_port_file(path: &Path) -> Option<u16> {
    let raw = std::fs::read_to_string(path).ok()?;
    let first = raw.lines().next()?.trim().to_string();
    match first.parse::<u16>() {
        Ok(p) if p > 0 => Some(p),
        _ => None,
    }
}

/// env pin → the daemon's port file → the launcher's last-port record →
/// [`DEFAULT_GATEWAY_PORT`].
///
/// Each step is EVIDENCE; the default is the answer only when there is none.
/// Skipping the last-port record would probe the shipped default on a machine
/// whose gateway fell back to another port — that is, report a healthy gateway
/// as down on every tick, and start a second one on top of it.
///
/// MUST MATCH `model_router.config.resolve_port` (the first two steps are its
/// order; the third is this workspace's own memory, which
/// `vco_lib.vscode_settings.resolve_gateway_ports` also reads).
pub fn resolve_port() -> u16 {
    if let Ok(raw) = std::env::var(PORT_ENV) {
        if let Ok(v) = raw.trim().parse::<u16>() {
            if v > 0 {
                return v;
            }
        }
    }
    read_port_file(&port_path())
        .or_else(|| read_port_file(&last_port_path()))
        .unwrap_or(DEFAULT_GATEWAY_PORT)
}

/// The daemon's recorded host: the first non-blank line of
/// [`host_path`], or `None` (absent, empty — the daemon has not run here,
/// or its record is unreadable).
pub fn recorded_host() -> Option<String> {
    std::fs::read_to_string(host_path())
        .ok()?
        .lines()
        .map(str::trim)
        .find(|l| !l.is_empty())
        .map(str::to_string)
}

/// The address the daemon binds as THIS process's environment says —
/// [`HOST_ENV`] when set to a non-blank value, else nothing.
pub fn env_host() -> Option<String> {
    std::env::var(HOST_ENV)
        .ok()
        .map(|h| h.trim().to_string())
        .filter(|h| !h.is_empty())
}

/// The gateway's EFFECTIVE host: the one its daemon RECORDED (the daemon's
/// own `model_router.config.resolve_host`, which is what it bound), else
/// this process's [`HOST_ENV`], else [`DEFAULT_HOST`]. The record wins
/// because the daemon's environment need not equal the reader's. Read the
/// way `resolve_host` reads the variable (trimmed, blank = unset). The
/// loopback-refusal is the DAEMON's to make: an unpinned or unusable value
/// only means the caller's probe finds nothing to ask ([`gateway_targets`])
/// — except a recorded one, which is skipped when unusable
/// ([`resolve_host_with`]).
pub fn resolve_host() -> String {
    resolve_host_with(recorded_host(), env_host())
}

/// [`resolve_host`] with both sources injected.
///
/// A recorded value that names no address a probe may ask ([`gateway_targets`]
/// refuses it) is no evidence and is SKIPPED: the daemon refuses to BIND such
/// a host, so it never wrote that line — the record is damaged. Obeyed, it
/// answered every port check "not free", refused every start, and left no
/// daemon able to run and rewrite it. The environment pin gets no such
/// pardon: it is this process's own configuration, and its refusal is the
/// caller's to see.
pub fn resolve_host_with(recorded: Option<String>, env_host: Option<String>) -> String {
    let trim = |value: String| {
        let value = value.trim().to_string();
        (!value.is_empty()).then_some(value)
    };
    recorded
        .and_then(trim)
        .filter(|record| gateway_targets(record).is_ok())
        .or(env_host.and_then(trim))
        .unwrap_or_else(|| DEFAULT_HOST.to_string())
}

/// Why a host names no address a probe may ask. The daemon refuses to BIND
/// such a host (`model_router.config.HostNotLoopbackError`), so nothing is
/// probed and nothing can be called silent.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct NotLoopback;

/// Every loopback address a gateway binding `host` serves on — the SAME
/// rule the daemon binds by (`model_router.__main__._bind_socket`: EVERY
/// distinct address `getaddrinfo` returns for the host, all-or-nothing).
/// A literal is that one address; a NAME is every address it resolves to,
/// and every one of them must be loopback or the host is [`NotLoopback`]
/// (`model_router.config.is_loopback`). Deduplicated, in resolver order.
/// The ONE home of that rule: the hub's watchdog and the launcher's own
/// port check both ask it, so they cannot disagree about which addresses
/// are the gateway's.
pub fn gateway_targets(host: &str) -> Result<Vec<std::net::IpAddr>, NotLoopback> {
    if let Ok(ip) = host.parse::<std::net::IpAddr>() {
        return literal_targets(ip);
    }
    let resolved: Result<Vec<std::net::IpAddr>, std::io::Error> = (host, 0u16)
        .to_socket_addrs()
        .map(|addrs| addrs.map(|a| a.ip()).collect());
    targets_from(&resolved.unwrap_or_default())
}

/// A literal host: loopback is probed, anything else is refused.
fn literal_targets(ip: std::net::IpAddr) -> Result<Vec<std::net::IpAddr>, NotLoopback> {
    targets_from(&[ip])
}

/// The loopback-only, all-or-nothing rule over the addresses a host names.
fn targets_from(resolved: &[std::net::IpAddr]) -> Result<Vec<std::net::IpAddr>, NotLoopback> {
    if resolved.is_empty() || !resolved.iter().all(|ip| ip.is_loopback()) {
        return Err(NotLoopback);
    }
    let mut targets = Vec::with_capacity(resolved.len());
    for ip in resolved {
        if !targets.contains(ip) {
            targets.push(*ip);
        }
    }
    Ok(targets)
}

/// [`gateway_targets`] with the name resolution injected: `host` as a
/// literal is decided here, a name's addresses come from `resolve`.
pub fn targets_with(
    host: &str,
    resolve: impl FnOnce(&str) -> Result<Vec<std::net::IpAddr>, NotLoopback>,
) -> Result<Vec<std::net::IpAddr>, NotLoopback> {
    match host.parse::<std::net::IpAddr>() {
        Ok(ip) => literal_targets(ip),
        Err(_) => resolve(host).and_then(|addrs| targets_from(&addrs)),
    }
}

/// Can a gateway that binds every address in `targets` bind `port` — does a
/// listener bind each of them right now? Asked with
/// `child_supervision::single_address_binds`, the one bind primitive.
pub fn gateway_binds(port: u16, targets: &[std::net::IpAddr]) -> bool {
    gateway_binds_with(targets, |ip| {
        crate::services::child_supervision::single_address_binds(&ip.to_string(), port)
    })
}

/// [`gateway_binds`] with the one-address bind probe injected.
pub fn gateway_binds_with(
    targets: &[std::net::IpAddr],
    binds: impl FnMut(&std::net::IpAddr) -> bool,
) -> bool {
    !targets.is_empty() && targets.iter().all(binds)
}

/// Can a gateway bind `port` on every loopback address its EFFECTIVE host
/// names ([`resolve_host`], [`gateway_targets`])? `false` for a host that is
/// not loopback: a gateway binds nothing there, so nothing is free for it.
/// The launcher's own port check and the hub's watchdog ask this same
/// question of the same addresses.
pub fn gateway_port_binds(port: u16) -> bool {
    match gateway_targets(&resolve_host()) {
        Ok(targets) => gateway_binds(port, &targets),
        Err(NotLoopback) => false,
    }
}

/// The loopback base URL for a gateway on `port`.
///
/// `127.0.0.1`, never `localhost`: the gateway REFUSES a non-loopback bind and
/// rejects any request whose peer is not loopback, and `localhost` can resolve
/// to a routable address on a misconfigured host — a probe URL that does not
/// match the bind is a probe that reports the wrong thing.
pub fn base_url(port: u16) -> String {
    format!("http://127.0.0.1:{}", port)
}

/// `/health` URL for a gateway on `port`.
pub fn health_url(port: u16) -> String {
    format!("{}/health", base_url(port))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The repo root, from this crate's manifest dir. `None` when the sources
    /// are not beside the build (a packaged binary).
    fn repo_root() -> Option<PathBuf> {
        Path::new(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .and_then(Path::parent)
            .and_then(Path::parent)
            .map(Path::to_path_buf)
    }

    #[test]
    fn port_file_reader_is_damage_tolerant() {
        let dir = tempfile::tempdir().unwrap();
        let good = dir.path().join("good");
        std::fs::write(&good, "11460\n").unwrap();
        assert_eq!(read_port_file(&good), Some(11460));

        let empty = dir.path().join("empty");
        std::fs::write(&empty, "").unwrap();
        assert_eq!(read_port_file(&empty), None);

        let junk = dir.path().join("junk");
        std::fs::write(&junk, "not-a-port\n").unwrap();
        assert_eq!(read_port_file(&junk), None);

        let zero = dir.path().join("zero");
        std::fs::write(&zero, "0\n").unwrap();
        assert_eq!(read_port_file(&zero), None, "0 is not a port");

        assert_eq!(read_port_file(&dir.path().join("absent")), None);
    }

    #[test]
    fn health_url_is_loopback_and_carries_the_resolved_port() {
        assert_eq!(base_url(11437), "http://127.0.0.1:11437");
        assert_eq!(health_url(11437), "http://127.0.0.1:11437/health");
        assert!(!health_url(11436).contains("localhost"));
        assert!(!health_url(11436).contains("0.0.0.0"));
    }

    #[test]
    fn the_bind_address_defaults_to_the_daemons_own_loopback_literal() {
        // Only the unpinned case: another test in this process may hold the
        // env var, and a pinned value is the daemon's to validate; and with
        // no daemon record on this machine's state dir.
        use crate::test_env::with_state_dir;
        with_state_dir(|_root| {
            if std::env::var(HOST_ENV).is_err() {
                assert_eq!(resolve_host(), DEFAULT_HOST);
            }
        });
        assert!(DEFAULT_HOST.parse::<std::net::IpAddr>().is_ok());
    }

    // ----- the daemon's effective host and the addresses it serves on -----

    #[test]
    fn the_recorded_host_wins_over_the_environment_and_the_default() {
        assert_eq!(
            resolve_host_with(Some("::1".into()), Some("localhost".into())),
            "::1",
            "the daemon's own record beats whatever the reader's environment says"
        );
        assert_eq!(
            resolve_host_with(None, Some(" localhost ".into())),
            "localhost"
        );
        assert_eq!(resolve_host_with(None, Some("  ".into())), DEFAULT_HOST);
        assert_eq!(resolve_host_with(None, None), DEFAULT_HOST);
        assert_eq!(
            resolve_host_with(Some("localhost".into()), None),
            "localhost"
        );
    }

    #[test]
    fn a_damaged_host_record_names_no_loopback_address_and_is_skipped() {
        // Literals only: the test must not ask a resolver anything.
        let lan = "192.0.2.10";
        for damaged in [lan, "0.0.0.0"] {
            assert_eq!(
                resolve_host_with(Some(damaged.into()), None),
                DEFAULT_HOST,
                "{damaged}: a record no daemon could have written is no record"
            );
            assert_eq!(
                resolve_host_with(Some(damaged.into()), Some("::1".into())),
                "::1",
                "{damaged}: the environment pin is the next evidence"
            );
        }
        // The environment pin is NOT given that pardon.
        assert_eq!(resolve_host_with(None, Some(lan.into())), lan);
    }

    #[test]
    fn a_damaged_host_record_reads_as_no_record() {
        use crate::test_env::with_state_dir;
        with_state_dir(|root| {
            assert_eq!(recorded_host(), None, "absent");
            let path = root.join(HOST_BASENAME);
            assert_eq!(path, host_path());
            std::fs::write(&path, "\n \n").unwrap();
            assert_eq!(recorded_host(), None, "blank lines only");
            std::fs::write(&path, "localhost\n").unwrap();
            assert_eq!(recorded_host().as_deref(), Some("localhost"));
            std::fs::write(&path, "::1").unwrap();
            assert_eq!(
                recorded_host().as_deref(),
                Some("::1"),
                "no trailing newline"
            );
        });
    }

    const V6: std::net::IpAddr = std::net::IpAddr::V6(std::net::Ipv6Addr::LOCALHOST);
    const V4: std::net::IpAddr = std::net::IpAddr::V4(std::net::Ipv4Addr::LOCALHOST);

    #[test]
    fn a_literal_host_is_its_own_address_and_a_non_loopback_one_is_refused() {
        assert_eq!(
            targets_with("127.0.0.1", |_| panic!("a literal is never resolved")),
            Ok(vec![V4])
        );
        assert_eq!(
            targets_with("::1", |_| panic!("a literal is never resolved")),
            Ok(vec![V6])
        );
        // The daemon refuses to bind these (`HostNotLoopbackError`), so a
        // probe must refuse them too — never probe, never call them silent.
        for refused in ["0.0.0.0", "::", "192.0.2.1"] {
            assert_eq!(
                targets_with(refused, |_| panic!("must be refused before resolving")),
                Err(NotLoopback)
            );
        }
    }

    #[test]
    fn a_name_is_every_loopback_address_it_resolves_to_and_only_loopback() {
        assert_eq!(
            targets_with("localhost", |_| Ok(vec![V6, V4])),
            Ok(vec![V6, V4]),
            "the daemon binds every address the name has, in resolver order"
        );
        assert_eq!(
            targets_with("localhost", |_| Ok(vec![V4, V4])),
            Ok(vec![V4]),
            "deduplicated"
        );
        // One non-loopback answer refuses the whole host, as `is_loopback` does.
        assert_eq!(
            targets_with("localhost", |_| Ok(vec![V4, "192.0.2.1".parse().unwrap()])),
            Err(NotLoopback)
        );
        assert_eq!(
            targets_with("localhost", |_| Ok(vec![])),
            Err(NotLoopback),
            "a name that resolves to nothing"
        );
        assert_eq!(
            targets_with("localhost", |_| Err(NotLoopback)),
            Err(NotLoopback),
            "a name that does not resolve"
        );
    }

    #[test]
    fn localhost_resolves_to_loopback_addresses_on_this_machine() {
        // The real resolver, on the one name the daemon documents: whatever
        // it answers here must be loopback and non-empty, or the watchdog
        // could never settle a `localhost` gateway on this machine.
        let targets = gateway_targets("localhost").expect("localhost is loopback");
        assert!(!targets.is_empty());
        assert!(targets.iter().all(|ip| ip.is_loopback()), "{targets:?}");
        assert_eq!(gateway_targets(DEFAULT_HOST).ok(), Some(vec![V4]));
        assert_eq!(gateway_targets("192.0.2.1"), Err(NotLoopback));
    }

    #[test]
    fn a_gateway_binds_only_when_every_one_of_its_addresses_binds() {
        use std::cell::Cell;
        let asked = Cell::new(0);
        let both = |_: &std::net::IpAddr| {
            asked.set(asked.get() + 1);
            true
        };
        assert!(gateway_binds_with(&[V6, V4], both));
        assert_eq!(asked.get(), 2);
        let none = |_: &std::net::IpAddr| true;
        assert!(
            !gateway_binds_with(&[], none),
            "no address is nothing to bind"
        );
        assert!(
            !gateway_binds_with(&[V6, V4], |ip| *ip == V6),
            "the IPv4 address is held"
        );
        assert!(
            !gateway_binds_with(&[V6, V4], |ip| *ip == V4),
            "the IPv6 address is held"
        );
    }

    /// The (C)-tier mirror's obligation: these literals must still be the ones
    /// the DAEMON uses. Reads the Python source.
    ///
    /// This is the ONE parity pin for the port chain now. Before v0.2.95 the
    /// hub carried a second copy of both the constants and this test, and that
    /// test read the LAUNCHER'S source as well — a three-way agreement
    /// maintained by hand. The Rust side is one home; this pins it to Python.
    #[test]
    fn the_literals_still_match_the_gateway_package() {
        let Some(repo) = repo_root() else { return };
        let py_path = repo.join("claude_mcp_servers/model_router/config.py");
        // Packaged builds do not ship sources; skip rather than fail there.
        if !py_path.is_file() {
            return;
        }
        let py = std::fs::read_to_string(py_path).unwrap();
        for needle in [
            format!("DEFAULT_PORT = {}", DEFAULT_GATEWAY_PORT),
            format!("_PORT_BASENAME = \"{}\"", PORT_BASENAME),
            format!("LAST_PORT_BASENAME = \"{}\"", LAST_PORT_BASENAME),
            format!("SERVICE_NAME = \"{}\"", GATEWAY_SERVICE),
            // The env name is read inline rather than declared as a constant,
            // so this pins the expression the daemon actually evaluates (the
            // shared reader `vco_lib.env_values.env_int` since v0.2.102).
            format!("env_int(\"{}\"", PORT_ENV),
            format!("DEFAULT_HOST = \"{}\"", DEFAULT_HOST),
            format!("os.environ.get(\"{}\")", HOST_ENV),
            // The daemon's recorded host and the loopback-only
            // half of the loopback-target rule `gateway_targets` mirrors.
            format!("_HOST_BASENAME = \"{}\"", HOST_BASENAME),
            "def is_loopback(host: str) -> bool:".to_string(),
        ] {
            assert!(
                py.contains(&needle),
                "the mirrored constant `{}` is no longer in \
                 claude_mcp_servers/model_router/config.py — move BOTH sides, \
                 or every Rust reader probes a port nothing serves",
                needle
            );
        }
        // The other half lives where the daemon binds: every address the
        // host names, and the write of the host record beside the port file.
        let main_path = repo.join("claude_mcp_servers/model_router/__main__.py");
        if !main_path.is_file() {
            return;
        }
        let py = std::fs::read_to_string(main_path).unwrap();
        for needle in [
            "socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)".to_string(),
            "_write_owner_only(host_path()".to_string(),
        ] {
            assert!(
                py.contains(&needle),
                "the mirrored rule `...{needle}...` is no longer in \
                 claude_mcp_servers/model_router/__main__.py — move BOTH sides, \
                 or the probes ask addresses the gateway does not serve",
            );
        }
    }
}
