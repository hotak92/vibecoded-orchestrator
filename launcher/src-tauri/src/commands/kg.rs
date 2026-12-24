//! KG dashboard backend.
//!
//! Proxies to the user's local Weaviate instance so the React UI can render
//! an Obsidian-style knowledge graph, search nodes, and manage per-project
//! collection access without needing a Weaviate client library in JS.
//!
//! Access enforcement happens in the launcher, NOT in Weaviate: the DB
//! table `kg_collection_access` decides what a given project can read or
//! write to. The launcher refuses requests for collections the project
//! hasn't been granted access to. This is a local-only policy layer.

use serde::{Deserialize, Serialize};
use tauri::{command, State};

use crate::db::Db;

/// Where the KG dashboard reaches Weaviate — the machine row
/// (`service_endpoints::machine_weaviate_url`). The launcher reads no
/// endpoint env var: it is machine-scoped, and a project's hook may have
/// started it with that project's projected `WEAVIATE_URL` (v0.2.97).
fn weaviate_url(db: &Db) -> String {
    vct_launcher_core::services::service_endpoints::machine_weaviate_url(db)
}

/// A client for `base` (the machine's Weaviate — loopback unless adopted
/// elsewhere): `vct_launcher_core::services::loopback_http::client_for`.
fn weaviate_client(base: &str) -> Result<reqwest::Client, String> {
    vct_launcher_core::services::loopback_http::client_for(base, std::time::Duration::from_secs(15))
}

// ─── Collection access ───────────────────────────────────────────────────

#[derive(Debug, Serialize)]
pub struct KgCollectionAccess {
    pub name: String,
    /// v0.2.105 lazy-load counts: `None` = never counted (the GUI shows
    /// "—"). Live only for the acting project's own/shared/granted
    /// collections; everything else carries the last cached value.
    pub node_count: Option<u32>,
    /// Epoch-ms moment `node_count` was measured (`None` with a `None`
    /// count). The GUI renders the age next to the number.
    pub counted_at: Option<i64>,
    pub access: String, // "read" | "write" | "none"
    pub is_shared: bool,
    /// The registered project this collection belongs to, from launcher.db.
    /// The shared collection carries the orchestrator root's id when it is
    /// also the root's own notes. `None` when no project claims it.
    pub owner_project_id: Option<String>,
    /// "knowledge" | "docs" | "diagrams" | "shared" | "other"
    /// ("other" = an archive binding, or a class no record places).
    pub kind: &'static str,
    /// The access level stored for each project (a project without a row is
    /// not listed): what the "Access…" dialog starts from.
    pub grants: Vec<KgGrant>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct KgGrant {
    pub project_id: String,
    pub level: String, // "read" | "write" | "none"
}

/// Do both names mean one Weaviate class? Weaviate capitalises the first
/// letter of a class, so a record may differ there and nowhere else: a name
/// that differs in the case of another letter can be another install's notes.
fn same_class(a: &str, b: &str) -> bool {
    let (mut a, mut b) = (a.chars(), b.chars());
    match (a.next(), b.next()) {
        (Some(x), Some(y)) => x.eq_ignore_ascii_case(&y) && a.as_str() == b.as_str(),
        (None, None) => true,
        _ => false,
    }
}

/// The level `rows` (one project's `kg_list_access`) give for a collection
/// ([`same_class`]); an exact row decides first. `None` = no row.
fn access_level_of<'a>(rows: &'a [(String, String)], collection: &str) -> Option<&'a str> {
    rows.iter()
        .find(|(name, _)| name == collection)
        .or_else(|| rows.iter().find(|(name, _)| same_class(name, collection)))
        .map(|(_, level)| level.as_str())
}

/// Who a KG collection belongs to and what it holds.
#[derive(Debug, Clone, PartialEq, Eq)]
struct KgCollectionOwner {
    project_id: Option<String>,
    kind: &'static str,
}

/// Owner and kind of every KG collection launcher.db knows, keyed by the
/// lower-cased class name (Weaviate class names are unique ignoring case,
/// and it capitalises the first letter of the bound name).
///
/// The names are the ones [`kg_own_collections`] resolves, the same rule the
/// access rows and the live-count scope use. First claim wins, strongest
/// record first: the orchestrator root, then projects with a primary
/// binding, then projects whose names can only be derived from their display
/// name. A derived name therefore never takes a collection another project
/// is bound to. Classes nobody claims are absent: the caller lists them as
/// "other", without guessing from their name.
fn kg_collection_owners(
    db: &Db,
    canonical_root: &str,
) -> Result<std::collections::HashMap<String, KgCollectionOwner>, String> {
    let mut claims = Vec::new();
    for project in db.list_projects()? {
        let bindings = db.list_project_kg_bindings(&project.id)?;
        let own = kg_own_collections(db, &project.id, canonical_root);
        let bound = bindings
            .iter()
            .any(|b| b.role == "primary" && !b.collection_name.trim().is_empty());
        let strength = match (own.is_root, bound) {
            (true, _) => 0,
            (false, true) => 1,
            (false, false) => 2,
        };
        claims.push((strength, project.id, own, bindings));
    }
    // Stable: equal strength keeps `list_projects` order (by name).
    claims.sort_by_key(|c| c.0);

    let mut owners = std::collections::HashMap::new();
    let mut claim = |name: &str, project_id: Option<&str>, kind: &'static str| {
        let key = name.trim().to_ascii_lowercase();
        if !key.is_empty() {
            owners.entry(key).or_insert_with(|| KgCollectionOwner {
                project_id: project_id.map(str::to_string),
                kind,
            });
        }
    };
    let is_canonical =
        |name: &str| !canonical_root.is_empty() && name.trim().eq_ignore_ascii_case(canonical_root);
    for (_, id, own, _) in &claims {
        let notes_kind = if is_canonical(&own.primary) {
            "shared"
        } else {
            "knowledge"
        };
        claim(&own.primary, Some(id), notes_kind);
        claim(&own.dev, Some(id), "docs");
        claim(&own.diagrams, Some(id), "diagrams");
    }
    claim(canonical_root, None, "shared");
    for (_, id, _, bindings) in &claims {
        for b in bindings {
            match b.role.as_str() {
                "shared" => claim(&b.collection_name, None, "shared"),
                "archive" => claim(&b.collection_name, Some(id), "other"),
                _ => {}
            }
        }
    }
    Ok(owners)
}

/// Heuristic: returns true for the codegraph entity classes —
/// both per-project prefixed (`<Prefix>_CodeModule` etc.) AND bare
/// (`CodeModule` etc., legacy pre-multi-project orchestrator schema).
///
/// Used by the KG dashboard to filter codegraph classes OUT (they
/// belong on the dedicated /codegraph route), and by the codegraph
/// dashboard to filter them IN.
///
/// v0.2.18 (Commit 8, locked 2026-05-19): bare-name classes are
/// hidden from BOTH dashboards in the GUI — they hold legitimate
/// pre-multi-project data but don't correspond to any current
/// project, so surfacing them as standalone "projects" would be
/// misleading. The underlying data stays in Weaviate; only the GUI
/// representation is filtered. Mirrors
/// `vco_lib.weaviate_schema.is_code_collection`'s Python predicate
/// (which considers both bare and prefixed names code-shaped).
fn is_codegraph_class(name: &str) -> bool {
    // Bare-name match (CodeFunction, CodeClass, …).
    if matches!(
        name,
        "CodeModule" | "CodeClass" | "CodeFunction" | "CodeAPI" | "CodeInteraction"
    ) {
        return true;
    }
    // Prefixed-name match (<Prefix>_CodeFunction, …).
    matches!(
        name.rsplit_once('_').map(|(_, suffix)| suffix),
        Some("CodeModule")
            | Some("CodeClass")
            | Some("CodeFunction")
            | Some("CodeAPI")
            | Some("CodeInteraction")
    )
}

/// List all Weaviate collections along with this project's access level.
///
/// A collection appears in the result if Weaviate has it AND the project
/// has an explicit access row OR the collection is the declared shared
/// cross-project one (`Db::get_orchestrator_root_kg_collection`).
///
/// Filters OUT codegraph entity classes (`<Prefix>_CodeFunction` etc.) —
/// those live in the dedicated /codegraph dashboard. Mixing them into
/// the KG card grid produced 25+ tiles per project where most were
/// duplicates of the same codebase. Reported 2026-04-28.
/// v0.2.105 lazy-load counts: the classes the KG view may Aggregate-count
/// LIVE — exactly the acting project's granted collections (`read`/`write`
/// rows in `kg_collection_access`; its own primary row carries `write`),
/// the project's OWN collections from launcher.db (`own` = primary KG +
/// its `_Development` / `_Diagrams` siblings via
/// `Db::own_kg_access_collections` — the dev collection has no access row
/// on installs whose access matrix was seeded before it existed, so the
/// grants map alone under-counts the project's own classes), plus the
/// canonical shared/root KG. Every other class is served from the
/// count cache, because a live Aggregate lazy-loads the class into
/// Weaviate's RAM for good (Weaviate 1.28 never unloads), and no project
/// has a reason to pay that for a collection it cannot read. The explicit
/// "Refresh counts" action (`refresh_collection_counts`) is the one
/// caller-agnostic path that counts everything.
fn kg_live_count_scope(
    grants: &std::collections::HashMap<String, String>,
    canonical_shared_root: &str,
    own: &crate::db::access::OwnKgAccessCollections,
) -> std::collections::HashSet<String> {
    let mut scope: std::collections::HashSet<String> = grants
        .iter()
        .filter(|(_, level)| matches!(level.as_str(), "read" | "write"))
        .map(|(name, _)| name.clone())
        .collect();
    // The acting project's OWN collections count live regardless of the
    // access-matrix rows: primary, dev, diagrams (all derived from the
    // one binding-first naming rule, never from the display name alone
    // for the root project — see `own_kg_access_collections`). An EMPTY
    // name — a degraded resolution (no project row, a DB error) — adds
    // NOTHING: no placeholder ever lands in the live scope (v0.2.105
    // fix round NIT).
    for own_name in [&own.primary, &own.dev, &own.diagrams] {
        if !own_name.is_empty() {
            scope.insert(own_name.to_string());
        }
    }
    if !canonical_shared_root.is_empty() {
        scope.insert(canonical_shared_root.to_string());
    }
    scope
}

/// The Db side of the KG live-count scope (v0.2.105 fix round, counts
/// LOW+NIT): the acting project's OWN collections, resolved binding-first
/// by [`Db::own_kg_access_collections`]. One home, so the Db-backed test
/// drives the SAME function the command calls.
///
/// `get_project` is read ONCE here, and a missing row or a DB error
/// degrades to `OwnKgAccessCollections::default()` — no own names, so those
/// classes are simply served from the count cache — never to the hand-built
/// empty-string struct that used to insert `""` into the live scope.
fn kg_own_collections(
    db: &Db,
    project_id: &str,
    canonical_root: &str,
) -> crate::db::access::OwnKgAccessCollections {
    db.get_project(project_id)
        .ok()
        .flatten()
        .map(|p| db.own_kg_access_collections(project_id, &p.name, canonical_root))
        .unwrap_or_default()
}

/// `project_id: null` = no acting project ("All projects" with nothing
/// selected): every access is `none` and every count comes from the cache.
#[command]
pub async fn kg_list_collections(
    project_id: Option<String>,
    db: State<'_, Db>,
) -> Result<Vec<KgCollectionAccess>, String> {
    kg_list_collections_inner(project_id.as_deref(), db.inner()).await
}

/// The command body without the Tauri `State` wrapper (v0.2.105 fix round,
/// counts LOW): the Db-backed test drives the REAL command path — schema
/// fetch, own/grants scope resolution, live+cached counts — against a fake
/// Weaviate, so deleting the own-collections wiring turns it red.
pub async fn kg_list_collections_inner(
    project_id: Option<&str>,
    db: &Db,
) -> Result<Vec<KgCollectionAccess>, String> {
    let base = weaviate_url(db);
    let client = weaviate_client(&base)?;
    // Weaviate exposes a schema listing at /v1/schema
    let schema_resp = client
        .get(format!("{}/v1/schema", &base))
        .send()
        .await
        .map_err(|e| format!("weaviate /v1/schema: {}", e))?;

    if !schema_resp.status().is_success() {
        return Err(format!(
            "weaviate returned {}",
            schema_resp.status().as_u16()
        ));
    }

    let schema: serde_json::Value = schema_resp
        .json()
        .await
        .map_err(|e| format!("schema parse: {}", e))?;

    let classes = schema
        .get("classes")
        .and_then(|c| c.as_array())
        .cloned()
        .unwrap_or_default();

    let grants: std::collections::HashMap<String, String> = match project_id {
        Some(id) => db.kg_list_access(id)?.into_iter().collect(),
        None => std::collections::HashMap::new(),
    };

    // v0.2.49 access-matrix Phase 2 (item #7, S-1) — byte-equality
    // against the persisted canonical name from
    // `app_state['orchestrator_root_kg_collection']` (see the full
    // rationale in the git history; a DB error reading the setting falls
    // back to empty, which only affects the shared sort badge and the
    // live-count scope, never access).
    let canonical_root = db
        .get_orchestrator_root_kg_collection()
        .unwrap_or_else(|_| String::new());

    // v0.2.105 fix: the project's OWN collections (primary KG + dev +
    // diagrams) count live even when the access matrix carries no row
    // for them (e.g. a pre-populate install's `_Development` class) —
    // resolved from launcher.db alone, never from Weaviate. Soft-fail:
    // a missing project row or a DB error degrades to NO own names (the
    // classes are then served from the count cache), never to an error
    // here and never to empty-string placeholders in the scope.
    let own = project_id
        .map(|id| kg_own_collections(db, id, &canonical_root))
        .unwrap_or_default();
    let owners = kg_collection_owners(db, &canonical_root)?;
    let access_rows = db
        .list_projects()?
        .into_iter()
        .map(|p| Ok((db.kg_list_access(&p.id)?, p.id)))
        .collect::<Result<Vec<_>, String>>()?;

    let mut names = Vec::with_capacity(classes.len());
    for cls in classes {
        let name = cls
            .get("class")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();
        if name.is_empty() {
            continue;
        }
        // Skip codegraph entity classes — they belong on /codegraph,
        // not in the KG card grid. See is_codegraph_class doc.
        if is_codegraph_class(&name) {
            continue;
        }
        names.push(name);
    }

    // v0.2.105 lazy-load counts: live Aggregate only for own/shared/
    // granted; the rest from the launcher.db count cache ("—" when
    // never counted). One home for the policy: weaviate_counts.
    // Without an acting project nothing is counted live, the shared one
    // included.
    let live_scope: std::collections::HashSet<String> = match project_id {
        Some(_) => {
            // The records may differ from the class names in case.
            let scope: std::collections::HashSet<String> =
                kg_live_count_scope(&grants, &canonical_root, &own)
                    .iter()
                    .map(|n| n.to_ascii_lowercase())
                    .collect();
            names
                .iter()
                .filter(|n| scope.contains(&n.to_ascii_lowercase()))
                .cloned()
                .collect()
        }
        None => std::collections::HashSet::new(),
    };
    let counts =
        vct_launcher_core::weaviate_counts::resolve_counts(db, &client, &base, &names, &live_scope)
            .await;

    let mut out = Vec::with_capacity(names.len());
    for (name, count) in names.into_iter().zip(counts.into_iter()) {
        let grants: Vec<KgGrant> = access_rows
            .iter()
            .filter_map(|(rows, id)| {
                access_level_of(rows, &name).map(|level| KgGrant {
                    project_id: id.clone(),
                    level: level.to_string(),
                })
            })
            .collect();
        let access = grants
            .iter()
            .find(|g| Some(g.project_id.as_str()) == project_id)
            .map(|g| g.level.clone())
            .unwrap_or_else(|| "none".to_string());
        let is_shared = !canonical_root.is_empty() && name.eq_ignore_ascii_case(&canonical_root);
        let (owner_project_id, kind) = match owners.get(&name.to_ascii_lowercase()) {
            Some(o) => (o.project_id.clone(), o.kind),
            None => (None, "other"),
        };
        out.push(KgCollectionAccess {
            name,
            node_count: count.count.map(|n| n as u32),
            counted_at: count.counted_at,
            access,
            is_shared,
            owner_project_id,
            kind,
            grants,
        });
    }
    // Alphabetical, shared collections first.
    out.sort_by(|a, b| b.is_shared.cmp(&a.is_shared).then(a.name.cmp(&b.name)));
    Ok(out)
}

/// v0.2.105 "Refresh counts": explicitly live-count EVERY class on the
/// machine once and refill the launcher.db count cache. This is the only
/// KG-surface path (besides the equally explicit legacy/orphan wizard)
/// that Aggregate-counts collections outside the acting project's scope —
/// the user asked for it. Both the KG collections view's and the
/// /codegraph page's "Refresh counts" buttons call this, then reload
/// their list.
#[command]
pub async fn refresh_collection_counts(db: State<'_, Db>) -> Result<usize, String> {
    let base = weaviate_url(&db);
    let client = weaviate_client(&base)?;
    let schema_resp = client
        .get(format!("{}/v1/schema", &base))
        .send()
        .await
        .map_err(|e| format!("weaviate /v1/schema: {}", e))?;
    if !schema_resp.status().is_success() {
        return Err(format!(
            "weaviate returned {}",
            schema_resp.status().as_u16()
        ));
    }
    let schema: serde_json::Value = schema_resp
        .json()
        .await
        .map_err(|e| format!("schema parse: {}", e))?;
    let classes: Vec<String> = schema
        .get("classes")
        .and_then(|c| c.as_array())
        .map(|arr| {
            arr.iter()
                .filter_map(|cls| cls.get("class").and_then(|v| v.as_str()))
                .filter(|n| !n.is_empty())
                .map(str::to_string)
                .collect()
        })
        .unwrap_or_default();
    let n = classes.len();
    vct_launcher_core::weaviate_counts::refresh_counts(&db, &client, &base, &classes).await;
    Ok(n)
}

// ─── Codegraph dashboard listing ─────────────────────────────────────────

/// One project's codegraph footprint: the prefix + total entity count
/// across all five namespaced classes (CodeModule + CodeClass +
/// CodeFunction + CodeAPI + CodeInteraction). The five classes share
/// settings (one prefix, one embedding model) so we render one card
/// per project on the codegraph dashboard, not five.
#[derive(Debug, Serialize)]
pub struct CodegraphProjectSummary {
    /// The owner project's real name (e.g. "my-project"), or the prefix when
    /// no registered project claims it. Used as the dashboard card heading.
    pub project_name: String,
    /// The registered project this code graph belongs to (`None` = nobody
    /// claims the prefix). Look projects up by this, never by the name.
    pub owner_project_id: Option<String>,
    /// Sanitized prefix used for namespacing the five classes
    /// (e.g. "MyProject" → `MyProject_CodeFunction`). Empty if the project
    /// has no codegraph_binding row yet.
    pub prefix: String,
    /// v0.2.105 lazy-load counts: `None` = never counted ("—" in the GUI).
    /// Live only for the acting project's own codegraph (write) and the
    /// ones it was granted read access to; the rest carry the last cached
    /// value.
    pub module_count: Option<u32>,
    pub class_count: Option<u32>,
    pub function_count: Option<u32>,
    pub api_count: Option<u32>,
    pub interaction_count: Option<u32>,
    /// Epoch-ms moment the newest of the five counts was measured
    /// (`None` when none of them was ever counted).
    pub counted_at: Option<i64>,
    /// Acting project's access level: "read" | "write" | "none". For
    /// the project's OWN codegraph this is always "write".
    pub access: String,
}

/// Scan Weaviate for codegraph classes, group them by prefix (= project),
/// and return one summary row per project. Used by the /codegraph
/// dashboard's card grid. The acting project sees its own codegraph
/// (always "write") plus any others it's been granted read access to
/// via the codegraph access table.
///
/// v0.2.16 (W4 / 0.11): `include_untracked_projects` (default `false`)
/// filters out classes whose prefix doesn't map to any currently-tracked
/// project. The GUI's /codegraph route uses `Some(false)` for a clean
/// view; the advanced /preferences/weaviate-untracked page passes
/// `Some(true)` to surface data from since-deleted projects. The
/// default keeps pre-v0.2.16 callers on the clean view automatically.
/// v0.2.105 lazy-load counts: which codegraph classes the /codegraph view
/// may Aggregate-count LIVE — exactly the classes whose prefix the acting
/// project owns (`write`) or was granted `read` access to via the
/// `codegraph_access` matrix. `none`/unknown prefixes are served from the
/// count cache instead (a live Aggregate lazy-loads the class into
/// Weaviate's RAM for good; Weaviate 1.28 never unloads). Pure function so
/// the policy is unit-testable without a Weaviate seam.
fn codegraph_live_count_scope<'a>(
    classes: impl Iterator<Item = &'a str>,
    access_by_prefix: &std::collections::HashMap<String, String>,
) -> std::collections::HashSet<String> {
    classes
        .filter(|name| {
            let prefix = name.rsplit_once('_').map(|(p, _)| p).unwrap_or("");
            matches!(
                access_by_prefix.get(prefix).map(String::as_str),
                Some("write") | Some("read")
            )
        })
        .map(str::to_string)
        .collect()
}

/// A registered project and the code-graph prefix it is bound to, if any.
struct CodegraphOwner {
    id: String,
    name: String,
    bound_prefix: Option<String>,
}

fn codegraph_owners(db: &Db) -> Result<Vec<CodegraphOwner>, String> {
    db.list_projects()?
        .into_iter()
        .map(|p| {
            let bound_prefix = db
                .get_project_codegraph_binding(&p.id)?
                .map(|b| b.collection_prefix)
                .filter(|prefix| !prefix.trim().is_empty());
            Ok(CodegraphOwner {
                id: p.id,
                name: p.name,
                bound_prefix,
            })
        })
        .collect()
}

/// The project a code-graph prefix belongs to: the one bound to it (Weaviate
/// capitalises class names, so a binding may differ in case), else a project
/// WITHOUT a binding whose name gives this prefix — the prefix the analyzer
/// writes to for it.
fn codegraph_owner_of<'a>(
    owners: &'a [CodegraphOwner],
    prefix: &str,
) -> Option<&'a CodegraphOwner> {
    let bound = |same: fn(&str, &str) -> bool| {
        owners
            .iter()
            .find(|o| o.bound_prefix.as_deref().is_some_and(|b| same(b, prefix)))
    };
    bound(|a, b| a == b)
        .or_else(|| bound(|a, b| a.eq_ignore_ascii_case(b)))
        .or_else(|| {
            owners.iter().find(|o| {
                o.bound_prefix.is_none()
                    && crate::project_naming::canonical_class_prefix(&o.name)
                        .is_ok_and(|p| p == prefix)
            })
        })
}

/// `project_id: null` = no acting project: every access is `none` and every
/// count comes from the cache.
#[command]
pub async fn codegraph_list_projects(
    project_id: Option<String>,
    db: State<'_, Db>,
    include_untracked_projects: Option<bool>,
) -> Result<Vec<CodegraphProjectSummary>, String> {
    codegraph_list_projects_inner(
        project_id.as_deref(),
        include_untracked_projects.unwrap_or(false),
        db.inner(),
    )
    .await
}

/// The command body without the Tauri `State` wrapper, so the tests drive
/// the real path against a fake Weaviate.
pub async fn codegraph_list_projects_inner(
    project_id: Option<&str>,
    include_untracked: bool,
    db: &Db,
) -> Result<Vec<CodegraphProjectSummary>, String> {
    let base = weaviate_url(db);
    let client = weaviate_client(&base)?;
    let schema_resp = client
        .get(format!("{}/v1/schema", &base))
        .send()
        .await
        .map_err(|e| format!("weaviate /v1/schema: {}", e))?;
    if !schema_resp.status().is_success() {
        return Err(format!(
            "weaviate returned {}",
            schema_resp.status().as_u16()
        ));
    }
    let schema: serde_json::Value = schema_resp
        .json()
        .await
        .map_err(|e| format!("schema parse: {}", e))?;
    let classes = schema
        .get("classes")
        .and_then(|c| c.as_array())
        .cloned()
        .unwrap_or_default();

    // Collect <Prefix>_<Suffix> class names first — counts are resolved
    // in ONE batched pass after access is known (v0.2.105 lazy-load
    // counts), not per schema row.
    let mut by_prefix: std::collections::HashMap<String, Vec<String>> =
        std::collections::HashMap::new();
    for cls in classes {
        let name = cls
            .get("class")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();
        if name.is_empty() || !is_codegraph_class(&name) {
            continue;
        }
        if let Some((prefix, _suffix)) = name.rsplit_once('_') {
            by_prefix.entry(prefix.to_string()).or_default().push(name);
        }
    }

    // Resolve access: the acting project's own codegraph is "write";
    // others depend on db.codegraph_check (returns Some("read") if
    // granted).
    let owners = codegraph_owners(db)?;

    // v0.2.16 (W4 / 0.11): build the set of currently-tracked prefixes
    // when filtering is requested. Includes the canonical_class_prefix
    // for every tracked project — that's the prefix the analyzer writes
    // to. Anything not in this set, and without an owner by
    // `codegraph_owner_of`, is "untracked" and only surfaces when
    // include_untracked_projects=true. Renamed projects keep their old data under
    // the old prefix as untracked (matches plan 0.10 edge case — no
    // automatic rename, user re-analyses to migrate).
    let tracked_prefixes: std::collections::HashSet<String> = if include_untracked {
        std::collections::HashSet::new()
    } else {
        owners
            .iter()
            .flat_map(|o| {
                // Primary signal: the project's codegraph binding row (what
                // new analyses write to). Fallback: canonical from name
                // (what analyze_code_graph.py uses when no binding exists).
                o.bound_prefix
                    .clone()
                    .into_iter()
                    .chain(crate::project_naming::canonical_class_prefix(&o.name).ok())
            })
            .collect()
    };

    // Resolve per-prefix access FIRST (v0.2.105: the count pass below
    // needs it to decide live-vs-cached), then batch-resolve the counts.
    let mut access_by_prefix: std::collections::HashMap<String, String> =
        std::collections::HashMap::new();
    for prefix in by_prefix.keys() {
        // v0.2.16 (W4 / 0.11): filter out untracked-project prefixes.
        // A prefix with an owner is tracked whatever its case.
        if !include_untracked
            && !tracked_prefixes.contains(prefix)
            && codegraph_owner_of(&owners, prefix).is_none()
        {
            continue;
        }
        let access = match (codegraph_owner_of(&owners, prefix), project_id) {
            (Some(owner), Some(acting)) if owner.id == acting => "write".to_string(),
            (Some(owner), Some(acting)) => db
                .codegraph_check(&owner.id, acting)
                .ok()
                .flatten()
                .unwrap_or_else(|| "none".to_string()),
            // No owner — the prefix exists in Weaviate but the launcher DB
            // has no record — or no acting project. Show as "none" so the
            // user can see it but can't browse without explicit access.
            _ => "none".to_string(),
        };
        access_by_prefix.insert(prefix.clone(), access);
    }

    // v0.2.105 lazy-load counts: live Aggregate only for the acting
    // project's own codegraph and the ones it can read; every other
    // prefix is served from the launcher.db count cache.
    let kept_classes: Vec<String> = by_prefix
        .iter()
        .filter(|(prefix, _)| access_by_prefix.contains_key(*prefix))
        .flat_map(|(_, names)| names.iter().cloned())
        .collect();
    let live_scope =
        codegraph_live_count_scope(kept_classes.iter().map(String::as_str), &access_by_prefix);
    let counts = vct_launcher_core::weaviate_counts::resolve_counts(
        db,
        &client,
        &base,
        &kept_classes,
        &live_scope,
    )
    .await;
    let count_of: std::collections::HashMap<&str, vct_launcher_core::weaviate_counts::ClassCount> =
        kept_classes
            .iter()
            .map(String::as_str)
            .zip(counts.into_iter())
            .collect();

    let mut out: Vec<CodegraphProjectSummary> = Vec::new();
    for prefix in by_prefix.into_keys() {
        let access = match access_by_prefix.get(&prefix) {
            Some(a) => a.clone(),
            // Filtered out above (untracked) — not rendered at all.
            None => continue,
        };
        let owner = codegraph_owner_of(&owners, &prefix);

        let get = |suffix: &str| -> (Option<u32>, Option<i64>) {
            let class_name = format!("{}_{}", prefix, suffix);
            match count_of.get(class_name.as_str()) {
                Some(c) => (c.count.map(|n| n as u32), c.counted_at),
                // The class doesn't exist in Weaviate — nothing was ever
                // counted and nothing ever will be; keep the pre-v0.2.105
                // "absent class renders 0" behaviour.
                None => (Some(0), None),
            }
        };
        let (module_count, m_at) = get("CodeModule");
        let (class_count, c_at) = get("CodeClass");
        let (function_count, f_at) = get("CodeFunction");
        let (api_count, a_at) = get("CodeAPI");
        let (interaction_count, i_at) = get("CodeInteraction");
        let counted_at = [m_at, c_at, f_at, a_at, i_at].into_iter().flatten().max();
        out.push(CodegraphProjectSummary {
            project_name: owner.map_or_else(|| prefix.clone(), |o| o.name.clone()),
            owner_project_id: owner.map(|o| o.id.clone()),
            prefix: prefix.clone(),
            module_count,
            class_count,
            function_count,
            api_count,
            interaction_count,
            counted_at,
            access,
        });
    }
    // Acting project's own codegraph first, then alphabetical.
    out.sort_by(|a, b| {
        let a_own = a.access == "write";
        let b_own = b.access == "write";
        b_own.cmp(&a_own).then(a.project_name.cmp(&b.project_name))
    });
    Ok(out)
}

// `fetch_class_count` (the per-file live Aggregate copy) was removed in
// v0.2.105: the one live-fetch implementation now lives in
// `vct_launcher_core::weaviate_counts::fetch_class_count`, shared with the
// hub twins and the lazy-load count policy. `kg_load_graph` (an explicit
// single-collection read the user opened, gated by require_kg_read) keeps
// its live count through that shared function; the listing commands go
// through resolve_counts / refresh_counts.

// `kg_set_collection_access` (the singular per-row setter) was removed
// 2026-05-09 as part of the dead-code sweep. The GUI uses
// `kg_set_collection_access_mode` (mode-based, fans out access rows for
// every project) exclusively, and that function calls `db.kg_set_access`
// directly. No external consumer depended on the singular Tauri command.
// If a future caller needs the per-row primitive, expose `db.kg_set_access`
// (already public on the Db handle) instead of re-adding a Tauri command.

// ─── Graph load for Obsidian-style view ─────────────────────────────────

#[derive(Debug, Serialize)]
pub struct KgNode {
    pub id: String,
    pub title: String,
    pub node_type: String,
    pub tags: Vec<String>,
    pub collection: String,
    pub excerpt: String,
    pub file_path: Option<String>,
    /// Frontmatter `status` (active / idea / deprecated / archived). `None`
    /// when the collection has no `status` property or the row left it empty.
    pub status: Option<String>,
    /// Last update as an RFC 3339 string. `None` when the collection has no
    /// `updated_at` property or the row left it empty. Integer epoch values
    /// (the diagrams schema) are converted.
    pub updated_at: Option<String>,
    /// Project ids granted per-node read access (`*` = every project), from
    /// the `cross_project_access` property. Empty when absent.
    pub cross_project_access: Vec<String>,
}

/// Properties a KG-shaped collection MAY carry beyond the base set. Asking
/// Weaviate's GraphQL for a property a class does not define fails the whole
/// query, so these are requested only after the class schema shows them
/// (older collections, Development and Diagrams classes lack some).
const KG_OPTIONAL_PROPS: [&str; 3] = ["status", "updated_at", "cross_project_access"];

/// Node-kind properties every KG class has but the docs collections
/// (`<Project>_Development`, Diagrams) do not: asking a class for a property
/// it lacks fails the whole GraphQL query ("Cannot query field node_type"),
/// so they too are requested only when the schema declares them.
const KG_KIND_PROPS: [&str; 2] = ["node_type", "tags"];

/// Property names declared by one `/v1/schema/<class>` response.
fn schema_property_names(schema: &serde_json::Value) -> std::collections::HashSet<String> {
    schema
        .get("properties")
        .and_then(|p| p.as_array())
        .map(|arr| {
            arr.iter()
                .filter_map(|p| p.get("name").and_then(|n| n.as_str()).map(str::to_string))
                .collect()
        })
        .unwrap_or_default()
}

/// How a class stores `typed_links`, which decides how GraphQL must ask
/// for it: a scalar `text[]` is selected bare, an `object[]` (the schema
/// `sync_knowledge_graph.py` creates) needs its sub-fields, and asking for
/// either shape the wrong way fails the whole query.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum LinksField {
    Absent,
    Text,
    Object,
    /// Schema unreadable: keep the pre-schema-probe behaviour (bare field).
    Unknown,
}

/// What one collection's schema lets a node query ask for.
#[derive(Debug, Clone, PartialEq, Eq)]
struct KgClassShape {
    /// `node_type` / `tags`, when the class has them.
    kind: Vec<&'static str>,
    optional: Vec<&'static str>,
    links: LinksField,
}

impl KgClassShape {
    /// Shape used when the schema cannot be read: the pre-probe query
    /// (node kind fields asked for), no optional properties.
    fn unknown() -> Self {
        Self {
            kind: KG_KIND_PROPS.to_vec(),
            optional: Vec::new(),
            links: LinksField::Unknown,
        }
    }
}

/// The class shape one `/v1/schema/<class>` response declares.
fn kg_class_shape(schema: &serde_json::Value) -> KgClassShape {
    let names = schema_property_names(schema);
    let kind = KG_KIND_PROPS
        .iter()
        .copied()
        .filter(|p| names.contains(*p))
        .collect();
    let optional = KG_OPTIONAL_PROPS
        .iter()
        .copied()
        .filter(|p| names.contains(*p))
        .collect();
    let links_type = schema
        .get("properties")
        .and_then(|p| p.as_array())
        .and_then(|arr| {
            arr.iter()
                .find(|p| p.get("name").and_then(|n| n.as_str()) == Some("typed_links"))
        })
        .and_then(|p| p.pointer("/dataType/0"))
        .and_then(|t| t.as_str())
        .map(str::to_ascii_lowercase);
    let links = match links_type.as_deref() {
        None => LinksField::Absent,
        Some(t) if t.starts_with("object") => LinksField::Object,
        Some(_) => LinksField::Text,
    };
    KgClassShape {
        kind,
        optional,
        links,
    }
}

/// Shape of `class`. Soft-fails to `KgClassShape::unknown()` when the
/// schema cannot be read: the base query still works, the rows just carry
/// no status / date / grants.
async fn kg_class_shape_of(client: &reqwest::Client, base: &str, class: &str) -> KgClassShape {
    let resp = match client
        .get(format!("{}/v1/schema/{}", base, class))
        .send()
        .await
    {
        Ok(r) if r.status().is_success() => r,
        _ => return KgClassShape::unknown(),
    };
    match resp.json::<serde_json::Value>().await {
        Ok(schema) => kg_class_shape(&schema),
        Err(_) => KgClassShape::unknown(),
    }
}

/// GraphQL selection set for a KG node row.
fn kg_node_selection(shape: &KgClassShape, with_links: bool) -> String {
    let mut fields = vec!["title"];
    fields.extend_from_slice(&shape.kind);
    fields.extend_from_slice(&["content", "file_path"]);
    fields.extend_from_slice(&shape.optional);
    if with_links {
        match shape.links {
            LinksField::Absent => {}
            LinksField::Text | LinksField::Unknown => fields.push("typed_links"),
            LinksField::Object => fields.push("typed_links { relation_type target_title }"),
        }
    }
    format!("{} _additional {{ id }}", fields.join(" "))
}

/// `(relation, target title)` of one typed link, in either stored shape:
/// the string `"rel::Target"` or the object `{relation_type, target_title}`.
fn typed_link_parts(v: &serde_json::Value) -> Option<(String, String)> {
    let (rel, target) = match v {
        serde_json::Value::String(raw) => {
            let (r, t) = raw.split_once("::")?;
            (r.trim().to_string(), t.trim().to_string())
        }
        serde_json::Value::Object(o) => (
            o.get("relation_type")
                .and_then(|x| x.as_str())
                .unwrap_or("relatedTo")
                .trim()
                .to_string(),
            o.get("target_title")
                .and_then(|x| x.as_str())?
                .trim()
                .to_string(),
        ),
        _ => return None,
    };
    if target.is_empty() {
        return None;
    }
    Some((
        if rel.is_empty() {
            "relatedTo".to_string()
        } else {
            rel
        },
        target,
    ))
}

/// `updated_at` as RFC 3339: a non-empty string is kept as written; an
/// integer is read as epoch seconds (or milliseconds when it is too large
/// to be seconds).
fn kg_updated_at_string(v: Option<&serde_json::Value>) -> Option<String> {
    match v? {
        serde_json::Value::String(s) if !s.trim().is_empty() => Some(s.trim().to_string()),
        serde_json::Value::Number(n) => {
            let raw = n.as_i64().or_else(|| n.as_f64().map(|f| f as i64))?;
            if raw <= 0 {
                return None;
            }
            let secs = if raw > 100_000_000_000 {
                raw / 1000
            } else {
                raw
            };
            chrono::DateTime::from_timestamp(secs, 0).map(|d| d.to_rfc3339())
        }
        _ => None,
    }
}

/// The first message of a GraphQL `errors` array, if any.
fn graphql_error_message(body: &serde_json::Value) -> Option<String> {
    body.get("errors")
        .and_then(|e| e.as_array())
        .and_then(|a| a.first())
        .map(|e| {
            e.get("message")
                .and_then(|m| m.as_str())
                .map(str::to_string)
                .unwrap_or_else(|| e.to_string())
        })
}

fn str_array(v: Option<&serde_json::Value>) -> Vec<String> {
    v.and_then(|v| v.as_array())
        .map(|a| {
            a.iter()
                .filter_map(|t| t.as_str().map(str::to_string))
                .collect()
        })
        .unwrap_or_default()
}

/// One GraphQL result row as a `KgNode`; `None` when it has no id or title.
/// The one parser behind both `kg_load_graph` and `kg_search`.
fn kg_node_from_item(item: &serde_json::Value, collection: &str) -> Option<KgNode> {
    let id = item
        .pointer("/_additional/id")
        .and_then(|v| v.as_str())
        .unwrap_or("");
    let title = item.get("title").and_then(|v| v.as_str()).unwrap_or("");
    if id.is_empty() || title.is_empty() {
        return None;
    }
    let status = item
        .get("status")
        .and_then(|v| v.as_str())
        .map(|s| s.trim().to_lowercase())
        .filter(|s| !s.is_empty());
    Some(KgNode {
        id: id.to_string(),
        title: title.to_string(),
        node_type: item
            .get("node_type")
            .and_then(|v| v.as_str())
            .unwrap_or("concept")
            .to_string(),
        tags: str_array(item.get("tags")),
        collection: collection.to_string(),
        excerpt: item
            .get("content")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .chars()
            .take(300)
            .collect(),
        file_path: item
            .get("file_path")
            .and_then(|v| v.as_str())
            .map(str::to_string),
        status,
        updated_at: kg_updated_at_string(item.get("updated_at")),
        cross_project_access: str_array(item.get("cross_project_access")),
    })
}

#[derive(Debug, Serialize)]
pub struct KgEdge {
    pub from_id: String,
    pub to_id: String,
    pub relationship_type: String,
}

#[derive(Debug, Serialize)]
pub struct KgGraph {
    pub nodes: Vec<KgNode>,
    pub edges: Vec<KgEdge>,
    pub total_nodes_in_collection: u32,
    pub truncated: bool,
}

fn require_kg_read(db: &Db, project_id: &str, collection: &str) -> Result<(), String> {
    let rows = db.kg_list_access(project_id)?;
    match access_level_of(&rows, collection) {
        Some("read") | Some("write") => Ok(()),
        // R9 (v0.2.76): an ABSENT row (`None`) is a DENY BY DESIGN — the read
        // gate is deny-by-default, so a project with no kg_collection_access
        // row for this collection has no read access. Do NOT align this with
        // the WRITE endpoint's `resolve_default_access_level` fall-through
        // (which fails OPEN to a permissive default when no row exists): the
        // read path must never fabricate access for an ungranted collection.
        _ => Err(format!(
            "project {} has no read access to collection {}",
            project_id, collection
        )),
    }
}

#[command]
pub async fn kg_load_graph(
    project_id: String,
    collection: String,
    tag_filter: Option<Vec<String>>,
    max_nodes: Option<u32>,
    db: State<'_, Db>,
) -> Result<KgGraph, String> {
    require_kg_read(&db, &project_id, &collection)?;
    let limit = max_nodes.unwrap_or(500).min(2000);

    let base = weaviate_url(&db);
    let client = weaviate_client(&base)?;
    let total = vct_launcher_core::weaviate_counts::fetch_class_count(&client, &base, &collection)
        .await
        .unwrap_or(0) as u32;

    let shape = kg_class_shape_of(&client, &base, &collection).await;
    let tags = tag_filter.as_deref().filter(|t| !t.is_empty());
    let q = kg_graph_query(&collection, limit, tags, &shape);
    let resp = client
        .post(format!("{}/v1/graphql", &base))
        .json(&serde_json::json!({ "query": q }))
        .send()
        .await
        .map_err(|e| format!("graphql: {}", e))?;
    let body: serde_json::Value = resp.json().await.map_err(|e| format!("parse: {}", e))?;

    let empty_vec = vec![];
    let items = match body
        .pointer(&format!("/data/Get/{}", collection))
        .and_then(|v| v.as_array())
    {
        Some(items) => items,
        // No rows AND a GraphQL error: say so instead of showing an empty
        // collection that is not empty.
        None => match graphql_error_message(&body) {
            Some(msg) => return Err(format!("weaviate graphql: {}", msg)),
            None => &empty_vec,
        },
    };

    let mut nodes = Vec::with_capacity(items.len());
    let mut edges = Vec::new();
    let mut title_to_id: std::collections::HashMap<String, String> =
        std::collections::HashMap::new();

    // First pass: build nodes + title -> id lookup.
    for item in items {
        let Some(node) = kg_node_from_item(item, &collection) else {
            continue;
        };
        title_to_id.insert(node.title.clone(), node.id.clone());
        nodes.push(node);
    }

    // Second pass: resolve typed_links `[rel::Target]` into edges. Links
    // to titles we didn't fetch are skipped — caller can fetch the target
    // on demand if the user clicks on a "shadow" reference.
    // Rows are read by their own id (not zipped with `nodes`), so a skipped
    // row cannot shift every later row's links onto the wrong node.
    for item in items {
        let Some(from) = kg_node_from_item(item, &collection) else {
            continue;
        };
        let links = item
            .get("typed_links")
            .and_then(|v| v.as_array())
            .map(|a| a.iter().filter_map(typed_link_parts).collect::<Vec<_>>())
            .unwrap_or_default();
        for (rel, target) in links {
            if let Some(target_id) = title_to_id.get(&target) {
                edges.push(KgEdge {
                    from_id: from.id.clone(),
                    to_id: target_id.clone(),
                    relationship_type: rel,
                });
            }
        }
    }

    Ok(KgGraph {
        nodes,
        edges,
        total_nodes_in_collection: total,
        truncated: kg_graph_truncated(
            total,
            items.len(),
            limit,
            tags.is_some() && kg_tag_filter_applies(&shape),
        ),
    })
}

/// Whether the tag filter can be sent: only when the class has `tags`
/// (asking a docs collection for it fails the whole query).
fn kg_tag_filter_applies(shape: &KgClassShape) -> bool {
    shape.kind.contains(&"tags")
}

/// The `kg_load_graph` GraphQL query: lightweight fields (no full content
/// beyond the excerpt source) for the first `limit` rows, newest first when
/// the class has `updated_at`, so a truncated load is the most recent notes
/// rather than whatever order Weaviate returns (review F5, 2026-12-04).
/// `tags` (non-empty) narrows to rows carrying any of them, when the class
/// has a `tags` property. Values are JSON-escaped, which GraphQL string
/// syntax accepts.
fn kg_graph_query(
    collection: &str,
    limit: u32,
    tags: Option<&[String]>,
    shape: &KgClassShape,
) -> String {
    let mut args = format!("limit: {}", limit);
    if let Some(tags) = tags.filter(|t| !t.is_empty() && kg_tag_filter_applies(shape)) {
        let joined = tags
            .iter()
            .map(|t| serde_json::to_string(t).unwrap_or_else(|_| "\"\"".to_string()))
            .collect::<Vec<_>>()
            .join(",");
        args.push_str(&format!(
            ", where: {{path:[\"tags\"], operator:ContainsAny, valueText:[{}]}}",
            joined
        ));
    }
    if shape.optional.contains(&"updated_at") {
        args.push_str(", sort: [{path:[\"updated_at\"], order:desc}]");
    }
    format!(
        "{{ Get {{ {cls}({args}) {{ {sel} }} }} }}",
        cls = collection,
        args = args,
        sel = kg_node_selection(shape, true),
    )
}

/// Whether more rows exist than were loaded. Unfiltered: the class count
/// says so. Filtered: the class count is not the match count, so a full
/// page (`returned == limit`) is the only sign that more may match.
fn kg_graph_truncated(total: u32, returned: usize, limit: u32, filtered: bool) -> bool {
    if filtered {
        returned as u64 >= limit as u64
    } else {
        total > limit
    }
}

#[command]
pub async fn kg_search(
    project_id: String,
    collections: Vec<String>,
    query: String,
    limit: Option<u32>,
    db: State<'_, Db>,
) -> Result<Vec<KgNode>, String> {
    for c in &collections {
        require_kg_read(&db, &project_id, c)?;
    }
    let limit = limit.unwrap_or(20).min(100);
    let base = weaviate_url(&db);
    let client = weaviate_client(&base)?;

    let mut out = Vec::new();
    for collection in collections {
        // GraphQL safety: validate the class name against a strict
        // whitelist (Weaviate only ever creates classes matching
        // `[A-Za-z][A-Za-z0-9_]*`), and escape backslashes BEFORE
        // quotes in the query string. The original code did only
        // `query.replace('"', "\\\"")` — which means a query like `\"`
        // becomes `\\\"` and Weaviate parses it as literal-backslash +
        // escaped-quote, letting the user's input slip through. Fixed
        // 2026-04-27 alongside the parallel fix in hub/cli_api.rs.
        if !collection
            .chars()
            .next()
            .map(|c| c.is_ascii_alphabetic())
            .unwrap_or(false)
            || !collection
                .chars()
                .all(|c| c.is_ascii_alphanumeric() || c == '_')
        {
            return Err(format!(
                "invalid collection name: {} (must match [A-Za-z][A-Za-z0-9_]*)",
                collection
            ));
        }
        let shape = kg_class_shape_of(&client, &base, &collection).await;
        let escaped_query = query.replace('\\', "\\\\").replace('"', "\\\"");
        let q = format!(
            "{{ Get {{ {cls}(nearText: {{concepts: [\"{query}\"]}}, limit: {lim}) \
                {{ {sel} }} }} }}",
            cls = collection,
            query = escaped_query,
            lim = limit,
            sel = kg_node_selection(&shape, false),
        );
        let resp = client
            .post(format!("{}/v1/graphql", &base))
            .json(&serde_json::json!({ "query": q }))
            .send()
            .await;
        let body: serde_json::Value = match resp {
            Ok(r) => r.json().await.unwrap_or(serde_json::json!({})),
            Err(_) => continue,
        };
        let empty_vec = vec![];
        let items = body
            .pointer(&format!("/data/Get/{}", collection))
            .and_then(|v| v.as_array())
            .unwrap_or(&empty_vec);
        out.extend(
            items
                .iter()
                .filter_map(|item| kg_node_from_item(item, &collection)),
        );
    }
    Ok(out)
}

/// A note's access rule as stored: `None` (absent or null) = never
/// restricted, which is not the same as `[]` = private.
fn node_access_rule(v: Option<&serde_json::Value>) -> Option<Vec<String>> {
    v.filter(|v| !v.is_null()).map(|v| str_array(Some(v)))
}

// ─── Node detail + promote ──────────────────────────────────────────────

#[derive(Debug, Serialize)]
pub struct KgNodeFull {
    pub id: String,
    pub title: String,
    pub node_type: String,
    pub tags: Vec<String>,
    pub collection: String,
    pub content: String,
    pub file_path: Option<String>,
    pub outgoing_links: Vec<KgEdge>,
    /// As stored: `None` = no rule on this note, `[]` = private.
    pub cross_project_access: Option<Vec<String>>,
}

#[command]
pub async fn kg_get_node(
    project_id: String,
    collection: String,
    node_id: String,
    db: State<'_, Db>,
) -> Result<KgNodeFull, String> {
    require_kg_read(&db, &project_id, &collection)?;
    let base = weaviate_url(&db);
    let client = weaviate_client(&base)?;
    let resp = client
        .get(format!("{}/v1/objects/{}/{}", &base, collection, node_id))
        .send()
        .await
        .map_err(|e| format!("weaviate GET: {}", e))?;
    if !resp.status().is_success() {
        return Err(format!("weaviate returned {}", resp.status().as_u16()));
    }
    let body: serde_json::Value = resp.json().await.map_err(|e| format!("parse: {}", e))?;
    let props = body
        .get("properties")
        .cloned()
        .unwrap_or(serde_json::json!({}));
    Ok(KgNodeFull {
        id: node_id,
        title: props
            .get("title")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string(),
        node_type: props
            .get("node_type")
            .and_then(|v| v.as_str())
            .unwrap_or("concept")
            .to_string(),
        tags: props
            .get("tags")
            .and_then(|v| v.as_array())
            .map(|a| {
                a.iter()
                    .filter_map(|t| t.as_str().map(str::to_string))
                    .collect()
            })
            .unwrap_or_default(),
        collection,
        content: props
            .get("content")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string(),
        file_path: props
            .get("file_path")
            .and_then(|v| v.as_str())
            .map(str::to_string),
        outgoing_links: vec![], // caller can fetch neighbors via kg_load_graph
        cross_project_access: node_access_rule(props.get("cross_project_access")),
    })
}

#[derive(Debug, Deserialize)]
pub struct PromoteReq {
    pub project_id: String,
    pub source_collection: String,
    pub node_id: String,
    /// Defaults to the orchestrator root's shared collection.
    pub shared_collection: Option<String>,
}

/// The collection a note is promoted into: the one asked for, else the
/// canonical shared one. An error when neither is known.
fn promote_target(db: &Db, requested: Option<String>) -> Result<String, String> {
    let target = match requested {
        Some(name) => name,
        None => db.get_orchestrator_root_kg_collection()?,
    };
    if target.trim().is_empty() {
        return Err("no shared knowledge graph collection is set on this machine".to_string());
    }
    Ok(target)
}

#[command]
pub async fn kg_promote_to_shared(req: PromoteReq, db: State<'_, Db>) -> Result<(), String> {
    require_kg_read(&db, &req.project_id, &req.source_collection)?;
    let shared = promote_target(&db, req.shared_collection)?;

    let base = weaviate_url(&db);
    let client = weaviate_client(&base)?;
    // 1. Fetch the source node (properties only)
    let src = client
        .get(format!(
            "{}/v1/objects/{}/{}",
            &base, req.source_collection, req.node_id
        ))
        .send()
        .await
        .map_err(|e| format!("fetch source: {}", e))?;
    if !src.status().is_success() {
        return Err(format!("source node not found ({})", src.status().as_u16()));
    }
    let src_body: serde_json::Value = src.json().await.map_err(|e| format!("parse: {}", e))?;
    let mut props = src_body
        .get("properties")
        .cloned()
        .unwrap_or(serde_json::json!({}));
    // Mark provenance so later we can tell where a shared node came from.
    if let Some(obj) = props.as_object_mut() {
        obj.insert(
            "promoted_from_project".into(),
            serde_json::json!(req.project_id),
        );
        obj.insert(
            "promoted_from_collection".into(),
            serde_json::json!(req.source_collection),
        );
        obj.insert(
            "promoted_at".into(),
            serde_json::json!(chrono::Utc::now().to_rfc3339()),
        );
    }

    // 2. Upsert into shared collection.
    let payload = serde_json::json!({
        "class": shared,
        "properties": props,
    });
    let upsert = client
        .post(format!("{}/v1/objects", &base))
        .json(&payload)
        .send()
        .await
        .map_err(|e| format!("upsert: {}", e))?;
    if !upsert.status().is_success() {
        return Err(format!("upsert failed ({})", upsert.status().as_u16()));
    }

    db.audit(
        "kg_promote_to_shared",
        Some(&req.project_id),
        None,
        &serde_json::json!({
            "source_collection": req.source_collection,
            "node_id": req.node_id,
            "shared_collection": shared,
        }),
    )?;
    Ok(())
}

// ─── High-level access mode (collection) ────────────────────────────────
//
// The UI presents four modes: shared / projects / private / none. The DB
// stores per-(project, collection) access levels (read|write|none). This
// wrapper maps the UI mode onto rows for a given owner project + selected
// projects:
//
//   shared:   write row for owner; read row for every other project that exists
//   projects: write row for owner; read row for each id in `project_ids`;
//             none for the rest
//   private:  write row for owner only; none for everyone else
//   none:     v0.2.49 access-matrix Phase 5 (item #14, F-2b) — owner row
//             gets `none` (cuts the owner's own KG MCP read path);
//             peers default to `none`. Used by the GUI's "Remove access"
//             button so revoking the project's own access is distinct
//             from re-granting itself via `private`.
//
// All peer mutations (everything inside the loop iterating `all_projects`)
// are subject to the v0.2.49 Phase 5 item #15 (F-2c) filter: peer rows
// where `is_user_configured()` returns true are NOT touched. This
// preserves user-chosen peer-level downgrades against subsequent
// owner-side mode changes.
//
//   changes:  exactly the levels in `changes`, one per project, and no other
//             row. What the KG page's "Access…" dialog sends: each one is an
//             explicit choice, so the F-2c filter does not apply to it.

#[derive(Debug, Deserialize)]
pub struct CollectionAccessModeReq {
    pub owner_project_id: String,
    pub collection: String,
    pub mode: String, // shared | projects | private | none | changes
    #[serde(default)]
    pub project_ids: Vec<String>,
    #[serde(default)]
    pub changes: Vec<KgGrant>,
}

/// Write the levels chosen in the "Access…" dialog and leave every other row
/// alone. Everything is checked before the first write. The project that owns
/// the collection always keeps `write`; the others get `read` or `none`.
fn apply_access_changes(db: &Db, collection: &str, changes: &[KgGrant]) -> Result<(), String> {
    let root = db.get_orchestrator_root_kg_collection()?;
    let owner = kg_collection_owners(db, &root)?
        .get(&collection.to_ascii_lowercase())
        .and_then(|o| o.project_id.clone());
    let mut writes = Vec::with_capacity(changes.len());
    for c in changes {
        if db.get_project(&c.project_id)?.is_none() {
            return Err(format!("unknown project {}", c.project_id));
        }
        let is_owner = owner.as_deref() == Some(c.project_id.as_str());
        let valid = match c.level.as_str() {
            "write" => is_owner,
            "read" | "none" => !is_owner,
            _ => false,
        };
        if !valid {
            return Err(format!(
                "invalid access level '{}' for project {} on collection {}",
                c.level, c.project_id, collection
            ));
        }
        // Every row that names this collection ([`same_class`]): one left
        // behind would keep the access that was just taken away.
        let mut names: Vec<String> = db
            .kg_list_access(&c.project_id)?
            .into_iter()
            .map(|(name, _)| name)
            .filter(|name| same_class(name, collection))
            .collect();
        if names.is_empty() {
            names.push(collection.to_string());
        }
        writes.push((c, names));
    }
    for (c, names) in writes {
        for name in names {
            db.kg_set_access(&c.project_id, &name, &c.level)?;
        }
    }
    Ok(())
}

#[command]
pub async fn kg_set_collection_access_mode(
    req: CollectionAccessModeReq,
    app: tauri::AppHandle,
    db: State<'_, Db>,
) -> Result<(), String> {
    if req.mode == "changes" {
        let applied = apply_access_changes(&db, &req.collection, &req.changes);
        // First, and also after a failure: part of it may be stored, and the
        // running sessions must know about what is.
        refresh_env_after_access_change(app).await;
        applied?;
        db.audit(
            "kg_collection_access_mode_set",
            Some(&req.owner_project_id),
            None,
            &serde_json::json!({
                "collection": req.collection, "mode": req.mode,
                "changes": req.changes,
            }),
        )?;
        return Ok(());
    }
    if !matches!(
        req.mode.as_str(),
        "shared" | "projects" | "private" | "none"
    ) {
        return Err(format!("invalid mode: {}", req.mode));
    }
    // v0.2.44 V44-C: structural-row guard.
    //
    // The orchestrator-root project's WRITE access to its own primary collection
    // is structural — revoking it breaks the install (kg-sync etc. would refuse
    // to write to the canonical KG). All OTHER access-matrix mutations remain
    // user-controlled (per-project opt-outs, granting read to other projects,
    // non-structural-collection changes, etc.).
    {
        let owner = db
            .get_project(&req.owner_project_id)
            .map_err(|e| format!("get_project failed: {}", e))?;
        if let Some(owner_row) = owner {
            if owner_row.host == crate::db::models::ProjectHost::OrchestratorRoot {
                let primary_binding = db
                    .list_project_kg_bindings(&req.owner_project_id)
                    .map_err(|e| format!("list_project_kg_bindings failed: {}", e))?
                    .into_iter()
                    .find(|b| b.role == "primary");
                if let Some(pb) = primary_binding {
                    if pb.collection_name == req.collection && req.mode != "shared" {
                        return Err(format!(
                            "Refusing to change access mode for orchestrator-root's \
                             structural row (collection '{}', mode '{}'). The \
                             orchestrator-root project must retain write access to its \
                             primary collection.",
                            req.collection, req.mode,
                        ));
                    }
                }
            }
        }
    }
    // v0.2.49 access-matrix Phase 5 item #14 (F-2b): owner row depends
    // on mode. For modes shared/projects/private the owner retains
    // `write` on its own collection. For mode='none' (the GUI's
    // "Remove access" payload) the owner is explicitly set to `none` —
    // this cuts the project's hooks + MCP read path on its own KG.
    // The orchestrator-root structural-row guard above already rejects
    // mode='none' before we reach this write, so we never attempt to
    // demote the structural row here.
    let owner_level = if req.mode == "none" { "none" } else { "write" };
    db.kg_set_access(&req.owner_project_id, &req.collection, owner_level)?;

    // v0.2.49 access-matrix Phase 5 item #15 (F-2c): the peer-mutation
    // loop only touches rows where `is_user_configured()` reads FALSE
    // (i.e. seed-path rows with `created_at == updated_at`). Rows the
    // user has explicitly downgraded/upgraded through any prior
    // mutation are preserved unconditionally. This honours the
    // "explicit user choice wins over later owner-side mode set"
    // invariant from the v0.2.49 access-matrix overhaul.
    //
    // Soft-fail on the row-read step: a DB error when reading a peer's
    // access row is treated as "row is not user-configured" so the
    // loop still applies the mode-derived default. The conservative
    // alternative (skip on any read error) would silently drop
    // mutations and surface as "mode change didn't take effect."
    let all_projects = db.list_projects()?;
    for p in all_projects.iter() {
        if p.id == req.owner_project_id {
            continue;
        }
        let peer_is_user_configured = db
            .kg_get_access_row(&p.id, &req.collection)
            .ok()
            .flatten()
            .map(|row| row.is_user_configured())
            .unwrap_or(false);
        if peer_is_user_configured {
            continue;
        }
        let level = match req.mode.as_str() {
            "shared" => "read",
            "projects" => {
                if req.project_ids.iter().any(|x| x == &p.id) {
                    "read"
                } else {
                    "none"
                }
            }
            // private | none — every peer that isn't user-configured
            // gets `none`.
            _ => "none",
        };
        db.kg_set_access(&p.id, &req.collection, level)?;
    }
    refresh_env_after_access_change(app).await;
    db.audit(
        "kg_collection_access_mode_set",
        Some(&req.owner_project_id),
        None,
        &serde_json::json!({
            "collection": req.collection, "mode": req.mode,
            "project_count": req.project_ids.len(),
        }),
    )?;
    Ok(())
}

async fn refresh_env_after_access_change(app: tauri::AppHandle) {
    // P1-D (2026-05-08): refresh env files for every affected project so
    // running sessions pick up the new VCT_KG_ACCESS_LIST without a
    // restart. The mode setter modifies every other project's row, so
    // we refresh all projects. Soft-fail per project; one bad write
    // does not abort the remaining refreshes.
    //
    // v0.2.101 review S6 (found tracing the callers of the all-projects
    // re-projection): this used to be a hand-rolled inline loop over
    // `refresh_project_env_with_db` — a second copy of
    // `refresh_all_projects_env_with_db` minus its phantom-folder skip, run
    // on a tokio worker for N × (up to 300 s) subprocesses. It now calls the
    // one core, on the blocking pool (F3). The access rows above have
    // already committed, so a join failure is logged, never propagated.
    if let Err(e) = crate::commands::blocking::run_with_db_on_blocking_pool(
        app,
        "kg_set_collection_access_mode env re-projection",
        |db| {
            let report = crate::commands::projects_v2::refresh_all_projects_env_with_db(db);
            if !report.global_warnings.is_empty() || !report.failed.is_empty() {
                tracing::warn!(
                    "[vct] kg_set_collection_access_mode: env re-projection warnings: \
                     global={:?} failed={:?}",
                    report.global_warnings,
                    report.failed
                );
            }
        },
    )
    .await
    {
        tracing::warn!(
            "[vct] warning: kg_set_collection_access_mode: {} (access rows already committed)",
            e
        );
    }
}

// ─── Per-node access (cross-project scoping) ────────────────────────────
//
// Stores allowed project IDs in the Weaviate object's `cross_project_access`
// property. If the property doesn't exist on the schema yet, Weaviate's
// REST PATCH will fail; we catch and report so callers can run a schema
// migration. This is best-effort — the launcher's collection-level access
// gate is still authoritative for reads.
//
// ENFORCED SINCE v0.2.102 (S2 + W4-G) on EVERY KG read surface, through
// one verdict (`vco_lib/kg_node_access.py`): the weaviate-kg MCP fan-out
// (`hybrid_search` / `semantic_graph_search` over the shared KG +
// `VCT_KG_ACCESS_LIST`, `search_code_graph` over
// `VCT_CODE_GRAPH_ACCESS_LIST`), the hook router's KG leg
// (`rl_kg_search.py`, every context-injection surface) and the kg-search /
// kg-info CLIs filter every NON-SELF row carrying a `cross_project_access`
// restriction to the requesting project. Rows without the property
// stay unrestricted (legacy back-compat); `*` = every project; `[]` =
// private; a list = exactly those launcher project IDs. The node writers carry
// the property over a rewrite (same module, `carried_restriction`). The KG screen says
// so next to the control (`lib/kg/node-access-notice.ts`).

#[derive(Debug, Deserialize)]
pub struct NodeAccessReq {
    pub project_id: String,
    pub collection: String,
    pub node_id: String,
    pub mode: String, // shared | projects | private
    #[serde(default)]
    pub project_ids: Vec<String>,
}

#[command]
pub async fn kg_set_node_access(req: NodeAccessReq, db: State<'_, Db>) -> Result<(), String> {
    require_kg_read(&db, &req.project_id, &req.collection)?;
    if !matches!(req.mode.as_str(), "shared" | "projects" | "private") {
        return Err(format!("invalid mode: {}", req.mode));
    }
    let allowed = compute_allowed_ids(&req.mode, &req.project_ids);
    let base = weaviate_url(&db);
    let client = weaviate_client(&base)?;
    set_node_access(&client, &base, &req.collection, &req.node_id, &allowed).await?;
    db.audit(
        "kg_node_access_set",
        Some(&req.project_id),
        None,
        &serde_json::json!({
            "collection": req.collection, "node_id": req.node_id,
            "mode": req.mode, "project_count": req.project_ids.len(),
        }),
    )?;
    Ok(())
}

fn compute_allowed_ids(mode: &str, project_ids: &[String]) -> Vec<String> {
    match mode {
        "shared" => vec!["*".to_string()],
        "projects" => project_ids.to_vec(),
        _ => vec![],
    }
}

/// Set the access of the node `row_id` belongs to, on EVERY row of the node.
///
/// A long node is stored as one row per chunk, the KG screen lists rows, and
/// every reader judges row by row (`vco_lib/kg_node_access.py`): restricting
/// only the row the owner clicked left the rest of the note readable.
async fn set_node_access(
    client: &reqwest::Client,
    base_url: &str,
    collection: &str,
    row_id: &str,
    allowed: &[String],
) -> Result<(), String> {
    for id in node_row_ids(client, base_url, collection, row_id).await? {
        patch_node_access(client, base_url, collection, &id, allowed).await?;
    }
    Ok(())
}

/// The rows that store the same node as `row_id`: those with its exact
/// `file_path` (a node's identity). Just `row_id` when it has no path.
async fn node_row_ids(
    client: &reqwest::Client,
    base_url: &str,
    collection: &str,
    row_id: &str,
) -> Result<Vec<String>, String> {
    const PAGE: usize = 1000;
    let row = get_json(
        client.get(format!("{base_url}/v1/objects/{collection}/{row_id}")),
        "read the node",
    )
    .await?;
    let path = row
        .pointer("/properties/file_path")
        .and_then(|v| v.as_str())
        .unwrap_or("");
    let mut ids = vec![row_id.to_string()];
    if path.trim().is_empty() {
        return Ok(ids);
    }
    // `file_path` is word-tokenized, so Equal also returns other files whose
    // path contains the same words, in either separator spelling: it only
    // narrows, the exact path decides.
    let wanted = canonical_node_path(path);
    let quoted = serde_json::to_string(&wanted).map_err(|e| format!("quote path: {e}"))?;
    let mut offset = 0;
    loop {
        let query = format!(
            "{{ Get {{ {collection}(where: {{path:[\"file_path\"], operator:Equal, \
             valueText:{quoted}}}, limit: {PAGE}, offset: {offset}) \
             {{ file_path _additional {{ id }} }} }} }}"
        );
        let body = get_json(
            client
                .post(format!("{base_url}/v1/graphql"))
                .json(&serde_json::json!({ "query": query })),
            "list the node's rows",
        )
        .await?;
        if let Some(msg) = graphql_error_message(&body) {
            return Err(format!("weaviate graphql: {msg}"));
        }
        let rows = body
            .pointer(&format!("/data/Get/{collection}"))
            .and_then(|v| v.as_array())
            .ok_or("weaviate returned no row list for the node")?;
        for row in rows {
            let same = row
                .get("file_path")
                .and_then(|v| v.as_str())
                .is_some_and(|p| canonical_node_path(p) == wanted);
            let id = row.pointer("/_additional/id").and_then(|v| v.as_str());
            if let (true, Some(id)) = (same, id) {
                if !ids.iter().any(|known| known == id) {
                    ids.push(id.to_string());
                }
            }
        }
        if rows.len() < PAGE {
            return Ok(ids);
        }
        offset += PAGE;
    }
}

/// `file_path` with POSIX separators: rows written on Windows by old versions
/// carry backslashes.
fn canonical_node_path(path: &str) -> String {
    path.trim().replace('\\', "/")
}

async fn get_json(req: reqwest::RequestBuilder, what: &str) -> Result<serde_json::Value, String> {
    let resp = req
        .send()
        .await
        .map_err(|e| format!("weaviate, {what}: {e}"))?;
    if !resp.status().is_success() {
        return Err(format!("weaviate returned {} ({what})", resp.status()));
    }
    resp.json()
        .await
        .map_err(|e| format!("weaviate, {what}: {e}"))
}

async fn patch_node_access(
    client: &reqwest::Client,
    base_url: &str,
    collection: &str,
    node_id: &str,
    allowed: &[String],
) -> Result<(), String> {
    let payload = serde_json::json!({
        "class": collection,
        "properties": { "cross_project_access": allowed },
    });
    let resp = client
        .patch(format!(
            "{}/v1/objects/{}/{}",
            base_url, collection, node_id
        ))
        .json(&payload)
        .send()
        .await
        .map_err(|e| format!("weaviate PATCH {}: {}", node_id, e))?;
    if !resp.status().is_success() {
        let status = resp.status().as_u16();
        let body = resp.text().await.unwrap_or_default();
        return Err(format!(
            "weaviate returned {} for node {}: {}. Schema may be missing 'cross_project_access' property — run kg_ensure_node_access_schema.",
            status,
            node_id,
            body.chars().take(200).collect::<String>()
        ));
    }
    Ok(())
}

// ─── Bulk per-node access ────────────────────────────────────────────────
//
// Apply the same access mode to many nodes in a single collection (each on
// all of its rows, `set_node_access`).
// Uses iteration (not a Weaviate batch endpoint — Weaviate's batch API
// is for object create / delete, not partial-property updates).
// Continues on per-node failure and returns a summary so the UI can
// render "47 / 50 succeeded" instead of stopping at the first error.

#[derive(Debug, Deserialize)]
pub struct NodeAccessBulkReq {
    pub project_id: String,
    pub collection: String,
    pub node_ids: Vec<String>,
    pub mode: String, // shared | projects | private
    #[serde(default)]
    pub project_ids: Vec<String>,
}

#[derive(Debug, Serialize)]
pub struct BulkAccessResult {
    pub succeeded: usize,
    pub failed: usize,
    pub failures: Vec<BulkFailure>,
}

#[derive(Debug, Serialize)]
pub struct BulkFailure {
    pub id: String,
    pub error: String,
}

#[command]
pub async fn kg_set_node_access_bulk(
    req: NodeAccessBulkReq,
    db: State<'_, Db>,
) -> Result<BulkAccessResult, String> {
    require_kg_read(&db, &req.project_id, &req.collection)?;
    if !matches!(req.mode.as_str(), "shared" | "projects" | "private") {
        return Err(format!("invalid mode: {}", req.mode));
    }
    if req.node_ids.is_empty() {
        return Ok(BulkAccessResult {
            succeeded: 0,
            failed: 0,
            failures: vec![],
        });
    }

    let allowed = compute_allowed_ids(&req.mode, &req.project_ids);
    let base = weaviate_url(&db);
    let client = weaviate_client(&base)?;

    let mut succeeded = 0usize;
    let mut failures: Vec<BulkFailure> = Vec::new();
    for node_id in &req.node_ids {
        match set_node_access(&client, &base, &req.collection, node_id, &allowed).await {
            Ok(()) => succeeded += 1,
            Err(e) => failures.push(BulkFailure {
                id: node_id.clone(),
                error: e,
            }),
        }
    }

    // Single audit event for the bulk op, not one per node.
    db.audit(
        "kg_node_access_set_bulk",
        Some(&req.project_id),
        None,
        &serde_json::json!({
            "collection": req.collection,
            "mode": req.mode,
            "project_count": req.project_ids.len(),
            "node_count": req.node_ids.len(),
            "succeeded": succeeded,
            "failed": failures.len(),
        }),
    )?;

    Ok(BulkAccessResult {
        succeeded,
        failed: failures.len(),
        failures,
    })
}

/// Add `cross_project_access: text[]` to a Weaviate collection's schema if
/// it's missing. Idempotent. Returns true if added, false if already present.
#[command]
pub async fn kg_ensure_node_access_schema(
    collection: String,
    db: State<'_, Db>,
) -> Result<bool, String> {
    let base = weaviate_url(&db);
    let client = weaviate_client(&base)?;
    let url = format!("{}/v1/schema/{}", &base, collection);
    let resp = client
        .get(&url)
        .send()
        .await
        .map_err(|e| format!("weaviate GET schema: {}", e))?;
    if !resp.status().is_success() {
        return Err(format!("schema fetch returned {}", resp.status().as_u16()));
    }
    let schema: serde_json::Value = resp.json().await.map_err(|e| format!("parse: {}", e))?;
    let already = schema_property_names(&schema).contains("cross_project_access");
    if already {
        return Ok(false);
    }
    let body = serde_json::json!({
        "name": "cross_project_access",
        "dataType": ["text[]"],
        "description": "Project IDs with cross-project read access ('*' = shared with all)",
    });
    let resp = client
        .post(format!("{}/properties", url))
        .json(&body)
        .send()
        .await
        .map_err(|e| format!("add property: {}", e))?;
    if !resp.status().is_success() {
        return Err(format!(
            "add property returned {}: {}",
            resp.status().as_u16(),
            resp.text().await.unwrap_or_default()
        ));
    }
    Ok(true)
}

#[cfg(test)]
mod tests {
    use super::is_codegraph_class;
    use crate::db::models::ProjectHost;
    use crate::db::Db;
    use serde_json::Value as JsonValue;

    // ── v0.2.105 lazy-load counts: live-count scope policies ──────────
    //
    // A live Aggregate lazy-loads a Weaviate class into RAM for good, so
    // the listing commands may count LIVE only what the acting project
    // can actually read (own + granted + the shared root on the KG side;
    // own + read-granted prefixes on the codegraph side). Everything
    // else comes from the launcher.db count cache. The HTTP/cache half
    // of the policy is tested in vct_launcher_core::weaviate_counts;
    // these tests pin the SCOPE decision both views feed it.

    fn grants(pairs: &[(&str, &str)]) -> std::collections::HashMap<String, String> {
        pairs
            .iter()
            .map(|(k, v)| (k.to_string(), v.to_string()))
            .collect()
    }

    fn own(primary: &str) -> crate::db::access::OwnKgAccessCollections {
        // Derive the `_Development` / `_Diagrams` siblings exactly like
        // `Db::own_kg_access_collections` does (suffix-swap).
        let dev = format!(
            "{}_Development",
            primary.strip_suffix("_KnowledgeGraph").unwrap_or(primary)
        );
        let diagrams = format!(
            "{}_Diagrams",
            primary.strip_suffix("_KnowledgeGraph").unwrap_or(primary)
        );
        crate::db::access::OwnKgAccessCollections {
            primary: primary.to_string(),
            dev,
            diagrams,
            is_root: false,
        }
    }

    #[test]
    fn kg_live_scope_is_granted_plus_own_plus_shared_only() {
        let g = grants(&[
            ("Own_KnowledgeGraph", "write"),
            ("Granted_KnowledgeGraph", "read"),
            ("Revoked_KnowledgeGraph", "none"),
        ]);
        let scope = super::kg_live_count_scope(
            &g,
            "VibeCodedOrchestrator_KnowledgeGraph",
            &own("Own_KnowledgeGraph"),
        );
        // ACT: own (write) and granted (read) count live.
        assert!(scope.contains("Own_KnowledgeGraph"));
        assert!(scope.contains("Granted_KnowledgeGraph"));
        // ACT: the shared root counts live even without a grant row.
        assert!(scope.contains("VibeCodedOrchestrator_KnowledgeGraph"));
        // LEAVE-ALONE: revoked / ungranted collections are NOT in scope —
        // they are served from the cache and never Aggregate-queried.
        assert!(!scope.contains("Revoked_KnowledgeGraph"));
        assert!(!scope.contains("Strangers_KnowledgeGraph"));
        assert_eq!(
            scope.len(),
            5,
            "scope must be exactly: own kg + own dev + own diagrams + granted + shared"
        );
    }

    // v0.2.105 fix: the project's OWN Development collection counts live
    // even when the access matrix carries NO row for it (the state the
    // review found: a pre-populate install's `_Development` class showed
    // "—" or a stale cached number although it is the project's own).
    #[test]
    fn kg_live_scope_counts_the_projects_own_dev_and_diagrams_live() {
        // The access matrix knows ONLY the primary KG — no dev row.
        let g = grants(&[("Acme_KnowledgeGraph", "write")]);
        let scope = super::kg_live_count_scope(&g, "", &own("Acme_KnowledgeGraph"));
        // ACT: the own dev + diagrams classes are in the live scope.
        assert!(
            scope.contains("Acme_Development"),
            "the project's own Development collection must count live"
        );
        assert!(
            scope.contains("Acme_Diagrams"),
            "the project's own Diagrams collection must count live"
        );
        // LEAVE-ALONE: another project's dev class is NOT pulled in.
        assert!(!scope.contains("Other_Development"));
        assert_eq!(scope.len(), 3, "primary + dev + diagrams only");
    }

    #[test]
    fn kg_live_scope_without_shared_root_is_grants_plus_own() {
        let g = grants(&[("Own_KnowledgeGraph", "write")]);
        let scope = super::kg_live_count_scope(&g, "", &own("Own_KnowledgeGraph"));
        assert_eq!(scope.len(), 3);
        assert!(scope.contains("Own_KnowledgeGraph"));
    }

    // ── v0.2.105 fix round (counts LOW + NIT): the Db-backed wiring ──────
    //
    // The pure-scope tests above hand-build `own(...)`, so nothing in them
    // could fail if the command passed an EMPTY OwnKgAccessCollections (or
    // deleted the own computation entirely). These tests drive the SAME
    // `kg_own_collections` the command calls, against a real seeded Db —
    // binding-first, no access rows — and the command body itself against a
    // fake Weaviate.

    #[test]
    fn kg_own_collections_come_from_the_binding_not_the_access_rows() {
        let db = Db::open_in_memory().unwrap();
        db.insert_project("p1", "Acme", "/tmp/acme", ProjectHost::Base, "acme")
            .unwrap();
        db.set_project_kg_binding(
            "p1",
            "primary",
            "Acme_KnowledgeGraph",
            None,
            None,
            None,
            &serde_json::json!({}),
        )
        .unwrap();
        // NO kg_collection_access rows at all: the matrix knows nothing
        // about Acme_Development — the pre-populate-install state the
        // v0.2.105 fix exists for.
        let own = super::kg_own_collections(&db, "p1", "");
        assert_eq!(own.primary, "Acme_KnowledgeGraph");
        assert_eq!(own.dev, "Acme_Development");
        assert_eq!(own.diagrams, "Acme_Diagrams");
        let scope = super::kg_live_count_scope(&std::collections::HashMap::new(), "", &own);
        assert!(
            scope.contains("Acme_Development"),
            "the own dev class must reach the live scope through the Db wiring: {scope:?}"
        );
        assert!(scope.contains("Acme_Diagrams"), "{scope:?}");
    }

    #[test]
    fn kg_own_collections_for_an_unknown_project_never_put_empty_strings_in_scope() {
        // LEAVE-ALONE + the NIT: no project row → the degraded default, and
        // the scope drops the empty names instead of inserting "" placeholders.
        let db = Db::open_in_memory().unwrap();
        let own = super::kg_own_collections(&db, "missing", "");
        assert_eq!(
            (
                own.primary.as_str(),
                own.dev.as_str(),
                own.diagrams.as_str()
            ),
            ("", "", "")
        );
        let scope = super::kg_live_count_scope(&std::collections::HashMap::new(), "", &own);
        assert!(
            scope.is_empty(),
            "a degraded own-resolution must add nothing to the live scope: {scope:?}"
        );
    }

    /// A minimal fake Weaviate over raw TCP (the same shape as the
    /// `vct-launcher-core::weaviate_counts` test harness): serves
    /// `GET /v1/schema` with `classes`, answers `POST /v1/graphql`
    /// Aggregate queries out of `counts`, and records every class it was
    /// asked to count so the test asserts EXACTLY which classes were
    /// Aggregate-queried (a live count lazy-loads a class into RAM — the
    /// whole reason the scope exists).
    struct FakeWeaviate {
        port: u16,
        asked: std::sync::Arc<std::sync::Mutex<Vec<String>>>,
    }

    impl FakeWeaviate {
        async fn start(classes: Vec<String>, counts: Vec<(String, u64)>) -> Self {
            let asked = std::sync::Arc::new(std::sync::Mutex::new(Vec::new()));
            let asked_srv = asked.clone();
            let port = Self::serve(move |text| {
                if text.lines().next().unwrap_or("").contains("/v1/schema") {
                    return serde_json::json!({
                        "classes": classes.iter()
                            .map(|c| serde_json::json!({"class": c}))
                            .collect::<Vec<_>>()
                    });
                }
                // Extract the class out of "Aggregate { <Class> {".
                let class = text
                    .split("Aggregate { ")
                    .nth(1)
                    .and_then(|rest| rest.split(" {").next())
                    .unwrap_or("")
                    .to_string();
                asked_srv.lock().unwrap().push(class.clone());
                match counts.iter().find(|(c, _)| *c == class) {
                    Some((c, n)) => serde_json::json!({
                        "data": {"Aggregate": {c: [{"meta": {"count": n}}]}}
                    }),
                    None => serde_json::json!({"data": {}}),
                }
            })
            .await;
            FakeWeaviate { port, asked }
        }

        /// The HTTP half: answers every request (`answer` gets its full text)
        /// with 200 and the JSON it returns. Returns the port.
        async fn serve(answer: impl Fn(&str) -> serde_json::Value + Send + Sync + 'static) -> u16 {
            use tokio::io::{AsyncReadExt, AsyncWriteExt};

            let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
                .await
                .expect("bind");
            let port = listener.local_addr().expect("addr").port();
            let answer = std::sync::Arc::new(answer);
            tokio::spawn(async move {
                loop {
                    let (mut stream, _) = match listener.accept().await {
                        Ok(s) => s,
                        Err(_) => return,
                    };
                    let answer = answer.clone();
                    tokio::spawn(async move {
                        let mut buf = Vec::new();
                        let mut tmp = [0u8; 4096];
                        loop {
                            match stream.read(&mut tmp).await {
                                Ok(0) | Err(_) => return,
                                Ok(n) => {
                                    buf.extend_from_slice(&tmp[..n]);
                                    if let Some(hdr_end) =
                                        buf.windows(4).position(|w| w == b"\r\n\r\n")
                                    {
                                        let headers =
                                            String::from_utf8_lossy(&buf[..hdr_end]).to_string();
                                        let len = headers
                                            .lines()
                                            .find_map(|l| {
                                                let (k, v) = l.split_once(':')?;
                                                if k.trim().eq_ignore_ascii_case("content-length") {
                                                    v.trim().parse::<usize>().ok()
                                                } else {
                                                    None
                                                }
                                            })
                                            .unwrap_or(0);
                                        if buf.len() >= hdr_end + 4 + len {
                                            break;
                                        }
                                    }
                                }
                            }
                        }
                        let text = String::from_utf8_lossy(&buf).to_string();
                        let payload = answer(&text).to_string();
                        let http = format!(
                            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\
                             Content-Length: {}\r\nConnection: close\r\n\r\n{}",
                            payload.len(),
                            payload
                        );
                        let _ = stream.write_all(http.as_bytes()).await;
                    });
                }
            });
            port
        }
    }

    /// Restricting one listed row of a long note restricts all of its rows,
    /// in both path spellings, and no other note's.
    #[tokio::test]
    async fn node_access_is_set_on_every_row_of_the_node() {
        let patched = std::sync::Arc::new(std::sync::Mutex::new(Vec::<String>::new()));
        let log = patched.clone();
        let port = FakeWeaviate::serve(move |text| {
            let first = text.lines().next().unwrap_or("");
            if first.starts_with("PATCH") {
                assert!(text.contains(r#""cross_project_access":["p1"]"#), "{text}");
                let id = first.split(' ').nth(1).unwrap().rsplit('/').next().unwrap();
                log.lock().unwrap().push(id.to_string());
                return serde_json::json!({});
            }
            if first.contains("/v1/objects/Acme_KnowledgeGraph/no-path") {
                return serde_json::json!({"properties": {"title": "t"}});
            }
            if first.contains("/v1/objects/") {
                return serde_json::json!({"properties": {"file_path": "knowledge/a/note.md"}});
            }
            let row = |id: &str, path: &str| {
                serde_json::json!({"file_path": path, "_additional": {"id": id}})
            };
            serde_json::json!({"data": {"Get": {"Acme_KnowledgeGraph": [
                row("c1", "knowledge/a/note.md"),
                row("c2", "knowledge/a/note.md"),
                row("win", r"knowledge\a\note.md"),
                row("other", "knowledge/a/long-note.md"),
            ]}}})
        })
        .await;
        let base = format!("http://127.0.0.1:{port}");
        let client = super::weaviate_client(&base).unwrap();
        let allowed = vec!["p1".to_string()];
        for (clicked, want) in [
            ("c2", vec!["c1", "c2", "win"]),
            ("no-path", vec!["no-path"]),
        ] {
            super::set_node_access(&client, &base, "Acme_KnowledgeGraph", clicked, &allowed)
                .await
                .unwrap();
            let mut got = std::mem::take(&mut *patched.lock().unwrap());
            got.sort();
            assert_eq!(got, want, "clicked {clicked}");
        }
    }

    #[tokio::test]
    async fn kg_list_collections_counts_the_projects_own_dev_class_live() {
        // THE COMMAND PATH (counts LOW): seeded project + primary binding,
        // NO `_Development` access row — the dev class must be counted LIVE
        // (Some(7)) because `kg_list_collections_inner` folds the Db-resolved
        // own collections into the scope. Deleting the `kg_own_collections`
        // wiring (or passing an empty struct) drops it to the never-counted
        // cache value (None) and turns this red.
        let fake = FakeWeaviate::start(
            vec![
                "Acme_KnowledgeGraph".to_string(),
                "Acme_Development".to_string(),
                "Strangers_KnowledgeGraph".to_string(),
            ],
            vec![
                ("Acme_KnowledgeGraph".to_string(), 3),
                ("Acme_Development".to_string(), 7),
                ("Strangers_KnowledgeGraph".to_string(), 99),
            ],
        )
        .await;
        let db = Db::open_in_memory().unwrap();
        db.lock()
            .execute(
                "INSERT INTO service_endpoints \
                 (service, mode, scheme, host, port, grpc_port, source, updated_at) \
                 VALUES ('weaviate','adopted_external','http','127.0.0.1',?1,?1,'install_probe',0)",
                rusqlite::params![fake.port],
            )
            .unwrap();
        db.insert_project("p1", "Acme", "/tmp/acme", ProjectHost::Base, "acme")
            .unwrap();
        db.set_project_kg_binding(
            "p1",
            "primary",
            "Acme_KnowledgeGraph",
            None,
            None,
            None,
            &serde_json::json!({}),
        )
        .unwrap();

        let out = super::kg_list_collections_inner(Some("p1"), &db)
            .await
            .expect("command");
        let by_name = |n: &str| {
            out.iter()
                .find(|c| c.name == n)
                .unwrap_or_else(|| panic!("{n} not listed: {out:?}"))
        };
        assert_eq!(
            by_name("Acme_Development").node_count,
            Some(7),
            "the project's OWN dev collection counts live through the command's own-wiring"
        );
        assert_eq!(by_name("Acme_KnowledgeGraph").node_count, Some(3));
        // LEAVE-ALONE: a stranger's collection is NOT Aggregate-queried —
        // it shows the (never-set) cache value, "—" in the GUI.
        assert_eq!(by_name("Strangers_KnowledgeGraph").node_count, None);
        let asked = fake.asked.lock().unwrap();
        assert!(
            asked.iter().any(|c| c == "Acme_Development"),
            "the dev class was never live-queried: {asked:?}"
        );
        assert!(
            !asked.iter().any(|c| c == "Strangers_KnowledgeGraph"),
            "an out-of-scope class must never be Aggregate-queried: {asked:?}"
        );
    }

    /// An in-memory launcher.db whose Weaviate endpoint is `fake`.
    fn db_for(fake: &FakeWeaviate) -> Db {
        let db = Db::open_in_memory().unwrap();
        db.lock()
            .execute(
                "INSERT INTO service_endpoints \
                 (service, mode, scheme, host, port, grpc_port, source, updated_at) \
                 VALUES ('weaviate','adopted_external','http','127.0.0.1',?1,?1,'install_probe',0)",
                rusqlite::params![fake.port],
            )
            .unwrap();
        db
    }

    fn bind_kg(db: &Db, project_id: &str, role: &str, collection: &str) {
        db.set_project_kg_binding(
            project_id,
            role,
            collection,
            None,
            None,
            None,
            &serde_json::json!({}),
        )
        .unwrap();
    }

    fn strings(names: &[&str]) -> Vec<String> {
        names.iter().map(|n| n.to_string()).collect()
    }

    const KG_CLASSES: [&str; 9] = [
        "Shared_KnowledgeGraph",
        "Shared_Development",
        "Shop_notes_KnowledgeGraph",
        "Shop_notes_Development",
        "Shop_notes_Diagrams",
        "TravelApp_KnowledgeGraph",
        "Old_trips_KnowledgeGraph",
        "Leftover_KnowledgeGraph",
        "MyShop_KnowledgeGraph",
    ];

    /// Root + "my-shop" bound to a name its own name does not give + a
    /// project without any binding.
    fn seed_owners(db: &Db) {
        db.insert_project(
            "root",
            "orchestrator",
            "/tmp/root",
            ProjectHost::OrchestratorRoot,
            "orchestrator",
        )
        .unwrap();
        db.insert_project(
            "p1",
            "my-shop",
            "/tmp/my-shop",
            ProjectHost::Base,
            "my-shop",
        )
        .unwrap();
        db.insert_project(
            "p2",
            "Travel App",
            "/tmp/travel-app",
            ProjectHost::Base,
            "travel-app",
        )
        .unwrap();
        bind_kg(db, "root", "primary", "Shared_KnowledgeGraph");
        // Lower-case on purpose: Weaviate capitalises the class.
        bind_kg(db, "p1", "primary", "shop_notes_KnowledgeGraph");
        bind_kg(db, "p1", "archive", "Old_trips_KnowledgeGraph");
        db.set_orchestrator_root_kg_collection("Shared_KnowledgeGraph")
            .unwrap();
    }

    #[tokio::test]
    async fn kg_list_collections_names_owner_and_kind_from_the_records() {
        let fake = FakeWeaviate::start(strings(&KG_CLASSES), vec![]).await;
        let db = db_for(&fake);
        seed_owners(&db);
        let out = super::kg_list_collections_inner(Some("p1"), &db)
            .await
            .expect("command");
        let got = |n: &str| {
            let c = out.iter().find(|c| c.name == n).expect(n);
            (c.owner_project_id.as_deref(), c.kind)
        };
        assert_eq!(got("Shop_notes_KnowledgeGraph"), (Some("p1"), "knowledge"));
        assert_eq!(got("Shop_notes_Development"), (Some("p1"), "docs"));
        assert_eq!(got("Shop_notes_Diagrams"), (Some("p1"), "diagrams"));
        assert_eq!(got("Old_trips_KnowledgeGraph"), (Some("p1"), "other"));
        // No binding: the one naming rule still places its notes.
        assert_eq!(got("TravelApp_KnowledgeGraph"), (Some("p2"), "knowledge"));
        // The shared notes are the root's own notes.
        assert_eq!(got("Shared_KnowledgeGraph"), (Some("root"), "shared"));
        assert_eq!(got("Shared_Development"), (Some("root"), "docs"));
        // Nobody's, although the names look like a project's notes; the
        // second one even looks like my-shop's, whose binding says otherwise.
        assert_eq!(got("Leftover_KnowledgeGraph"), (None, "other"));
        assert_eq!(got("MyShop_KnowledgeGraph"), (None, "other"));
    }

    // Regression: records in another case than the class were not found, so
    // my-shop "had no permission to read" its own notes.
    #[tokio::test]
    async fn kg_access_rows_are_found_ignoring_case() {
        let fake = FakeWeaviate::start(
            strings(&KG_CLASSES),
            vec![("Shop_notes_KnowledgeGraph".to_string(), 12)],
        )
        .await;
        let db = db_for(&fake);
        seed_owners(&db);
        db.kg_set_access("p1", "shop_notes_KnowledgeGraph", "write")
            .unwrap();
        db.kg_set_access("p2", "shop_notes_KnowledgeGraph", "none")
            .unwrap();
        let out = super::kg_list_collections_inner(Some("p1"), &db)
            .await
            .expect("command");
        let notes = out
            .iter()
            .find(|c| c.name == "Shop_notes_KnowledgeGraph")
            .unwrap();
        assert_eq!(notes.access, "write");
        assert_eq!(notes.node_count, Some(12), "own notes are counted live");
        let mut grants = notes.grants.clone();
        grants.sort_by(|a, b| a.project_id.cmp(&b.project_id));
        assert_eq!(
            grants,
            [grant("p1", "write"), grant("p2", "none")],
            "the stored levels, one per project with a row"
        );

        let read = |id: &str, name: &str| super::require_kg_read(&db, id, name);
        read("p1", "Shop_notes_KnowledgeGraph").expect("own notes");
        // Still deny by default: a `none` row, no row, another collection.
        assert!(read("p2", "Shop_notes_KnowledgeGraph").is_err());
        assert!(read("root", "Shop_notes_KnowledgeGraph").is_err());
        assert!(read("p1", "Shop_notes_Development").is_err());
        // The exact row decides over one in another case.
        db.kg_set_access("p2", "Shop_notes_KnowledgeGraph", "read")
            .unwrap();
        read("p2", "Shop_notes_KnowledgeGraph").expect("exact row");
        assert!(read("p2", "shop_notes_KnowledgeGraph").is_err());
    }

    fn grant(project_id: &str, level: &str) -> super::KgGrant {
        super::KgGrant {
            project_id: project_id.to_string(),
            level: level.to_string(),
        }
    }

    /// Stored levels per project for one collection name.
    fn levels(db: &Db, collection: &str, ids: &[&str]) -> Vec<Option<String>> {
        ids.iter()
            .map(|id| db.kg_get_access(id, collection).unwrap())
            .collect()
    }

    #[test]
    fn access_changes_are_always_applied_and_touch_nothing_else() {
        let db = Db::open_in_memory().unwrap();
        seed_owners(&db);
        for id in ["p3", "p4", "p5"] {
            seed_base_project(&db, id);
        }
        let c = "Shop_notes_KnowledgeGraph";
        db.kg_seed_access("p1", c, "write").unwrap();
        db.kg_seed_access("p2", c, "read").unwrap();
        // Both changed once already: `mode` skips such rows.
        for (id, first, now) in [("p3", "read", "none"), ("p4", "none", "read")] {
            db.kg_seed_access(id, c, first).unwrap();
            db.kg_set_access(id, c, now).unwrap();
            db.lock()
                .execute(
                    "UPDATE kg_collection_access SET updated_at = created_at + 1 \
                     WHERE project_id = ?1",
                    [id],
                )
                .unwrap();
        }
        let changes = [
            grant("p3", "read"),
            grant("p4", "none"),
            grant("p5", "read"),
        ];
        super::apply_access_changes(&db, c, &changes).unwrap();
        let some = |l: &str| Some(l.to_string());
        assert_eq!(
            levels(&db, c, &["p1", "p2", "p3", "p4", "p5", "root"]),
            [
                some("write"),
                some("read"),
                some("read"),
                some("none"),
                some("read"),
                None
            ],
        );
    }

    /// A grant for one collection never opens another whose name differs in
    /// the case of a letter inside: that can be another install's notes.
    #[test]
    fn a_grant_does_not_open_a_collection_with_a_similar_name() {
        let db = Db::open_in_memory().unwrap();
        seed_owners(&db);
        db.kg_set_access("p2", "VibecodedNotes_KnowledgeGraph", "read")
            .unwrap();
        let read = |name: &str| super::require_kg_read(&db, "p2", name);
        assert!(read("VibecodedNotes_KnowledgeGraph").is_ok());
        assert!(read("vibecodedNotes_KnowledgeGraph").is_ok(), "one class");
        assert!(read("VibeCodedNotes_KnowledgeGraph").is_err());
        let c = "VibeCodedNotes_KnowledgeGraph";
        super::apply_access_changes(&db, c, &[grant("p2", "none")]).unwrap();
        assert!(
            read("VibecodedNotes_KnowledgeGraph").is_ok(),
            "and changing one leaves the other"
        );
    }

    #[test]
    fn access_changes_reach_rows_in_another_case() {
        let db = Db::open_in_memory().unwrap();
        seed_owners(&db);
        db.kg_seed_access("p2", "shop_notes_KnowledgeGraph", "read")
            .unwrap();
        let c = "Shop_notes_KnowledgeGraph";
        super::apply_access_changes(&db, c, &[grant("p2", "none")]).unwrap();
        assert_eq!(
            db.kg_list_access("p2").unwrap(),
            [("shop_notes_KnowledgeGraph".to_string(), "none".to_string())]
        );
    }

    #[test]
    fn a_refused_access_change_writes_nothing() {
        let db = Db::open_in_memory().unwrap();
        seed_owners(&db);
        let c = "Shop_notes_KnowledgeGraph";
        for bad in [
            grant("p1", "none"),    // the owner keeps its notes
            grant("root", "write"), // only the owner writes
            grant("root", "admin"),
            grant("gone", "read"),
        ] {
            let changes = [grant("p2", "read"), bad.clone()];
            assert!(
                super::apply_access_changes(&db, c, &changes).is_err(),
                "{bad:?}"
            );
            assert_eq!(levels(&db, c, &["p1", "p2", "root"]), [None, None, None]);
        }
        // The owner can get back what was taken from it.
        super::apply_access_changes(&db, c, &[grant("p1", "write")]).unwrap();
        assert_eq!(levels(&db, c, &["p1"]), [Some("write".to_string())]);
    }

    #[test]
    fn promote_goes_to_the_shared_collection_of_this_machine() {
        let db = Db::open_in_memory().unwrap();
        db.set_orchestrator_root_kg_collection("Shared_KnowledgeGraph")
            .unwrap();
        assert_eq!(
            super::promote_target(&db, None).unwrap(),
            "Shared_KnowledgeGraph"
        );
        assert_eq!(
            super::promote_target(&db, Some("Team_KnowledgeGraph".into())).unwrap(),
            "Team_KnowledgeGraph"
        );
        db.app_state_set("orchestrator_root_kg_collection", "")
            .unwrap();
        assert!(super::promote_target(&db, None).is_err());
    }

    #[test]
    fn a_note_without_a_rule_is_not_a_private_note() {
        let rule = |v: serde_json::Value| super::node_access_rule(v.get("cross_project_access"));
        assert_eq!(rule(serde_json::json!({})), None);
        assert_eq!(
            rule(serde_json::json!({"cross_project_access": null})),
            None
        );
        assert_eq!(
            rule(serde_json::json!({"cross_project_access": []})),
            Some(vec![])
        );
        assert_eq!(
            rule(serde_json::json!({"cross_project_access": ["p1"]})),
            Some(vec!["p1".to_string()])
        );
    }

    // Regression: bound to `shop` while Weaviate stores `Shop_CodeModule`,
    // the default view left the code graph out ("not built yet").
    #[tokio::test]
    async fn codegraph_bound_in_another_case_is_listed() {
        let fake = FakeWeaviate::start(
            strings(&["Shop_CodeModule", "Leftover_CodeModule"]),
            vec![("Shop_CodeModule".to_string(), 4)],
        )
        .await;
        let db = db_for(&fake);
        db.insert_project(
            "p1",
            "my-shop",
            "/tmp/my-shop",
            ProjectHost::Base,
            "my-shop",
        )
        .unwrap();
        db.set_project_codegraph_binding(
            "p1",
            "shop",
            None,
            None,
            None,
            None,
            true,
            &serde_json::json!({}),
        )
        .unwrap();
        let out = super::codegraph_list_projects_inner(Some("p1"), false, &db)
            .await
            .expect("command");
        assert_eq!(out.len(), 1, "{out:?}");
        assert_eq!(out[0].owner_project_id.as_deref(), Some("p1"));
        assert_eq!(out[0].access, "write");
        assert_eq!(out[0].module_count, Some(4));
    }

    #[test]
    fn a_name_derived_claim_never_takes_a_bound_collection() {
        let db = Db::open_in_memory().unwrap();
        // "Aaa" sorts first and its name gives Aaa_KnowledgeGraph, but the
        // record binds that collection to p2.
        db.insert_project("p1", "Aaa", "/tmp/aaa", ProjectHost::Base, "aaa")
            .unwrap();
        db.insert_project("p2", "Zzz", "/tmp/zzz", ProjectHost::Base, "zzz")
            .unwrap();
        bind_kg(&db, "p2", "primary", "Aaa_KnowledgeGraph");
        let owners = super::kg_collection_owners(&db, "").unwrap();
        assert_eq!(
            owners["aaa_knowledgegraph"].project_id.as_deref(),
            Some("p2")
        );
    }

    #[tokio::test]
    async fn kg_list_collections_without_a_project_has_no_access_and_counts_nothing_live() {
        let fake = FakeWeaviate::start(
            strings(&KG_CLASSES),
            vec![("Shared_KnowledgeGraph".to_string(), 57)],
        )
        .await;
        let db = db_for(&fake);
        seed_owners(&db);
        db.kg_set_access("p1", "Shop_notes_KnowledgeGraph", "write")
            .unwrap();
        let out = super::kg_list_collections_inner(None, &db)
            .await
            .expect("command");
        assert_eq!(out.len(), KG_CLASSES.len());
        assert!(out.iter().all(|c| c.access == "none"), "{out:?}");
        assert!(out.iter().all(|c| c.node_count.is_none()), "{out:?}");
        // Ownership does not depend on who is asking.
        assert!(out.iter().any(|c| c.name == "Shop_notes_KnowledgeGraph"
            && c.owner_project_id.as_deref() == Some("p1")));
        assert!(fake.asked.lock().unwrap().is_empty());
    }

    #[tokio::test]
    async fn codegraph_list_projects_gives_every_owner_by_id_and_real_name() {
        let fake = FakeWeaviate::start(
            strings(&[
                "My_shop_CodeModule",
                "Notes_api_CodeModule",
                "TravelApp_CodeModule",
                "Leftover_CodeModule",
            ]),
            vec![
                ("My_shop_CodeModule".to_string(), 4),
                ("Notes_api_CodeModule".to_string(), 9),
            ],
        )
        .await;
        let db = db_for(&fake);
        for (id, name, slug) in [
            ("p1", "my-shop", "my-shop"),
            ("p2", "notes-api", "notes-api"),
            ("p3", "Travel App", "travel-app"),
        ] {
            db.insert_project(id, name, &format!("/tmp/{slug}"), ProjectHost::Base, slug)
                .unwrap();
        }
        for (id, prefix) in [("p1", "My_shop"), ("p2", "Notes_api")] {
            db.set_project_codegraph_binding(
                id,
                prefix,
                None,
                None,
                None,
                None,
                true,
                &serde_json::json!({}),
            )
            .unwrap();
        }

        let out = super::codegraph_list_projects_inner(Some("p1"), true, &db)
            .await
            .expect("command");
        let got = |prefix: &str| {
            let s = out.iter().find(|s| s.prefix == prefix).expect(prefix);
            (
                s.owner_project_id.as_deref(),
                s.project_name.as_str(),
                s.access.as_str(),
                s.module_count,
            )
        };
        assert_eq!(got("My_shop"), (Some("p1"), "my-shop", "write", Some(4)));
        // Another project: its real name, never the prefix.
        assert_eq!(got("Notes_api"), (Some("p2"), "notes-api", "none", None));
        assert_eq!(got("TravelApp"), (Some("p3"), "Travel App", "none", None));
        assert_eq!(got("Leftover"), (None, "Leftover", "none", None));

        // The default view leaves the unclaimed prefix out.
        let tracked = super::codegraph_list_projects_inner(Some("p1"), false, &db)
            .await
            .expect("command");
        assert_eq!(tracked.len(), 3);

        // No acting project: same owners, no access, nothing counted live.
        fake.asked.lock().unwrap().clear();
        let nobody = super::codegraph_list_projects_inner(None, false, &db)
            .await
            .expect("command");
        assert_eq!(nobody.len(), 3);
        assert!(nobody
            .iter()
            .all(|s| s.access == "none" && s.owner_project_id.is_some()));
        assert!(fake.asked.lock().unwrap().is_empty());
    }

    #[test]
    fn codegraph_live_scope_is_write_and_read_prefixes_only() {
        let access: std::collections::HashMap<String, String> =
            grants(&[("Mine", "write"), ("Readable", "read"), ("Others", "none")]);
        // "Unknown" has no row at all — the implicit-deny leg.
        let classes = [
            "Mine_CodeModule",
            "Mine_CodeFunction",
            "Readable_CodeClass",
            "Others_CodeModule",
            "Unknown_CodeAPI",
        ];
        let scope = super::codegraph_live_count_scope(classes.into_iter(), &access);
        // ACT: the acting project's own prefix and read-granted prefixes
        // count live (all five classes of each).
        assert!(scope.contains("Mine_CodeModule"));
        assert!(scope.contains("Mine_CodeFunction"));
        assert!(scope.contains("Readable_CodeClass"));
        // LEAVE-ALONE: access "none" and unknown prefixes are cached-only.
        assert!(!scope.contains("Others_CodeModule"));
        assert!(!scope.contains("Unknown_CodeAPI"));
        assert_eq!(scope.len(), 3);
    }

    #[test]
    fn is_codegraph_class_matches_prefixed_names() {
        // Per-project prefixed names — the v0.2.11+ shape.
        assert!(is_codegraph_class("MyProject_CodeFunction"));
        assert!(is_codegraph_class("MyProject_CodeClass"));
        assert!(is_codegraph_class("MyProject_CodeModule"));
        assert!(is_codegraph_class("MyProject_CodeAPI"));
        assert!(is_codegraph_class("MyProject_CodeInteraction"));
        // Underscored project names still split correctly.
        assert!(is_codegraph_class("Sim_Racing_AI_CodeFunction"));
    }

    #[test]
    fn is_codegraph_class_matches_bare_names() {
        // v0.2.18 Commit 8 (locked 2026-05-19): bare-name classes
        // (CodeFunction etc., legacy pre-multi-project orchestrator
        // schema) must also be recognised so the KG card grid filters
        // them out. The underlying data stays in Weaviate; only the
        // GUI representation is hidden.
        assert!(is_codegraph_class("CodeFunction"));
        assert!(is_codegraph_class("CodeClass"));
        assert!(is_codegraph_class("CodeModule"));
        assert!(is_codegraph_class("CodeAPI"));
        assert!(is_codegraph_class("CodeInteraction"));
    }

    #[test]
    fn is_codegraph_class_rejects_non_code_names() {
        // KG / Development / unrelated shapes must NOT match.
        assert!(!is_codegraph_class("MyProject_KnowledgeGraph"));
        assert!(!is_codegraph_class("MyProject_Development"));
        // Canonical v0.2.23 B1 capital-C casing.
        assert!(!is_codegraph_class("VibeCodedOrchestrator_KnowledgeGraph"));
        // Legacy v0.2.12–v0.2.22 lowercase-c casing.
        assert!(!is_codegraph_class("VibecodedOrchestrator_KnowledgeGraph"));
        assert!(!is_codegraph_class("CodeBase"));
        assert!(!is_codegraph_class("CodeReview"));
        // Empty / odd shapes.
        assert!(!is_codegraph_class(""));
        assert!(!is_codegraph_class("Code"));
        // `_CodeFunction` (leading underscore, empty prefix) IS treated
        // as a code class — `rsplit_once('_')` yields ("", "CodeFunction").
        // The hide-from-KG-dashboard outcome is the same as for bare
        // names, so this is the desired behavior.
        assert!(is_codegraph_class("_CodeFunction"));
    }

    // ── v0.2.44 V44-C: structural-row guard ──────────────────────────────
    //
    // Verify that `kg_set_collection_access_mode`'s guard refuses to revoke
    // the orchestrator-root project's WRITE access to its own primary
    // collection (the "structural row"). All other access-matrix mutations
    // remain user-controlled.
    //
    // The Tauri command itself takes `State<'_, Db>` and `async`, which
    // cannot be constructed in a unit test. These tests exercise the
    // underlying DB state + replicate the guard's conditions so the
    // test fails if either the DB API or the guard's preconditions drift.
    // The actual guard wiring is exercised by the GUI integration tests.

    /// Helper: replicate the guard's structural-row check against a fresh
    /// DB so the test signs the exact contract the real guard depends on.
    /// Returns `Some(error_message)` when the guard would refuse, `None` when
    /// the mutation is allowed.
    fn check_structural_row_guard(
        db: &Db,
        owner_project_id: &str,
        collection: &str,
        mode: &str,
    ) -> Option<String> {
        let owner = db
            .get_project(owner_project_id)
            .expect("get_project must not fail in tests");
        let owner_row = owner.as_ref()?;
        if owner_row.host != ProjectHost::OrchestratorRoot {
            return None;
        }
        let bindings = db
            .list_project_kg_bindings(owner_project_id)
            .expect("list_project_kg_bindings must not fail in tests");
        let primary = bindings.iter().find(|b| b.role == "primary")?;
        if primary.collection_name == collection && mode != "shared" {
            return Some(format!(
                "Refusing to change access mode for orchestrator-root's \
                 structural row (collection '{}', mode '{}'). The \
                 orchestrator-root project must retain write access to its \
                 primary collection.",
                collection, mode,
            ));
        }
        None
    }

    /// Seed an in-memory DB with an orchestrator-root project that has a
    /// `primary` binding at the canonical collection name. Returns the
    /// project id so tests can address it.
    fn seed_root_with_primary(db: &Db, collection: &str) -> String {
        let id = "root-project-uuid".to_string();
        db.insert_project(
            &id,
            "VibeCodedOrchestrator",
            "/tmp/orchestrator-root-folder",
            ProjectHost::OrchestratorRoot,
            "vibecoded-orchestrator",
        )
        .expect("insert root project");
        db.set_project_kg_binding(
            &id,
            "primary",
            collection,
            None,
            None,
            None,
            &JsonValue::Null,
        )
        .expect("set primary binding");
        id
    }

    /// R9 (v0.2.76): the read gate is DENY-BY-DEFAULT. A collection with a
    /// `read`/`write` access row → Ok; an ABSENT row → Err (no fail-open to a
    /// permissive default like the write endpoint's fall-through).
    #[test]
    fn require_kg_read_denies_on_absent_row() {
        let db = Db::open_in_memory().expect("in-memory db");
        // A plain (non-orchestrator-root) project so the structural-row guard
        // in kg_set_access doesn't fire on a peer collection.
        let id = "peer-project-uuid".to_string();
        db.insert_project(
            &id,
            "PeerProject",
            "/tmp/peer-folder",
            ProjectHost::Base,
            "peer",
        )
        .expect("insert peer project");
        let collection = "PeerGranted_KnowledgeGraph";

        // ACT: a granted read row → Ok.
        db.kg_set_access(&id, collection, "read")
            .expect("grant read");
        assert!(
            super::require_kg_read(&db, &id, collection).is_ok(),
            "a granted read row must pass the gate"
        );
        // ACT: a write row also satisfies read.
        db.kg_set_access(&id, collection, "write")
            .expect("grant write");
        assert!(super::require_kg_read(&db, &id, collection).is_ok());

        // DENY: no row for a different collection → Err (deny-by-default).
        let ungranted = "Ungranted_KnowledgeGraph";
        let err = super::require_kg_read(&db, &id, ungranted)
            .expect_err("an absent access row must DENY");
        assert!(err.contains("no read access"), "err: {}", err);

        // DENY: an explicit `none` row → Err too.
        db.kg_set_access(&id, ungranted, "none").expect("set none");
        assert!(
            super::require_kg_read(&db, &id, ungranted).is_err(),
            "an explicit 'none' row must DENY"
        );
    }

    /// Revoking write access to the orchestrator-root's primary collection
    /// (mode='private' on the structural row) is refused with a clear,
    /// human-readable error message identifying the collection and mode.
    #[test]
    fn kg_set_collection_access_mode_rejects_root_structural_row_revoke() {
        let db = Db::open_in_memory().expect("in-memory db");
        let collection = "VibeCodedOrchestrator_KnowledgeGraph";
        let owner_id = seed_root_with_primary(&db, collection);

        // mode="private" on the structural row → guard fires.
        let err = check_structural_row_guard(&db, &owner_id, collection, "private")
            .expect("guard must fire on private mode for structural row");
        assert!(
            err.contains("structural row"),
            "error message must name 'structural row', got: {}",
            err,
        );
        assert!(
            err.contains(collection),
            "error message must include the collection name, got: {}",
            err,
        );
        assert!(
            err.contains("private"),
            "error message must include the rejected mode, got: {}",
            err,
        );

        // mode="projects" on the structural row → also refused (any non-shared
        // mode revokes the implicit cross-project read; the guard rejects all
        // non-shared modes equally).
        let err2 = check_structural_row_guard(&db, &owner_id, collection, "projects")
            .expect("guard must also fire on projects mode for structural row");
        assert!(
            err2.contains("structural row"),
            "guard must reject 'projects' on the structural row, got: {}",
            err2,
        );
    }

    /// The structural-row guard is narrowly scoped: it only fires for the
    /// exact tuple (host=OrchestratorRoot AND collection==primary AND
    /// mode!="shared"). All other mutations remain user-controlled.
    #[test]
    fn kg_set_collection_access_mode_allows_non_structural_mutations() {
        let db = Db::open_in_memory().expect("in-memory db");
        let collection = "VibeCodedOrchestrator_KnowledgeGraph";
        let owner_id = seed_root_with_primary(&db, collection);

        // (a) mode="shared" on the structural row → ALLOWED. Sharing the
        //     orchestrator's KG is the canonical setup (every other project
        //     reads from it via SHARED_KG_COLLECTION).
        assert!(
            check_structural_row_guard(&db, &owner_id, collection, "shared").is_none(),
            "mode='shared' on the structural row must be allowed (default state)",
        );

        // (b) mode="private" on a DIFFERENT collection → ALLOWED. The guard
        //     only protects the row whose collection_name equals the primary
        //     binding's collection_name.
        let other_collection = "SomeOtherProject_KnowledgeGraph";
        assert!(
            check_structural_row_guard(&db, &owner_id, other_collection, "private").is_none(),
            "mode='private' on a non-structural collection must be allowed",
        );

        // (c) mode="private" on a NON-root project's primary → ALLOWED. The
        //     guard scopes itself to host=OrchestratorRoot owners only.
        let base_id = "base-project-uuid".to_string();
        db.insert_project(
            &base_id,
            "MyApp",
            "/tmp/my-app",
            ProjectHost::Base,
            "my-app",
        )
        .expect("insert base project");
        db.set_project_kg_binding(
            &base_id,
            "primary",
            "MyApp_KnowledgeGraph",
            None,
            None,
            None,
            &JsonValue::Null,
        )
        .expect("set base primary");
        assert!(
            check_structural_row_guard(&db, &base_id, "MyApp_KnowledgeGraph", "private",).is_none(),
            "mode='private' on a base project's primary must be allowed",
        );
    }

    // ── v0.2.49 access-matrix Phase 5 items #14 + #15 ──────────────────
    //
    // Items #14 (F-2b) and #15 (F-2c simplified) extend
    // `kg_set_collection_access_mode` with:
    //   - acceptance of `mode='none'` (the GUI's "Remove access" payload
    //     for revoking the project's OWN access to a collection), and
    //   - a peer-row filter that skips rows where `is_user_configured()`
    //     returns true (`created_at != updated_at`).
    //
    // The Tauri command takes `State<'_, Db>` + is `async`, neither of
    // which can be constructed in a unit test. These tests replicate the
    // command's mutation loop against a fresh in-memory DB so the
    // assertions sign the exact contract the production code depends on.

    /// Helper: replicates the v0.2.49 Phase 5 mutation loop body. Each
    /// (peer_id, level) mutation is gated by `is_user_configured` — if
    /// the peer's existing row reads as user-configured the mutation is
    /// skipped. Owner mutation honours item #14's mode='none' rule.
    /// Returns `Ok(())`; per-write errors propagate.
    fn apply_mode_to_db(
        db: &Db,
        owner_project_id: &str,
        collection: &str,
        mode: &str,
        project_ids: &[String],
    ) -> Result<(), String> {
        // Owner row (item #14): mode='none' → 'none'; else 'write'.
        let owner_level = if mode == "none" { "none" } else { "write" };
        db.kg_set_access(owner_project_id, collection, owner_level)?;

        // Peer rows (item #15): skip user-configured rows; otherwise
        // apply mode-derived default.
        for p in db.list_projects()? {
            if p.id == owner_project_id {
                continue;
            }
            let peer_is_user_configured = db
                .kg_get_access_row(&p.id, collection)
                .ok()
                .flatten()
                .map(|row| row.is_user_configured())
                .unwrap_or(false);
            if peer_is_user_configured {
                continue;
            }
            let level = match mode {
                "shared" => "read",
                "projects" => {
                    if project_ids.iter().any(|x| x == &p.id) {
                        "read"
                    } else {
                        "none"
                    }
                }
                _ => "none", // private | none
            };
            db.kg_set_access(&p.id, collection, level)?;
        }
        Ok(())
    }

    /// Seed a non-root project with a primary KG binding so the
    /// structural-row guard doesn't fire (it scopes itself to host =
    /// OrchestratorRoot only).
    fn seed_base_project_with_binding(db: &Db, project_id: &str, name: &str, collection: &str) {
        db.insert_project(
            project_id,
            name,
            &format!("/tmp/{}", name),
            ProjectHost::Base,
            name,
        )
        .expect("insert base project");
        db.set_project_kg_binding(
            project_id,
            "primary",
            collection,
            None,
            None,
            None,
            &JsonValue::Null,
        )
        .expect("set base primary");
    }

    /// Insert a base project without a binding (acts as a generic peer).
    fn seed_base_project(db: &Db, project_id: &str) {
        db.insert_project(
            project_id,
            project_id,
            &format!("/tmp/{}", project_id),
            ProjectHost::Base,
            project_id,
        )
        .expect("insert base project");
    }

    // ── Item #14 (F-2b): mode='none' fans out 'none' to every peer ──
    //
    // The new payload represents the GUI's "Remove access" action: owner
    // explicitly gets `none` (cuts launcher's hooks + MCP read path),
    // and every peer that the owner-side mutation would touch defaults
    // to `none` too. Peers that are user-configured are NOT touched
    // (item #15 invariant), so this test seeds only seed-path peers.
    #[test]
    fn mode_none_sets_all_peers_to_none_only_for_default_rows() {
        let db = Db::open_in_memory().expect("in-memory db");
        let collection = "OwnerProject_KnowledgeGraph";
        let owner_id = "owner-uuid".to_string();
        seed_base_project_with_binding(&db, &owner_id, "OwnerProject", collection);
        seed_base_project(&db, "peer-a");
        seed_base_project(&db, "peer-b");

        // Seed peer rows via `kg_seed_access` so `is_user_configured`
        // reads FALSE for both. Owner row starts at 'write' (its own).
        db.kg_set_access(&owner_id, collection, "write").unwrap();
        db.kg_seed_access("peer-a", collection, "read").unwrap();
        db.kg_seed_access("peer-b", collection, "read").unwrap();

        // Apply mode='none'.
        apply_mode_to_db(&db, &owner_id, collection, "none", &[]).unwrap();

        // Owner row: 'none' (item #14).
        assert_eq!(
            db.kg_get_access(&owner_id, collection).unwrap(),
            Some("none".to_string()),
            "mode='none' must set owner row to 'none' (item #14)",
        );
        // Peer rows: 'none' (seed-path rows are touched by the mutation loop).
        assert_eq!(
            db.kg_get_access("peer-a", collection).unwrap(),
            Some("none".to_string()),
            "seed-path peer must be set to 'none' under mode='none'",
        );
        assert_eq!(
            db.kg_get_access("peer-b", collection).unwrap(),
            Some("none".to_string()),
            "seed-path peer must be set to 'none' under mode='none'",
        );
    }

    // ── Item #15 (F-2c): peer-revoke skips user-configured rows ──
    //
    // The mutation loop must NOT touch a peer row when
    // `is_user_configured()` returns true. This preserves any explicit
    // user choice (granting peer access, downgrading peer access)
    // against subsequent owner-side mode changes.
    #[test]
    fn peer_revoke_skips_user_configured_rows() {
        let db = Db::open_in_memory().expect("in-memory db");
        let collection = "OwnerProject_KnowledgeGraph";
        let owner_id = "owner-uuid".to_string();
        seed_base_project_with_binding(&db, &owner_id, "OwnerProject", collection);
        seed_base_project(&db, "peer-default");
        seed_base_project(&db, "peer-user-touched");

        // Owner starts at 'write'. One peer is seed-path; the other was
        // user-configured (we simulate that by sleeping enough to bump
        // `updated_at` past `created_at` — but since the simulation must
        // be deterministic, we use `kg_set_access` twice: the first
        // INSERT sets both timestamps equal, the second UPSERT bumps
        // only `updated_at`). The UPSERT's `updated_at` is `now()` —
        // we need it to exceed `created_at`, so a small sleep is
        // unavoidable on systems where `now()` has millisecond
        // resolution. To keep the test deterministic without sleeping,
        // use `kg_seed_access` for the default row (timestamps equal
        // by construction) and `kg_set_access` followed by a forced
        // timestamp bump for the user-touched row.
        db.kg_set_access(&owner_id, collection, "write").unwrap();
        db.kg_seed_access("peer-default", collection, "read")
            .unwrap();
        // User-touched peer: write an explicit row via kg_set_access,
        // then nudge `updated_at` forward by 1ms so the predicate flips
        // to TRUE (since `kg_set_access` writes
        // `created_at == updated_at` on INSERT, we need the row to
        // already exist before the touch).
        db.kg_seed_access("peer-user-touched", collection, "read")
            .unwrap();
        {
            // Bump updated_at by +1ms to flip is_user_configured to true.
            // This mirrors a real "user touched the row" event without
            // requiring the test to sleep.
            let guard = db.lock();
            guard
                .execute(
                    "UPDATE kg_collection_access
                        SET updated_at = updated_at + 1
                      WHERE project_id = ?1 AND collection_name = ?2",
                    rusqlite::params!["peer-user-touched", collection],
                )
                .expect("bump updated_at");
        }

        // Confirm the predicate state before applying the mutation.
        let touched_row = db
            .kg_get_access_row("peer-user-touched", collection)
            .unwrap()
            .expect("touched row must exist");
        assert!(
            touched_row.is_user_configured(),
            "test precondition: touched row must read as user-configured \
             (created_at={}, updated_at={})",
            touched_row.created_at,
            touched_row.updated_at,
        );
        let default_row = db
            .kg_get_access_row("peer-default", collection)
            .unwrap()
            .expect("default row must exist");
        assert!(
            !default_row.is_user_configured(),
            "test precondition: default row must read as NOT user-configured \
             (created_at={}, updated_at={})",
            default_row.created_at,
            default_row.updated_at,
        );

        // Apply mode='private' — this would normally fan 'none' to
        // every peer. Item #15 says the user-touched peer must remain
        // untouched.
        apply_mode_to_db(&db, &owner_id, collection, "private", &[]).unwrap();

        // Default peer: was 'read', now 'none' (loop touched it).
        assert_eq!(
            db.kg_get_access("peer-default", collection).unwrap(),
            Some("none".to_string()),
            "seed-path peer must be re-written by the mutation loop",
        );
        // User-touched peer: must still be 'read' (loop skipped it).
        assert_eq!(
            db.kg_get_access("peer-user-touched", collection).unwrap(),
            Some("read".to_string()),
            "user-configured peer must NOT be touched by the mutation \
             loop (F-2c invariant)",
        );
    }
}

#[cfg(test)]
mod kg_node_parse_tests {
    use super::{
        graphql_error_message, kg_class_shape, kg_graph_query, kg_graph_truncated,
        kg_node_from_item, kg_node_selection, kg_updated_at_string, typed_link_parts, KgClassShape,
        LinksField, KG_KIND_PROPS,
    };
    use serde_json::json;

    #[test]
    fn shape_lists_only_the_optional_props_the_schema_declares() {
        let kg = json!({"properties": [
            {"name": "title", "dataType": ["text"]},
            {"name": "updated_at", "dataType": ["date"]},
            {"name": "status", "dataType": ["text"]},
            {"name": "cross_project_access", "dataType": ["text[]"]}
        ]});
        let shape = kg_class_shape(&kg);
        assert_eq!(
            shape.optional,
            vec!["status", "updated_at", "cross_project_access"]
        );
        assert_eq!(shape.links, LinksField::Absent);
        let old = json!({"properties": [{"name": "title"}, {"name": "content"}]});
        assert!(kg_class_shape(&old).optional.is_empty());
        assert!(kg_class_shape(&json!({})).optional.is_empty());
    }

    #[test]
    fn shape_reads_how_typed_links_are_stored() {
        let obj = json!({"properties": [{"name": "typed_links", "dataType": ["object[]"]}]});
        let txt = json!({"properties": [{"name": "typed_links", "dataType": ["text[]"]}]});
        assert_eq!(kg_class_shape(&obj).links, LinksField::Object);
        assert_eq!(kg_class_shape(&txt).links, LinksField::Text);
    }

    #[test]
    fn selection_asks_for_links_in_the_stored_shape_and_only_when_asked() {
        let base = "title node_type tags content file_path";
        assert_eq!(
            kg_node_selection(&KgClassShape::unknown(), false),
            format!("{base} _additional {{ id }}")
        );
        // Unknown schema keeps the pre-probe behaviour: bare field.
        assert_eq!(
            kg_node_selection(&KgClassShape::unknown(), true),
            format!("{base} typed_links _additional {{ id }}")
        );
        let shape = KgClassShape {
            kind: KG_KIND_PROPS.to_vec(),
            optional: vec!["status", "updated_at"],
            links: LinksField::Object,
        };
        assert_eq!(
            kg_node_selection(&shape, true),
            format!("{base} status updated_at typed_links {{ relation_type target_title }} _additional {{ id }}")
        );
        let none = KgClassShape {
            kind: KG_KIND_PROPS.to_vec(),
            optional: vec![],
            links: LinksField::Absent,
        };
        assert_eq!(
            kg_node_selection(&none, true),
            format!("{base} _additional {{ id }}")
        );
    }

    /// Review F5: a truncated load is the newest notes (sort by updated_at
    /// when the class has it), and the tag filter is sent only to a class
    /// with `tags`, values escaped.
    #[test]
    fn graph_query_sorts_newest_first_and_filters_tags_when_the_class_allows() {
        let full = KgClassShape {
            kind: KG_KIND_PROPS.to_vec(),
            optional: vec!["updated_at"],
            links: LinksField::Absent,
        };
        let q = kg_graph_query("C", 500, None, &full);
        assert!(
            q.starts_with("{ Get { C(limit: 500, sort: [{path:[\"updated_at\"], order:desc}]) {"),
            "{q}"
        );
        let tags = vec!["vco".to_string(), "a\"b\\".to_string()];
        let q = kg_graph_query("C", 10, Some(&tags), &full);
        assert!(
            q.contains(
                r#"where: {path:["tags"], operator:ContainsAny, valueText:["vco","a\"b\\"]}"#
            ),
            "{q}"
        );
        // No updated_at: no sort. No tags property: no filter. Empty list: no filter.
        let bare = KgClassShape {
            kind: vec![],
            optional: vec![],
            links: LinksField::Absent,
        };
        let q = kg_graph_query("D", 10, Some(&tags), &bare);
        assert!(!q.contains("sort:") && !q.contains("where:"), "{q}");
        assert!(!kg_graph_query("C", 10, Some(&[]), &full).contains("where:"));
    }

    #[test]
    fn graph_truncated_uses_the_page_when_filtered_and_the_count_otherwise() {
        assert!(kg_graph_truncated(2666, 500, 500, false));
        assert!(!kg_graph_truncated(400, 400, 500, false));
        // Filtered: the class count says nothing about the matches.
        assert!(!kg_graph_truncated(2666, 12, 500, true));
        assert!(kg_graph_truncated(2666, 500, 500, true));
    }

    /// A docs collection (`<Project>_Development`) has no node_type, tags or
    /// typed_links: the query must not ask for them (field report 2026-12-04:
    /// "Cannot query field node_type on type VibeCodedOrchestrator_Development").
    #[test]
    fn docs_collection_query_skips_the_kind_fields_it_lacks() {
        let dev = json!({"properties": [
            {"name": "title", "dataType": ["text"]},
            {"name": "content", "dataType": ["text"]},
            {"name": "file_path", "dataType": ["text"]},
            {"name": "status", "dataType": ["text"]},
            {"name": "updated_at", "dataType": ["date"]}
        ]});
        let shape = kg_class_shape(&dev);
        assert!(shape.kind.is_empty());
        assert_eq!(
            kg_node_selection(&shape, true),
            "title content file_path status updated_at _additional { id }"
        );
    }

    #[test]
    fn typed_links_parse_from_both_stored_shapes() {
        assert_eq!(
            typed_link_parts(&json!("uses::Weaviate")),
            Some(("uses".to_string(), "Weaviate".to_string()))
        );
        assert_eq!(
            typed_link_parts(&json!({"relation_type": "extends", "target_title": " Base "})),
            Some(("extends".to_string(), "Base".to_string()))
        );
        assert_eq!(
            typed_link_parts(&json!({"target_title": "T"})),
            Some(("relatedTo".to_string(), "T".to_string()))
        );
        assert_eq!(typed_link_parts(&json!("no separator")), None);
        assert_eq!(typed_link_parts(&json!({"relation_type": "uses"})), None);
        assert_eq!(typed_link_parts(&json!(3)), None);
    }

    #[test]
    fn graphql_error_message_reads_the_first_error() {
        assert_eq!(
            graphql_error_message(&json!({"errors": [{"message": "boom"}, {"message": "x"}]})),
            Some("boom".to_string())
        );
        assert_eq!(graphql_error_message(&json!({"data": {}})), None);
    }

    #[test]
    fn node_reads_status_updated_at_and_grants() {
        let item = json!({
            "title": "Shared KG", "node_type": "concept", "tags": ["kg"],
            "content": "body", "file_path": "knowledge/a.md",
            "status": " Active ", "updated_at": "2026-11-28T10:00:00Z",
            "cross_project_access": ["*"],
            "_additional": {"id": "u1"}
        });
        let n = kg_node_from_item(&item, "C").expect("node");
        assert_eq!(n.status.as_deref(), Some("active"));
        assert_eq!(n.updated_at.as_deref(), Some("2026-11-28T10:00:00Z"));
        assert_eq!(n.cross_project_access, vec!["*".to_string()]);
        assert_eq!(n.collection, "C");
    }

    #[test]
    fn node_tolerates_missing_optional_values() {
        let item =
            json!({"title": "T", "status": null, "updated_at": "", "_additional": {"id": "u"}});
        let n = kg_node_from_item(&item, "C").expect("node");
        assert_eq!(n.node_type, "concept");
        assert!(n.status.is_none());
        assert!(n.updated_at.is_none());
        assert!(n.cross_project_access.is_empty());
        assert!(n.tags.is_empty());
    }

    #[test]
    fn node_without_id_or_title_is_skipped() {
        assert!(kg_node_from_item(&json!({"title": "T"}), "C").is_none());
        assert!(kg_node_from_item(&json!({"_additional": {"id": "u"}}), "C").is_none());
    }

    #[test]
    fn integer_updated_at_is_read_as_epoch_seconds_or_millis() {
        let secs = kg_updated_at_string(Some(&json!(1_764_000_000))).unwrap();
        let millis = kg_updated_at_string(Some(&json!(1_764_000_000_000_i64))).unwrap();
        assert_eq!(secs, millis);
        assert!(secs.starts_with("2025-11-24"));
        assert!(kg_updated_at_string(Some(&json!(0))).is_none());
        assert!(kg_updated_at_string(None).is_none());
    }
}
