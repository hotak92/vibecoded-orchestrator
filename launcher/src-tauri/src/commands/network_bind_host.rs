// SPDX-License-Identifier: AGPL-3.0-or-later
//! Preferences → Services: "Allow other devices on my network to reach VCO's
//! services" (v0.2.111, owner ruling 2026-12-16: loopback publish by default,
//! ONE opt-in widens it).
//!
//! Same shape as `commands::session_autostart`: the launcher WRITES this row
//! and never reads it for its own behaviour. The reader is
//! `vco_lib/compose_env.py::network_bind_host`, run by `install.py`, which
//! turns it into `VCT_BIND_HOST` in `infrastructure/.env` — so the switch
//! takes effect at the next `python install.py --update`, never at once.
//! The default lives in code on both sides (absent row = `127.0.0.1`); only
//! the two values below are ever written, and anything else a hand-edited
//! row holds is shown as invalid and read as loopback by the Python reader.
//!
//! Everything here describes the STORED row. The launcher never reads the
//! running services (they follow whatever the last update wrote), so no
//! field says what is live. A read that FAILS is an `Err`, never "no row":
//! the page shows an error state and keeps the switch disabled instead of
//! rendering a broken database as OFF.

use serde::Serialize;
use tauri::{command, State};

use crate::db::Db;

/// `app_state` key holding the preference.
///
/// MUST MATCH `vco_lib/launcher_db_reader.py::APP_STATE_KEY_NETWORK_BIND_HOST`
/// (pinned on the Python side by `tests/test_v02111_pn6_gui_parity.py`).
pub const APP_STATE_NETWORK_BIND_HOST: &str = "network.bind_host";

/// Loopback: the services answer this machine only (the shipped default).
///
/// MUST MATCH `vco_lib/compose_env.py::BIND_HOST_LOOPBACK`.
pub const BIND_HOST_LOOPBACK: &str = "127.0.0.1";

/// Every interface: the user's deliberate opt-in.
///
/// MUST MATCH `vco_lib/compose_env.py::BIND_HOST_ALL`.
pub const BIND_HOST_ALL: &str = "0.0.0.0";

/// What the Preferences toggle shows.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct NetworkBindHostState {
    /// The stored value (`None` = no row: the default applies).
    pub stored: Option<String>,
    /// Whether the STORED preference asks for every interface. install.py
    /// applies it at the next update; this is not a reading of the running
    /// services.
    pub bind_all: bool,
    /// A stored value that is neither of the two (hand-edited row): the
    /// installer reads it as loopback at the next update, the GUI shows the
    /// switch OFF and names the value.
    pub stored_invalid: bool,
}

/// PURE: is `raw` one of the two values this switch may store? Accepts the
/// exact two, trimmed; refuses every other address (a narrower interface, an
/// IPv6 any, a hostname) — a wider bind than the user chose must never be
/// written, and a value the Python reader would report is never stored.
pub(crate) fn validate_bind_host(raw: &str) -> Result<&'static str, String> {
    match raw.trim() {
        BIND_HOST_LOOPBACK => Ok(BIND_HOST_LOOPBACK),
        BIND_HOST_ALL => Ok(BIND_HOST_ALL),
        other => Err(format!(
            "network.bind_host must be {BIND_HOST_LOOPBACK} or {BIND_HOST_ALL}, not {other:?}"
        )),
    }
}

fn state_from(stored: Option<String>) -> NetworkBindHostState {
    let valid = stored.as_deref().and_then(|s| validate_bind_host(s).ok());
    NetworkBindHostState {
        stored_invalid: stored.is_some() && valid.is_none(),
        bind_all: valid == Some(BIND_HOST_ALL),
        stored,
    }
}

/// Free-function core of [`get_network_bind_host`]. `Err` only when the
/// database cannot be read (`Db::app_state_get_strict`): a failed read must
/// not be mistaken for an absent row.
pub fn network_bind_host_state(db: &Db) -> Result<NetworkBindHostState, String> {
    Ok(state_from(
        db.app_state_get_strict(APP_STATE_NETWORK_BIND_HOST)?,
    ))
}

/// Validate and store ONE of the two values. Refuses anything else rather
/// than storing a value the installer would not honour. The caller switches
/// it only once the stored value was READ: nothing is written over a row
/// this build could not show.
pub fn set_network_bind_host_with_db(db: &Db, value: &str) -> Result<NetworkBindHostState, String> {
    let value = validate_bind_host(value)?;
    db.app_state_set(APP_STATE_NETWORK_BIND_HOST, value)?;
    network_bind_host_state(db)
}

#[command]
pub async fn get_network_bind_host(db: State<'_, Db>) -> Result<NetworkBindHostState, String> {
    network_bind_host_state(&db)
}

/// `value` is `127.0.0.1` or `0.0.0.0`; anything else is refused and nothing
/// is written. Takes effect at the next `python install.py --update`.
#[command]
pub async fn set_network_bind_host(
    value: String,
    db: State<'_, Db>,
) -> Result<NetworkBindHostState, String> {
    let state = set_network_bind_host_with_db(&db, &value)?;
    tracing::info!(
        "[vct] network.bind_host set to {} (applies at the next python install.py --update)",
        value
    );
    Ok(state)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_key_and_the_two_values_match_the_python_reader() {
        // Cross-language pin; the Python side asserts the same literals
        // against this file (tests/test_v02111_pn6_gui_parity.py).
        assert_eq!(APP_STATE_NETWORK_BIND_HOST, "network.bind_host");
        assert_eq!(BIND_HOST_LOOPBACK, "127.0.0.1");
        assert_eq!(BIND_HOST_ALL, "0.0.0.0");
    }

    #[test]
    fn validation_accepts_exactly_the_two_values() {
        assert_eq!(validate_bind_host("127.0.0.1").unwrap(), BIND_HOST_LOOPBACK);
        assert_eq!(validate_bind_host("0.0.0.0").unwrap(), BIND_HOST_ALL);
        assert_eq!(validate_bind_host(" 0.0.0.0 ").unwrap(), BIND_HOST_ALL);
        for refused in [
            "",
            "::",
            "*",
            "192.168.1.5",
            "localhost",
            "0.0.0.00",
            "127.0.0.2",
        ] {
            assert!(
                validate_bind_host(refused).is_err(),
                "{refused:?} must be refused"
            );
        }
    }

    #[test]
    fn no_row_means_loopback() {
        let db = Db::open_in_memory().unwrap();
        let state = network_bind_host_state(&db).unwrap();
        assert_eq!(
            state,
            NetworkBindHostState {
                stored: None,
                bind_all: false,
                stored_invalid: false
            }
        );
    }

    #[test]
    fn set_writes_the_value_and_it_reads_back() {
        let db = Db::open_in_memory().unwrap();
        let on = set_network_bind_host_with_db(&db, BIND_HOST_ALL).unwrap();
        assert!(on.bind_all);
        assert_eq!(on.stored.as_deref(), Some(BIND_HOST_ALL));
        assert_eq!(
            db.app_state_get(APP_STATE_NETWORK_BIND_HOST)
                .unwrap()
                .as_deref(),
            Some("0.0.0.0")
        );
        let off = set_network_bind_host_with_db(&db, BIND_HOST_LOOPBACK).unwrap();
        assert!(!off.bind_all);
        assert_eq!(
            db.app_state_get(APP_STATE_NETWORK_BIND_HOST)
                .unwrap()
                .as_deref(),
            Some("127.0.0.1")
        );
    }

    #[test]
    fn a_refused_value_writes_nothing() {
        let db = Db::open_in_memory().unwrap();
        let err = set_network_bind_host_with_db(&db, "::").unwrap_err();
        assert!(err.contains("network.bind_host must be"));
        assert_eq!(db.app_state_get(APP_STATE_NETWORK_BIND_HOST).unwrap(), None);
    }

    #[test]
    fn a_hand_edited_row_is_shown_invalid_and_reads_as_loopback() {
        let db = Db::open_in_memory().unwrap();
        db.app_state_set(APP_STATE_NETWORK_BIND_HOST, "0.0.0.0; rm -rf /")
            .unwrap();
        let state = network_bind_host_state(&db).unwrap();
        assert!(state.stored_invalid);
        assert!(!state.bind_all);
    }

    #[test]
    fn a_database_that_cannot_be_read_is_an_error_never_off() {
        // Kimi review 2026-12-16: `Db::app_state_get` folds every error into
        // "no row", which this switch would render as OFF with "the default".
        // Drop the table to make the read fail for real.
        let db = Db::open_in_memory().unwrap();
        db.lock().execute_batch("DROP TABLE app_state").unwrap();
        let err = network_bind_host_state(&db).unwrap_err();
        assert!(err.contains("app_state_get(network.bind_host)"), "{err}");
        // The strict reader tells "no row" and "cannot read" apart; the
        // permissive one does not (why this command does not use it).
        let whole = Db::open_in_memory().unwrap();
        assert_eq!(
            whole.app_state_get_strict("network.bind_host").unwrap(),
            None
        );
        assert!(db.app_state_get_strict("network.bind_host").is_err());
        assert_eq!(db.app_state_get("network.bind_host").unwrap(), None);
    }
}
