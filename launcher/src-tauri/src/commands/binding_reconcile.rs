// SPDX-License-Identifier: AGPL-3.0-or-later
//! v0.2.89 (BUG 4 §5.3) — boot-time, evidence-gated repair for installs that
//! were HALF-RENAMED by the pre-.89 rename machinery.
//!
//! ## What broke, historically
//!
//! Until v0.2.89, `rename_project_v2` MOVED the code-graph binding prefix to
//! the new-name-derived prefix (v0.2.75 C-10) and rewrote
//! `kg_collection_access` rows to new-name-derived collection names
//! (v0.2.49). After v0.2.84 made every read path BINDING-first, those moves
//! pointed consumers at classes that don't exist: the CG binding tracked an
//! empty `NewName_Code*` set while the populated rows stayed under
//! `OldName_Code*` (the field reporter's 'HouseOfFlirt' phantom vs the real
//! 'HouseOfFire_*' classes), and access rows referenced phantom
//! `{new_sanitized}_KnowledgeGraph`-shaped names. v0.2.89 makes names
//! IMMUTABLE post-creation (rename = display name + slug only), which stops
//! NEW damage; this module heals the EXISTING damage.
//!
//! ## Discipline
//!
//! * **Positive evidence only, never guess.** Every repair requires the full
//!   gate chain to pass; any miss → no write (an honest
//!   `codegraph_binding_phantom` deferral at most).
//! * **Probe failure ≠ absence.** The Weaviate `/v1/schema` snapshot is
//!   fetched ONCE per boot; if the fetch fails we do NOTHING — an
//!   unreachable Weaviate is not evidence that classes are missing (the
//!   §5.4 negative-cache lesson).
//! * **Fully soft-fail.** Any per-project error logs and moves on; the
//!   sweep can never block launcher boot. Idempotent: after a successful
//!   repair the "prefix classes absent" gate fails on the next boot.
//!
//! Called once from `lib.rs::setup()` (spawned async task, after migrations,
//! alongside the resume sweeps).

use std::collections::HashSet;
use std::path::Path;

use crate::db::Db;

/// Outcome summary for the boot log line.
#[derive(Debug, Default)]
pub(crate) struct BindingReconcileReport {
    /// The `/v1/schema` fetch failed — nothing was inspected or written.
    pub probe_failed: bool,
    /// CG bindings restored to their evidence-backed historical prefix.
    pub bindings_repaired: usize,
    /// `codegraph_binding_phantom` deferrals actually WRITTEN (wave-2 F8:
    /// emissions only — a phantom project with no resolvable repo root, or
    /// a failed emit, is logged but not counted).
    pub phantom_deferrals: usize,
    /// `kg_collection_access` rows rewritten back from v0.2.49 phantom
    /// names to their binding-backed siblings.
    pub access_rows_restored: usize,
    /// v0.2.92 W12 — `role='shared'` KG binding rows repointed off a class
    /// that does not exist, by
    /// [`shared_kg_binding::repair_shared_kg_bindings`]. A different table and
    /// a different defect from `bindings_repaired` (which is CODE-GRAPH
    /// bindings), sharing this sweep only because both need the SAME
    /// `/v1/schema` snapshot.
    pub shared_bindings_repaired: usize,
    /// Retired `codegraph_rename_split_pending` entries settled on a project
    /// whose binding is HEALTHY: no classes are left under the old prefix it
    /// names, and the project-root `.env` carries no live stale
    /// `KG_COLLECTION` line.
    pub rename_residues_settled: usize,
}

/// What the project-root `.env` says about `KG_COLLECTION`: one of the two
/// claims of a residual `codegraph_rename_split_pending` entry that can still
/// be TRUE on a HEALTHY binding. The other, rows left under the old class
/// names, is [`old_prefix_still_holds_classes`].
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum DotenvKgLine {
    /// No `.env`, or no active `KG_COLLECTION` assignment in it.
    Absent,
    /// The winning assignment is the project's bound collection.
    Current,
    /// The winning assignment names another collection: a live stale line.
    Stale,
    /// The file exists but could not be read through the `.env` parser.
    Unreadable,
}

/// Pure reading of the `.env`'s effective `KG_COLLECTION` (`assignment`: the
/// winning value, `None` when nothing assigns it, `Err` when it could not be
/// read) against the bound collection `bound_kg`.
pub(crate) fn dotenv_kg_line(
    assignment: Result<Option<&str>, &str>,
    bound_kg: &str,
) -> DotenvKgLine {
    match assignment {
        Err(_) => DotenvKgLine::Unreadable,
        Ok(None) => DotenvKgLine::Absent,
        Ok(Some(v)) if v == bound_kg => DotenvKgLine::Current,
        Ok(Some(_)) => DotenvKgLine::Stale,
    }
}

/// May a residual `codegraph_rename_split_pending` entry be settled on a
/// HEALTHY binding? Only when the current sources provably carry the current
/// binding: no `KG_COLLECTION` line at all, or the bound one. A line that
/// still names another collection is the live claim the entry makes — the
/// entry stays so its remediation stays readable; an unreadable `.env` proves
/// nothing, so the entry stays there too.
pub(crate) fn healthy_binding_settles_rename_residue(dotenv_kg: &DotenvKgLine) -> bool {
    matches!(dotenv_kg, DotenvKgLine::Absent | DotenvKgLine::Current)
}

/// Does the entry's code-graph claim ("the existing rows live under the
/// `<old>_Code*` classes") still stand? True while the old prefix differs from
/// the bound one and still has classes in the schema snapshot. A healthy
/// binding does not disprove it: health asks only whether the bound classes
/// EXIST, so they may be empty while the old ones hold the graph. Weaviate
/// class names that differ only in case are one class here, as in
/// [`prefix_has_classes`].
pub(crate) fn old_prefix_still_holds_classes(
    old_prefix: Option<&str>,
    bound_prefix: &str,
    classes_lower: &HashSet<String>,
) -> bool {
    old_prefix.is_some_and(|old| {
        !old.eq_ignore_ascii_case(bound_prefix) && prefix_has_classes(old, classes_lower)
    })
}

/// The retired condition id a pre-v0.2.89 rename could leave in a project's
/// ledger. One name for the residue check and the resolve.
const RENAME_RESIDUE_ID: &str = "codegraph_rename_split_pending";

/// The repair decision for one project's code-graph binding. Pure output of
/// [`decide_binding_repair`] so every gate is unit-testable without HTTP/DB.
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum RepairDecision {
    /// No CG binding row — nothing to reconcile.
    NoBinding,
    /// The binding's prefix has populated classes (case-insensitive) — leave
    /// it alone.
    Healthy,
    /// All gates passed: restore the binding prefix to `candidate`.
    Repair {
        candidate: String,
        evidence: Evidence,
    },
    /// The prefix is a phantom (no classes) but no candidate satisfied the
    /// evidence chain — emit the honest deferral, write nothing.
    Phantom,
}

/// Which evidence leg produced the restoration candidate (recorded in the
/// audit row + deferral so a human can retrace the repair).
#[derive(Debug, PartialEq, Eq, Clone, Copy)]
pub(crate) enum Evidence {
    /// §5.3.3a — the project's `codegraph_rename_split_pending` deferral
    /// named `cg_prefix_old`.
    RenameDeferral,
    /// §5.3.3b — the stem of the primary KG binding
    /// (`X_KnowledgeGraph` → `X`). CAVEAT: KG stems use the
    /// underscore-DROPPING sanitizer while CG prefixes use the
    /// underscore-PRESERVING one, so for underscore-bearing names the stem
    /// is NOT the historical prefix and the candidate-classes-exist gate
    /// simply fails (honest phantom, no repair) — by design.
    KgStem,
}

impl Evidence {
    fn as_str(&self) -> &'static str {
        match self {
            Evidence::RenameDeferral => "rename-deferral cg_prefix_old",
            Evidence::KgStem => "primary KG binding stem",
        }
    }
}

/// True when either `<prefix>_CodeModule` or `<prefix>_CodeFunction` exists
/// in the schema snapshot. Case-insensitive: a case-different sibling means
/// reads DO resolve (the hub's casing rebind adopts on-disk casing), so it
/// is not a phantom.
fn prefix_has_classes(prefix: &str, classes_lower: &HashSet<String>) -> bool {
    classes_lower.contains(&format!("{}_codemodule", prefix.to_lowercase()))
        || classes_lower.contains(&format!("{}_codefunction", prefix.to_lowercase()))
}

/// §5.3 evidence chain, as a pure function.
///
/// * `binding_prefix` — `None` = no binding row.
/// * `deferral_prefix_old` — the `cg_prefix_old` recovered from the
///   project's `codegraph_rename_split_pending` deferral, if any (leg 3a).
/// * `kg_primary_collection` — the primary KG binding's collection name, if
///   any (leg 3b takes its `_KnowledgeGraph` stem).
/// * `classes_lower` — lowercased class names from ONE successful
///   `/v1/schema` fetch. The caller must NOT call this at all when the
///   fetch failed (probe failure ≠ absence).
/// * `owned_by_other_project` — cross-tenant guard: true when the candidate
///   prefix is the binding prefix of a DIFFERENT project (never steal).
pub(crate) fn decide_binding_repair(
    binding_prefix: Option<&str>,
    deferral_prefix_old: Option<&str>,
    kg_primary_collection: Option<&str>,
    classes_lower: &HashSet<String>,
    owned_by_other_project: impl Fn(&str) -> bool,
) -> RepairDecision {
    // Gate 1: a binding must exist.
    let prefix = match binding_prefix {
        Some(p) if !p.is_empty() => p,
        _ => return RepairDecision::NoBinding,
    };

    // Gate 2: the binding's prefix must be a phantom (no populated classes).
    if prefix_has_classes(prefix, classes_lower) {
        return RepairDecision::Healthy;
    }

    // Gate 3: restoration candidates in evidence order — the rename-time
    // deferral's cg_prefix_old first (it names the EXACT pre-rename
    // prefix), the KG stem second (coincides with the historical CG prefix
    // only for underscore-free names; gate 4 rejects the divergent case).
    let candidates: [(Option<String>, Evidence); 2] = [
        (
            deferral_prefix_old
                .filter(|c| !c.is_empty())
                .map(str::to_string),
            Evidence::RenameDeferral,
        ),
        (
            kg_primary_collection
                .and_then(|c| c.strip_suffix("_KnowledgeGraph"))
                .filter(|c| !c.is_empty())
                .map(str::to_string),
            Evidence::KgStem,
        ),
    ];

    for (candidate, evidence) in candidates {
        let Some(candidate) = candidate else { continue };
        // Gate 4: candidate must differ from the phantom, its classes must
        // POSITIVELY exist, and it must not belong to another project.
        if candidate == prefix {
            continue;
        }
        if !prefix_has_classes(&candidate, classes_lower) {
            continue;
        }
        if owned_by_other_project(&candidate) {
            continue;
        }
        return RepairDecision::Repair {
            candidate,
            evidence,
        };
    }

    RepairDecision::Phantom
}

/// v0.2.103 F7 (Windows field run): is a `Phantom` outcome worth a
/// `codegraph_binding_phantom` deferral? Only when a walk has EVER completed
/// for the binding (`last_analyzed_at` set): then the bound classes existed
/// once and their absence is a real defect. A binding no walk has finished —
/// a fresh install whose code graph simply has not been built yet — has no
/// classes by construction; telling that user "the binding points at classes
/// that do not exist" is noise, and the first build resolves it on its own.
pub(crate) fn phantom_is_reportable(last_analyzed_at: Option<i64>) -> bool {
    last_analyzed_at.is_some()
}

/// §5.3 (second half) — should a v0.2.49 phantom access row be rewritten
/// back to its binding-backed sibling? Pure gates:
/// the two names differ, a row exists at the phantom name, the phantom
/// class is POSITIVELY absent, and the binding-backed class POSITIVELY
/// exists. (Caller guarantees the schema snapshot came from a successful
/// probe.)
pub(crate) fn should_repair_access_row(
    phantom_name: &str,
    binding_backed: &str,
    phantom_row_exists: bool,
    classes_lower: &HashSet<String>,
) -> bool {
    phantom_name != binding_backed
        && phantom_row_exists
        && !classes_lower.contains(&phantom_name.to_lowercase())
        && classes_lower.contains(&binding_backed.to_lowercase())
}

/// Recover `cg_prefix_old` from a project's `UPDATE_DEFERRED.md` (§5.3.3a).
///
/// The pre-.89 `codegraph_rename_split_pending` emitter wrote (verbatim
/// format string, now deleted from projects_v2.rs):
/// ``The existing code-graph rows live under the `X_Code*` classes.``
/// We scan for that stable sentence rather than parsing the whole report.
/// Returns `None` when the file lacks the condition, the sentence, or the
/// recovered prefix contains non-identifier characters (a user-edited file
/// falls back to the KG-stem leg — conservative).
pub(crate) fn extract_cg_prefix_old(deferred_md: &str) -> Option<String> {
    if !deferred_md.contains("codegraph_rename_split_pending") {
        return None;
    }
    const MARKER: &str = "live under the `";
    const SUFFIX: &str = "_Code*`";
    let start = deferred_md.find(MARKER)? + MARKER.len();
    let rest = &deferred_md[start..];
    let end = rest.find(SUFFIX)?;
    let prefix = &rest[..end];
    if prefix.is_empty()
        || !prefix
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '_')
    {
        return None;
    }
    Some(prefix.to_string())
}

/// Fetch `/v1/schema` once and return the LOWERCASED class-name set.
/// `Err` = probe failed (the caller must then do nothing at all).
async fn fetch_schema_classes_lower(weaviate_url: &str) -> Result<HashSet<String>, String> {
    let client = vct_launcher_core::services::loopback_http::client_for(
        weaviate_url,
        std::time::Duration::from_secs(5),
    )
    .map_err(|e| format!("binding_reconcile: {}", e))?;
    let url = format!("{}/v1/schema", weaviate_url.trim_end_matches('/'));
    let resp = client
        .get(&url)
        .send()
        .await
        .map_err(|e| format!("binding_reconcile: GET {}: {}", url, e))?;
    if !resp.status().is_success() {
        return Err(format!(
            "binding_reconcile: {} returned status {}",
            url,
            resp.status().as_u16()
        ));
    }
    let schema: serde_json::Value = resp
        .json()
        .await
        .map_err(|e| format!("binding_reconcile: parse {}: {}", url, e))?;
    Ok(schema
        .get("classes")
        .and_then(|c| c.as_array())
        .map(|arr| {
            arr.iter()
                .filter_map(|c| c.get("class").and_then(|v| v.as_str()))
                .map(|s| s.to_lowercase())
                .collect()
        })
        .unwrap_or_default())
}

/// Boot entry point. One schema fetch, then a per-project sweep applying
/// [`decide_binding_repair`] + the access-row reconcile. Every write is
/// audit-logged; user-visible outcomes land as deferral entries in the
/// affected project's `UPDATE_DEFERRED.md` (best-effort — a deferral-emit
/// failure never blocks the repair itself).
pub(crate) async fn reconcile_half_renamed_bindings_at_boot(
    db: &Db,
    weaviate_url: &str,
) -> BindingReconcileReport {
    let mut report = BindingReconcileReport::default();

    // ONE schema fetch per boot. Failure → do nothing (probe ≠ absence).
    let classes_lower = match fetch_schema_classes_lower(weaviate_url).await {
        Ok(c) => c,
        Err(e) => {
            tracing::warn!(
                "[vct] binding-reconcile: schema probe failed ({}); skipping — \
                 probe failure is not evidence of absence, next boot retries",
                e
            );
            report.probe_failed = true;
            return report;
        }
    };

    let projects = match db.list_projects() {
        Ok(p) => p,
        Err(e) => {
            tracing::warn!("[vct] binding-reconcile: list_projects failed: {}", e);
            return report;
        }
    };

    // sys_path_root for the Python deferral bridge; deferrals are skipped
    // (soft-fail) when the orchestrator clone can't be located.
    let repo_root = crate::commands::installer::find_local_repo_root().ok();

    // ── v0.2.92 W12: `role='shared'` KG binding repair ───────────────────
    //
    // A DIFFERENT defect from this module's own (a last-resort CONSTANT
    // persisted as a binding row on a re-pointed install, rather than a
    // half-completed rename), but the same evidence discipline and — the
    // reason it lives here — the same input: ONE `/v1/schema` snapshot.
    // Calling it from this sweep costs zero extra probes; giving it its own
    // boot task would double the boot-time Weaviate traffic to answer the
    // same question twice.
    //
    // Placed BEFORE the per-project loop deliberately. The two sweeps are
    // independent (this one reads/writes `project_kg_bindings` rows with
    // `role='shared'`; the loop below touches `project_codegraph_bindings`
    // and `kg_collection_access`, and never the shared role), so ordering
    // cannot change either outcome — but a fixed order keeps the boot log
    // and any ledger records deterministic across runs.
    //
    // `Some(&classes_lower)`: reaching this line already PROVES the probe
    // succeeded — the `Err` arm above returned. The `Option` is the callee's
    // own contract, exercised directly in its unit tests.
    //
    // Scope precondition (checked, currently inert): this snapshot comes from
    // ONE machine-global Weaviate URL, while `project_kg_bindings` carries a
    // per-row `weaviate_url` column. That column is only ever PRESERVED
    // (`project_identity` carries it forward on a rewrite) — no resolver reads
    // it: the hub's `/config`, every project's env and this boot sweep all
    // resolve the ONE machine URL (`vct_launcher_core::services::
    // service_endpoints`, v0.2.97). So every retrieval client sees the same
    // instance this snapshot describes,
    // and "absent here" means "absent for that client". If a per-project
    // Weaviate URL ever becomes a real resolver leg, this sweep (and the
    // code-graph one below, which has the same exposure) must fetch per URL
    // instead — otherwise a project on another instance would look phantom.
    let shared =
        crate::commands::project_state_populate::shared_kg_binding::repair_shared_kg_bindings(
            db,
            Some(&classes_lower),
            repo_root.as_deref(),
        );
    report.shared_bindings_repaired = shared.repaired;
    if shared.repaired > 0
        || shared.skipped_manual_override > 0
        || shared.phantom_without_evidence > 0
    {
        tracing::info!(
            "[vct] shared-kg-repair (boot): inspected {}, repaired {}, \
             ledger records {}, left alone: {} manual-override / {} \
             phantom-without-evidence",
            shared.inspected,
            // The REPORT field, not the local — this is the value a caller
            // sees, so reading it here keeps the log honest if the two ever
            // drift apart.
            report.shared_bindings_repaired,
            shared.deferrals_emitted,
            shared.skipped_manual_override,
            shared.phantom_without_evidence,
        );
    }

    for project in &projects {
        // ── CG binding repair ────────────────────────────────────────────
        let binding = match db.get_project_codegraph_binding(&project.id) {
            Ok(b) => b,
            Err(e) => {
                tracing::warn!(
                    "[vct] binding-reconcile: get binding for {}: {}",
                    project.id,
                    e
                );
                None
            }
        };

        let deferred_md = std::fs::read_to_string(
            Path::new(&project.folder_path)
                .join(".claude")
                .join("context")
                .join("UPDATE_DEFERRED.md"),
        )
        .ok();
        let deferral_prefix_old = deferred_md.as_deref().and_then(extract_cg_prefix_old);

        let kg_bindings = db.list_project_kg_bindings(&project.id).unwrap_or_default();
        let kg_primary = kg_bindings
            .iter()
            .find(|b| b.role == "primary")
            .map(|b| b.collection_name.clone());

        let decision = decide_binding_repair(
            binding.as_ref().map(|b| b.collection_prefix.as_str()),
            deferral_prefix_old.as_deref(),
            kg_primary.as_deref(),
            &classes_lower,
            |candidate| {
                matches!(
                    db.find_project_by_codegraph_prefix(candidate),
                    Ok(Some(owner)) if owner != project.id
                )
            },
        );

        match decision {
            RepairDecision::NoBinding => {}
            RepairDecision::Healthy => {
                let bound_prefix = binding
                    .as_ref()
                    .map(|b| b.collection_prefix.as_str())
                    .unwrap_or_default();
                if old_prefix_still_holds_classes(
                    deferral_prefix_old.as_deref(),
                    bound_prefix,
                    &classes_lower,
                ) {
                    tracing::info!(
                        "[vct] binding-reconcile: project {:?} keeps its retired {:?} \
                         entry — the old prefix {:?} it names still has classes \
                         (bound prefix {:?})",
                        project.name,
                        RENAME_RESIDUE_ID,
                        deferral_prefix_old,
                        bound_prefix
                    );
                    continue;
                }
                settle_rename_residue_on_healthy_binding(
                    db,
                    project,
                    deferred_md.as_deref(),
                    repo_root.as_deref(),
                    &mut report,
                );
            }
            RepairDecision::Repair {
                candidate,
                evidence,
            } => {
                // Unwrap is safe: Repair implies a binding row (gate 1).
                let b = binding.as_ref().expect("Repair decision requires binding");
                let old_prefix = b.collection_prefix.clone();
                if let Err(e) = db.set_project_codegraph_binding(
                    &project.id,
                    &candidate,
                    b.embedding_model.as_deref(),
                    b.embedding_dim,
                    b.last_analyzed_commit.as_deref(),
                    b.last_analyzed_at,
                    b.enabled,
                    &b.config,
                ) {
                    tracing::warn!(
                        "[vct] binding-reconcile: restore {} → {} for {} failed: {}",
                        old_prefix,
                        candidate,
                        project.id,
                        e
                    );
                    continue;
                }
                db.audit(
                    "codegraph_binding_update",
                    Some(&project.id),
                    None,
                    &serde_json::json!({
                        "field": "collection_prefix",
                        "old_value": old_prefix,
                        "new_value": candidate,
                        "reason": "binding_reconcile_half_rename_repair",
                        "evidence": evidence.as_str(),
                    }),
                )
                .ok();
                tracing::info!(
                    "[vct] binding-reconcile: restored codegraph binding for {:?} \
                     ({} → {}, evidence: {})",
                    project.name,
                    old_prefix,
                    candidate,
                    evidence.as_str()
                );
                report.bindings_repaired += 1;

                if let Some(root) = &repo_root {
                    let folder = Path::new(&project.folder_path);
                    let detected = format!(
                        "A pre-v0.2.89 rename left this project's code-graph \
                         binding on the phantom prefix {:?} (no populated \
                         classes) while the real rows live under {:?}. The \
                         launcher restored the binding automatically at boot \
                         (evidence: {}).",
                        old_prefix,
                        candidate,
                        evidence.as_str()
                    );
                    let fields = crate::services::deferral::DeferralEntryFields {
                        condition_id: "codegraph_binding_repaired",
                        title: "Code-graph binding restored after a half-completed rename",
                        detected: &detected,
                        why_deferred: "Informational record of an automatic, \
                             evidence-gated repair — collection names are \
                             immutable post-creation as of v0.2.89, so this \
                             cannot recur.",
                        command_to_apply: "# No action needed — the binding was \
                             already restored. This entry is an informational \
                             record of the automatic repair.",
                        severity: "info",
                    };
                    if let Err(e) =
                        crate::services::deferral::emit_deferral_entry(root, folder, &fields)
                    {
                        tracing::warn!(
                            "[vct] binding-reconcile: repair deferral emit failed \
                             (non-fatal): {}",
                            e
                        );
                    }
                    // Settle the stale pre-.89 rename deferral: its "rebuild
                    // under the new name" remediation is now wrong (the
                    // binding is back on the populated historical prefix).
                    if let Err(e) = crate::services::deferral::resolve_deferral_conditions(
                        root,
                        folder,
                        &[RENAME_RESIDUE_ID],
                    ) {
                        tracing::warn!(
                            "[vct] binding-reconcile: settling stale rename \
                             deferral failed (non-fatal): {}",
                            e
                        );
                    }
                }
            }
            RepairDecision::Phantom
                if !phantom_is_reportable(binding.as_ref().and_then(|b| b.last_analyzed_at)) =>
            {
                tracing::debug!(
                    "[vct] binding-reconcile: project {:?} has no code-graph \
                     classes yet and no walk has ever completed — not built \
                     yet, not a phantom; no deferral",
                    project.name
                );
            }
            RepairDecision::Phantom => {
                tracing::warn!(
                    "[vct] binding-reconcile: project {:?} has a phantom \
                     codegraph prefix {:?} and no evidence-backed restoration \
                     candidate; leaving it alone",
                    project.name,
                    binding
                        .as_ref()
                        .map(|b| b.collection_prefix.as_str())
                        .unwrap_or("")
                );
                if let Some(root) = &repo_root {
                    let folder = Path::new(&project.folder_path);
                    let prefix = binding
                        .as_ref()
                        .map(|b| b.collection_prefix.clone())
                        .unwrap_or_default();
                    let detected = format!(
                        "This project's code-graph binding points at prefix {:?}, \
                         but no {}_CodeModule/_CodeFunction classes exist on \
                         Weaviate and no restoration candidate passed the \
                         evidence gates (rename-deferral prefix, KG-binding \
                         stem). The graph is effectively empty until a rebuild.",
                        prefix, prefix
                    );
                    // POSIX single-quote the display name for the emitted
                    // rebuild command (same escape as every other emitter).
                    let name_sh = format!("'{}'", project.name.replace('\'', r"'\''"));
                    let cmd = format!(
                        "# Rebuild this project's code graph (fills the bound \
                         prefix), or set the correct\n# prefix in the \
                         launcher's Identity tab (code-graph prefix) first:\n\
                         cd {}\n\
                         .claude/scripts/code-graph-analyze . --project {}",
                        project.folder_path, name_sh
                    );
                    let fields = crate::services::deferral::DeferralEntryFields {
                        condition_id: "codegraph_binding_phantom",
                        title: "Code-graph binding points at classes that do not exist",
                        detected: &detected,
                        why_deferred: "Repair requires positive evidence of the \
                             historical prefix; guessing could steal another \
                             project's collections or bind to the wrong data. \
                             A rebuild (or a manual prefix fix in the Identity \
                             tab) resolves it.",
                        command_to_apply: &cmd,
                        severity: "warning",
                    };
                    // Wave-2 review F8: count only ACTUAL emissions — the
                    // boot log line reports "phantom deferrals: N" as
                    // written entries, so a missing repo root or a failed
                    // emit must not inflate the counter.
                    match crate::services::deferral::emit_deferral_entry(root, folder, &fields) {
                        Ok(()) => report.phantom_deferrals += 1,
                        Err(e) => tracing::warn!(
                            "[vct] binding-reconcile: phantom deferral emit failed \
                             (non-fatal): {}",
                            e
                        ),
                    }
                }
            }
        }

        // ── kg_collection_access phantom reconcile (v0.2.49 rewrites) ────
        // Rows the old rename machinery pointed at
        // `{sanitize(current display)}{suffix}` names that don't exist on
        // Weaviate, while the binding-backed sibling does → rewrite back.
        let Some(kg_primary) = kg_primary else {
            continue; // no primary binding → no binding-backed target names
        };
        let name_derived = crate::commands::projects_v2::sanitize_kg_collection(&project.name);
        let mut restored_here: Vec<(String, String)> = Vec::new();
        for suffix in ["_KnowledgeGraph", "_Development", "_Diagrams"] {
            let phantom_name = format!("{}{}", name_derived, suffix);
            let binding_backed = if suffix == "_KnowledgeGraph" {
                kg_primary.clone()
            } else {
                vct_launcher_core::collection_naming::derive_sibling_collection(
                    &kg_primary,
                    suffix,
                    &project.slug,
                )
            };
            let phantom_row_exists =
                matches!(db.kg_get_access(&project.id, &phantom_name), Ok(Some(_)));
            if should_repair_access_row(
                &phantom_name,
                &binding_backed,
                phantom_row_exists,
                &classes_lower,
            ) {
                match db.kg_rename_access(&project.id, &phantom_name, &binding_backed) {
                    Ok(n) if n > 0 => {
                        db.audit(
                            "kg_access_phantom_repaired",
                            Some(&project.id),
                            None,
                            &serde_json::json!({
                                "from": phantom_name,
                                "to": binding_backed,
                                "reason": "binding_reconcile_v0249_rename_rewrite",
                            }),
                        )
                        .ok();
                        restored_here.push((phantom_name, binding_backed));
                        report.access_rows_restored += 1;
                    }
                    Ok(_) => {}
                    Err(e) => {
                        tracing::warn!(
                            "[vct] binding-reconcile: kg_rename_access({} → {}) \
                             for {} failed: {}",
                            phantom_name,
                            binding_backed,
                            project.id,
                            e
                        );
                    }
                }
            }
        }
        if !restored_here.is_empty() {
            tracing::info!(
                "[vct] binding-reconcile: rewrote {} phantom kg_collection_access \
                 row(s) for {:?}: {:?}",
                restored_here.len(),
                project.name,
                restored_here
            );
            if let Some(root) = &repo_root {
                let folder = Path::new(&project.folder_path);
                let detected = format!(
                    "Pre-v0.2.89 renames rewrote this project's KG access rows \
                     to name-derived collection names that do not exist on \
                     Weaviate. The launcher rewrote them back to the \
                     binding-backed names at boot: {:?}.",
                    restored_here
                );
                let fields = crate::services::deferral::DeferralEntryFields {
                    condition_id: "kg_access_phantom_repaired",
                    title: "KG access rows restored to binding-backed collection names",
                    detected: &detected,
                    why_deferred: "Informational record of an automatic, \
                         evidence-gated repair (phantom name absent on \
                         Weaviate, binding-backed sibling present).",
                    command_to_apply: "# No action needed — the access rows were \
                         already restored.",
                    severity: "info",
                };
                if let Err(e) =
                    crate::services::deferral::emit_deferral_entry(root, folder, &fields)
                {
                    tracing::warn!(
                        "[vct] binding-reconcile: access-repair deferral emit \
                         failed (non-fatal): {}",
                        e
                    );
                }
            }
        }
    }

    report
}

/// Settle a residual `codegraph_rename_split_pending` entry on a project
/// whose code-graph binding is HEALTHY (its own classes exist).
///
/// Until v0.2.112 only the Repair arm settled that entry, so a project whose
/// binding was never damaged carried it for ever. The pre-.89 emitter also
/// wrote it for a `.env` with NO `KG_COLLECTION` line and for every rename
/// whose `.env` — correctly — kept the creation-time collection, so the
/// "Stale project-root .env …" note a user reads in the ledger is usually
/// false. The code-graph half of the entry is the CALLER's gate: it calls this
/// only when no classes are left under the old prefix the entry names
/// ([`old_prefix_still_holds_classes`]). The `.env` half is READ: the entry is
/// resolved only when the project-root `.env` carries no `KG_COLLECTION`
/// line or the bound one ([`healthy_binding_settles_rename_residue`]). A
/// line that still names another collection keeps the entry, because that
/// claim is live and so is its remediation.
///
/// Soft-fail: a failed resolve logs and moves on (the next boot retries).
fn settle_rename_residue_on_healthy_binding(
    db: &Db,
    project: &crate::db::models::ProjectRow,
    deferred_md: Option<&str>,
    repo_root: Option<&Path>,
    report: &mut BindingReconcileReport,
) {
    if !deferred_md.is_some_and(|md| md.contains(RENAME_RESIDUE_ID)) {
        return; // no residue: nothing to settle
    }
    let Some(root) = repo_root else {
        return; // no orchestrator root: the deferral bridge is unreachable
    };
    let folder = Path::new(&project.folder_path);
    let bound_kg = vct_launcher_core::collection_naming::resolve_project_collections(
        db,
        Some(&project.id),
        &project.name,
        Some(&project.slug),
    )
    .kg;
    // The same read the rename path does (v0.2.97): the assignment that
    // WINS, through the `.env` writer's own parser. No `.env` at all is the
    // known "nothing assigns it" answer, so no child is spawned for it.
    let assignment = if folder.join(".env").is_file() {
        crate::services::vco_lib_bridge::read_project_env_assignment(
            Some(root),
            folder,
            "KG_COLLECTION",
        )
        .map(|(value, _in_block)| value)
    } else {
        Ok(None)
    };
    let dotenv_kg = dotenv_kg_line(
        assignment
            .as_ref()
            .map(|value| value.as_deref())
            .map_err(String::as_str),
        &bound_kg,
    );
    if !healthy_binding_settles_rename_residue(&dotenv_kg) {
        tracing::info!(
            "[vct] binding-reconcile: project {:?} keeps its retired {:?} entry — \
             its project-root .env answer is {:?} (bound KG collection {}), which \
             does not prove the entry's stale-line claim over",
            project.name,
            RENAME_RESIDUE_ID,
            dotenv_kg,
            bound_kg
        );
        return;
    }
    match crate::services::deferral::resolve_deferral_conditions(
        root,
        folder,
        &[RENAME_RESIDUE_ID],
    ) {
        Ok(()) => {
            tracing::info!(
                "[vct] binding-reconcile: settled the retired {:?} entry of project \
                 {:?} — its binding is healthy and the project-root .env is {:?}",
                RENAME_RESIDUE_ID,
                project.name,
                dotenv_kg
            );
            report.rename_residues_settled += 1;
        }
        Err(e) => tracing::warn!(
            "[vct] binding-reconcile: settling the retired {:?} entry of project \
             {:?} failed (non-fatal): {}",
            RENAME_RESIDUE_ID,
            project.name,
            e
        ),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn classes(names: &[&str]) -> HashSet<String> {
        names.iter().map(|s| s.to_lowercase()).collect()
    }

    // ── decide_binding_repair: the §5.3 gate chain ──────────────────────

    /// ACT: phantom prefix + rename-deferral names the old prefix + old
    /// classes present → restore from the deferral evidence (leg 3a wins
    /// over the KG stem).
    #[test]
    fn repair_fires_on_deferral_evidence() {
        let cls = classes(&["HouseOfFire_CodeModule", "HouseOfFire_KnowledgeGraph"]);
        let d = decide_binding_repair(
            Some("HouseOfFlirt"),
            Some("HouseOfFire"),
            Some("SomethingElse_KnowledgeGraph"),
            &cls,
            |_| false,
        );
        assert_eq!(
            d,
            RepairDecision::Repair {
                candidate: "HouseOfFire".to_string(),
                evidence: Evidence::RenameDeferral,
            }
        );
    }

    /// ACT: no deferral evidence, but the KG-binding stem's classes exist →
    /// restore from the stem (leg 3b, the no-underscore field case).
    #[test]
    fn repair_falls_back_to_kg_stem() {
        let cls = classes(&["HouseOfFire_CodeFunction"]);
        let d = decide_binding_repair(
            Some("HouseOfFlirt"),
            None,
            Some("HouseOfFire_KnowledgeGraph"),
            &cls,
            |_| false,
        );
        assert_eq!(
            d,
            RepairDecision::Repair {
                candidate: "HouseOfFire".to_string(),
                evidence: Evidence::KgStem,
            }
        );
    }

    /// LEAVE-ALONE (gate 2): the binding's own classes exist → Healthy, no
    /// repair even when a tempting candidate is on offer.
    #[test]
    fn healthy_prefix_is_left_alone() {
        let cls = classes(&["HouseOfFlirt_CodeModule", "HouseOfFire_CodeModule"]);
        let d = decide_binding_repair(
            Some("HouseOfFlirt"),
            Some("HouseOfFire"),
            Some("HouseOfFire_KnowledgeGraph"),
            &cls,
            |_| false,
        );
        assert_eq!(d, RepairDecision::Healthy);
    }

    /// LEAVE-ALONE (gate 2, case-insensitive): a case-different sibling of
    /// the binding's classes counts as populated — the hub's casing rebind
    /// makes reads work, so it is NOT a phantom.
    #[test]
    fn case_different_own_classes_count_as_healthy() {
        let cls = classes(&["houseofflirt_codemodule"]);
        let d = decide_binding_repair(
            Some("HouseOfFlirt"),
            Some("HouseOfFire"),
            None,
            &cls,
            |_| false,
        );
        assert_eq!(d, RepairDecision::Healthy);
    }

    /// LEAVE-ALONE (gate 4a): candidate classes absent → honest Phantom, no
    /// guessing. This is also the underscore-divergence outcome: the
    /// KG stem 'HouseOfFire' cannot restore a historical 'House_Of_Fire'
    /// prefix because the stem's classes don't exist under the stem name.
    #[test]
    fn missing_candidate_classes_yield_phantom_not_guess() {
        let cls = classes(&["House_Of_Fire_CodeModule"]);
        let d = decide_binding_repair(
            Some("HouseOfFlirt"),
            None,
            Some("HouseOfFire_KnowledgeGraph"),
            &cls,
            |_| false,
        );
        assert_eq!(d, RepairDecision::Phantom);
    }

    /// LEAVE-ALONE (gate 4b): the candidate prefix belongs to ANOTHER
    /// project → never steal a tenant's collections; honest Phantom.
    #[test]
    fn candidate_owned_by_other_project_is_rejected() {
        let cls = classes(&["HouseOfFire_CodeModule"]);
        let d = decide_binding_repair(
            Some("HouseOfFlirt"),
            Some("HouseOfFire"),
            None,
            &cls,
            |candidate| candidate == "HouseOfFire",
        );
        assert_eq!(d, RepairDecision::Phantom);
    }

    /// LEAVE-ALONE (gate 1): no binding row → nothing to reconcile, no
    /// deferral noise for never-analyzed projects.
    #[test]
    fn no_binding_is_a_noop() {
        let cls = classes(&["Anything_CodeModule"]);
        let d = decide_binding_repair(None, Some("Anything"), None, &cls, |_| false);
        assert_eq!(d, RepairDecision::NoBinding);
    }

    /// Gate 4 also rejects a candidate equal to the phantom itself (e.g. a
    /// KG stem that matches the current prefix) — otherwise we'd "repair" a
    /// binding to its own phantom value.
    #[test]
    fn candidate_equal_to_phantom_is_skipped() {
        let cls = classes(&[]);
        let d = decide_binding_repair(
            Some("HouseOfFlirt"),
            Some("HouseOfFlirt"),
            Some("HouseOfFlirt_KnowledgeGraph"),
            &cls,
            |_| false,
        );
        assert_eq!(d, RepairDecision::Phantom);
    }

    /// v0.2.103 F7: a never-built binding (no completed walk) is not
    /// reported as a phantom; one whose walk once completed still is.
    #[test]
    fn phantom_deferral_only_after_a_completed_walk() {
        assert!(!phantom_is_reportable(None));
        assert!(phantom_is_reportable(Some(1_700_000_000)));
    }

    // ── extract_cg_prefix_old ───────────────────────────────────────────

    #[test]
    fn extracts_prefix_from_rename_deferral_sentence() {
        // Verbatim shape the (now deleted) v0.2.75 emitter produced.
        let md = "## codegraph_rename_split_pending (info)\n\
                  Project renamed from \"HouseOfFire\" to \"HouseOfFlirt\". \
                  The code-graph binding prefix (the source of truth \
                  consumers read) now tracks the NEW name, so reads target an \
                  initially-empty class set until a rebuild fills it. The \
                  existing code-graph rows live under the `HouseOfFire_Code*` \
                  classes.";
        assert_eq!(extract_cg_prefix_old(md).as_deref(), Some("HouseOfFire"));
    }

    #[test]
    fn extract_returns_none_without_the_condition_or_sentence() {
        // No condition id at all.
        assert_eq!(
            extract_cg_prefix_old("live under the `X_Code*` classes."),
            None
        );
        // Condition present but the never-analyzed variant (no prefix line).
        let md = "## codegraph_rename_split_pending (info)\n\
                  This project has no code-graph binding yet (nothing to \
                  rebuild until the first analyze runs).";
        assert_eq!(extract_cg_prefix_old(md), None);
    }

    #[test]
    fn extract_rejects_non_identifier_prefixes() {
        // A user-mangled file must not smuggle arbitrary text into a
        // binding write (conservative: fall back to the KG-stem leg).
        let md = "codegraph_rename_split_pending\n\
                  rows live under the `weird name!$_Code*` classes.";
        assert_eq!(extract_cg_prefix_old(md), None);
    }

    #[test]
    fn extract_handles_underscore_bearing_prefixes() {
        let md = "codegraph_rename_split_pending\n\
                  rows live under the `House_Of_Fire_Code*` classes.";
        assert_eq!(extract_cg_prefix_old(md).as_deref(), Some("House_Of_Fire"));
    }

    // ── should_repair_access_row ────────────────────────────────────────

    #[test]
    fn access_repair_gates() {
        let cls = classes(&["Bound_KnowledgeGraph"]);
        // ACT: row exists at absent phantom, binding-backed class present.
        assert!(should_repair_access_row(
            "Phantom_KnowledgeGraph",
            "Bound_KnowledgeGraph",
            true,
            &cls
        ));
        // LEAVE-ALONE: no row at the phantom name.
        assert!(!should_repair_access_row(
            "Phantom_KnowledgeGraph",
            "Bound_KnowledgeGraph",
            false,
            &cls
        ));
        // LEAVE-ALONE: the "phantom" class actually exists (not a phantom).
        let cls2 = classes(&["Phantom_KnowledgeGraph", "Bound_KnowledgeGraph"]);
        assert!(!should_repair_access_row(
            "Phantom_KnowledgeGraph",
            "Bound_KnowledgeGraph",
            true,
            &cls2
        ));
        // LEAVE-ALONE: binding-backed class absent (no positive target).
        let cls3 = classes(&[]);
        assert!(!should_repair_access_row(
            "Phantom_KnowledgeGraph",
            "Bound_KnowledgeGraph",
            true,
            &cls3
        ));
        // LEAVE-ALONE: names identical — nothing to rewrite.
        assert!(!should_repair_access_row(
            "Same_KnowledgeGraph",
            "Same_KnowledgeGraph",
            true,
            &cls
        ));
    }

    // ── full-path tests (in-memory DB + fake / unreachable Weaviate) ────

    use crate::db::models::ProjectHost;
    use crate::db::Db;

    fn spawn_fake_weaviate_schema(
        class_names: Vec<String>,
    ) -> (String, tokio::task::JoinHandle<()>) {
        use axum::{routing::get, Json, Router};
        let payload: Vec<serde_json::Value> = class_names
            .iter()
            .map(|c| serde_json::json!({ "class": c }))
            .collect();
        let body = serde_json::json!({ "classes": payload });
        let app: Router = Router::new().route(
            "/v1/schema",
            get(move || {
                let b = body.clone();
                async move { Json(b) }
            }),
        );
        let (tx, rx) = std::sync::mpsc::channel();
        let handle = tokio::spawn(async move {
            let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
            tx.send(listener.local_addr().unwrap()).unwrap();
            let _ = axum::serve(listener, app).await;
        });
        let addr = rx.recv().unwrap();
        (format!("http://{}", addr), handle)
    }

    /// v0.2.103 F7 (end-to-end): a bound prefix with no classes is reported
    /// as `codegraph_binding_phantom` only when a walk once completed for it;
    /// a never-built binding (fresh install) gets no deferral at all.
    #[tokio::test(flavor = "multi_thread")]
    async fn boot_reconcile_never_built_binding_is_not_a_phantom() {
        let mut written = Vec::new();
        for (name, last_analyzed_at) in [("NeverBuilt", None), ("OnceBuilt", Some(1_700_000_000))] {
            let db = Db::open_in_memory().unwrap();
            let pid = uuid::Uuid::new_v4().to_string();
            let td = tempfile::TempDir::new().unwrap();
            db.insert_project(
                &pid,
                name,
                &td.path().to_string_lossy(),
                ProjectHost::Base,
                &name.to_lowercase(),
            )
            .unwrap();
            db.set_project_codegraph_binding(
                &pid,
                name,
                Some("jina"),
                Some(768),
                None,
                last_analyzed_at,
                true,
                &serde_json::json!({}),
            )
            .unwrap();
            let (url, _server) = spawn_fake_weaviate_schema(vec![]);
            let report = reconcile_half_renamed_bindings_at_boot(&db, &url).await;
            assert!(!report.probe_failed);
            let ledger = std::fs::read_to_string(
                td.path()
                    .join(".claude")
                    .join("context")
                    .join("UPDATE_DEFERRED.md"),
            )
            .unwrap_or_default();
            written.push((
                report.phantom_deferrals,
                ledger.contains("codegraph_binding_phantom"),
            ));
        }
        assert_eq!(
            written[0],
            (0, false),
            "never-built binding must not be a phantom"
        );
        assert_eq!(
            written[1],
            (1, true),
            "a once-built binding with no classes is reported"
        );
    }

    /// ACT (end-to-end): phantom prefix + deferral naming the old prefix +
    /// old classes present on (fake) Weaviate → the binding is restored with
    /// every provenance column preserved.
    #[tokio::test(flavor = "multi_thread")]
    async fn boot_reconcile_restores_half_renamed_binding() {
        let db = Db::open_in_memory().unwrap();
        let pid = uuid::Uuid::new_v4().to_string();
        let td = tempfile::TempDir::new().unwrap();
        db.insert_project(
            &pid,
            "HouseOfFlirt",
            &td.path().to_string_lossy(),
            ProjectHost::Base,
            "houseofflirt",
        )
        .unwrap();
        db.set_project_codegraph_binding(
            &pid,
            "HouseOfFlirt", // the phantom the pre-.89 rename minted
            Some("codesage-large-v2"),
            Some(2048),
            Some("cafebabe"),
            Some(1_700_000_000),
            true,
            &serde_json::json!({"k": "v"}),
        )
        .unwrap();
        // Evidence 3a: the pre-.89 rename deferral naming the old prefix.
        let ctx = td.path().join(".claude").join("context");
        std::fs::create_dir_all(&ctx).unwrap();
        std::fs::write(
            ctx.join("UPDATE_DEFERRED.md"),
            "## codegraph_rename_split_pending (info)\n\
             The existing code-graph rows live under the `HouseOfFire_Code*` \
             classes.\n",
        )
        .unwrap();

        let (url, _server) = spawn_fake_weaviate_schema(vec!["HouseOfFire_CodeModule".to_string()]);
        let report = reconcile_half_renamed_bindings_at_boot(&db, &url).await;

        assert!(!report.probe_failed);
        assert_eq!(report.bindings_repaired, 1);
        assert_eq!(report.phantom_deferrals, 0);
        let after = db.get_project_codegraph_binding(&pid).unwrap().unwrap();
        assert_eq!(after.collection_prefix, "HouseOfFire");
        // Provenance columns preserved through the repair.
        assert_eq!(after.embedding_model.as_deref(), Some("codesage-large-v2"));
        assert_eq!(after.embedding_dim, Some(2048));
        assert_eq!(after.last_analyzed_commit.as_deref(), Some("cafebabe"));
        assert_eq!(after.last_analyzed_at, Some(1_700_000_000));
        assert!(after.enabled);
        assert_eq!(after.config, serde_json::json!({"k": "v"}));
    }

    // ── v0.2.92 W12: the `role='shared'` KG repair, through THIS entry ──
    //
    // The gate chain itself is unit-tested in
    // `project_state_populate::shared_kg_binding`. What these three prove is
    // the thing those tests cannot: that the sweep is actually REACHED from
    // the boot entry point, with the boot snapshot, and that the boot path
    // honours the two promises the repair makes.

    /// Seed the machine that produced the outage: an orchestrator-root whose
    /// real KG is `VCODev_KnowledgeGraph`, and one project whose `role='shared'`
    /// row still names the bundled constant (a class that does not exist).
    fn seed_poisoned_shared_binding(
        db: &Db,
        project_folder: &std::path::Path,
        shared_config: serde_json::Value,
    ) -> String {
        db.insert_project(
            "w12-root",
            "VibeCoded Orchestrator",
            &project_folder.join("_root").to_string_lossy(),
            ProjectHost::OrchestratorRoot,
            "orchestrator-root",
        )
        .unwrap();
        crate::db::bindings_writer::write_kg_binding(
            db,
            "w12-root",
            "primary",
            "VCODev_KnowledgeGraph",
            None,
            None,
            None,
            &serde_json::Value::Null,
        )
        .unwrap();

        let pid = "w12-victim".to_string();
        db.insert_project(
            &pid,
            "Transcrypt",
            &project_folder.to_string_lossy(),
            ProjectHost::Base,
            "transcrypt",
        )
        .unwrap();
        crate::db::bindings_writer::write_kg_binding(
            db,
            &pid,
            "shared",
            "VibeCodedOrchestrator_KnowledgeGraph",
            None,
            None,
            None,
            &shared_config,
        )
        .unwrap();
        pid
    }

    fn shared_name(db: &Db, pid: &str) -> Option<String> {
        db.list_project_kg_bindings(pid)
            .unwrap()
            .into_iter()
            .find(|b| b.role == "shared")
            .map(|b| b.collection_name)
    }

    fn deferred_md(folder: &std::path::Path) -> String {
        std::fs::read_to_string(
            folder
                .join(".claude")
                .join("context")
                .join("UPDATE_DEFERRED.md"),
        )
        .unwrap_or_default()
    }

    /// ACT (end-to-end): the shared-KG repair RUNS at boot off the same schema
    /// snapshot the code-graph sweep fetched — no second probe, no separate
    /// task. Without the wiring this is the test that goes red: the repair
    /// function existed and was fully tested for six hours while never
    /// executing once.
    #[tokio::test(flavor = "multi_thread")]
    async fn boot_reconcile_repairs_the_shared_kg_binding() {
        let db = Db::open_in_memory().unwrap();
        let td = tempfile::TempDir::new().unwrap();
        let pid = seed_poisoned_shared_binding(&db, td.path(), serde_json::Value::Null);

        // The live schema: the real shared KG exists, the bundled-constant
        // class does not.
        let (url, _server) = spawn_fake_weaviate_schema(vec![
            "VCODev_KnowledgeGraph".to_string(),
            "Transcrypt_KnowledgeGraph".to_string(),
        ]);
        let report = reconcile_half_renamed_bindings_at_boot(&db, &url).await;

        assert!(!report.probe_failed);
        assert_eq!(
            report.shared_bindings_repaired, 1,
            "the boot sweep must RUN the shared-KG repair, not just own a field"
        );
        assert_eq!(
            shared_name(&db, &pid).as_deref(),
            Some("VCODev_KnowledgeGraph"),
        );

        // The ledger record (W12 Task 4). The emit shells out to
        // `vco_lib.deferral_emit`, so it needs BOTH a locatable orchestrator
        // clone and a resolvable interpreter. Key the assertion on those
        // PRECONDITIONS rather than on the outcome — an outcome-keyed branch
        // would pass vacuously on the day the emit silently stops working,
        // which is the failure mode this whole cycle is about.
        let md = deferred_md(td.path());
        let can_emit = crate::commands::installer::find_local_repo_root().is_ok()
            && vct_launcher_core::python_resolve::resolve_python_for_vco_lib().is_some();
        if can_emit {
            assert!(
                md.contains("shared_kg_binding_repaired"),
                "clone root + interpreter both resolve, so the repair record \
                 must have landed in the project's ledger. Got: {:?}",
                md
            );
            assert!(
                md.contains("Shared-KG binding repointed off a class that does not exist"),
                "ledger entry present but not the W12 record: {}",
                md
            );
            assert!(
                md.contains("VibeCodedOrchestrator_KnowledgeGraph")
                    && md.contains("VCODev_KnowledgeGraph"),
                "the record must name BOTH the phantom it replaced and the \
                 class it adopted, or a human cannot retrace it: {}",
                md
            );
        } else {
            assert!(
                md.contains("shared_kg_binding_repaired") == false,
                "no emit was possible, so nothing may claim one happened: {}",
                md
            );
        }
    }

    /// LEAVE-ALONE, through the boot path: a row carrying a deliberate human
    /// correction is never rewritten. This is the promise made to the affected
    /// user in writing, so it is pinned at the entry point a real boot uses —
    /// not only at the pure decision function.
    #[tokio::test(flavor = "multi_thread")]
    async fn boot_reconcile_never_touches_a_manual_override_shared_row() {
        let db = Db::open_in_memory().unwrap();
        let td = tempfile::TempDir::new().unwrap();
        let pid = seed_poisoned_shared_binding(
            &db,
            td.path(),
            serde_json::json!({"manual_override": "transcrypt-2026-09-01-phantom-shared-kg"}),
        );

        // Full repair evidence is on offer — and must still be declined.
        let (url, _server) = spawn_fake_weaviate_schema(vec![
            "VCODev_KnowledgeGraph".to_string(),
            "Transcrypt_KnowledgeGraph".to_string(),
        ]);
        let report = reconcile_half_renamed_bindings_at_boot(&db, &url).await;

        assert_eq!(report.shared_bindings_repaired, 0);
        assert_eq!(
            shared_name(&db, &pid).as_deref(),
            Some("VibeCodedOrchestrator_KnowledgeGraph"),
            "a manual_override row is not ours to overwrite"
        );
        assert!(
            !deferred_md(td.path()).contains("shared_kg_binding_repaired"),
            "a skipped row must not produce a repair record"
        );
    }

    /// LEAVE-ALONE (the §5.4 leg, shared-KG axis): Weaviate unreachable → the
    /// early return means the shared sweep is never even called, so a
    /// phantom-looking shared row survives untouched.
    #[tokio::test(flavor = "multi_thread")]
    async fn boot_reconcile_does_not_touch_shared_bindings_when_probe_fails() {
        let db = Db::open_in_memory().unwrap();
        let td = tempfile::TempDir::new().unwrap();
        let pid = seed_poisoned_shared_binding(&db, td.path(), serde_json::Value::Null);

        // Definitely-closed port.
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        drop(listener);

        let report =
            reconcile_half_renamed_bindings_at_boot(&db, &format!("http://{}", addr)).await;

        assert!(report.probe_failed);
        assert_eq!(report.shared_bindings_repaired, 0);
        assert_eq!(
            shared_name(&db, &pid).as_deref(),
            Some("VibeCodedOrchestrator_KnowledgeGraph"),
            "probe failure is not evidence of absence"
        );
        assert!(!deferred_md(td.path()).contains("shared_kg_binding_repaired"));
    }

    /// LEAVE-ALONE (the load-bearing §5.4 leg): Weaviate unreachable →
    /// probe failure ≠ absence — the phantom-looking binding is NOT touched
    /// and no deferral machinery fires.
    #[tokio::test(flavor = "multi_thread")]
    async fn boot_reconcile_does_nothing_when_probe_fails() {
        let db = Db::open_in_memory().unwrap();
        let pid = uuid::Uuid::new_v4().to_string();
        let td = tempfile::TempDir::new().unwrap();
        db.insert_project(
            &pid,
            "HouseOfFlirt",
            &td.path().to_string_lossy(),
            ProjectHost::Base,
            "houseofflirt",
        )
        .unwrap();
        db.set_project_codegraph_binding(
            &pid,
            "HouseOfFlirt",
            None,
            None,
            None,
            None,
            true,
            &serde_json::Value::Null,
        )
        .unwrap();
        // Access row at a phantom-shaped name — must ALSO stay untouched.
        db.kg_set_access(&pid, "Houseofflirt_KnowledgeGraph", "write")
            .unwrap();

        // Definitely-closed port.
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        drop(listener);

        let report =
            reconcile_half_renamed_bindings_at_boot(&db, &format!("http://{}", addr)).await;

        assert!(report.probe_failed);
        assert_eq!(report.bindings_repaired, 0);
        assert_eq!(report.phantom_deferrals, 0);
        assert_eq!(report.access_rows_restored, 0);
        let after = db.get_project_codegraph_binding(&pid).unwrap().unwrap();
        assert_eq!(
            after.collection_prefix, "HouseOfFlirt",
            "probe failure must never mutate a binding"
        );
        assert_eq!(
            db.kg_get_access(&pid, "Houseofflirt_KnowledgeGraph")
                .unwrap()
                .as_deref(),
            Some("write"),
            "probe failure must never touch access rows"
        );
        // No deferral file may appear on the probe-failure path.
        assert!(!td
            .path()
            .join(".claude")
            .join("context")
            .join("UPDATE_DEFERRED.md")
            .exists());
    }

    /// LEAVE-ALONE: a healthy binding (own classes present) is untouched
    /// end-to-end, even with a colliding KG stem candidate available.
    #[tokio::test(flavor = "multi_thread")]
    async fn boot_reconcile_leaves_healthy_binding_alone() {
        let db = Db::open_in_memory().unwrap();
        let pid = uuid::Uuid::new_v4().to_string();
        let td = tempfile::TempDir::new().unwrap();
        db.insert_project(
            &pid,
            "Acme",
            &td.path().to_string_lossy(),
            ProjectHost::Base,
            "acme",
        )
        .unwrap();
        db.set_project_codegraph_binding(
            &pid,
            "Acme",
            None,
            None,
            None,
            None,
            true,
            &serde_json::Value::Null,
        )
        .unwrap();
        db.set_project_kg_binding(
            &pid,
            "primary",
            "SomethingElse_KnowledgeGraph",
            None,
            None,
            None,
            &serde_json::Value::Null,
        )
        .unwrap();

        let (url, _server) = spawn_fake_weaviate_schema(vec![
            "Acme_CodeModule".to_string(),
            "SomethingElse_CodeModule".to_string(),
            "SomethingElse_KnowledgeGraph".to_string(),
        ]);
        let report = reconcile_half_renamed_bindings_at_boot(&db, &url).await;

        assert_eq!(report.bindings_repaired, 0);
        assert_eq!(report.phantom_deferrals, 0);
        let after = db.get_project_codegraph_binding(&pid).unwrap().unwrap();
        assert_eq!(after.collection_prefix, "Acme");
    }

    // ── the retired rename entry on a HEALTHY binding ───────────────────

    /// ACT + LEAVE-ALONE (pure): the `.env` answer decides whether the
    /// residue may be settled — nothing/current wins, a stale line or an
    /// unreadable file keeps it.
    #[test]
    fn healthy_binding_settles_the_rename_residue_only_on_a_proven_dotenv() {
        assert_eq!(dotenv_kg_line(Ok(None), "Acme_KnowledgeGraph"), DotenvKgLine::Absent);
        assert_eq!(
            dotenv_kg_line(Ok(Some("Acme_KnowledgeGraph")), "Acme_KnowledgeGraph"),
            DotenvKgLine::Current
        );
        assert_eq!(
            dotenv_kg_line(Ok(Some("OldName_KnowledgeGraph")), "Acme_KnowledgeGraph"),
            DotenvKgLine::Stale
        );
        assert_eq!(
            dotenv_kg_line(Err("parser failed"), "Acme_KnowledgeGraph"),
            DotenvKgLine::Unreadable
        );
        assert!(healthy_binding_settles_rename_residue(&DotenvKgLine::Absent));
        assert!(healthy_binding_settles_rename_residue(&DotenvKgLine::Current));
        assert!(!healthy_binding_settles_rename_residue(&DotenvKgLine::Stale));
        assert!(!healthy_binding_settles_rename_residue(&DotenvKgLine::Unreadable));
    }

    /// One healthy project with a planted retired entry and the `.env` the
    /// case names (`None` = no `.env` at all).
    fn healthy_project_with_rename_residue(
        db: &Db,
        dotenv: Option<&str>,
    ) -> (String, tempfile::TempDir) {
        let pid = uuid::Uuid::new_v4().to_string();
        let td = tempfile::TempDir::new().unwrap();
        db.insert_project(&pid, "Acme", &td.path().to_string_lossy(), ProjectHost::Base, "acme")
            .unwrap();
        db.set_project_codegraph_binding(
            &pid,
            "Acme",
            None,
            None,
            None,
            None,
            true,
            &serde_json::Value::Null,
        )
        .unwrap();
        let ctx = td.path().join(".claude").join("context");
        std::fs::create_dir_all(&ctx).unwrap();
        std::fs::write(
            ctx.join("UPDATE_DEFERRED.md"),
            "## codegraph_rename_split_pending (info)\n\
             Stale project-root .env detected: it still carries the pre-rename \
             KG_COLLECTION line. The existing code-graph rows live under the \
             `OldName_Code*` classes.\n",
        )
        .unwrap();
        if let Some(text) = dotenv {
            std::fs::write(td.path().join(".env"), text).unwrap();
        }
        (pid, td)
    }

    fn ledger(td: &tempfile::TempDir) -> String {
        std::fs::read_to_string(
            td.path()
                .join(".claude")
                .join("context")
                .join("UPDATE_DEFERRED.md"),
        )
        .unwrap_or_default()
    }

    /// ACT (end-to-end): a healthy binding (own classes present) with a
    /// planted residue and no `.env` → the entry is settled at boot; nothing
    /// else about the binding changes. A `.env` that carries the BOUND
    /// collection settles it too (the sources carry the current binding).
    #[tokio::test(flavor = "multi_thread")]
    async fn boot_reconcile_settles_rename_residue_on_a_healthy_binding() {
        for dotenv in [
            None,
            Some("KG_COLLECTION=Acme_KnowledgeGraph\n"),
        ] {
            let db = Db::open_in_memory().unwrap();
            let (pid, td) = healthy_project_with_rename_residue(&db, dotenv);
            assert!(ledger(&td).contains("codegraph_rename_split_pending"));

            let (url, _server) =
                spawn_fake_weaviate_schema(vec!["Acme_CodeModule".to_string()]);
            let report = reconcile_half_renamed_bindings_at_boot(&db, &url).await;

            assert!(!report.probe_failed);
            assert_eq!(report.bindings_repaired, 0);
            assert_eq!(
                report.rename_residues_settled, 1,
                "dotenv {:?}: the residue must be settled",
                dotenv
            );
            assert!(
                !ledger(&td).contains("codegraph_rename_split_pending"),
                "dotenv {:?}: ledger still holds the residue: {}",
                dotenv,
                ledger(&td)
            );
            let after = db.get_project_codegraph_binding(&pid).unwrap().unwrap();
            assert_eq!(after.collection_prefix, "Acme");
        }
    }

    /// LEAVE-ALONE (end-to-end): the bound classes exist, but the old prefix
    /// the entry names still has classes too — they may hold the graph, and
    /// the entry is the only pointer to them, so it stays.
    #[tokio::test(flavor = "multi_thread")]
    async fn boot_reconcile_keeps_rename_residue_while_the_old_classes_exist() {
        let db = Db::open_in_memory().unwrap();
        let (_pid, td) = healthy_project_with_rename_residue(&db, None);

        let (url, _server) = spawn_fake_weaviate_schema(vec![
            "Acme_CodeModule".to_string(),
            "OldName_CodeFunction".to_string(),
        ]);
        let report = reconcile_half_renamed_bindings_at_boot(&db, &url).await;

        assert!(!report.probe_failed);
        assert_eq!(report.rename_residues_settled, 0);
        assert!(ledger(&td).contains("codegraph_rename_split_pending"));
    }

    /// ACT + LEAVE-ALONE (pure): an old prefix counts only while it differs
    /// from the bound one and still has classes.
    #[test]
    fn old_prefix_claim_stands_only_for_other_surviving_classes() {
        let classes: HashSet<String> = ["acme_codemodule", "oldname_codemodule"]
            .iter()
            .map(|c| c.to_string())
            .collect();
        assert!(old_prefix_still_holds_classes(Some("OldName"), "Acme", &classes));
        assert!(!old_prefix_still_holds_classes(Some("Gone"), "Acme", &classes));
        assert!(!old_prefix_still_holds_classes(Some("ACME"), "Acme", &classes));
        assert!(!old_prefix_still_holds_classes(None, "Acme", &classes));
    }

    /// LEAVE-ALONE (end-to-end): the same healthy binding, but the
    /// project-root `.env` still names another `KG_COLLECTION` — the entry's
    /// stale-line claim is live, so the entry (and its remediation) stays.
    #[tokio::test(flavor = "multi_thread")]
    async fn boot_reconcile_keeps_rename_residue_naming_a_live_stale_dotenv_line() {
        let db = Db::open_in_memory().unwrap();
        let (_pid, td) =
            healthy_project_with_rename_residue(&db, Some("KG_COLLECTION=OldName_KnowledgeGraph\n"));

        let (url, _server) = spawn_fake_weaviate_schema(vec!["Acme_CodeModule".to_string()]);
        let report = reconcile_half_renamed_bindings_at_boot(&db, &url).await;

        assert!(!report.probe_failed);
        assert_eq!(report.rename_residues_settled, 0);
        assert!(
            ledger(&td).contains("codegraph_rename_split_pending"),
            "a residue that still names a live stale line must be kept: {}",
            ledger(&td)
        );
    }

    /// LEAVE-ALONE: the restoration candidate is owned by ANOTHER project →
    /// no write end-to-end (cross-tenant steal guard through the real DB
    /// ownership lookup).
    #[tokio::test(flavor = "multi_thread")]
    async fn boot_reconcile_never_steals_another_projects_prefix() {
        let db = Db::open_in_memory().unwrap();
        let victim = uuid::Uuid::new_v4().to_string();
        let phantom = uuid::Uuid::new_v4().to_string();
        let td_v = tempfile::TempDir::new().unwrap();
        let td_p = tempfile::TempDir::new().unwrap();
        db.insert_project(
            &victim,
            "HouseOfFire",
            &td_v.path().to_string_lossy(),
            ProjectHost::Base,
            "houseoffire",
        )
        .unwrap();
        db.set_project_codegraph_binding(
            &victim,
            "HouseOfFire",
            None,
            None,
            None,
            None,
            true,
            &serde_json::Value::Null,
        )
        .unwrap();
        db.insert_project(
            &phantom,
            "HouseOfFlirt",
            &td_p.path().to_string_lossy(),
            ProjectHost::Base,
            "houseofflirt",
        )
        .unwrap();
        db.set_project_codegraph_binding(
            &phantom,
            "HouseOfFlirt",
            None,
            None,
            None,
            None,
            true,
            &serde_json::Value::Null,
        )
        .unwrap();
        // KG stem of the PHANTOM project points at the victim's prefix.
        db.set_project_kg_binding(
            &phantom,
            "primary",
            "HouseOfFire_KnowledgeGraph",
            None,
            None,
            None,
            &serde_json::Value::Null,
        )
        .unwrap();

        let (url, _server) = spawn_fake_weaviate_schema(vec!["HouseOfFire_CodeModule".to_string()]);
        let report = reconcile_half_renamed_bindings_at_boot(&db, &url).await;

        assert_eq!(report.bindings_repaired, 0, "steal must be rejected");
        let after = db.get_project_codegraph_binding(&phantom).unwrap().unwrap();
        assert_eq!(after.collection_prefix, "HouseOfFlirt");
        let victim_after = db.get_project_codegraph_binding(&victim).unwrap().unwrap();
        assert_eq!(victim_after.collection_prefix, "HouseOfFire");
    }

    /// ACT: the v0.2.49 access-row phantom is rewritten back to the
    /// binding-backed name; unrelated rows stay untouched.
    #[tokio::test(flavor = "multi_thread")]
    async fn boot_reconcile_restores_phantom_access_rows() {
        let db = Db::open_in_memory().unwrap();
        let pid = uuid::Uuid::new_v4().to_string();
        let td = tempfile::TempDir::new().unwrap();
        // Display name "Beta" → sanitize → "Beta"; the v0.2.49 rename
        // rewrite pointed the access row at Beta_KnowledgeGraph while the
        // binding (immutable) stayed on Acme_KnowledgeGraph.
        db.insert_project(
            &pid,
            "Beta",
            &td.path().to_string_lossy(),
            ProjectHost::Base,
            "beta",
        )
        .unwrap();
        db.set_project_kg_binding(
            &pid,
            "primary",
            "Acme_KnowledgeGraph",
            None,
            None,
            None,
            &serde_json::Value::Null,
        )
        .unwrap();
        db.kg_set_access(&pid, "Beta_KnowledgeGraph", "write")
            .unwrap();
        // Unrelated row (shared) must survive untouched.
        db.kg_set_access(&pid, "VibeCodedOrchestrator_KnowledgeGraph", "write")
            .unwrap();

        let (url, _server) = spawn_fake_weaviate_schema(vec![
            "Acme_KnowledgeGraph".to_string(),
            "VibeCodedOrchestrator_KnowledgeGraph".to_string(),
        ]);
        let report = reconcile_half_renamed_bindings_at_boot(&db, &url).await;

        assert_eq!(report.access_rows_restored, 1);
        assert_eq!(
            db.kg_get_access(&pid, "Beta_KnowledgeGraph").unwrap(),
            None,
            "phantom row must be gone"
        );
        assert_eq!(
            db.kg_get_access(&pid, "Acme_KnowledgeGraph")
                .unwrap()
                .as_deref(),
            Some("write"),
            "row rewritten back to the binding-backed name, level preserved"
        );
        assert_eq!(
            db.kg_get_access(&pid, "VibeCodedOrchestrator_KnowledgeGraph")
                .unwrap()
                .as_deref(),
            Some("write"),
            "unrelated shared row untouched"
        );
    }

    /// LEAVE-ALONE: when the name-derived class actually EXISTS on Weaviate
    /// it is not a phantom — the access row must stay where it is.
    #[tokio::test(flavor = "multi_thread")]
    async fn boot_reconcile_leaves_existing_named_access_rows_alone() {
        let db = Db::open_in_memory().unwrap();
        let pid = uuid::Uuid::new_v4().to_string();
        let td = tempfile::TempDir::new().unwrap();
        db.insert_project(
            &pid,
            "Beta",
            &td.path().to_string_lossy(),
            ProjectHost::Base,
            "beta",
        )
        .unwrap();
        db.set_project_kg_binding(
            &pid,
            "primary",
            "Acme_KnowledgeGraph",
            None,
            None,
            None,
            &serde_json::Value::Null,
        )
        .unwrap();
        db.kg_set_access(&pid, "Beta_KnowledgeGraph", "read")
            .unwrap();

        // BOTH classes exist → the Beta row is legitimate data, not a
        // phantom (the user may genuinely use that collection).
        let (url, _server) = spawn_fake_weaviate_schema(vec![
            "Acme_KnowledgeGraph".to_string(),
            "Beta_KnowledgeGraph".to_string(),
        ]);
        let report = reconcile_half_renamed_bindings_at_boot(&db, &url).await;

        assert_eq!(report.access_rows_restored, 0);
        assert_eq!(
            db.kg_get_access(&pid, "Beta_KnowledgeGraph")
                .unwrap()
                .as_deref(),
            Some("read"),
            "an existing-on-Weaviate name is not a phantom — leave it alone"
        );
    }
}
