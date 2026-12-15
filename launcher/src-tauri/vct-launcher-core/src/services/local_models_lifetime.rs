// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools
//! How long the local model server keeps a model loaded after VCO last used
//! it (v0.2.106, owner ruling 2026-11-11: "the hub manages unloading"; on
//! llama.cpp's router since v0.2.111).
//!
//! The ONE owner of a model's idle time is `vct-hub` (`vct_hub::local_models_lifetime`):
//! it watches the local model server (`GET /models` status and each loaded
//! model's `/slots`) and unloads a model (`POST /models/unload`) once no
//! request has used it for the idle time the user picked in Preferences. The
//! server's own timer is OFF (the router preset's `sleep-idle-seconds` is
//! `-1`, v0.2.111): measured on build b13119, it fires in each model's child
//! whatever the hub does and releases the weights, so it would unload a model
//! the user said to keep. This module is what the hub and the launcher share:
//!
//! * the numbers in `vco_lib/local_model_lifetime.toml` — the default idle
//!   time and the largest one the hub accepts;
//! * the `app_state` key the preference lives in, and its "never" value;
//! * the ONE duration parser (Preferences validates with it, the hub resolves
//!   with it), so a value the GUI accepts is a value the hub honours.
//!
//! Which models are never unloaded for being idle is the Keep loaded list
//! (`local_models_keep_loaded`, beside this module).

use std::sync::OnceLock;

use crate::db::Db;

/// `app_state` key holding the idle time (a duration string, e.g. `"10m"`).
/// Absent = [`LifetimeTable::default_idle_secs`].
pub const IDLE_APP_STATE_KEY: &str = "local_models.idle_unload";

/// The stored idle time that means the hub never unloads a model for being idle.
pub const NEVER: &str = "never";

/// The shared table, compiled in (path pinned by
/// `tests/test_v02106_ollama_hub_lifetime.py`).
const LIFETIME_TOML: &str = include_str!("../../../../../vco_lib/local_model_lifetime.toml");

/// The parsed numbers of `vco_lib/local_model_lifetime.toml`, in seconds.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct LifetimeTable {
    /// The hub's idle time when Preferences holds no value.
    pub default_idle_secs: u64,
    /// The largest idle time the hub accepts as a duration.
    pub max_idle_secs: u64,
}

fn parse_table(text: &str) -> Result<LifetimeTable, String> {
    let doc: toml::Table = text
        .parse()
        .map_err(|e| format!("local_model_lifetime.toml: {e}"))?;
    let get = |key: &str| -> Result<u64, String> {
        let raw = doc
            .get(key)
            .and_then(|v| v.as_str())
            .ok_or_else(|| format!("local_model_lifetime.toml: `{key}` missing or not a string"))?;
        parse_duration_secs(raw).map_err(|e| format!("local_model_lifetime.toml: `{key}`: {e}"))
    };
    let table = LifetimeTable {
        default_idle_secs: get("default_idle")?,
        max_idle_secs: get("max_idle")?,
    };
    if table.default_idle_secs > table.max_idle_secs {
        return Err("local_model_lifetime.toml: default_idle exceeds max_idle".into());
    }
    Ok(table)
}

/// The compiled-in table. The file ships in the same checkout and is pinned
/// by tests, so a parse failure is a build defect, not a runtime condition.
pub fn table() -> LifetimeTable {
    static TABLE: OnceLock<LifetimeTable> = OnceLock::new();
    *TABLE.get_or_init(|| parse_table(LIFETIME_TOML).expect("vco_lib/local_model_lifetime.toml"))
}

/// Parse a duration: `"0"`, a whole number of seconds (`"90"`), or whole
/// `h`/`m`/`s` units (`"10m"`, `"1h"`, `"1m30s"`). Negative values, fractions
/// and other units are refused. [`NEVER`] is not a duration and is refused
/// here: it is the idle setting's own value, read by [`parse_idle_secs`].
pub fn parse_duration_secs(raw: &str) -> Result<u64, String> {
    let s = raw.trim();
    if s.is_empty() {
        return Err("empty duration".into());
    }
    if s.bytes().all(|b| b.is_ascii_digit()) {
        return s.parse::<u64>().map_err(|e| format!("'{raw}': {e}"));
    }
    let mut total: u64 = 0;
    let mut digits = String::new();
    let mut saw_unit = false;
    for ch in s.chars() {
        if ch.is_ascii_digit() {
            digits.push(ch);
            continue;
        }
        let mult = match ch {
            'h' => 3600,
            'm' => 60,
            's' => 1,
            _ => {
                return Err(format!(
                "'{raw}' is not a duration (use whole hours/minutes/seconds, e.g. 10m, 90s, 1m30s)"
            ))
            }
        };
        if digits.is_empty() {
            return Err(format!("'{raw}': a unit without a number"));
        }
        let n: u64 = digits.parse().map_err(|e| format!("'{raw}': {e}"))?;
        total = total
            .checked_add(
                n.checked_mul(mult)
                    .ok_or_else(|| format!("'{raw}' is too long"))?,
            )
            .ok_or_else(|| format!("'{raw}' is too long"))?;
        digits.clear();
        saw_unit = true;
    }
    if !digits.is_empty() || !saw_unit {
        return Err(format!("'{raw}': a number without a unit (h, m or s)"));
    }
    Ok(total)
}

/// The idle time a stored value means: `Ok(None)` for [`NEVER`] (the hub
/// unloads nothing for being idle), `Ok(Some(secs))` for a duration.
pub fn parse_idle_secs(raw: &str) -> Result<Option<u64>, String> {
    if raw.trim() == NEVER {
        return Ok(None);
    }
    parse_duration_secs(raw).map(Some)
}

/// `secs` in the shortest form: `0`, `45s`, `10m`, `1m30s`, `1h`.
pub fn format_secs(secs: u64) -> String {
    if secs == 0 {
        return "0".into();
    }
    let (h, m, s) = (secs / 3600, (secs % 3600) / 60, secs % 60);
    let mut out = String::new();
    if h > 0 {
        out.push_str(&format!("{h}h"));
    }
    if m > 0 {
        out.push_str(&format!("{m}m"));
    }
    if s > 0 {
        out.push_str(&format!("{s}s"));
    }
    out
}

/// An idle time as stored and shown: [`NEVER`], or [`format_secs`].
pub fn format_idle(secs: Option<u64>) -> String {
    match secs {
        None => NEVER.to_string(),
        Some(s) => format_secs(s),
    }
}

/// Validate a Preferences value: [`NEVER`], or a duration within `0..=max_idle`.
/// Returns the normalised string to store and what it means.
pub fn validate_idle(raw: &str) -> Result<(String, Option<u64>), String> {
    let secs = parse_idle_secs(raw)?;
    let max = table().max_idle_secs;
    if secs.is_some_and(|s| s > max) {
        return Err(format!(
            "'{}' is longer than the {} the hub accepts. Pick Never to unload nothing, or add \
             the model to the Keep loaded list to keep that one loaded.",
            raw.trim(),
            format_secs(max)
        ));
    }
    Ok((format_idle(secs), secs))
}

/// The idle time in force, and where it came from.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct IdleSetting {
    /// `None` = [`NEVER`]: the hub unloads nothing for being idle.
    pub secs: Option<u64>,
    /// The stored Preferences value, verbatim (`None` = no row).
    pub stored: Option<String>,
    /// `true` when a stored value could not be honoured (unparseable or out
    /// of range) and the default applies instead.
    pub stored_invalid: bool,
}

/// Resolve the idle time from a stored value (`None` = no row).
pub fn resolve_idle(stored: Option<String>) -> IdleSetting {
    let default = table().default_idle_secs;
    match stored.as_deref().map(str::trim).filter(|s| !s.is_empty()) {
        None => IdleSetting {
            secs: Some(default),
            stored,
            stored_invalid: false,
        },
        Some(v) => match validate_idle(v) {
            Ok((_, secs)) => IdleSetting {
                secs,
                stored,
                stored_invalid: false,
            },
            Err(_) => IdleSetting {
                secs: Some(default),
                stored,
                stored_invalid: true,
            },
        },
    }
}

/// [`resolve_idle`] reading launcher.db. Poison-tolerant (the hub's task
/// calls it on every tick).
pub fn idle_from_db(db: &Db) -> IdleSetting {
    resolve_idle(db.app_state_get_nonpanicking(IDLE_APP_STATE_KEY))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_shipped_table_parses_and_is_consistent() {
        let t = table();
        assert_eq!(
            t.default_idle_secs,
            10 * 60,
            "unset must equal the pre-v0.2.106 10m"
        );
        assert_eq!(t.max_idle_secs, 30 * 60);
    }

    /// v0.2.111: the server's own timer is off, so a duration longer than
    /// every idle time has nothing to guard against any more — the table
    /// parses, and nothing in Rust reads the key.
    #[test]
    fn the_table_no_longer_needs_a_caller_keep_alive_above_max_idle() {
        let same = "caller_keep_alive = \"30m\"\ndefault_idle = \"10m\"\nmax_idle = \"30m\"\n";
        assert!(parse_table(same).is_ok(), "{same}");
    }

    #[test]
    fn a_table_whose_default_exceeds_its_max_is_refused() {
        let bad = "default_idle = \"45m\"\nmax_idle = \"30m\"\n";
        assert!(parse_table(bad).is_err());
    }

    #[test]
    fn durations_parse() {
        assert_eq!(parse_duration_secs("0").unwrap(), 0);
        assert_eq!(parse_duration_secs("90").unwrap(), 90);
        assert_eq!(parse_duration_secs("10m").unwrap(), 600);
        assert_eq!(parse_duration_secs(" 1m30s ").unwrap(), 90);
        assert_eq!(parse_duration_secs("1h").unwrap(), 3600);
        for bad in ["", "-1", "never", "1.5m", "10x", "m", "10m5", "5ms", "abc"] {
            assert!(parse_duration_secs(bad).is_err(), "{bad:?} must be refused");
        }
    }

    /// "never" is the idle setting's own value, not a duration.
    #[test]
    fn never_is_an_idle_time_and_no_duration() {
        assert_eq!(parse_idle_secs(" never ").unwrap(), None);
        assert_eq!(parse_idle_secs("2m").unwrap(), Some(120));
        assert!(parse_idle_secs("forever").is_err());
        assert_eq!(format_idle(None), NEVER);
        assert_eq!(format_idle(Some(600)), "10m");
    }

    #[test]
    fn format_round_trips() {
        for secs in [0, 45, 90, 600, 1800, 3600, 3725] {
            assert_eq!(parse_duration_secs(&format_secs(secs)).unwrap(), secs);
        }
        assert_eq!(format_secs(600), "10m");
        assert_eq!(format_secs(90), "1m30s");
    }

    /// The field may offer "never": the hub accepts it as an idle time, and
    /// a duration above the maximum names the two ways to keep a model loaded.
    #[test]
    fn validate_accepts_never_and_caps_a_duration_at_max_idle() {
        assert!(validate_idle("600").unwrap().0 == "10m");
        assert!(validate_idle("30m").is_ok());
        assert!(
            validate_idle(" never ").is_ok(),
            "never is a valid idle time"
        );
        assert!(validate_idle("31m").is_err());
        let err = validate_idle("31m").unwrap_err();
        assert!(
            err.contains("Never") && err.contains("Keep loaded"),
            "{err}"
        );
        assert!(validate_idle("-1").is_err());
    }

    #[test]
    fn validate_normalises_and_stores_never_as_never() {
        assert_eq!(
            validate_idle(" never ").unwrap(),
            (NEVER.to_string(), None),
            "stored as never"
        );
        assert_eq!(validate_idle("30m").unwrap().1, Some(1800));
    }

    #[test]
    fn resolve_idle_defaults_and_flags_invalid_rows() {
        assert_eq!(resolve_idle(None).secs, Some(600));
        assert!(!resolve_idle(None).stored_invalid);
        assert_eq!(resolve_idle(Some("2m".into())).secs, Some(120));
        let bad = resolve_idle(Some("forever".into()));
        assert_eq!(bad.secs, Some(600));
        assert!(bad.stored_invalid);
        assert_eq!(resolve_idle(Some("0".into())).secs, Some(0));
    }

    /// The user can say "never" and the hub honours it: nothing is invalid,
    /// and the idle time is "no idle time".
    #[test]
    fn never_is_a_valid_stored_idle_time() {
        let st = resolve_idle(Some(NEVER.into()));
        assert!(
            !st.stored_invalid,
            "never must not fall back to the default"
        );
        assert!(st.secs.is_none());
        assert_eq!(format_idle(st.secs), NEVER);
    }

    #[test]
    fn idle_from_db_round_trip() {
        let db = Db::open_in_memory().expect("db");
        assert_eq!(idle_from_db(&db).secs, Some(600));
        db.app_state_set(IDLE_APP_STATE_KEY, "5m").unwrap();
        assert_eq!(idle_from_db(&db).secs, Some(300));
        assert!(db.app_state_delete(IDLE_APP_STATE_KEY).unwrap());
        assert_eq!(idle_from_db(&db).secs, Some(600));
    }

    /// What the command stores for "never" is what the hub resolves.
    #[test]
    fn idle_from_db_reads_never() {
        let db = Db::open_in_memory().expect("db");
        db.app_state_set(IDLE_APP_STATE_KEY, NEVER).unwrap();
        let st = idle_from_db(&db);
        assert!(!st.stored_invalid && st.secs.is_none());
    }
}
