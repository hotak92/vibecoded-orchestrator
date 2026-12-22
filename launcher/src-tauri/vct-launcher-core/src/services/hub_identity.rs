// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools

//! Is the pid in `hub.pid` really the hub? — asked before anything is
//! signalled or terminated on that pid's account, and before the hub counts
//! as running ([`pid_is_hub`]).
//!
//! `hub.pid` survives a crash or a power cut, and after a reboot its pid can
//! belong to any other process of the same user. A live pid is therefore not
//! an identity; the executable's file name is. ONE rule for every forced
//! stop: `vct-hub --stop` (`vct_hub::lifecycle`), the launcher's update stop
//! (`commands::installer`), the launcher's hub sweep
//! (`commands::update_gate`). `vco_lib/hub_process.py` is its Python twin
//! for `install.py`, which must work with no hub binary on disk; both run
//! `tests/fixtures/hub_exe_name_cases.json`. MUST MATCH that file.
//!
//! Three answers, three actions:
//!
//! * [`HubIdentity::Hub`] — it may be stopped.
//! * [`HubIdentity::NotHub`] — the lockfile is stale: the process is left
//!   alone and the hub counts as not running.
//! * [`HubIdentity::Unreadable`] — nobody can tell: nothing is stopped and
//!   the lockfile stays.
//!
//! The third blocks no stop that would have worked. For a process this user
//! may terminate, the executable is readable on every OS; it is unreadable
//! for another user's process (whose termination is denied too) and for one
//! that has already exited (which a termination does not change).

use std::path::{Path, PathBuf};

use crate::process::{pid_is_alive, process_exe};

/// What the executable of a pid says about it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum HubIdentity {
    Hub,
    /// Provably another program: its executable.
    NotHub(PathBuf),
    /// The executable could not be read.
    Unreadable,
}

/// Is `name` the file name of a hub executable on this OS?
pub fn hub_exe_name_match(name: &str) -> bool {
    hub_exe_name_match_on(name, cfg!(windows))
}

/// [`hub_exe_name_match`] with the OS as an argument, so every OS's rule is
/// tested on every OS. The whole name must match, never a substring. Two
/// spellings of a RUNNING hub whose file changed under it count as well:
/// Linux's ` (deleted)` (the binary was replaced on disk) and the
/// `.old-<pid>` name an update sets a binary aside under.
pub fn hub_exe_name_match_on(name: &str, windows: bool) -> bool {
    let name = name.strip_suffix(" (deleted)").unwrap_or(name);
    let name = match name.rsplit_once(".old-") {
        Some((stem, pid)) if !pid.is_empty() && pid.bytes().all(|b| b.is_ascii_digit()) => stem,
        _ => name,
    };
    if windows {
        name.eq_ignore_ascii_case("vct-hub") || name.eq_ignore_ascii_case("vct-hub.exe")
    } else {
        name == "vct-hub"
    }
}

/// The identity an executable path stands for.
pub fn classify_exe(exe: Option<&Path>) -> HubIdentity {
    match exe.and_then(|p| Some((p, p.file_name()?))) {
        Some((_, name)) if hub_exe_name_match(&name.to_string_lossy()) => HubIdentity::Hub,
        Some((path, _)) => HubIdentity::NotHub(path.to_path_buf()),
        None => HubIdentity::Unreadable,
    }
}

/// The identity of the process running as `pid`.
pub fn hub_identity(pid: u32) -> HubIdentity {
    classify_exe(process_exe(pid).as_deref())
}

/// Does a running hub own `pid`? — the question behind "already running"
/// (`vct-hub --start-if-not-running` / `--status` / the lockfile claim, the
/// launcher's tray). A pid that is alive but not provably the hub is NOT one:
/// taken for the hub, a reused pid would keep every hub from starting.
/// [`HubIdentity::Unreadable`] is a no here as well: the hub is this user's
/// process, whose executable is readable (see the module docs), and starting
/// a hub harms nothing that is running.
pub fn pid_is_hub(pid: u32) -> bool {
    pid_is_alive(pid) && hub_identity(pid) == HubIdentity::Hub
}

/// Remove the lockfile at `path` only while its first line still names
/// `pid`: a hub started since then has written its own pid there, and that
/// claim is not ours to delete. Absent or unreadable: left alone.
pub fn remove_lockfile_naming(path: &Path, pid: u32) -> std::io::Result<()> {
    let named = std::fs::read_to_string(path)
        .ok()
        .and_then(|raw| raw.lines().next()?.trim().parse::<u32>().ok());
    if named != Some(pid) {
        return Ok(());
    }
    match std::fs::remove_file(path) {
        Err(e) if e.kind() != std::io::ErrorKind::NotFound => Err(e),
        _ => Ok(()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_shared_name_table_holds() {
        let table = Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../../../tests/fixtures/hub_exe_name_cases.json");
        let doc: serde_json::Value =
            serde_json::from_str(&std::fs::read_to_string(table).unwrap()).unwrap();
        let cases = doc["cases"].as_array().unwrap();
        assert!(cases.len() > 15);
        for case in cases {
            assert_eq!(
                hub_exe_name_match_on(
                    case["name"].as_str().unwrap(),
                    case["windows"].as_bool().unwrap()
                ),
                case["hub"].as_bool().unwrap(),
                "{case}"
            );
        }
    }

    #[test]
    fn an_exe_path_is_the_hub_another_program_or_unreadable() {
        let hub = Path::new("/opt/vco/dist").join(if cfg!(windows) { "vct-hub.exe" } else { "vct-hub" });
        assert_eq!(classify_exe(Some(&hub)), HubIdentity::Hub);
        // The directory does not make a hub.
        let other = Path::new("/opt/vct-hub/python3");
        assert_eq!(classify_exe(Some(other)), HubIdentity::NotHub(other.into()));
        assert_eq!(classify_exe(None), HubIdentity::Unreadable);
    }

    #[test]
    fn a_live_process_that_is_not_the_hub_reads_as_not_the_hub() {
        // This test binary.
        assert!(matches!(hub_identity(std::process::id()), HubIdentity::NotHub(_)));
        assert!(!pid_is_hub(std::process::id()));
        assert_eq!(hub_identity(u32::MAX), HubIdentity::Unreadable);
        assert!(!pid_is_hub(u32::MAX));
    }

    #[test]
    fn a_lockfile_is_removed_only_while_it_names_the_pid() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("hub.pid");
        // A new hub's claim is left alone; so is a file nobody can parse.
        for other in ["77\n0.2.112\n", "junk\n", ""] {
            std::fs::write(&path, other).unwrap();
            remove_lockfile_naming(&path, 42).unwrap();
            assert_eq!(std::fs::read_to_string(&path).unwrap(), other);
        }
        std::fs::write(&path, "42\n0.2.112\n").unwrap();
        remove_lockfile_naming(&path, 42).unwrap();
        assert!(!path.exists());
        remove_lockfile_naming(&path, 42).expect("already gone is fine");
    }
}
