#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""
Summary-degradation health: pending-set scan, once-per-event degradation
notice, backfill, and the recheck command (v0.2.96 WP-7, register issues
13 + 14).

The stopping half of quota exhaustion shipped in v0.2.92 WP-Q
(``summary_backends``' circuit breaker). This module is the THREE halves
that were missing:

1. NOTICE. When a summary tier's breaker opens on a ``quota``
   (token/budget exhaustion) or ``trust`` (headless CLI refused: workspace
   not trusted) failure, the trip seam in ``summary_backends`` spawns
   ``python -m vco_lib.summary_health note-degradation`` detached, which
   emits ONE ledger entry (``kg_summaries_degraded``) — ONLY when the
   PREFERRED tier is the one that cannot serve (it tripped, or its breaker
   is open too; v0.2.112: a fallback tripping while the preferred tier is
   usable is a log line, no entry) — stating: summaries
   are generating on a fallback tier (or not at all), exactly WHICH rows
   are pending (always measured against the preferred tier), and that the
   retry happens on the 5 h cooldown or via the
   recheck command. ONE entry per event, not per attempt: the ledger's
   add-entry is last-write-wins per condition_id, so re-notify replaces
   rather than stacks.

2. KNOW-WHAT-IS-MISSING, by SCANNING not by a second ledger. Sidecars
   already record the backend that generated each summary, so the pending
   set is derivable: a KG node whose sidecar entry names a backend other
   than the preferred tier WITH a current content hash (a hash-drifted
   row is not pending — the ordinary run's hash gate regenerates it), a
   KG node with no summary at all, and a code entity whose sidecar entry
   names a non-preferred backend (row-hash currency is NOT checked here:
   it lives in Weaviate; the code leg regenerates every non-preferred
   entry and the generator's own staleness rules absorb any drift).

3. EXIT. ``summary-recheck`` clears the breaker latch (``persisted=True``
   — the cross-process file), re-derives the pending set, and
   regenerates EXACTLY it through the now-preferred tier, then resolves
   the ledger entry when the post-scan finds nothing pending. Backend
   selection re-runs inside each generator child (one process per node,
   latch cleared); this module never calls the LLM itself. Idempotent: a
   re-run finds an empty pending set and only re-checks.

``other``-storm demotions (v0.2.96: N consecutive unclassified failures)
do NOT emit the notice — an unknown failure is not known to be token
exhaustion, and the breaker log line already names it.

Sidecar shapes (read-only here; the generators own the writes):
  KG   ``<root>/knowledge/.node_formats.json`` — keyed by rel path,
       entry ``{title, description, summary, generated_at,
       content_hash, backend}`` where ``content_hash`` is
       sha256(full file text)[:16].
  code ``<root>/.claude/.code_formats.json`` — keyed
       ``file_path::full_name``, entry carries ``backend`` +
       ``content_hash`` taken from the Weaviate row.
  An entry whose text is deliberately absent (source too short, or no shorter
  answer) says so in ``omitted`` and is never pending
  (``vco_lib.summary_length``).
  Both also carry ``model`` since v0.2.112 (additive: older entries lack
  it and stay current — the pending scan reads backend and hash only).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from vco_lib.console_text import subprocess_text_kwargs as _text_kwargs

if __package__ in (None, ""):  # direct-script execution fallback
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    __package__ = "vco_lib"  # type: ignore[assignment]

from vco_lib import deferral_emit, python_exe
from vco_lib.deferral_report import DeferralEntry
from vco_lib.node_formats_keys import canonicalize_keys, sidecar_key
from vco_lib.summary_length import MIN_NOTE_CHARS, shows_own_text

#: The ONE condition id this module emits / resolves. Declared in
#: ``vco_lib/deferral_conditions.toml`` (class action_required,
#: paired-resolution) — the completeness test source-scans this constant.
CONDITION_ID = "kg_summaries_degraded"

#: The ladder's top tier — what "regenerated" means for the recheck. It is
#: the first rung ``select_backend`` tries with the latch cleared.
PREFERRED_TIER = "cli"

#: How a model id's family token is written in a display name — the vendors'
#: own spelling (``DeepSeek``, not ``Deepseek``). Presentation only.
_FAMILY_LABELS = {
    "claude": "Claude", "deepseek": "DeepSeek", "glm": "GLM", "qwen": "Qwen",
    "k3.1": "Kimi K3.1",
}

#: Prefix of the ONE summary line ``summary-recheck`` prints. MUST MATCH
#: ``launcher/src-tauri/src/commands/kg_summary.rs`` — ``RECHECK_LINE_PREFIX``
#: and ``parse_recheck_summary_line``, which splits on the separators
#: :func:`format_recheck_summary_line` writes.
RECHECK_LINE_PREFIX = "[summary-health] recheck:"

#: The optional trailing segment, and the substring the Rust parser tests for
#: (``rest.contains("code leg SKIPPED")``) before splitting the counts off at
#: ``"; code leg"``. Kept as a constant so the parity test compares values,
#: not prose.
RECHECK_CODE_LEG_SKIPPED = "; code leg SKIPPED (unresolved project name)"

_ORCHESTRATOR_ROOT = Path(__file__).resolve().parent.parent
_TEMPLATES_SCRIPTS = _ORCHESTRATOR_ROOT / "templates" / "scripts"
if str(_TEMPLATES_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_TEMPLATES_SCRIPTS))
# Path-imported template script (runtime sys.path insert three lines
# above; pyright cannot follow a dynamic insert — sanctioned single-line
# ignore per pyrightconfig.json's own contract).
import summary_backends as _sb  # noqa: E402  # pyright: ignore[reportMissingImports]

KG_SIDECAR_RELPATH = Path("knowledge") / ".node_formats.json"
CODE_SIDECAR_RELPATH = Path(".claude") / ".code_formats.json"

_log = print


def _kg_content_hash(text: str) -> str:
    """sha256(full text)[:16] — the KG sidecar's own hash scheme.

    MIRROR of ``generate-kg-summary.py::content_hash`` (cross-language
    rule tier C): the generator is a stdlib-only template script that
    cannot import vco_lib, and this module must not depend on loading it
    by path just for one hash line. Pinned by
    ``tests/test_v0296_summary_quota_breaker.py`` against the real
    function — if either side changes, the pin fails.
    """
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


# ──────────────────────────────────────────────────────────────────────
# Pending-set scan
# ──────────────────────────────────────────────────────────────────────
@dataclass
class PendingSet:
    """Exactly what a recheck regenerates. Lists are sorted rel paths /
    entry keys, so scans are deterministic and comparable."""

    #: KG nodes whose sidecar names a non-preferred backend AND whose
    #: content hash is CURRENT — the frozen rows ordinary runs skip.
    kg_stale: list = field(default_factory=list)
    #: KG nodes with no usable summary entry at all (archived, empty and very
    #: short ones have none by design and are not listed).
    kg_missing: list = field(default_factory=list)
    #: Code sidecar entry keys naming a non-preferred backend.
    code_stale: list = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.kg_stale) + len(self.kg_missing) + len(self.code_stale)


def _load_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _is_summarized(node_path: Path) -> bool:
    """Does the generator write a summary for this node at all? Not for an
    archived one, nor for a file whose text below its frontmatter is too short
    to summarize (or absent)."""
    from vco_lib.kg_node_status import is_archived_content  # noqa: PLC0415

    try:
        text = node_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return True  # the ordinary run will surface it
    parts = text.split("---", 2) if text.startswith("---") else []
    body = parts[2] if len(parts) == 3 else text
    return len(body.strip()) >= MIN_NOTE_CHARS and not is_archived_content(node_path, text)[0]


def scan_pending(project_root: Path, *, preferred: str = PREFERRED_TIER) -> PendingSet:
    """Derive the degradation-pending set from the sidecars (no ledger).

    Reads ONLY the two sidecar files + the knowledge tree; never touches
    Weaviate, so it is safe to run anywhere (including the
    ``note-degradation`` child, which must stay cheap).
    """
    project_root = Path(project_root).resolve()
    pending = PendingSet()
    knowledge_dir = project_root / "knowledge"
    if knowledge_dir.is_dir():
        formats = _load_json(knowledge_dir / KG_SIDECAR_RELPATH.name)
        # v0.2.103 B1: the sidecar's keys are canonical POSIX (the shape
        # every reader looks up by); a pre-fix Windows sidecar may still
        # carry `\` keys, re-keyed here in memory so a node is not counted
        # pending twice (or missing) for its separator alone.
        canonicalize_keys(formats)
        for node_path in sorted(knowledge_dir.rglob("*.md")):
            rel = sidecar_key(node_path, project_root)
            entry = formats.get(rel)
            if not isinstance(entry, dict) or not (
                entry.get("summary") or entry.get("description")
            ):
                if not shows_own_text(entry) and _is_summarized(node_path):
                    pending.kg_missing.append(rel)
                continue
            if entry.get("backend") == preferred:
                continue
            try:
                current = _kg_content_hash(
                    node_path.read_text(encoding="utf-8"))
            except OSError:
                continue  # unreadable now; the ordinary run will surface it
            if entry.get("content_hash") == current:
                pending.kg_stale.append(rel)
    code_formats = _load_json(project_root / CODE_SIDECAR_RELPATH)
    for key, entry in code_formats.items():
        if (isinstance(entry, dict) and entry.get("backend") != preferred
                and not shows_own_text(entry, ("one_liner",))):
            pending.code_stale.append(key)
    pending.code_stale.sort()
    return pending


# ──────────────────────────────────────────────────────────────────────
# Degradation notice (once per event; last-write-wins per condition_id)
# ──────────────────────────────────────────────────────────────────────
def _model_label(model_id: str) -> str:
    """A model id as a person reads it: ``sonnet`` -> ``Sonnet``,
    ``deepseek-v4.1-flash-1214`` -> ``DeepSeek V4.1 Flash``,
    ``glm-5.3-flash`` -> ``GLM-5.3-Flash``, ``claude-haiku-5-5`` ->
    ``Claude Haiku 5.5``. Presentation only — the id itself is never
    changed. A trailing bare build number (``1214``) is dropped and a family
    written as an acronym keeps the vendor's hyphenated form.
    """
    id_ = re.sub(r"(?<=\d)-(?=\d)", ".", model_id.strip().lower())
    tokens = [t for t in id_.replace("_", "-").split("-") if t]
    if len(tokens) > 1 and tokens[-1].isdigit():
        tokens.pop()
    words = [_FAMILY_LABELS.get(t, t[0].upper() + t[1:]) for t in tokens]
    if not words:
        return model_id.strip()
    acronym = words[0].isalpha() and words[0].isupper()
    return ("-".join(words) if acronym and len(words) > 1
            else " ".join(words))


def tier_display_name(tier: str) -> str:
    """``<model> (<provider>) [`<id>`]`` — what a summary tier is called
    where a user reads it (the degradation entry).

    v0.2.112: the entry named the raw tier id (``'qwen'``), which a user
    meets nowhere but ``KG_SUMMARY_BACKEND``. The MODEL is never a second
    table here: it is :func:`summary_backends.tier_model` (the KG commit
    reviewer's rungs; each other tier the constant its own call uses).
    The provider name is the gateway registry's own vendor display name.
    Anything unresolvable degrades to the raw id — the raw id always stays,
    because ``KG_SUMMARY_BACKEND`` takes it.
    """
    model, provider = _sb.tier_model(tier), ""
    try:
        if tier in _sb.cloud_vendor_rungs():
            vendors = _sb._load_gateway_registry()[0]
            vendor = vendors.get(tier)
            if vendor is not None:
                from model_router.vendors import vendor_display_name

                provider = vendor_display_name(vendor)
        elif tier == PREFERRED_TIER:
            model, provider = (f"claude-{model}" if model else ""), "Claude Code"
        elif tier == "ollama":
            provider = "local model server"
        elif tier == "api":
            provider = "Anthropic API"
        elif tier == "openai":
            provider = "OpenAI API"
    except Exception:  # noqa: BLE001 — a name is never worth failing the notice
        pass
    named = f"{_model_label(model)} ({provider})" if model and provider else \
        provider
    return f"{named} [`{tier}`]" if named else f"tier `{tier}`"


def _failure_flavour(tier: str, reason: str) -> str:
    if reason == "trust" and tier == PREFERRED_TIER:
        return (
            "the headless `claude -p` summary call was refused because the "
            "workspace has not been trusted (terminal for this tier — "
            "re-accept the trust dialog in that project, then recheck)"
        )
    if reason == "quota":
        return (
            f"token/budget exhaustion on the `{tier}` tier (the 5 h or "
            f"one-week account window)"
        )
    return f"a `{reason}` failure on the `{tier}` tier"


def note_degradation(project_root: Path, *, tier: str, reason: str,
                     preferred_not_serving: str = "") -> bool:
    """Emit — or deliberately NOT emit — the ONE ``kg_summaries_degraded``
    ledger entry.

    Called by the breaker trip seam (detached child) on a FRESH quota or
    trust latch, and safe to re-run by hand. Re-notifying REPLACES the
    entry (the ledger's per-cid last-write-wins), which is what makes it
    once-per-event rather than once-per-attempt.

    The entry is about the PREFERRED tier (v0.2.112). *tier* is whichever
    tier tripped, and the pending set is ALWAYS scanned against
    :data:`PREFERRED_TIER` — the previous scan took the tripped tier as the
    yardstick, so a FALLBACK tripping counted every preferred-tier summary as
    "on a fallback backend" (a real project's notice said 603 pending; the
    true figure was 14) and called the fallback the preferred backend.

    What the user must act on is read from the breaker's own state (the
    latch file — no second store):

    * *tier* IS the preferred tier, or its breaker is ALSO open: emit /
      refresh the one entry, worded for the preferred tier; a tripped
      fallback is named as unavailable too.
    * a fallback tripped and *preferred_not_serving* says the run that
      tripped it could not use the preferred tier although its breaker is
      closed (``probe``: missing, logged out or refused at its check;
      ``forced``: summaries are pinned to the fallback): emit.
    * a fallback tripped and the preferred tier is usable: summaries keep
      coming from the preferred tier, so NO entry — a log line only — and
      an existing entry is left exactly as it is.
    * the state cannot be read: emit, correctly worded for the tier that
      tripped — a real degradation is never lost. "Cannot be read" is
      recognised by the trip that spawned this call being invisible: the
      seam writes the latch BEFORE spawning, so a readable store shows
      *tier* open (``summary_backends._load_breaker_file`` swallows every
      read error, so a missing/corrupt file is otherwise indistinguishable
      from "nothing open").
    """
    project_root = Path(project_root).resolve()
    pending = scan_pending(project_root)
    tripped_name = tier_display_name(tier)
    if tier == PREFERRED_TIER:
        preferred_reason, state_unreadable = reason, False
    else:
        preferred = _sb.breaker_state(PREFERRED_TIER)
        if preferred is None and preferred_not_serving:
            state_unreadable, preferred_reason = False, ""
        elif preferred is None:
            if _sb.breaker_state(tier) is not None:
                _log(
                    f"[summary-health] {tripped_name} breaker-open ({reason}) "
                    f"while the preferred `{PREFERRED_TIER}` tier is usable — "
                    f"summaries keep coming from it; no {CONDITION_ID} entry"
                )
                return True
            state_unreadable = True
            preferred_reason = ""
        else:
            state_unreadable = False
            preferred_reason = str(preferred.get("reason") or reason)
    flavour = _failure_flavour(tier, reason)

    if tier == PREFERRED_TIER:
        title = (f"KG/code summaries degraded (backend '{tier}' "
                 f"breaker-open: {reason})")
        head = (
            f"Preferred summary backend {tripped_name} opened its circuit "
            f"breaker on a {reason} failure: {flavour}."
        )
        tail = (
            "Until it returns, summaries generate on a fallback tier (or "
            "not at all when no fallback answers)."
        )
    elif preferred_not_serving and not preferred_reason:
        forced = preferred_not_serving == "forced"
        title = (f"KG/code summaries degraded (backend '{tier}' "
                 f"breaker-open: {reason}; preferred tier "
                 f"{'not used' if forced else 'not available'})")
        head = (
            f"Summary backend {tripped_name} opened its circuit "
            f"breaker on a {reason} failure: {flavour}."
        )
        tail = (
            "Summaries are pinned to that tier (the KG_SUMMARY_BACKEND / "
            "CODE_SUMMARY_BACKEND variable or the launcher's Preferences), so "
            "none generate until it returns or the pin is removed."
            if forced else
            f"The preferred `{PREFERRED_TIER}` tier did not answer its check "
            "either (not installed, logged out, or out of quota), so summaries "
            "generate on another fallback tier or not at all."
        )
    elif state_unreadable:
        title = (f"KG/code summaries degraded (backend '{tier}' "
                 f"breaker-open: {reason}; preferred tier state unreadable)")
        head = (
            f"Summary backend {tripped_name} opened its circuit "
            f"breaker on a {reason} failure: {flavour}."
        )
        tail = (
            "The preferred tier's breaker state could not be read (the "
            f"latch file is missing, unreadable or the breaker is off), so "
            f"whether `{PREFERRED_TIER}` still serves is unknown: summaries "
            "may be generating on a fallback tier or not at all."
        )
    else:
        title = (f"KG/code summaries degraded (backend '{PREFERRED_TIER}' "
                 f"breaker-open: {preferred_reason})")
        flavour = _failure_flavour(PREFERRED_TIER, preferred_reason)
        head = (
            f"Preferred summary backend {tier_display_name(PREFERRED_TIER)} "
            f"opened its circuit breaker on a {preferred_reason} failure: "
            f"{flavour}."
        )
        tail = (
            f"The fallback {tripped_name} is unavailable too "
            f"(breaker open: {reason}). Until the preferred tier returns, "
            "summaries generate on a lower fallback tier (or not at all "
            "when none answers)."
        )
    detected = (
        f"{head} {tail} Pending regeneration, derived from the sidecars' "
        f"recorded backends: "
        f"{len(pending.kg_stale)} KG node(s) on a fallback backend, "
        f"{len(pending.kg_missing)} KG node(s) with no summary, "
        f"{len(pending.code_stale)} code entit(y/ies) on a fallback backend "
        f"— {pending.total} in total."
    )
    why = (
        "New and changed nodes resume on the preferred tier automatically "
        "when the breaker's cooldown expires (default 18 000 s = the 5 h "
        "re-check; VCO_SUMMARY_BREAKER_QUOTA_COOLDOWN), but rows already "
        "summarized by a fallback tier are hash-frozen — ordinary runs "
        "correctly skip them — so they regenerate only via the recheck "
        "command below (also the GUI 'Recheck summary backend now' action)."
    )
    entry = DeferralEntry(
        condition_id=CONDITION_ID,
        title=title,
        detected=detected,
        why_deferred=why,
        command_to_apply=(
            f"python -m vco_lib.summary_health summary-recheck "
            f"--project-root {project_root}"
        ),
        severity="warning",
    )
    return deferral_emit.emit(project_root, entry)


# ──────────────────────────────────────────────────────────────────────
# Backfill — regenerate EXACTLY the pending set
# ──────────────────────────────────────────────────────────────────────
@dataclass
class BackfillResult:
    spawned: int = 0
    failures: int = 0
    code_leg_skipped: bool = False


def _resolve_script(project_root: Path, name: str) -> "Path | None":
    """Prefer the project's installed copy, fall back to the template.

    The ``_resolve_analyzer`` pattern (codegraph_resync): a project's
    ``.claude/scripts/`` copy is the one its hooks run; the template is
    the orchestrator root's own.
    """
    for candidate in (
        project_root / ".claude" / "scripts" / name,
        _TEMPLATES_SCRIPTS / name,
    ):
        if candidate.is_file():
            return candidate
    return None


def _resolve_project_name(project_root: Path) -> "str | None":
    """The code-graph collection prefix for *project_root*, from an
    AUTHORITATIVE source (:mod:`vco_lib.codegraph_project_prefix`: the hub's
    binding prefix, the settings ``CODE_GRAPH_PROJECT`` pin, or the
    ``launcher.db`` binding row).

    POSITIVE resolution only: the code-summary generator's GC prunes
    sidecar entries matching no live canonical row, and it derives those
    rows from the collection prefix this name selects — an unresolved
    name must therefore SKIP the code leg, never guess one.

    v0.2.105: this returned the registered project NAME. For a project whose
    name does not sanitize to its binding prefix (the orchestrator root,
    ``orchestrator-root`` vs ``VibeCodedOrchestrator``) the generator pruned
    the sidecar against a zombie collection.
    """
    try:
        from vco_lib.codegraph_project_prefix import resolve_codegraph_prefix

        return resolve_codegraph_prefix(project_root, authoritative_only=True) or None
    except Exception:  # noqa: BLE001 — resolution is best-effort
        return None


def _default_spawn(argv: list, *, cwd: str, env: dict) -> int:
    """Run one generator child synchronously; return its exit code."""
    try:
        result = subprocess.run(
            argv, cwd=cwd, env=env, capture_output=True, **_text_kwargs(),
        )
        return result.returncode
    except OSError as exc:
        _log(f"[summary-health] spawn failed ({argv[0]}): {exc}")
        return 1


def _child_env(project_root: Path) -> dict:
    return {
        **os.environ,
        "KG_PROJECT_ROOT": str(project_root),
        "VCT_ORCHESTRATOR_ROOT": str(_ORCHESTRATOR_ROOT),
    }


def backfill(
    project_root: Path,
    pending: PendingSet,
    *,
    spawn=None,
    project_name: "str | None" = None,
) -> BackfillResult:
    """Regenerate EXACTLY *pending* through the (now-preferred) tier.

    KG leg: one ``generate-kg-summary.py <file> --force`` per pending
    node — the generator's own per-node invocation shape, forced because
    the stale rows are precisely the ones whose hash gate would skip
    them. Soft-fail per node; a failure leaves the row pending for the
    next recheck.

    Code leg: delete EXACTLY the stale-backend keys from the sidecar
    (atomic write), then run the generator once — deleted keys read as
    missing and regenerate; hash-drifted rows regenerate by the
    generator's own staleness rules. Gated on POSITIVE project-name
    resolution (see ``_resolve_project_name``): with no resolvable name
    the generator's GC could prune the sidecar against the wrong
    (empty) prefix, so the leg is skipped with a log line instead.
    """
    project_root = Path(project_root).resolve()
    if spawn is None:
        spawn = _default_spawn
    result = BackfillResult()

    python = python_exe.resolve_or_current() or sys.executable
    kg_script = _resolve_script(project_root, "generate-kg-summary.py")
    if kg_script is None:
        if pending.kg_stale or pending.kg_missing:
            _log("[summary-health] no generate-kg-summary.py found — "
                 "KG leg skipped")
    else:
        env = _child_env(project_root)
        for rel in [*pending.kg_stale, *pending.kg_missing]:
            rc = spawn(
                [str(python), str(kg_script), str(project_root / rel), "--force"],
                cwd=str(project_root), env=env,
            )
            result.spawned += 1
            if rc != 0:
                result.failures += 1

    if pending.code_stale:
        name = project_name if project_name is not None else \
            _resolve_project_name(project_root)
        code_script = _resolve_script(project_root, "generate-code-summary.py")
        if name is None or code_script is None:
            result.code_leg_skipped = True
            _log(
                "[summary-health] code leg skipped — "
                + ("no generate-code-summary.py found"
                   if code_script is None else
                   "project not positively resolved in launcher.db "
                   "(refusing to run the generator against a guessed "
                   "prefix: its GC would prune the sidecar)")
            )
        else:
            from vco_lib.atomic import atomic_write_text

            sidecar_path = project_root / CODE_SIDECAR_RELPATH
            formats = _load_json(sidecar_path)
            for key in pending.code_stale:
                formats.pop(key, None)
            sidecar_path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(
                sidecar_path,
                json.dumps(formats, indent=2, ensure_ascii=False) + "\n",
            )
            rc = spawn(
                [str(python), str(code_script),
                 "--project", name, "--project-root", str(project_root)],
                cwd=str(project_root), env=_child_env(project_root),
            )
            result.spawned += 1
            if rc != 0:
                result.failures += 1
    return result


# ──────────────────────────────────────────────────────────────────────
# Recheck — the GUI / CLI exit
# ──────────────────────────────────────────────────────────────────────
@dataclass
class RecheckResult:
    pending_before: int
    pending_after: int
    spawned: int
    failures: int
    code_leg_skipped: bool


def format_recheck_summary_line(result: "RecheckResult") -> str:
    """Render the ONE machine-read line ``summary-recheck`` prints.

    v0.2.96 (duplication register D-2): the format lived inline in
    :func:`main`'s ``print(...)`` while the launcher parsed it in
    ``kg_summary.rs::parse_recheck_summary_line`` — a cross-language mirror
    with no "must match" comment on either side and no parity test (the Rust
    tests HAND-WROTE the line they parse, so the two could drift with every
    test green). Pulling the format into a named function makes it something
    a parity test can call, which
    ``tests/test_v0296_lane_python_core.py::SummaryRecheckLineGrammarParity``
    does: it renders a line from a known result and drives the Rust parser's
    own splitting rules over it.

    The separators are load-bearing, not cosmetic. The parser splits the
    counts on ``';'`` and each half on ``','``, then reads the LEADING
    integer of each segment — so segment ORDER and the ``"; "`` / ``", "``
    separators are the contract, while the trailing prose in each segment
    ("pending before", "generator run(s)") is free text.
    """
    line = (
        f"{RECHECK_LINE_PREFIX} {result.pending_before} pending "
        f"before, {result.pending_after} after; {result.spawned} "
        f"generator run(s), {result.failures} failure(s)"
    )
    if result.code_leg_skipped:
        line += RECHECK_CODE_LEG_SKIPPED
    return line


def summary_recheck(project_root: Path, *, spawn=None) -> RecheckResult:
    """Clear the breaker, regenerate the pending set, resolve the entry.

    Covers tokens returning BEFORE the 5 h cooldown (the owner's GUI
    "Recheck summary backend now" action invokes this). Selection re-runs
    inside each generator child with the latch cleared; if the tier is
    STILL quota-dead the children fall to the fallback again, the
    post-scan finds the same pending set, and the ledger entry stays —
    which is correct, because the degradation is still real. Idempotent:
    an empty pending set performs no spawns and only re-resolves.
    """
    project_root = Path(project_root).resolve()
    _sb.reset_breaker(persisted=True)
    pending = scan_pending(project_root)
    if pending.total == 0:
        _settle(project_root, "nothing pending")
        return RecheckResult(0, 0, 0, 0, False)
    backfill_result = backfill(project_root, pending, spawn=spawn)
    after = scan_pending(project_root)
    if after.total == 0:
        _settle(project_root, f"regenerated {pending.total} pending item(s)")
    return RecheckResult(
        pending_before=pending.total,
        pending_after=after.total,
        spawned=backfill_result.spawned,
        failures=backfill_result.failures,
        code_leg_skipped=backfill_result.code_leg_skipped,
    )


def _settle(project_root: Path, detail: str) -> None:
    """Paired resolution of the degradation entry (the registry contract)."""
    removed = deferral_emit.resolve_conditions(project_root, [CONDITION_ID])
    if removed:
        deferral_emit.record_auto_resolution(
            project_root, CONDITION_ID, "summary-recheck", detail,
        )
        _log(f"[summary-health] resolved {CONDITION_ID} — {detail}")


# ──────────────────────────────────────────────────────────────────────
# CLI
# ──────────────────────────────────────────────────────────────────────
def _default_project_root() -> Path:
    env_root = os.environ.get("KG_PROJECT_ROOT", "").strip()
    if env_root:
        return Path(env_root).resolve()
    return _ORCHESTRATOR_ROOT


def main(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m vco_lib.summary_health",
        description="KG/code summary degradation: notice, pending scan, "
                    "backfill, recheck (v0.2.96 WP-7).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    recheck = sub.add_parser(
        "summary-recheck",
        help="Clear the summary-backend breaker and regenerate exactly the "
             "pending (fallback-tier / missing) summaries.",
    )
    recheck.add_argument("--project-root", default=None,
                         help="Project root (default: $KG_PROJECT_ROOT, else "
                              "the orchestrator root)")

    note = sub.add_parser(
        "note-degradation",
        help="Emit/refresh the kg_summaries_degraded ledger entry (used by "
             "the breaker trip seam; safe to run by hand).",
    )
    note.add_argument("--project-root", required=True)
    note.add_argument("--tier", required=True,
                      help="The tier that breaker-opened (e.g. 'cli'). The "
                           "entry is written only when the preferred tier "
                           "cannot serve (see note_degradation)")
    note.add_argument("--preferred-not-serving", default="",
                      choices=("", "probe", "forced"),
                      help="Why the run that tripped a fallback tier was not "
                           "using the preferred one although its breaker is "
                           "closed")
    note.add_argument("--reason", required=True,
                      help="Breaker reason: 'quota' or 'trust'")

    args = parser.parse_args(argv)
    if args.command == "summary-recheck":
        project_root = Path(
            args.project_root or _default_project_root()).resolve()
        result = summary_recheck(project_root)
        # ONE home for the format (v0.2.96 D-2) — the launcher parses this
        # exact line; see `format_recheck_summary_line`'s docstring.
        print(format_recheck_summary_line(result))
        return 0

    project_root = Path(args.project_root).resolve()
    ok = note_degradation(
        project_root, tier=args.tier, reason=args.reason,
        preferred_not_serving=args.preferred_not_serving)
    print(f"[summary-health] degradation notice {'ok' if ok else 'FAILED'}"
          f" for {project_root} ({args.reason}/{args.tier})")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
