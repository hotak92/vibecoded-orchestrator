//! Coordination tab backend.
//!
//! Manages the per-project configuration of the `vct-coordination` module:
//! Supabase URL + service key (in keychain), team username, channels,
//! optional Telegram bridge. Provides a test_connection command that
//! probes Supabase directly from the launcher and a team_status proxy that
//! reads the coordination tables for the live activity panel.
//!
//! ─── Not released yet ────────────────────────────────────────────────
//!
//! Coordination will be an optional module; until it is released the page
//! says "coming soon" (`routes/coordination/+layout.svelte`), except on a
//! machine that already has it ([`has_coordination`]). EVERY command of this
//! module asks the same question before it reads a secret or spawns anything:
//! hiding the page alone would leave `coordination_apply_schema`, which its
//! own copy calls destructive, one typed URL away.

use serde::{Deserialize, Serialize};
use tauri::{command, State};

use crate::db::Db;
use crate::secrets::{self, SecretScope};
use vct_launcher_core::licensing::tier_rank;
use vct_launcher_core::process::CommandExt as _;
use vct_launcher_core::registered_modules;
use vct_launcher_core::secrets_file_store::Presence;

const MODULE_ID: &str = "vct-coordination";

/// Does this machine have the coordination module? Yes when a license covers
/// it (any active license, or the module's own), when the launcher installed
/// it, or when it is present and registered with Claude Code
/// (`registered_modules`). A read that fails counts as "no".
fn has_coordination(db: &Db) -> bool {
    let licensed = db.get_tier_cache().is_ok_and(|c| {
        tier_rank(&c.orchestrator_tier) > tier_rank("free")
            || c.module_licenses
                .get(MODULE_ID)
                .is_some_and(|m| m.get("tier").is_some())
    });
    let installed = || {
        db.get_global_module_install(MODULE_ID)
            .is_ok_and(|r| r.is_some())
            || db
                .list_per_project_installs_for_module(MODULE_ID)
                .is_ok_and(|r| !r.is_empty())
    };
    licensed || installed() || registered_modules::is_registered(db, MODULE_ID)
}

/// Refuse a command of this module where the module is not there.
fn require_coordination(db: &Db) -> Result<(), String> {
    if has_coordination(db) {
        Ok(())
    } else {
        Err("Team coordination is coming soon.".to_string())
    }
}

/// Whether the Coordination page is shown (else: "coming soon").
#[command]
pub async fn coordination_available(db: State<'_, Db>) -> Result<bool, String> {
    Ok(has_coordination(&db))
}

// ─── Config view + update ────────────────────────────────────────────────

#[derive(Debug, Serialize)]
pub struct CoordinationConfig {
    pub project_id: String,
    pub installed: bool,
    pub enabled: bool,
    pub supabase_url: Option<String>, // URL is not a secret — we return it
    /// Presence only, never a value — and TRI-state, not a boolean.
    ///
    /// A locked or erroring keychain used to collapse to `false` here,
    /// which the page rendered as "Required." for a key that was in fact
    /// set. The user's response to that is to re-paste the secret, which
    /// overwrites a perfectly good entry — "we could not look" and "it is
    /// not there" ask for opposite actions, so they cannot share a state.
    /// Same `Presence` type the secrets panel's `StoreReport` uses.
    pub supabase_key_presence: Presence,
    pub telegram_bot_token_presence: Presence,
    pub username: Option<String>,
    pub user_aliases: Vec<String>,
    pub channels_enabled: Vec<String>,
    pub telegram_group_id: Option<String>,
}

/// Probe the keychain for one key's PRESENCE, tri-state.
///
/// Extracted from `coordination_get_config`'s body so the Err arm is
/// unit-testable against the mock keychain — the decision this function
/// exists to make cannot be reached from the command without a Tauri
/// `State<Db>` and a licensed tier.
///
/// WHY TRI-STATE: this used to return `bool`, mapping a locked or erroring
/// keychain to `false`. The page rendered that as "Required." for a key that
/// was in fact set, and the user's response to "Required." is to paste the
/// secret again — overwriting a working entry. A check that could not run
/// must not read as absence
/// (`knowledge/concepts/a-check-that-could-not-run-reads-as-absence-2026-09-03.md`).
///
/// `Background` context is deliberate: a page-mount fetch must never pop an
/// OS unlock dialog. That is exactly why `Err` is common enough here to
/// matter — a locked login keychain is the ordinary state on a fresh boot.
fn keychain_presence(scope: SecretScope<'_>, key: &str) -> Presence {
    match secrets::is_set_with_context(scope, MODULE_ID, key, secrets::CallContext::Background) {
        Ok(true) => Presence::Present,
        Ok(false) => Presence::Absent,
        Err(e) => {
            tracing::warn!(
                "[vct-coordination] keychain read for {key:?} unavailable \
                 ({e}); reporting UNKNOWN (not absent) for this page load"
            );
            Presence::Unknown
        }
    }
}

#[command]
pub async fn coordination_get_config(
    project_id: String,
    db: State<'_, Db>,
) -> Result<CoordinationConfig, String> {
    require_coordination(&db)?;
    let scope = SecretScope::PerProject {
        project_id: &project_id,
    };
    let install_row = db.get_module_install(&project_id, MODULE_ID)?;

    // Settings
    let username = db
        .get_setting(&project_id, MODULE_ID, "VCT_USERNAME")?
        .and_then(|v| v.as_str().map(str::to_string));
    let aliases_raw = db
        .get_setting(&project_id, MODULE_ID, "VCT_USER_ALIASES")?
        .and_then(|v| v.as_str().map(str::to_string))
        .unwrap_or_default();
    let user_aliases: Vec<String> = aliases_raw
        .split(',')
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .collect();
    let channels_enabled = db
        .get_setting(&project_id, MODULE_ID, "CHANNEL_WATCH")?
        .and_then(|v| v.as_array().cloned())
        .map(|a| {
            a.iter()
                .filter_map(|x| x.as_str().map(str::to_string))
                .collect()
        })
        .unwrap_or_else(|| vec!["messages".to_string()]);
    let telegram_group_id = db
        .get_setting(&project_id, MODULE_ID, "TELEGRAM_GROUP_CHAT_ID")?
        .and_then(|v| v.as_str().map(str::to_string));

    // Secrets (presence only for key + telegram token; URL is returned).
    //
    // v0.2.82 (WP-4a): this is a page-mount fetch (Background) — it must NEVER
    // pop an OS unlock dialog. See `keychain_presence` for why an errored read
    // is `Unknown` rather than the `false` this used to report.
    let bg = secrets::CallContext::Background;
    let read_presence = |key: &str| -> Presence { keychain_presence(scope, key) };
    let supabase_url = match secrets::get_with_context(scope, MODULE_ID, "SUPABASE_URL", bg) {
        Ok(v) => v,
        Err(e) => {
            tracing::warn!(
                "[vct-coordination] keychain read for SUPABASE_URL unavailable \
                 ({e}); reporting unset for this page load"
            );
            None
        }
    };
    let supabase_key_presence = read_presence("SUPABASE_KEY");
    let telegram_bot_token_presence = read_presence("TELEGRAM_BOT_TOKEN");

    Ok(CoordinationConfig {
        project_id,
        installed: install_row.is_some(),
        enabled: install_row.map(|r| r.enabled).unwrap_or(false),
        supabase_url,
        supabase_key_presence,
        telegram_bot_token_presence,
        username,
        user_aliases,
        channels_enabled,
        telegram_group_id,
    })
}

#[derive(Debug, Deserialize, Default)]
pub struct CoordinationConfigUpdate {
    pub supabase_url: Option<String>,
    pub supabase_key: Option<String>,
    pub telegram_bot_token: Option<String>,
    pub username: Option<String>,
    pub user_aliases: Option<Vec<String>>,
    pub channels_enabled: Option<Vec<String>>,
    pub telegram_group_id: Option<String>,
}

#[command]
pub async fn coordination_set_config(
    project_id: String,
    update: CoordinationConfigUpdate,
    db: State<'_, Db>,
) -> Result<CoordinationConfig, String> {
    require_coordination(&db)?;
    let scope = SecretScope::PerProject {
        project_id: &project_id,
    };

    if let Some(url) = update.supabase_url.as_deref() {
        let re = regex::Regex::new(r"^https://[a-z0-9-]+\.supabase\.co$")
            .map_err(|e| format!("regex: {}", e))?;
        if !re.is_match(url) {
            return Err("supabase_url must match https://<ref>.supabase.co".into());
        }
        secrets::set(scope, MODULE_ID, "SUPABASE_URL", url)?;
    }
    if let Some(key) = update.supabase_key.as_deref() {
        // service_role keys are either sb_secret_* (new) or eyJ... JWTs (legacy)
        let ok = key.starts_with("sb_secret_") || key.starts_with("eyJ");
        if !ok || key.len() < 20 {
            return Err(
                "supabase_key looks malformed (expected sb_secret_* or eyJ... with len>=20)".into(),
            );
        }
        secrets::set(scope, MODULE_ID, "SUPABASE_KEY", key)?;
    }
    if let Some(tok) = update.telegram_bot_token.as_deref() {
        let re = regex::Regex::new(r"^[0-9]+:[A-Za-z0-9_-]{30,}$")
            .map_err(|e| format!("regex: {}", e))?;
        if !re.is_match(tok) {
            return Err("telegram_bot_token format invalid".into());
        }
        secrets::set(scope, MODULE_ID, "TELEGRAM_BOT_TOKEN", tok)?;
    }

    if let Some(u) = update.username.as_deref() {
        let re = regex::Regex::new(r"^[a-z0-9_-]+$").unwrap();
        if !re.is_match(u) {
            return Err("username must be lowercase alphanumeric + hyphen/underscore".into());
        }
        db.set_setting(
            &project_id,
            MODULE_ID,
            "VCT_USERNAME",
            &serde_json::Value::String(u.to_string()),
        )?;
    }
    if let Some(aliases) = update.user_aliases.as_ref() {
        let joined = aliases.join(",");
        db.set_setting(
            &project_id,
            MODULE_ID,
            "VCT_USER_ALIASES",
            &serde_json::Value::String(joined),
        )?;
    }
    if let Some(ch) = update.channels_enabled.as_ref() {
        let allowed = [
            "messages",
            "decisions",
            "work_items",
            "activity",
            "bugs",
            "telegram",
        ];
        for c in ch {
            if !allowed.contains(&c.as_str()) {
                return Err(format!("unknown channel: {}", c));
            }
        }
        let arr = serde_json::Value::Array(
            ch.iter()
                .map(|s| serde_json::Value::String(s.clone()))
                .collect(),
        );
        db.set_setting(&project_id, MODULE_ID, "CHANNEL_WATCH", &arr)?;
    }
    if let Some(gid) = update.telegram_group_id.as_deref() {
        db.set_setting(
            &project_id,
            MODULE_ID,
            "TELEGRAM_GROUP_CHAT_ID",
            &serde_json::Value::String(gid.to_string()),
        )?;
    }

    db.audit(
        "coordination_config_update",
        Some(&project_id),
        Some(MODULE_ID),
        &serde_json::json!({
            "supabase_url_changed": update.supabase_url.is_some(),
            "supabase_key_changed": update.supabase_key.is_some(),
            "telegram_token_changed": update.telegram_bot_token.is_some(),
            "username_changed": update.username.is_some(),
            "aliases_changed": update.user_aliases.is_some(),
            "channels_changed": update.channels_enabled.is_some(),
            "telegram_group_changed": update.telegram_group_id.is_some(),
            // Never log the actual values.
        }),
    )?;

    coordination_get_config(project_id, db).await
}

// ─── Connection testing ─────────────────────────────────────────────────

#[derive(Debug, Serialize)]
pub struct ConnectionTestResult {
    pub reachable: bool,
    pub latency_ms: Option<u32>,
    pub auth_ok: bool,
    pub schema_applied: bool,
    pub error: Option<String>,
}

#[command]
pub async fn coordination_test_connection(
    project_id: String,
    db: State<'_, Db>,
) -> Result<ConnectionTestResult, String> {
    require_coordination(&db)?;
    let scope = SecretScope::PerProject {
        project_id: &project_id,
    };
    let url = secrets::get(scope, MODULE_ID, "SUPABASE_URL")?.ok_or("SUPABASE_URL not set")?;
    let key = secrets::get(scope, MODULE_ID, "SUPABASE_KEY")?.ok_or("SUPABASE_KEY not set")?;

    let client = reqwest::Client::builder()
        .timeout(std::time::Duration::from_secs(8))
        .build()
        .map_err(|e| format!("http client: {}", e))?;
    let start = std::time::Instant::now();

    // 1. Reachability + auth: query team_members (small table, exists in v1 schema)
    let resp = client
        .get(format!(
            "{}/rest/v1/team_members?select=username&limit=1",
            url
        ))
        .header("apikey", &key)
        .header("Authorization", format!("Bearer {}", key))
        .send()
        .await;

    let (reachable, latency, status_code) = match resp {
        Ok(r) => {
            let latency = start.elapsed().as_millis() as u32;
            let code = r.status().as_u16();
            (true, Some(latency), code)
        }
        Err(e) => {
            return Ok(ConnectionTestResult {
                reachable: false,
                latency_ms: None,
                auth_ok: false,
                schema_applied: false,
                error: Some(format!("unreachable: {}", e)),
            });
        }
    };

    let auth_ok = matches!(status_code, 200 | 206 | 404); // 404 = table absent (schema not applied), still auth'd
    let schema_applied = status_code == 200 || status_code == 206;

    let error = if !auth_ok {
        Some(format!("HTTP {}", status_code))
    } else if !schema_applied {
        Some(format!(
            "auth OK but schema not applied (got {})",
            status_code
        ))
    } else {
        None
    };

    Ok(ConnectionTestResult {
        reachable,
        latency_ms: latency,
        auth_ok,
        schema_applied,
        error,
    })
}

#[command]
pub async fn coordination_apply_schema(
    project_id: String,
    db: State<'_, Db>,
) -> Result<(), String> {
    // Tier gate FIRST — this is the destructive one (the page's own copy
    // warns it can drop/reshape conflicting tables), so it must refuse
    // before it reads a secret or spawns a process.
    require_coordination(&db)?;
    // Runs the coordination module's setup.py --non-interactive with the
    // project's Supabase env injected. The setup script itself knows how
    // to apply schema.sql / schema_v2.sql.
    let install = db
        .get_module_install(&project_id, MODULE_ID)?
        .ok_or("coordination module not installed for this project")?;
    let scope = SecretScope::PerProject {
        project_id: &project_id,
    };
    let url = secrets::get(scope, MODULE_ID, "SUPABASE_URL")?.ok_or("SUPABASE_URL not set")?;
    let key = secrets::get(scope, MODULE_ID, "SUPABASE_KEY")?.ok_or("SUPABASE_KEY not set")?;

    let python = if cfg!(target_os = "windows") {
        format!("{}\\.venv\\Scripts\\python.exe", install.install_path)
    } else {
        format!("{}/.venv/bin/python", install.install_path)
    };

    let output = tokio::process::Command::new(&python)
        .silent()
        .args(["setup.py", "--non-interactive"])
        .current_dir(&install.install_path)
        .env_clear()
        .env("SUPABASE_URL", url)
        .env("SUPABASE_KEY", key)
        .env("PATH", std::env::var("PATH").unwrap_or_default())
        .env("HOME", std::env::var("HOME").unwrap_or_default())
        .output()
        .await
        .map_err(|e| format!("spawn setup.py: {}", e))?;

    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr);
        return Err(format!(
            "setup.py exit {}: {}",
            output.status.code().unwrap_or(-1),
            stderr.chars().take(500).collect::<String>()
        ));
    }
    db.audit(
        "coordination_apply_schema",
        Some(&project_id),
        Some(MODULE_ID),
        &serde_json::json!({}),
    )?;
    Ok(())
}

// ─── Live activity / team status ─────────────────────────────────────────

#[derive(Debug, Serialize)]
pub struct TeamStatus {
    pub members: Vec<TeamMember>,
    pub presence: Vec<PresenceEntry>,
    pub recent_messages_count: u32,
    pub online_now: u32,
    pub connection_ok: bool,
}

#[derive(Debug, Serialize)]
pub struct TeamMember {
    pub username: String,
    pub display_name: String,
    pub role: String,
}

#[derive(Debug, Serialize)]
pub struct PresenceEntry {
    pub username: String,
    pub source: String,
    pub status: String,
    pub last_seen: String,
}

#[command]
pub async fn coordination_team_status(
    project_id: String,
    db: State<'_, Db>,
) -> Result<TeamStatus, String> {
    require_coordination(&db)?;
    let scope = SecretScope::PerProject {
        project_id: &project_id,
    };
    let url = secrets::get(scope, MODULE_ID, "SUPABASE_URL")?.ok_or("SUPABASE_URL not set")?;
    let key = secrets::get(scope, MODULE_ID, "SUPABASE_KEY")?.ok_or("SUPABASE_KEY not set")?;

    let client = reqwest::Client::builder()
        .timeout(std::time::Duration::from_secs(8))
        .build()
        .map_err(|e| format!("http client: {}", e))?;

    let mut connection_ok = true;

    // Members
    let members_resp = client
        .get(format!(
            "{}/rest/v1/team_members?select=username,display_name,role&is_active=eq.true",
            url
        ))
        .header("apikey", &key)
        .header("Authorization", format!("Bearer {}", key))
        .send()
        .await;
    let members: Vec<TeamMember> = match members_resp {
        Ok(r) if r.status().is_success() => {
            let items: Vec<serde_json::Value> = r.json().await.unwrap_or_default();
            items
                .into_iter()
                .map(|v| TeamMember {
                    username: v
                        .get("username")
                        .and_then(|x| x.as_str())
                        .unwrap_or("")
                        .to_string(),
                    display_name: v
                        .get("display_name")
                        .and_then(|x| x.as_str())
                        .unwrap_or("")
                        .to_string(),
                    role: v
                        .get("role")
                        .and_then(|x| x.as_str())
                        .unwrap_or("contributor")
                        .to_string(),
                })
                .collect()
        }
        _ => {
            connection_ok = false;
            vec![]
        }
    };

    // Presence
    let presence_resp = client
        .get(format!(
            "{}/rest/v1/team_presence?order=last_seen.desc&limit=20",
            url
        ))
        .header("apikey", &key)
        .header("Authorization", format!("Bearer {}", key))
        .send()
        .await;
    let presence: Vec<PresenceEntry> = match presence_resp {
        Ok(r) if r.status().is_success() => {
            let items: Vec<serde_json::Value> = r.json().await.unwrap_or_default();
            items
                .into_iter()
                .map(|v| PresenceEntry {
                    username: v
                        .get("username")
                        .and_then(|x| x.as_str())
                        .unwrap_or("")
                        .to_string(),
                    source: v
                        .get("source")
                        .and_then(|x| x.as_str())
                        .unwrap_or("")
                        .to_string(),
                    status: v
                        .get("status")
                        .and_then(|x| x.as_str())
                        .unwrap_or("offline")
                        .to_string(),
                    last_seen: v
                        .get("last_seen")
                        .and_then(|x| x.as_str())
                        .unwrap_or("")
                        .to_string(),
                })
                .collect()
        }
        _ => vec![],
    };

    let online_now = presence.iter().filter(|p| p.status == "online").count() as u32;

    // Recent messages count (last 24h)
    let since = (chrono::Utc::now() - chrono::Duration::hours(24)).to_rfc3339();
    let msg_resp = client
        .get(format!(
            "{}/rest/v1/messages?select=id&created_at=gte.{}",
            url, since
        ))
        .header("apikey", &key)
        .header("Authorization", format!("Bearer {}", key))
        .header("Prefer", "count=exact")
        .send()
        .await;
    let recent_messages_count = match msg_resp {
        Ok(r) => r
            .headers()
            .get("content-range")
            .and_then(|v| v.to_str().ok())
            .and_then(|s| s.split('/').nth(1))
            .and_then(|n| n.parse::<u32>().ok())
            .unwrap_or(0),
        _ => 0,
    };

    Ok(TeamStatus {
        members,
        presence,
        recent_messages_count,
        online_now,
        connection_ok,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    /// v0.3.0 — the coordination page reported `supabase_key_set: false`
    /// whenever the keychain READ FAILED, so a locked login keychain (the
    /// ordinary state right after a boot, and the reason this probe runs in
    /// `Background` context at all) rendered "Required." for a key that was
    /// set. The user's response to that is to paste the secret again,
    /// overwriting a working entry — so the collapse was not cosmetic.
    ///
    /// Driven through the REAL probe against the mock keychain, including
    /// its error arm, so removing the `Err => Unknown` mapping reddens this.
    #[test]
    fn errored_keychain_read_is_unknown_not_absent() {
        let _g = vct_launcher_core::secrets::for_tests::MockGuard::new();
        let scope = SecretScope::PerProject {
            project_id: "coord-proj",
        };

        // ABSENT: the store answered, and the answer was "no such key".
        assert_eq!(
            keychain_presence(scope, "SUPABASE_KEY"),
            Presence::Absent,
            "a store that answered 'no' must report Absent"
        );

        // PRESENT: the store answered, and it holds a value.
        vct_launcher_core::secrets::set(scope, MODULE_ID, "SUPABASE_KEY", "sb_secret_synthetic")
            .expect("mock set");
        assert_eq!(keychain_presence(scope, "SUPABASE_KEY"), Presence::Present);

        // UNKNOWN: the store could not be read. The value is STILL THERE —
        // which is precisely why reporting Absent here is a lie that costs
        // the user their stored secret.
        vct_launcher_core::secrets::for_tests::fail_next_get("SUPABASE_KEY");
        assert_eq!(
            keychain_presence(scope, "SUPABASE_KEY"),
            Presence::Unknown,
            "an unreadable keychain must NOT be reported as absence"
        );
        assert_ne!(keychain_presence(scope, "SUPABASE_KEY"), Presence::Absent);
    }

    /// Nothing here: refused, in plain words, with no tier to buy.
    #[test]
    fn without_the_module_every_command_says_coming_soon() {
        let _home = vct_launcher_core::test_env::state_dir_guard();
        let db = Db::open_in_memory().expect("in-memory db");
        assert_eq!(
            require_coordination(&db).unwrap_err(),
            "Team coordination is coming soon."
        );
        // A slug no server issues is not a license.
        assert!(tier_rank("titanium") == tier_rank("free"));
    }

    /// Whoever has it keeps it: any active license, the module's own, an
    /// install by the launcher, or a server registered with Claude Code.
    #[test]
    fn a_machine_that_has_the_module_keeps_the_page() {
        let home = vct_launcher_core::test_env::state_dir_guard();
        for tier in ["pro", "mao", "enterprise", "admin"] {
            let db = Db::open_in_memory().unwrap();
            db.set_tier_cache(tier, &serde_json::json!({}), None)
                .unwrap();
            assert!(has_coordination(&db), "{tier}");
        }

        let db = Db::open_in_memory().unwrap();
        let own = serde_json::json!({ "vct-coordination": { "tier": "active" } });
        db.set_tier_cache("free", &own, None).unwrap();
        assert!(has_coordination(&db), "the module's own license");

        let db = Db::open_in_memory().unwrap();
        db.insert_project(
            "p1",
            "P",
            "/tmp/p",
            crate::db::models::ProjectHost::Base,
            "p",
        )
        .unwrap();
        db.insert_module_install("i1", "p1", MODULE_ID, "1.0.0", "/m")
            .unwrap();
        assert!(has_coordination(&db), "installed by the launcher");

        let db = Db::open_in_memory().unwrap();
        assert!(!has_coordination(&db));
        vct_launcher_core::registered_modules::for_tests::register(home.path(), MODULE_ID, &[]);
        assert!(has_coordination(&db), "registered by hand");
    }
}
