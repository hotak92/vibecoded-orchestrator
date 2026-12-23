# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The ONE home for "which local models does this machine need" (v0.2.100 AD-6).

Owner rule (2026-09-29): pull ONLY the models VCO actually uses —

* **KG** — its active text embedder (``qwen3-embedding:0.6b`` /
  ``snowflake-arctic-embed2:latest``; OpenAI = no local model), PLUS the
  second KG embedder ONLY when the user opted into dual embeddings;
* **code graph** — exactly ONE embedder, never dual: CodeSage runs in the
  code_embed service (NO local model); otherwise jina or qwen3 (shared with
  the KG);
* **text generation** — the ONE model of the host's capability tier (no
  lower rungs);
* nothing else.

Before v0.2.100 the pull list had four homes (``EMBEDDING_CONFIGS``' static
lists, ``gpu_profile.apply_tier_overrides`` appending, ``install.py``'s
``_build_local_model_pull_list`` and the embedding service's write set), so a
replayed ``cpu`` profile pulled jina while qwen3 served code, and nothing
pulled arctic when the dual opt-in was switched on (L1-F11/F12).

:func:`plan` is PURE. :func:`plan_from_machine` reads the recorded install
profile plus the launcher.db dual-flag cascade (read-only) and is what both
``install.py`` (step 7) and the launcher's dual-flag toggle
(``python -m vco_lib.embedding_pull_plan ensure --json``) run, so the two can
never disagree.

The secondary-KG-embedder rule (:func:`kg_secondary_models`) is also what
``embedding_service.configured_text_models`` fans out to, so "pulled" and
"written" are the same set by construction.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence

from vco_lib.containers import runtime_command_hint

TEXT_QWEN3 = "qwen3-embedding:0.6b"
TEXT_ARCTIC = "snowflake-arctic-embed2:latest"
CODE_JINA = "unclemusclez/jina-embeddings-v2-base-code:latest"
CODE_CODESAGE = "codesage-large-v2"

#: ACTIVE_EMBEDDING profile name → the Ollama model it uses (None = not Ollama).
_KG_PROFILE_MODEL: Mapping[str, Optional[str]] = {
    "qwen3": TEXT_QWEN3,
    "arctic": TEXT_ARCTIC,
    "openai": None,
}

#: Where install.py records the profile this machine was installed with.
RECORD_REL = Path(".claude") / "state" / "local_models_profile.json"
#: The record's name before v0.2.111 (P7, D8): :func:`read_record` reads it
#: when the new file does not exist yet — the one-release read fallback,
#: deleted in v0.2.112. Nothing writes it any more.
LEGACY_RECORD_REL = Path(".claude") / "state" / "ollama_pull_profile.json"

CODE_EMBED_UNAVAILABLE_CID = "code_embed_backend_unavailable"
#: The same outage for a code_embed VCO does not run (an adopted service, or a
#: container another compose project created): VCO's session-start ensure
#: does not touch it, so a human must (W3R-04 (c) / W4R-06).
CODE_EMBED_ADOPTED_UNAVAILABLE_CID = "code_embed_adopted_backend_unavailable"


@dataclass(frozen=True)
class PullPlan:
    """The exact local model set, split by consequence of a failed pull.

    ``embedding`` are every local embedding model; of them only the
    knowledge graph's (:attr:`kg_embedding`) are load-bearing — a failed pull
    aborts the install — while a failed CODE-graph embedder
    (``code_embedding``) is recorded and the run continues (W3R-09).
    ``inference`` models are the text-generation tier. ``code_backend_unavailable``
    is set when the configured code backend (CodeSage via code_embed) was
    probed and is down — reported, never silently replaced;
    ``code_backend_detail`` says why and ``code_backend_vco_managed`` whether
    VCO runs that container (it picks the row's class, W4R-06).
    """

    embedding: tuple[str, ...]
    inference: tuple[str, ...]
    rationale: tuple[str, ...] = ()
    code_backend_unavailable: bool = False
    code_embedding: tuple[str, ...] = ()
    code_backend_detail: str = ""
    code_backend_vco_managed: bool = True

    @property
    def kg_embedding(self) -> tuple[str, ...]:
        """The knowledge graph's embedders — the load-bearing pulls."""
        return tuple(m for m in self.embedding if m not in self.code_embedding)

    @property
    def models(self) -> tuple[str, ...]:
        return _dedup((*self.embedding, *self.inference))

    def to_json(self) -> dict[str, Any]:
        out = asdict(self)
        out["models"] = list(self.models)
        return out


@dataclass(frozen=True)
class KgSelection:
    """One KG embedding choice: the active embedder + the two dual opt-ins."""

    active: str
    write_all: bool = False
    arctic_secondary: bool = False
    origin: str = "install"


class PlanUnavailable(RuntimeError):
    """No recorded install profile and no launcher.db to derive one from."""


def _dedup(items: Iterable[Optional[str]]) -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    for m in items:
        if m and m not in seen:
            seen.add(m)
            out.append(m)
    return tuple(out)


def _is_openai(model: str) -> bool:
    low = model.lower()
    return "openai" in low or low.startswith("text-embedding-")


def kg_model_for(active: str) -> Optional[str]:
    """Local model for a KG active embedder given as a profile name
    (``qwen3``/``arctic``/``openai``) or a model id; None when it is not one."""
    if active in _KG_PROFILE_MODEL:
        return _KG_PROFILE_MODEL[active]
    return None if (not active or _is_openai(active)) else active


def kg_secondary_models(
    active_model: str, *, write_all: bool, arctic_secondary: bool
) -> tuple[str, ...]:
    """The Ollama-served SECONDARY KG embedders the dual opt-in writes.

    The rule ``embedding_service.configured_text_models`` fans out to (it
    calls this): nothing without ``DUAL_EMBEDDING_WRITE_ALL_SLOTS``; with it,
    qwen3 unless qwen3 is already active, plus arctic when
    ``DUAL_EMBEDDING_ARCTIC_SECONDARY`` is also on and arctic is not active.
    (The OpenAI secondary needs no local model and stays in the service.)
    """
    if not write_all:
        return ()
    out: list[str] = []
    if active_model != TEXT_QWEN3:
        out.append(TEXT_QWEN3)
    if arctic_secondary and "arctic" not in active_model.lower():
        out.append(TEXT_ARCTIC)
    return tuple(out)


def plan(
    *,
    kg_active: str,
    dual_write_all: bool,
    dual_arctic_secondary: bool,
    code_backend: str,
    code_model: str,
    capability_tier: Sequence[str],
    profile_override: Optional[Sequence[str]],
    code_embed_reachable: Optional[bool] = None,
    local_summary_model: bool = True,
) -> PullPlan:
    """Pure: the exact model set for one KG choice + the machine's code/tier.

    ``local_summary_model=False`` (the user's opt-out,
    :mod:`vco_lib.local_summary_model`) drops the text-generation model:
    nothing in VCO then pulls it. Embedding models are never affected.

    ``capability_tier`` is the host's text-generation ladder (install.py's
    ``_inference_models_for_capability``); ``profile_override`` is a profile's
    explicit inference cap (``low_resource``), which wins over the tier.
    ``code_embed_reachable=False`` flags a down CodeSage backend — it never
    adds a local code model in its place.
    """
    why: list[str] = []
    kg = kg_model_for(kg_active)
    why.append(f"KG active embedder: {kg or 'none (OpenAI)'}")
    active_id = kg or kg_active
    secondaries = kg_secondary_models(
        active_id, write_all=dual_write_all, arctic_secondary=dual_arctic_secondary
    )
    if secondaries:
        why.append("dual embeddings opted in: + " + ", ".join(secondaries))
    code: Optional[str] = None
    unavailable = False
    if code_backend == "openai" or _is_openai(code_model):
        why.append("code embedder: OpenAI (no local model)")
    elif code_model == CODE_CODESAGE:
        why.append("code embedder: CodeSage via the code_embed service (no local model)")
        if code_embed_reachable is False:
            unavailable = True
            why.append("code_embed service unreachable — reported, no substitute embedder")
    else:
        code = code_model
        why.append(f"code embedder: {code_model}")
    # Owner 2026-09-29: text generation pulls ONLY the single model the tier
    # uses — never the lower rungs. The ladder's first entry is that model (a
    # multi-rung tier recorded by an older run collapses to it here, the ONE
    # home of the rule); an absent lower rung at runtime degrades to the next
    # summary backend (summary_backends.ollama_available), never a pull.
    inference = (tuple(profile_override) if profile_override else tuple(capability_tier))[:1]
    if not local_summary_model:
        why.append("text generation: none (local summary model turned off"
                   + (f"; {inference[0]} not pulled)" if inference else ")"))
        inference = ()
    else:
        why.append(
            ("text generation (profile cap): " if profile_override else "text generation tier: ")
            + (", ".join(inference) or "none")
        )
    kg_models = _dedup((kg, *secondaries))
    return PullPlan(
        embedding=_dedup((*kg_models, code)),
        inference=_dedup(inference),
        rationale=tuple(why),
        code_backend_unavailable=unavailable,
        # A code model that is ALSO a KG embedder stays load-bearing.
        code_embedding=_dedup((code,)) if code and code not in kg_models else (),
    )


def merge(plans: Sequence[PullPlan]) -> PullPlan:
    """Union of several plans (one per KG selection), order-preserving."""
    return PullPlan(
        embedding=_dedup(m for p in plans for m in p.embedding),
        inference=_dedup(m for p in plans for m in p.inference),
        rationale=_dedup(r for p in plans for r in p.rationale),
        code_backend_unavailable=any(p.code_backend_unavailable for p in plans),
        code_embedding=_merged_code_embedding(plans),
    )


def _merged_code_embedding(plans: Sequence[PullPlan]) -> tuple[str, ...]:
    """Code-only models of the union: a model any plan uses as a KG embedder
    is load-bearing for the whole machine."""
    kg = {m for p in plans for m in p.kg_embedding}
    return _dedup(m for p in plans for m in p.code_embedding if m not in kg)


# ── the recorded profile ────────────────────────────────────────────────────


#: The native local model server runtime keys of the record (v0.2.111 PN-3,
#: plan §6 "Placement"), written by install step [2c]
#: (:mod:`vco_lib.local_model_server.native`) through :func:`record_runtime`:
#: ``backend`` (``native``), ``release`` (the llama.cpp tag), ``asset`` and
#: ``sha256`` (the placed server archive), ``gpu`` (``cuda`` | ``hip`` |
#: ``vulkan`` | ``metal`` | ``cpu``) and ``exe`` (the placed ``llama-server``).
#: Step 7's :func:`record_profile` keeps them.
RUNTIME_KEYS = ("backend", "release", "asset", "sha256", "gpu", "exe")


def _write_record(root: Path, rec: Mapping[str, Any]) -> None:
    path = Path(root) / RECORD_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    from vco_lib.atomic import atomic_write_text

    atomic_write_text(path, json.dumps(dict(rec), indent=2) + "\n")


def record_profile(root: Path, embed_config: Mapping[str, Any],
                   capability_tier: Sequence[str]) -> dict[str, Any]:
    """Persist the install profile the plan derives from (install step 7).
    The runtime keys step [2c] recorded (:data:`RUNTIME_KEYS`) are kept."""
    rec: dict[str, Any] = {
        "text_model": embed_config.get("text_model"),
        "code_backend": embed_config.get("code_backend"),
        "code_model": embed_config.get("code_model"),
        "capability_tier": list(capability_tier),
        "profile_override": list(embed_config.get("inference_models_override") or []),
    }
    prior = _read_new_record(root)
    rec.update({k: prior[k] for k in RUNTIME_KEYS if k in prior})
    _write_record(root, rec)
    return rec


def record_runtime(root: Path, runtime: Mapping[str, Any]) -> dict[str, Any]:
    """Merge the native runtime keys (:data:`RUNTIME_KEYS`, nothing else) into
    the recorded profile, keeping every other key (install step [2c])."""
    unknown = set(runtime) - set(RUNTIME_KEYS)
    if unknown:
        raise ValueError(f"not runtime keys of the profile record: {sorted(unknown)}")
    rec = _read_new_record(root)
    rec.update(runtime)
    _write_record(root, rec)
    return rec


def _read_new_record(root: Path) -> dict[str, Any]:
    """The current record file (never the legacy one), ``{}`` when absent or
    unreadable — the merge base of the two writers above."""
    try:
        rec = json.loads((Path(root) / RECORD_REL).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return rec if isinstance(rec, dict) else {}


def read_record(root: Path) -> Optional[dict[str, Any]]:
    """The recorded install profile: :data:`RECORD_REL`, else — only while
    that file does not exist — the pre-v0.2.111 :data:`LEGACY_RECORD_REL`
    (one-release fallback, deleted in v0.2.112). An unreadable new file is
    ``None``, never a silent fall back to the older record."""
    path = Path(root) / RECORD_REL
    if not path.exists():
        path = Path(root) / LEGACY_RECORD_REL
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec, dict) else None


def recorded_code_model(roots: Optional[Sequence] = None) -> Optional[str]:
    """The code model of the profile install recorded (and pulled), or
    None — the ONE reader of that answer. v0.2.103 R43 N2 moved the loop
    here from ``vco_lib.code_embed_model`` (whose shim keeps the
    resolver-side name): this module is a stdlib-only leaf, so install.py
    can read the SAME answer before the venv exists. The root ladder is
    the same one ``vco_lib.summary_model`` resolves (``VCT_INSTALL_ROOT``,
    then the checkout this ``vco_lib`` is imported from)."""
    from vco_lib.summary_model import _orchestrator_roots

    for root in (roots if roots is not None else list(_orchestrator_roots())):
        rec = read_record(Path(root))
        model = rec.get("code_model") if isinstance(rec, dict) else None
        if isinstance(model, str) and model.strip():
            return model.strip()
    return None


# ── launcher.db (read-only) ─────────────────────────────────────────────────


def machine_kg_selections(launcher_db: Path) -> tuple[Optional[KgSelection], list[KgSelection]]:
    """``(machine_default, per_project)`` KG selections from launcher.db.

    Read-only, through config_projection's cascades (the ones the env
    projection and the hub use). Raises ``sqlite3.Error``/``OSError`` when the
    DB cannot be read — the caller decides what "unknown" means.
    """
    from vco_lib import config_projection as cp

    conn = cp._open_db_read_only(Path(launcher_db))
    try:
        default_active = cp._global_active_embedding(conn)
        default = KgSelection(
            active=default_active,
            write_all=cp._global_dual_flag(conn, cp.APP_STATE_KEY_DUAL_WRITE_DEFAULT),
            arctic_secondary=cp._global_dual_flag(conn, cp.APP_STATE_KEY_DUAL_ARCTIC_DEFAULT),
            origin="machine default",
        ) if default_active else None
        projects: list[KgSelection] = []
        for row in conn.execute("SELECT id, name FROM projects ORDER BY name").fetchall():
            write_all, _rl, arctic = cp._resolve_dual_flags_cascade(conn, row["id"])
            projects.append(KgSelection(
                active=cp._resolve_active_embedding_cascade(conn),
                write_all=write_all, arctic_secondary=arctic,
                origin=f"project {row['name']}",
            ))
        return default, projects
    finally:
        conn.close()


def plan_from_machine(
    root: Path,
    launcher_db: Optional[Path] = None,
    *,
    code_embed_reachable: Optional[bool] = None,
    local_summary_model: Optional[bool] = None,
) -> PullPlan:
    """The machine's plan: recorded profile × every KG selection in launcher.db.

    ``local_summary_model`` ``None`` (production) reads the user's switch
    (:func:`vco_lib.local_summary_model.resolve`: ``VCT_LOCAL_SUMMARY_MODEL``,
    else this launcher.db's Preferences toggle, else ON) — the ONE place every
    pull path (install, update, the launcher's ensure, the deferral retry)
    takes it from.

    Without launcher.db (a fresh install before the launcher's first boot)
    nobody can have opted into dual embeddings, so the recorded profile alone
    decides. Without a record (an install older than 0.2.100) the code model
    and machine default come from launcher.db and the inference tier is left
    to the next install run (stated in the rationale, never guessed).
    """
    rec = read_record(root) or {}
    notes: list[str] = []
    if launcher_db is None:
        from vco_lib.paths import launcher_db_path

        launcher_db = launcher_db_path()
    if local_summary_model is None:
        from vco_lib.local_summary_model import resolve as _local_summary_setting

        local_summary_model = _local_summary_setting(db_path=Path(launcher_db)).enabled
    default: Optional[KgSelection] = None
    projects: list[KgSelection] = []
    db_ok = False
    if Path(launcher_db).is_file():
        try:
            default, projects = machine_kg_selections(Path(launcher_db))
            db_ok = True
        except (sqlite3.Error, OSError) as exc:
            notes.append(f"launcher.db unreadable ({exc}); dual opt-ins taken as off")
    if not rec and not db_ok:
        raise PlanUnavailable(
            f"no recorded install profile at {Path(root) / RECORD_REL} and no readable "
            f"launcher.db at {launcher_db} — run install.py first"
        )
    code_model = str(rec.get("code_model") or "")
    code_backend = str(rec.get("code_backend") or "")
    if not code_model and db_ok:
        code_model, code_backend = _db_default_code_model(Path(launcher_db))
    if not rec:
        notes.append("no recorded install profile: text-generation tier left to the next install run")
    selections: list[KgSelection] = []
    if default is not None:
        selections.append(default)
    elif rec.get("text_model"):
        selections.append(KgSelection(active=str(rec["text_model"]), origin="install profile"))
    selections.extend(projects)
    plans = [
        plan(
            kg_active=s.active,
            dual_write_all=s.write_all,
            dual_arctic_secondary=s.arctic_secondary,
            code_backend=code_backend,
            code_model=code_model,
            capability_tier=rec.get("capability_tier") or (),
            profile_override=rec.get("profile_override") or None,
            code_embed_reachable=code_embed_reachable,
            local_summary_model=local_summary_model,
        )
        for s in selections
    ]
    merged = merge(plans)
    return replace(merged, rationale=_dedup((*notes, *merged.rationale)))


def _db_default_code_model(launcher_db: Path) -> tuple[str, str]:
    from vco_lib import config_projection as cp

    conn = cp._open_db_read_only(launcher_db)
    try:
        model = cp._fetch_app_state_str(conn, "default_code_embedding") or ""
    finally:
        conn.close()
    backend = "gpu" if model == CODE_CODESAGE else ("openai" if _is_openai(model) else "ollama")
    return model, backend


#: Sentinel: :func:`plan_for_install` reads the code_embed row itself.
_ROW_FROM_DB: Any = object()


def _code_embed_row(launcher_db: Optional[Path]) -> Any:
    """The machine's ``code_embed`` ``service_endpoints`` row, or ``None``
    (no DB / no row / unreadable — read as VCO's default, a managed service)."""
    from vco_lib import service_endpoints

    try:
        return service_endpoints.load_rows(launcher_db).get("code_embed")
    except Exception:  # noqa: BLE001 — an unreadable registry is "no row"
        return None


def plan_for_install(
    root: Path,
    embed_config: Mapping[str, Any],
    *,
    capability_tier: Sequence[str],
    code_embed_url: Optional[str] = None,
    launcher_db: Optional[Path] = None,
    runtime: str = "",
    code_embed_row: Any = _ROW_FROM_DB,
) -> PullPlan:
    """install.py step 7: record this run's profile, then derive the machine
    plan exactly as the launcher toggle does. Applied to the FINAL config —
    after tier overrides and on a replayed ``embedding_mode`` alike. A
    CodeSage config probes the code_embed service (bounded) so an outage is
    reported instead of being papered over with another embedder — and a
    service still LOADING its model (a running container, or a port that
    accepts but has not answered yet) is not an outage (W3R-04), for as long
    as the container is young enough to be loading (W4R-06). Whether VCO runs
    that container (``code_embed_row`` — default: the ``service_endpoints``
    row read from ``launcher_db`` — plus the container's own labels) decides
    which row an outage becomes."""
    record_profile(root, embed_config, capability_tier)
    reachable: Optional[bool] = None
    detail = ""
    managed = True
    if embed_config.get("code_model") == CODE_CODESAGE:
        from vco_lib import local_models_ops as _op

        if code_embed_row is _ROW_FROM_DB:
            code_embed_row = _code_embed_row(launcher_db)
        state, detail = _op.code_embed_verdict(
            code_embed_url, container=lambda: _op.service_container_run(
                root, runtime, "code_embed", code_embed_row))
        if state == _op.CODE_EMBED_WARMING:
            print(f"    - code_embed is loading its model ({detail}) — warming, not down; "
                  "nothing to do")
        reachable = None if state is None else state != _op.CODE_EMBED_DOWN
        if reachable is False:
            managed = _op.service_container(root, runtime, "code_embed", code_embed_row)[0] \
                != _op.NOT_OWNED
    pp = plan_from_machine(root, launcher_db, code_embed_reachable=reachable)
    return replace(pp, code_backend_detail=detail, code_backend_vco_managed=managed)


# ── the one code_embed-unavailable deferral ────────────────────────────────


def code_embed_unavailable_entry(detail: str, *, vco_managed: bool = True) -> Any:
    """The code_embed outage row — written by install step 7 only, for a
    code_embed that is DOWN (never for one still loading its model, and never
    from the embedding service's construction — W3R-04).

    Two rows, one per disposition (W3R-04 (c) / W4R-06):

    * VCO runs the container → ``code_embed_backend_unavailable``,
      ``auto_retryable``: the session-start ensure hook starts it, and the
      ``code_embed_backend`` retry handler clears the row once it answers;
    * an adopted / foreign code_embed → ``code_embed_adopted_backend_unavailable``,
      ``action_required``: VCO does not start what it does not run.
    """
    from vco_lib.deferral_report import DeferralEntry

    why = (
        "The code graph is configured for CodeSage in the code_embed service. VCO "
        "does not switch the code graph to another embedder behind your back — one "
        "code graph keeps exactly one embedder. The knowledge graph is unaffected."
    )
    if vco_managed:
        return DeferralEntry(
            condition_id=CODE_EMBED_UNAVAILABLE_CID,
            title="Code-embedding backend (code_embed service) unavailable",
            detected=detail,
            why_deferred=why,
            command_to_apply=(
                "Nothing to do if it comes back: the next session start starts VCO's "
                "code_embed container and VCO clears this entry once the service answers. "
                f"To start it now: `{runtime_command_hint('start vco_code_embed')}`, or "
                "re-run `python install.py --update`."
            ),
            severity="warning",
        )
    return DeferralEntry(
        condition_id=CODE_EMBED_ADOPTED_UNAVAILABLE_CID,
        title="Code-embedding backend (an adopted code_embed) unavailable",
        detected=detail,
        why_deferred=why + " VCO does not run this code_embed, so it does not start it.",
        command_to_apply=(
            "Start the code_embed service you configured (its container or host), then "
            "re-run `python install.py --update`."
        ),
        severity="warning",
    )


# ── CLI ─────────────────────────────────────────────────────────────────────


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m vco_lib.embedding_pull_plan",
        description="Show or ensure the exact local model set this machine uses.",
    )
    ap.add_argument("verb", choices=("show", "ensure"))
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--root", type=Path, default=None, help="install root")
    ap.add_argument("--launcher-db", type=Path, default=None)
    ap.add_argument("--wait-s", type=float, default=30.0,
                    help="ensure: bounded wait for the local model server to answer")
    args = ap.parse_args(argv)
    root = args.root or _repo_root()
    try:
        pp = plan_from_machine(root, args.launcher_db)
    except PlanUnavailable as exc:
        return _emit(args.json, {"ok": False, "error": str(exc)}, str(exc), 1)
    if args.verb == "show":
        return _emit(args.json, {"ok": True, "plan": pp.to_json()},
                     "\n".join([*pp.models, "", *pp.rationale]), 0)
    from vco_lib import local_models_ops

    out = local_models_ops.ensure_for_machine(pp, root, launcher_db=args.launcher_db,
                                         wait_s=args.wait_s, quiet=args.json)
    out["plan"] = pp.to_json()
    return _emit(args.json, out, out.get("error") or "ok", 0 if out["ok"] else 1)


def _emit(as_json: bool, payload: dict[str, Any], text: str, rc: int) -> int:
    if as_json:
        print(json.dumps(payload))
    else:
        print(text, file=sys.stderr if rc else sys.stdout)
    return rc


__all__ = [
    "CODE_EMBED_ADOPTED_UNAVAILABLE_CID", "CODE_EMBED_UNAVAILABLE_CID",
    "KgSelection", "PlanUnavailable", "PullPlan", "code_embed_unavailable_entry",
    "kg_model_for", "kg_secondary_models", "machine_kg_selections", "merge", "plan",
    "plan_for_install", "plan_from_machine", "read_record", "record_profile", "record_runtime",
]

if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
