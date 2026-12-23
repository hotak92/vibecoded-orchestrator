# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The ONE declaration of RETIRED hook REGISTRATIONS (v0.2.95).

Retiring a hook has two halves, and until this module existed VCO only did
the first one:

  1. the SCRIPT stops shipping — the bundle's manifest reconcile deletes
     ``.claude/hooks/<name>`` from the project, because the file is gone from
     ``templates/``;
  2. the REGISTRATION stops firing — the entry in the project's
     ``.claude/settings.json`` ``hooks`` block has to go too.

Nothing did (2). :func:`vco_lib.settings_merge.merge_hooks_block`
supersedes a shipped hook only while the TEMPLATE still ships a command with
the same identity; the moment a hook stops being shipped, its stale
registration stops being recognised as VCO's and is preserved byte-for-byte
as "the user's own hook" — forever, on every update. Field evidence
(field report 2026-09-14): two ``sync_knowledge_graph.py`` registrations VCO wrote
in 2026-04/05 were still firing on every ``Edit``/``Write`` a year later,
failing with ``ModuleNotFoundError: No module named 'weaviate_mcp'`` behind a
``|| true`` that hid the failure completely.

So the retirement has to be DECLARED, not inferred: this table is what a
bundle update matches the project's on-disk registrations against.

DESIGN RULES
------------

**State-keyed (ruling R26).** Every entry matches on content that is PRESENT
in the project's settings.json right now. Nothing here asks "what changed
since the previous release" — a project three releases behind, a project
updated yesterday and a project restored from an old backup all get the same
answer from the same table.

**Conservative matching.** Two matcher kinds, both anchored, neither of which
can fire on a command that merely CONTAINS a retired path as a substring:

  * ``KIND_HOOK_SCRIPT`` — the command INVOKES ``.claude/hooks/<basename>``.
    The identity is computed by :func:`vco_hook_script_identity` (in this
    module since the v0.2.95 extraction; built on
    :func:`vco_lib.hooks_settings.invoked_script_tokens`, the ONE anchor-walk,
    shared with the launcher's settings.json hook editor), so a command that
    names the path as an ARGUMENT or a pipe operand
    (``bash my-wrapper.sh --target .claude/hooks/x.sh``) yields no identity
    and is never matched. This is the right matcher for a hook VCO shipped
    and then deleted: whatever wrapper invokes it, the script is gone.
  * ``KIND_COMMAND`` — the WHOLE command, normalised
    (:func:`normalize_command`), equals a command string VCO itself shipped.
    Equality on the whole command is what makes this safe for inline
    one-liners, where there is no script-path anchor to walk: a user command
    that embeds a retired snippet inside something larger is a different
    string and is left alone.

**Only shapes VCO provably shipped.** Each ``KIND_COMMAND`` entry below was
read out of this repository's own git history (or, for the guard-less
variant, off a live install that predates the public repo). Guessing at
plausible variants would trade a preserved-but-dead hook for a deleted
user hook, which is the worse error — so an unrecognised variant is left
alone and reported by nothing, exactly as today.

Consumers: :func:`vco_lib.settings_merge.merge_hooks_block` — the hooks half
of the settings merge the ONE bundle engine runs (ruling R17), reached from
``project_init.install_project_bundle`` — calls
:func:`scrub_retired_registrations` before its supersede pass. It runs wherever an EXISTING ``settings.json`` is
merged — every ``--update``, and a first install onto a project that already
has the file. A first install that CREATES the file has nothing to scrub, by
construction. The engine surfaces the removals in its bundle envelope and
writes one ``record_auto_resolution`` audit row per removal via
:func:`emit_removal_audit_rows`. The scrub, the identity walk it matches
with and the audit emitters were extracted here from ``project_init`` in
v0.2.95 — that module is under a line-count ratchet that (correctly)
refuses further growth.

v0.2.101 consumers of the SAME table: :func:`carry_parked_async_disables`
(the bundle update's migration of a parked — disabled — retired async
registration into the per-project ``DISABLED_STEMS_ENV_KEY``), and the
``match`` CLI's ``carry_pending`` answer, with which the launcher's eager
prune holds a carry-pending row's bytes until the project's update has run
(``commands/project_hooks_settings.rs::parked_rows_to_prune``).

v0.2.101 (review B2) — RESHAPED registrations, a sibling table
(:data:`PRIOR_SHIPPED_SHAPES`). A hook whose SCRIPT still ships but whose
REGISTRATION SHAPE changed (a timeout raise, one if-less handler split into
an ``if``-filtered group) is invisible to both the scrub above (the identity
is still shipped) and the supersede pass (it rewrites the command string
only; ``timeout``/``if`` are user-wins). Without a declaration, every
upgraded install keeps the old shape forever and fresh and upgraded
installs behave differently. Each row is a shape VCO provably shipped —
event, matcher, script, and the EXACT inner-hook keys besides ``command``;
``settings_merge.merge_hooks_block`` replaces a user registration equal to a
row with the CURRENT template's registrations of that script under that
matcher. A registration that differs in any key is a user edit and is left
alone. Deliberately NOT part of :data:`RETIRED_REGISTRATIONS`: the scrub,
the parked re-enable refusal and the launcher's prune classifier must keep
treating these scripts as live (a parked prior-shape row re-enables
verbatim and the next update reshapes it). Reshapes report through the same
``retired_removed`` audit trail (a row exposes the attributes the envelope
and audit emitters read).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, Tuple

from vco_lib.console_text import read_stdin_utf8
from vco_lib.hooks_settings import (
    anchor_hook_command,
    hook_command_text,
    invoked_script_arguments,
    invoked_script_tokens,
)

#: Matcher kinds. See the module docstring for what each one is safe for.
KIND_HOOK_SCRIPT = "hook_script"
KIND_COMMAND = "command"

#: VCO's own "the user switched hooks off" guard, which prefixed most
#: shipped hook commands until v0.2.97. KEPT, not deleted: matching here is
#: state-keyed — retirements and command-identity comparisons run against
#: settings.json files written by EARLIER releases, and a pre-v0.2.97 install
#: still carries the prefixed form for as long as it never runs a bundle
#: update (and launcher-parked disabled entries restore it verbatim). Strip
#: it here so both eras of the same registration compare equal.
_DISABLE_GUARD_RE = re.compile(
    r"""^\[\s*-n\s+["']?\$\{?VCT_DISABLE_HOOKS(?::-)?\}?["']?\s*\]\s*\|\|\s*"""
)


def normalize_command(command: str) -> str:
    """Normalise a hook command for EQUALITY comparison.

    Three normalisations, each of which preserves meaning:

      * surrounding whitespace stripped;
      * internal whitespace runs collapsed to one space (a re-indented or
        re-wrapped settings.json must not defeat the match);
      * a leading ``[ -n "$VCT_DISABLE_HOOKS" ] || `` guard dropped — the
        guard stopped shipping in v0.2.97, but installs written before that
        release carry it (see ``_DISABLE_GUARD_RE``), so both eras of one
        registration must compare equal.

    Does NOT touch path separators or quoting: those are meaningful inside a
    ``python -c`` payload, and the ``KIND_HOOK_SCRIPT`` matcher (not this one)
    is where separator normalisation belongs.

    Returns ``""`` for a non-string / empty command, which matches nothing.
    """
    if not command or not isinstance(command, str):
        return ""
    collapsed = " ".join(command.split())
    return _DISABLE_GUARD_RE.sub("", collapsed).strip()


#: VCO-shipped PowerShell launch prefixes — the pre-v0.2.110 shell form
#: (``powershell -NoProfile -ExecutionPolicy Bypass -File ``) and the v0.2.110
#: exec form (``powershell.exe -NoProfile -NonInteractive -ExecutionPolicy
#: Bypass -File ``). Anchored at start-of-string and before a quoted VCO
#: ``.claude/hooks/`` path so a wrapped command or custom ``pwsh`` invocation
#: is never normalised.
_VCO_PS_LAUNCH_RE = re.compile(
    r"^powershell(?:\.exe)? -NoProfile(?: -NonInteractive)? "
    r'-ExecutionPolicy Bypass -File (?="\$\{CLAUDE_PROJECT_DIR\}/\.claude/hooks/)'
)
_VCO_PS_CANONICAL_PREFIX = (
    "powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "
)
#: Dead no-op trailing arguments that pre-v0.2.110 Windows templates passed to
#: ``pre-tool-use.ps1`` and ``pre-vercel-token-guard.ps1`` (those env vars
#: exist nowhere in Claude Code and always expanded to empty strings; dropped
#: when v0.2.110 moved Windows hooks to exec form).
_VCO_PS_NOOP_TRAILING_RE = re.compile(
    r'(?<=\.ps1") "\$CLAUDE_TOOL_NAME" "\$CLAUDE_USER_MESSAGE"$'
)


def hook_command_key(command: Any) -> str:
    """The key under which two spellings of ONE hook registration compare
    equal: :func:`normalize_command` of the command with its project hook
    scripts anchored (:func:`vco_lib.hooks_settings.anchor_hook_command`).

    Accepts either a command string or an inner-hook dict (shell or exec form).

    v0.2.97: the relative ``bash .claude/hooks/x.sh`` a pre-v0.2.97 install
    (or a launcher-parked entry, or the launcher DB's mirror row) still holds
    and the anchored form a bundle update now writes
    (``bash "${CLAUDE_PROJECT_DIR:-.}/.claude/hooks/x.sh"`` on Linux/macOS,
    ``powershell … -File "${CLAUDE_PROJECT_DIR}/.claude/hooks/x.ps1"`` on
    Windows) are the same hook; so are the guard-prefixed and bare forms, and
    every anchored spelling the cycle wrote.

    v0.2.110: the pre-v0.2.110 Windows shell-form spelling and the v0.2.110
    Windows exec-form spelling (``powershell.exe -NoProfile -NonInteractive
    -ExecutionPolicy Bypass -File ...``, with the dead ``"$CLAUDE_TOOL_NAME"
    "$CLAUDE_USER_MESSAGE"`` trailing pair dropped) collapse to ONE key so
    existing launcher DB mirror/parked rows, prior-shape rows, and the bundle
    merge treat them as the same registration.

    Narrower than ``parked_hooks.same_hook_command`` (script basename): it is
    what the hooks editor matches a named entry by, and what the launcher's
    Hooks tab keys rows by, so it must not merge two DIFFERENT commands that
    happen to run the same script.
    """
    text = hook_command_text(command)
    if not text:
        return ""
    key = normalize_command(anchor_hook_command(text))
    key = _VCO_PS_LAUNCH_RE.sub(_VCO_PS_CANONICAL_PREFIX, key)
    key = _VCO_PS_NOOP_TRAILING_RE.sub("", key)
    return key


@dataclass(frozen=True)
class RetiredRegistration:
    """One retired hook registration, as DATA.

    Attributes:
        event: the settings.json hook event the registration sits under
            (``PostToolUse``, ``Stop``, …). Matching is scoped to it so a
            retired ``Stop`` command cannot be removed from ``PreToolUse``.
        kind: :data:`KIND_HOOK_SCRIPT` or :data:`KIND_COMMAND`.
        target: for ``KIND_HOOK_SCRIPT``, the hook script BASENAME
            (``cost-tracker.sh``) — the same value
            ``_vco_hook_script_identity`` returns. For ``KIND_COMMAND``, the
            :func:`normalize_command` form of the command VCO shipped.
        reason: why it is dead, in a form a human reading
            ``auto-resolutions.jsonl`` can act on.
        retired_in: the release that retired it.
        replacement: what does the job now — named in the audit row so the
            removal never reads as "VCO deleted a thing and told you nothing".
            ``""`` when the capability itself was removed.
        async_only: (v0.2.101, review SF-3) match ONLY registrations that
            positively carry ``"async": true``. The v0.2.101 dispatcher rows
            set it: what VCO retired is its own ASYNC registration shape —
            a user's hand-made SYNCHRONOUS PostToolUse registration of the
            same script is theirs and is left alone (scrub, parked
            re-enable refusal and the launcher's prune classifier all take
            the evidence through ``match_retired_registration``'s
            ``is_async`` argument). Callers that cannot tell pass ``None``
            and async-only rows do NOT match — no positive evidence, no
            removal.
        group_matcher: (v0.2.102 W6-K) match ONLY registrations that sit in
            a group whose ``matcher`` equals this value verbatim. For events
            whose matcher selects a firing context (SessionStart's
            ``startup`` / ``compact`` / ``resume``), retiring ONE context
            must not touch the others: the v0.2.102 W6-F ``resume``
            registration of ``compact-context-reinject`` was withdrawn
            (owner 2026-10-11: a resumed chat already has CONTEXT_STATE in
            context) while the ``startup`` and ``compact`` groups keep
            firing. Callers that cannot see the group's matcher pass
            ``None`` and scoped rows do NOT match — same conservative
            no-evidence-no-removal rule as ``async_only``.
    """

    event: str
    kind: str
    target: str
    reason: str
    retired_in: str
    replacement: str
    async_only: bool = False
    group_matcher: str = ""

    @property
    def audit_replacement(self) -> str:
        """The replacement clause for the audit row (never empty prose)."""
        return self.replacement or "nothing (the capability was removed)"


#: The five scripts whose ASYNC PostToolUse registrations merged into the
#: single ``post-tool-use-async`` dispatcher in v0.2.101 and still ship (the
#: dispatcher routes to them). ONE list, three consumers: the retirement
#: rows below, :func:`carry_parked_async_disables`, and — by derivation
#: through the routing-table parity test — the dispatchers' ROUTE_TABLEs
#: (tests/test_v02101_async_posttooluse_dispatcher.py pins the row set and
#: the table stems to each other, so this list cannot drift from what the
#: dispatcher actually routes). ``post-file-delete`` was a sixth member until
#: v0.2.102 deleted the script with the diagrams integrations — it keeps its
#: OWN retirement rows below (retired_in ``v0.2.102``), which the parity
#: test's ``retired_in == "v0.2.101"`` filter deliberately excludes.
_ASYNC_MERGED_STEMS_V02101: Tuple[str, ...] = (
    "post-edit-outcome",
    "post-bash-context-record",
    "kg-summary-generator",
    "post-git-commit-kg-sync",
    "kg-update-nudge",
)

#: Deferral recorded when the SF-2 carry's env-file write FAILS (v0.2.101
#: re-review SF-A). While this row is open in a project's UPDATE_DEFERRED
#: ledger the launcher's prune gate keeps the parked bytes (the user's only
#: copy of their pre-merge disable), the next bundle update retries the
#: carry, and the probe ``async_subhook_disable_carry_still_owed`` clears
#: the row once the key holds every parked stem (or the evidence is gone).
#: Declared in ``vco_lib/deferral_conditions.toml``.
CARRY_FAILED_CID = "async_subhook_disable_carry_failed"

#: The per-project sub-hook disable key (v0.2.101 review SF-2 — the
#: per-registration toggle the merge would otherwise have lost). Lives in
#: ``<project>/.claude/env`` — the SAME per-project hook-knob channel the
#: lean-ctx toggle uses: the launcher writes it with its existing
#: ``set_claude_env_value`` command (``commands/claude_env.rs``, one home
#: for the file format on the GUI side), both dispatcher siblings read it
#: (the ``.sh`` sources the file like ``lean-ctx-rewrite.sh`` does, the
#: ``.ps1`` scans it like ``lean-ctx-rewrite.ps1`` does), and
#: :func:`vco_lib.envfile.upsert_env_key` is the Python writer the bundle
#: migration uses (mirroring the Rust ``write_key`` semantics). Value:
#: comma-separated hook STEMS (``kg-summary-generator,post-file-delete``);
#: a routed stem in the list is skipped by the dispatcher.
DISABLED_STEMS_ENV_KEY = "VCO_ASYNC_DISABLED_HOOKS"

#: The table. One row per retired registration shape.
RETIRED_REGISTRATIONS: Tuple[RetiredRegistration, ...] = (
    # ── the two inline sync_knowledge_graph.py registrations ───────────────
    #
    # Both bypass `.claude/scripts/kg-sync`, which is the wrapper that
    # resolves an interpreter able to import `weaviate`, `weaviate_mcp` AND
    # `vco_lib`. Invoked directly, the script dies at module import under any
    # interpreter that is merely first on PATH — and the trailing `|| true`
    # made that indistinguishable from a successful sync on every edit.
    # Superseded by `.claude/hooks/post-file-edit.{sh,ps1}`, which routes the
    # knowledge/ branch through the wrapper (v0.2.73 HK-3).
    RetiredRegistration(
        event="PostToolUse",
        kind=KIND_COMMAND,
        target=normalize_command(
            'python .claude/scripts/sync_knowledge_graph.py '
            '"$CLAUDE_TOOL_ARG_FILE_PATH" 2>&1 || true'
        ),
        reason=(
            "calls sync_knowledge_graph.py directly, bypassing the kg-sync "
            "wrapper's interpreter gate; fails with ModuleNotFoundError on "
            "every edit and the trailing `|| true` hides it"
        ),
        retired_in="v0.2.73",
        replacement=".claude/hooks/post-file-edit.sh (routes through .claude/scripts/kg-sync)",
    ),
    RetiredRegistration(
        event="PostToolUse",
        kind=KIND_COMMAND,
        target=normalize_command(
            'python3 -c "import json,sys,subprocess,os; '
            "d=json.loads(sys.stdin.read()) if not sys.stdin.isatty() else {}; "
            "fp=d.get('tool_input',{}).get('file_path',''); "
            "subprocess.run(['python','.claude/scripts/sync_knowledge_graph.py',fp]) "
            'if fp else None" 2>&1 || true'
        ),
        reason=(
            "inline python that shells into sync_knowledge_graph.py with a "
            "bare `python`, bypassing the kg-sync wrapper's interpreter gate; "
            "fails mutely on every edit"
        ),
        retired_in="v0.2.73",
        replacement=".claude/hooks/post-file-edit.sh (routes through .claude/scripts/kg-sync)",
    ),
    RetiredRegistration(
        event="PostToolUse",
        kind=KIND_COMMAND,
        target=normalize_command(
            'powershell -NoProfile -Command "try { python '
            ".claude/scripts/sync_knowledge_graph.py "
            '$env:CLAUDE_TOOL_ARG_FILE_PATH } catch { }"'
        ),
        reason=(
            "the Windows form of the same bypass — and its `catch { }` "
            "swallows the failure even more completely than `|| true`"
        ),
        retired_in="v0.2.73",
        replacement=".claude/hooks/post-file-edit.ps1 (routes through .claude/scripts/kg-sync.ps1)",
    ),
    # ── cost telemetry, removed in v0.2.95 ─────────────────────────────────
    #
    # The scripts are gone from `templates/hooks/`, so the manifest reconcile
    # deletes the FILE from every project on the next bundle update. Without
    # these two rows the registration would survive that deletion and every
    # session would end by invoking a script that is not there.
    RetiredRegistration(
        event="Stop",
        kind=KIND_HOOK_SCRIPT,
        target="cost-tracker.sh",
        reason=(
            "cost telemetry was removed in v0.2.95; the script no longer "
            "ships, so the registration invokes a file the bundle update "
            "deletes"
        ),
        retired_in="v0.2.95",
        replacement="",
    ),
    RetiredRegistration(
        event="Stop",
        kind=KIND_HOOK_SCRIPT,
        target="cost-tracker.ps1",
        reason=(
            "cost telemetry was removed in v0.2.95; the script no longer "
            "ships, so the registration invokes a file the bundle update "
            "deletes"
        ),
        retired_in="v0.2.95",
        replacement="",
    ),
    # ── the eight async PostToolUse registrations, merged in v0.2.101 ──────
    #
    # Unlike the retirements above, these SCRIPTS STILL SHIP — what is
    # retired is their individual PostToolUse REGISTRATIONS. Pre-v0.2.101
    # the settings templates carried eight async PostToolUse entries across
    # the six scripts below; one Bash tool call spawned up to 3 async
    # processes, and every async run that spoke (any stdout/stderr — e.g.
    # the kg-update-nudge E2BIG "Argument list too long" class) or died
    # (timeout) wrote a ~660 B `async_hook_response` attachment into the
    # session transcript. Measured on one maintainer machine: 700,330 such
    # records / 462.3 MB in a single transcript. The single
    # `post-tool-use-async.{sh,ps1}` dispatcher registration (matcher `*`,
    # async, timeout 15) now reads the hook stdin once and routes it to the
    # SAME unchanged scripts by tool_name, guaranteeing silence (child
    # stdout discarded; child stderr/non-zero exits condense to one line in
    # `<VCO metrics dir>/post-tool-use-async.log`).
    #
    # EVENT-SCOPED on purpose: every row is PostToolUse only, so
    # `kg-update-nudge`'s SYNC UserPromptSubmit + SessionStart(compact)
    # registrations (and any user registration of these scripts under
    # another event) are untouched by the scrub. Rows exist per OS
    # extension because the identity walk returns the BASENAME WITH
    # extension — a Windows install's `.ps1` registration must match too.
    #
    # ASYNC-ONLY (v0.2.101 review SF-3): every row also carries
    # `async_only=True`, so ONLY a registration that positively carries
    # `"async": true` matches — VCO shipped these six scripts under
    # PostToolUse exclusively as async registrations, and a user's own
    # SYNCHRONOUS registration of one of them is theirs: the scrub, the
    # parked re-enable refusal and the launcher's prune classifier all
    # leave it alone. Callers that cannot see the flag pass `is_async=None`
    # and get the same conservative leave-alone.
    #
    # DISABLE CARRIED ACROSS THE MERGE (review SF-2): pre-merge each of the
    # eight registrations was an individually toggleable Hooks-tab row, and
    # that granularity is kept — see `DISABLED_STEMS_ENV_KEY` and
    # :func:`carry_parked_async_disables`. The classifier's
    # `carry_pending` answer (below) additionally keeps a PARKED retired
    # row's bytes out of the launcher's eager prune until the project's
    # bundle update has run the carry — otherwise a Hooks-tab load before
    # the update would release the user's only copy of their disable.
    *(
        RetiredRegistration(
            event="PostToolUse",
            kind=KIND_HOOK_SCRIPT,
            target=f"{stem}.{ext}",
            reason=(
                "the ASYNC PostToolUse registration (async_only: a "
                "synchronous registration of this script is the user's own "
                "and is never matched) was superseded in v0.2.101 by the "
                "merged async dispatcher: each separate async registration "
                "wrote a ~660 B async_hook_response transcript record "
                "whenever it spoke or died (measured: 700k records / "
                "462 MB in one session transcript). The script itself "
                "still ships — the dispatcher routes to it"
            ),
            retired_in="v0.2.101",
            replacement=(
                f".claude/hooks/post-tool-use-async.{'sh' if ext == 'sh' else 'ps1'} "
                f"(the single async PostToolUse dispatcher; routes payloads "
                f"to {stem} by tool_name — switch this sub-hook off "
                f"individually with {DISABLED_STEMS_ENV_KEY} in "
                f"<project>/.claude/env or the launcher's Hooks tab)"
            ),
            async_only=True,
        )
        for stem in _ASYNC_MERGED_STEMS_V02101
        for ext in ("sh", "ps1")
    ),
    # ── the diagrams hooks, removed in v0.2.102 ────────────────────────────
    #
    # Owner ruling 2026-10-07: VCO drops the mermaid + excalidraw
    # integrations entirely. Both hook SCRIPTS below are deleted from
    # `templates/hooks/` in the same change, so the manifest reconcile
    # removes the FILE from every project on the next bundle update —
    # these rows remove the stale REGISTRATIONS that would otherwise be
    # preserved forever as "the user's own hook" (the exact field failure
    # mode this module was built for; see the docstring).
    #
    #   * `pre-diagram-path-validation` — a SYNC PreToolUse hook (two
    #     registrations per template: matchers `Write|Edit` and
    #     `mcp__mermaid__.*|mcp__excalidraw__.*`) that gated writes to
    #     `.claude/diagrams/` paths. Not async_only: VCO shipped it only
    #     as a synchronous registration, but a user's own variant under
    #     another event is untouched by the event-scoped match anyway.
    #   * `post-file-delete` — the diagram-delete cascade. Its whole
    #     purpose was dropping `.mmd` / `.excalidraw` deletes across
    #     SQLite + sidecar + Weaviate via `vco_lib.diagram_indexer`
    #     (verified: no non-diagram behaviour to preserve). ASYNC-ONLY
    #     (SF-3 shape): VCO shipped it under PostToolUse exclusively as
    #     an async registration (pre-v0.2.101 directly, v0.2.101+ as a
    #     dispatcher route), so only a positively-async registration
    #     matches. The v0.2.101 dispatcher keeps shipping and simply no
    #     longer routes to this stem.
    RetiredRegistration(
        event="PreToolUse",
        kind=KIND_HOOK_SCRIPT,
        target="pre-diagram-path-validation.sh",
        reason=(
            "the diagrams integrations (mermaid + excalidraw) were removed "
            "in v0.2.102; the script no longer ships, so the registration "
            "invokes a file the bundle update deletes"
        ),
        retired_in="v0.2.102",
        replacement="",
    ),
    RetiredRegistration(
        event="PreToolUse",
        kind=KIND_HOOK_SCRIPT,
        target="pre-diagram-path-validation.ps1",
        reason=(
            "the diagrams integrations (mermaid + excalidraw) were removed "
            "in v0.2.102; the script no longer ships, so the registration "
            "invokes a file the bundle update deletes"
        ),
        retired_in="v0.2.102",
        replacement="",
    ),
    RetiredRegistration(
        event="PostToolUse",
        kind=KIND_HOOK_SCRIPT,
        target="post-file-delete.sh",
        reason=(
            "the diagram-delete cascade hook was removed in v0.2.102 with "
            "the diagrams integrations (async_only: a synchronous "
            "registration of this script is the user's own and is never "
            "matched); the script no longer ships and the dispatcher no "
            "longer routes to it"
        ),
        retired_in="v0.2.102",
        replacement="",
        async_only=True,
    ),
    RetiredRegistration(
        event="PostToolUse",
        kind=KIND_HOOK_SCRIPT,
        target="post-file-delete.ps1",
        reason=(
            "the diagram-delete cascade hook was removed in v0.2.102 with "
            "the diagrams integrations (async_only: a synchronous "
            "registration of this script is the user's own and is never "
            "matched); the script no longer ships and the dispatcher no "
            "longer routes to it"
        ),
        retired_in="v0.2.102",
        replacement="",
        async_only=True,
    ),
    # v0.2.102 W6-K (owner ruling 2026-10-11): the W6-F `resume`
    # registration of the re-inject hook is withdrawn — a resumed chat
    # already carries CONTEXT_STATE in its context, so re-injecting it
    # duplicates the whole block. Matcher-scoped (group_matcher="resume"):
    # the `startup` and `compact` groups of the SAME script keep firing, so
    # this row must never match them.
    RetiredRegistration(
        event="SessionStart",
        kind=KIND_HOOK_SCRIPT,
        target="compact-context-reinject.sh",
        reason=(
            "the SessionStart `resume` re-inject registration was withdrawn "
            "in v0.2.102 (owner 2026-10-11): a resumed chat already has "
            "CONTEXT_STATE in context; only the startup and compact "
            "groups keep firing"
        ),
        retired_in="v0.2.102",
        replacement=(
            "compact-context-reinject under the startup and compact "
            "matchers (unchanged)"
        ),
        group_matcher="resume",
    ),
    RetiredRegistration(
        event="SessionStart",
        kind=KIND_HOOK_SCRIPT,
        target="compact-context-reinject.ps1",
        reason=(
            "the SessionStart `resume` re-inject registration was withdrawn "
            "in v0.2.102 (owner 2026-10-11): a resumed chat already has "
            "CONTEXT_STATE in context; only the startup and compact "
            "groups keep firing"
        ),
        retired_in="v0.2.102",
        replacement=(
            "compact-context-reinject under the startup and compact "
            "matchers (unchanged)"
        ),
        group_matcher="resume",
    ),
    # v0.2.102 W6-C2 (census F9): `subagent-start-suggest` read the agent's
    # launch prompt from the SubagentStart payload, which carries only
    # session_id / agent_id / agent_type (probe 2026-10-13, Claude Code
    # 2.1.285) — it exited on an empty prompt at every launch, so its
    # promised suggestions never reached any subagent. SUPERSEDED: the same
    # keyword matcher now runs on the PreToolUse(Agent) side, where the
    # brief exists, and its suggestions ride the agent brief's
    # `updatedInput` (hook_context_router.py, `agent` surface). The scripts
    # no longer ship, so the registration would invoke a deleted file.
    *(
        RetiredRegistration(
            event="SubagentStart",
            kind=KIND_HOOK_SCRIPT,
            target=f"subagent-start-suggest.{ext}",
            reason=(
                "the SubagentStart payload carries no launch prompt, so the "
                "hook never produced a suggestion; the script no longer "
                "ships"
            ),
            retired_in="v0.2.102",
            replacement=(
                "agent-brief-kg-inject (PreToolUse Agent|Task): the context "
                "router appends the keyword matcher's agent/skill "
                "suggestions to the brief it rewrites"
            ),
        )
        for ext in ("sh", "ps1")
    ),
    # ── the inline py_compile registration, retired in v0.2.75 ─────────────
    #
    # cb0ffb4e (2026-05-08) replaced the older `CLAUDE_TOOL_ARG_PATH` form
    # with these stdin-JSON one-liners; 94f78f82 (shipped in v0.2.75)
    # replaced THAT with the named, VCT_DISABLE_HOOKS-guarded and
    # env-scrubbed `py-compile-check.{sh,ps1}` pair. The inline entry has no
    # `.claude/hooks/` script for the supersede pass to key on, so every
    # install that ever carried it kept it firing beside the named hook.
    # Field evidence (the owner's v0.2.105 "Update all" report, 2026-11-05):
    # the Linux spelling is still registered in several projects and runs on
    # every `Write`. KIND_COMMAND: byte-equal after normalisation only — a
    # user's own compile command that differs by one character stays.
    RetiredRegistration(
        event="PostToolUse",
        kind=KIND_COMMAND,
        target=normalize_command(
            'python3 -c "import json,sys,py_compile; '
            "d=json.loads(sys.stdin.read()) if not sys.stdin.isatty() else {}; "
            "fp=d.get('tool_input',{}).get('file_path',''); "
            'py_compile.compile(fp) if fp else None" 2>&1 || echo "Syntax error"'
        ),
        reason=(
            "the inline py_compile one-liner was superseded in v0.2.75 by "
            "the named py-compile-check hook: it carried no "
            "VCT_DISABLE_HOOKS guard (so the documented opt-out was "
            "incomplete), ran with an unscrubbed environment, was not "
            "supersedable by a bundle update (no hook-script identity), and "
            "printed a fixed \"Syntax error\" on ANY failure — including "
            "malformed stdin, which is not a syntax error"
        ),
        retired_in="v0.2.75",
        replacement=(
            ".claude/hooks/py-compile-check.sh (the named hook — "
            "VCT_DISABLE_HOOKS-guarded, env-scrubbed, and it reports the "
            "true compiler message)"
        ),
    ),
    RetiredRegistration(
        event="PostToolUse",
        kind=KIND_COMMAND,
        target=normalize_command(
            'powershell -NoProfile -Command "try { $payload = '
            "[Console]::In.ReadToEnd() | ConvertFrom-Json; $fp = "
            "$payload.tool_input.file_path; if ($fp) { python -m py_compile "
            '$fp 2>&1 } } catch { Write-Output \\"Syntax error\\" }"'
        ),
        reason=(
            "the Windows form of the same inline py_compile one-liner, "
            "superseded in v0.2.75 by the named py-compile-check hook for "
            "the same reasons (no VCT_DISABLE_HOOKS guard, unscrubbed env, "
            "not supersedable by a bundle update, a fixed \"Syntax error\" "
            "on any failure)"
        ),
        retired_in="v0.2.75",
        replacement=(
            ".claude/hooks/py-compile-check.ps1 (the named hook — "
            "VCT_DISABLE_HOOKS-guarded, env-scrubbed, and it reports the "
            "true compiler message)"
        ),
    ),
    # The OLDER `CLAUDE_TOOL_ARG_PATH` forms the stdin-JSON one-liners above
    # replaced (cb0ffb4e, 2026-05-08). Shipped by a028ab91 (Linux, then in
    # `settings.json.template`) and da830e45 (both OS templates) between
    # 2026-04-28 and 2026-05-08 — verbatim from `git show cb0ffb4e^:templates/
    # settings.json.{linux,windows}.template` line 247. No tag carries them
    # without cb0ffb4e, so only installs taken from `main` in that window
    # have them; Claude Code never sets that variable, so the Linux form
    # printed "Syntax error" on every Write. Same retirement as above.
    RetiredRegistration(
        event="PostToolUse",
        kind=KIND_COMMAND,
        target=normalize_command(
            "python -m py_compile \"$CLAUDE_TOOL_ARG_PATH\" 2>&1 || echo 'Syntax error'"
        ),
        reason=(
            "the first inline py_compile one-liner read a "
            "CLAUDE_TOOL_ARG_PATH variable Claude Code never sets, so it "
            "printed \"Syntax error\" on every Write; it was replaced on "
            "2026-05-08 and the inline form was superseded in v0.2.75 by the "
            "named py-compile-check hook"
        ),
        retired_in="v0.2.75",
        replacement=(
            ".claude/hooks/py-compile-check.sh (the named hook — "
            "VCT_DISABLE_HOOKS-guarded, env-scrubbed, and it reports the "
            "true compiler message)"
        ),
    ),
    RetiredRegistration(
        event="PostToolUse",
        kind=KIND_COMMAND,
        target=normalize_command(
            'powershell -NoProfile -Command "try { python -m py_compile '
            "$env:CLAUDE_TOOL_ARG_PATH } catch { Write-Output 'Syntax error' }\""
        ),
        reason=(
            "the Windows form of the first inline py_compile one-liner "
            "(an unset CLAUDE_TOOL_ARG_PATH variable), replaced on "
            "2026-05-08 and superseded in v0.2.75 by the named "
            "py-compile-check hook"
        ),
        retired_in="v0.2.75",
        replacement=(
            ".claude/hooks/py-compile-check.ps1 (the named hook — "
            "VCT_DISABLE_HOOKS-guarded, env-scrubbed, and it reports the "
            "true compiler message)"
        ),
    ),
)


def match_retired_registration(
    event: str,
    command: str,
    *,
    hook_identity: Optional[str],
    is_async: Optional[bool] = None,
    group_matcher: Optional[str] = None,
) -> Optional[RetiredRegistration]:
    """Return the retirement this ``(event, command)`` matches, or ``None``.

    Args:
        event: the settings.json hook event the command sits under.
        command: the hook's ``command`` string, verbatim from settings.json.
        hook_identity: the result of
            ``project_init._vco_hook_script_identity(command)`` — the
            ``.claude/hooks/<name>`` basename when the command INVOKES such a
            script, else ``None``. Required (keyword-only, no default) so a
            caller cannot silently skip the ``KIND_HOOK_SCRIPT`` half by
            forgetting an argument; ``None`` is the correct value for every
            command that invokes no shipped hook.
        is_async: (v0.2.101, review SF-3) the registration's ``"async"``
            flag — ``True``/``False`` when the caller can see it (the scrub
            walks the inner-hook dicts; the parked paths parse the entry
            blob), ``None`` when it cannot. Rows with ``async_only`` match
            ONLY on ``is_async is True``: no positive evidence, no removal.
            Callers WITH the evidence must pass it; omitting it silently
            degrades to the conservative leave-alone, never to a deletion.
        group_matcher: (v0.2.102 W6-K) the matcher of the GROUP the
            registration sits in, when the caller can see it (the scrub
            walks groups); ``None`` when it cannot. Rows with a non-empty
            ``group_matcher`` match ONLY on an exact equality — a scoped
            retirement never fires on evidence the caller does not have.

    The walk is deliberately not re-implemented beside this table:
    :func:`vco_hook_script_identity` — the one home for "which token is the
    script actually being run", shared with the launcher's hook editor via
    ``hooks_settings`` — is what keeps this table from developing its own,
    subtly different, opinion about what a user's hook looks like.

    Never raises: a malformed entry (non-string command, empty event) simply
    matches nothing.
    """
    if not event or not isinstance(event, str):
        return None
    if not command or not isinstance(command, str):
        return None
    normalized = normalize_command(command)
    for entry in RETIRED_REGISTRATIONS:
        if entry.event != event:
            continue
        if entry.async_only and is_async is not True:
            continue  # SF-3: only a positively-async registration matches
        if entry.group_matcher and group_matcher != entry.group_matcher:
            continue  # W6-K: a matcher-scoped retirement needs the group's
            # matcher as POSITIVE evidence — a caller that cannot see it
            # leaves the registration alone (same rule as async_only).
        if entry.kind == KIND_HOOK_SCRIPT:
            if hook_identity and hook_identity == entry.target:
                return entry
        elif entry.kind == KIND_COMMAND:
            if normalized and normalized == entry.target:
                return entry
    return None


# ── RESHAPED registrations (v0.2.101, review B2) ───────────────────────────
#
# See the module docstring's last paragraph for why this is a SIBLING table
# rather than more RETIRED_REGISTRATIONS rows.


#: Keys an older installer (or a hand-made registration) put on the INNER hook
#: and Claude Code does not read there: ``background`` (VCO shipped it until
#: v0.2.0; the key that works is ``async``) and ``matcher`` (it belongs to the
#: group). A registration that differs from another only in these runs exactly
#: the same way, so they never make it "the user's own setting".
UNREAD_HOOK_KEYS = frozenset({"background", "matcher"})


def hook_fields(hook: Any) -> dict:
    """The settings of an inner hook that change how it runs: its keys minus
    the invocation (``command`` / ``args``, compared through
    :func:`hook_command_key`) and minus :data:`UNREAD_HOOK_KEYS`. ``{}`` for a
    non-dict. The one definition behind "same shape" here and in
    ``settings_merge``."""
    if not isinstance(hook, dict):
        return {}
    return {k: v for k, v in hook.items()
            if k not in ("command", "args") and k not in UNREAD_HOOK_KEYS}


@dataclass(frozen=True)
class PriorShippedShape:
    """One registration SHAPE VCO shipped and has since reshaped, as DATA.

    Attributes:
        event: the settings.json hook event (``PreToolUse``, …).
        matcher: the group ``matcher`` VCO shipped it under, verbatim
            (``normalize_matcher`` form: absent == ``""``).
        target: the hook script BASENAME — the value
            :func:`vco_hook_script_identity` returns.
        command_key: :func:`hook_command_key` of the command. Every spelling
            VCO shipped for one script (the pre-v0.2.97 guard-prefixed and
            relative forms, the pre-v0.2.69 backslash ``.ps1`` path, the
            anchored form) collapses to ONE key, so one row covers every
            era of the same registration — and a command the user changed
            (an extra flag, a wrapper) does not.
        fields: the inner-hook keys :func:`hook_fields` keeps, exactly as
            shipped (``type``, ``timeout``, ``if``, ``async`` …), as sorted
            ``(key, value)`` pairs. Matching is dict EQUALITY: a user who
            changed the timeout or added a key made the registration theirs.
        shipped: the releases that shipped this shape (audit prose).
        retired_in: the release whose template replaced it.
        reason: why the shape changed, for the audit row.
        replacement: what the merge installs instead, for the audit row.
    """

    event: str
    matcher: str
    target: str
    command_key: str
    fields: Tuple[Tuple[str, Any], ...]
    shipped: str
    retired_in: str
    reason: str
    replacement: str

    @property
    def audit_replacement(self) -> str:
        """Same contract as :attr:`RetiredRegistration.audit_replacement` —
        the envelope/audit emitters read reshape records through it."""
        return self.replacement

    def matches(self, event: str, matcher: str, hook: Any) -> bool:
        """True when ``hook`` (an inner-hook dict under ``matcher`` in
        ``event``) IS this shipped shape. Never raises."""
        # v0.2.102 W5-D: a group whose matcher the merge already widened
        # (MATCHER_MIGRATIONS) still carries this shipped shape.
        if event != self.event or matcher not in (
                self.matcher, migrated_matcher(self.event, self.matcher, self.target)):
            return False
        if not isinstance(hook, dict):
            return False
        cmd = hook_command_text(hook)
        if not cmd:
            return False
        if vco_hook_script_identity(hook) != self.target:
            return False
        if hook_command_key(hook) != self.command_key:
            return False
        return hook_fields(hook) == dict(self.fields)


def _v02101_reshape_rows() -> Tuple[PriorShippedShape, ...]:
    """The two v0.2.101 reshapes, per OS flavour (captured from the
    v0.2.52–v0.2.100 tagged templates: these key sets never changed across
    those 49 releases; only the command spelling did, which
    ``command_key`` absorbs).

      * ``pre-bash-context-inject`` — matcher ``Bash``, ``{type, timeout 8}``,
        no ``if``: one handler that spawned on EVERY Bash call. v0.2.101
        ships it as an ``if``-filtered group (one handler per READ/SEARCH
        verb rule, timeout 10) so routine commands spawn nothing.
      * ``pre-edit-context-inject`` — matcher ``Edit``,
        ``{type, timeout 8, if Edit(*)}``. v0.2.101 raises the timeout to 10
        (above the router's inner budget, so the router — not the harness —
        decides when to stop).
    """
    rows = []
    flavours = (
        ("sh", 'bash "${{CLAUDE_PROJECT_DIR:-.}}/.claude/hooks/{script}"'),
        ("ps1", 'powershell -NoProfile -ExecutionPolicy Bypass -File '
                '"${{CLAUDE_PROJECT_DIR}}/.claude/hooks/{script}"'),
    )
    for ext, cmd_fmt in flavours:
        bash_script = f"pre-bash-context-inject.{ext}"
        edit_script = f"pre-edit-context-inject.{ext}"
        rows.append(PriorShippedShape(
            event="PreToolUse", matcher="Bash", target=bash_script,
            command_key=hook_command_key(cmd_fmt.format(script=bash_script)),
            fields=(("timeout", 8), ("type", "command")),
            shipped="v0.2.52–v0.2.100",
            retired_in="v0.2.101",
            reason=(
                "the single if-less Bash handler spawned the hook on EVERY "
                "Bash command; v0.2.101 registers it as an if-filtered "
                "handler group so commands the classifier cannot use spawn "
                "no hook process at all"
            ),
            replacement=(
                f"the current template's if-filtered {bash_script} handler "
                f"group (matcher Bash, one handler per read/search verb rule)"
            ),
        ))
        rows.append(PriorShippedShape(
            event="PreToolUse", matcher="Edit", target=edit_script,
            command_key=hook_command_key(cmd_fmt.format(script=edit_script)),
            fields=(("if", "Edit(*)"), ("timeout", 8), ("type", "command")),
            shipped="v0.2.52–v0.2.100",
            retired_in="v0.2.101",
            reason=(
                "an 8 s harness timeout is not above the context router's "
                "own inner budget plus interpreter startup, so cold runs "
                "were killed by the harness and silently lost their "
                "injection"
            ),
            replacement=(
                f"the current template's {edit_script} registration "
                f"(matcher Edit, same if rule, raised timeout)"
            ),
        ))
    return tuple(rows)


def _v02102_reshape_rows() -> Tuple[PriorShippedShape, ...]:
    """The v0.2.102 W6-Q reshape, per OS flavour: ``worktree-guard`` under
    ``WorktreeCreate`` (no matcher), ``{type, timeout 3}`` since v0.2.71.

    v0.2.102 makes the hook build a snapshot commit of the working tree when
    the repository has no commits yet (``git add -A`` through a throwaway
    index), on top of the ``git worktree add`` checkout it always ran. A
    harness kill at 3 s fails the create, and a failed WorktreeCreate means
    the ``isolation: worktree`` agent cannot launch at all. The template
    registration therefore carries NO ``timeout``: Claude Code's command-hook
    default (600 s) applies, so a slow-but-working ``git worktree add`` on a
    very large repository (including a lane reservation's, v0.2.102 W6-AA) is
    never killed by a VCO-chosen bound (the hook only runs once per isolated
    launch).
    """
    rows = []
    flavours = (
        ("sh", 'bash "${{CLAUDE_PROJECT_DIR:-.}}/.claude/hooks/{script}"'),
        ("ps1", 'powershell -NoProfile -ExecutionPolicy Bypass -File '
                '"${{CLAUDE_PROJECT_DIR}}/.claude/hooks/{script}"'),
    )
    # v0.2.102 W6-C2 (census L1/L2/L5; owner ruling 2026-10-13 "never kill
    # slow-but-working jobs"): three registrations whose explicit timeout
    # could kill real work. The templates now carry NO timeout for them, so
    # the harness default applies:
    #   * subagent-stop-reconcile (SubagentStop, 2 s): the foreground now
    #     only parses + hands the work to a detached job, but a 2 s bound
    #     had killed the diff/reap/sync mid-run;
    #   * subagent-start-kg-inject (SubagentStart, 5 s): the synchronous
    #     shared-tree snapshot (up to 50 000 files) must finish before the
    #     agent's first edit — a kill left the reconciler log-only;
    #   * pre-compact-save (PreCompact, 5 s; group matcher `auto` before
    #     W6-D's widening to `*`): `git status` + the recent-file walk on a
    #     very large repository.
    timeout_rows = (
        ("SubagentStop", "", "subagent-stop-reconcile", 2, "through v0.2.101",
         "a 2 s harness timeout killed the reconcile (snapshot diff, worktree "
         "reap, KG sync) mid-run, losing its later steps and able to leave a "
         "half-removed worktree"),
        ("SubagentStart", "", "subagent-start-kg-inject", 5, "through v0.2.101",
         "a 5 s harness timeout could kill the synchronous shared-tree "
         "snapshot on a large tree or slow disk, leaving the SubagentStop "
         "reconciler without its baseline"),
        ("PreCompact", "auto", "pre-compact-save", 5, "through v0.2.101",
         "a 5 s harness timeout could kill the pre-compaction snapshot "
         "(`git status` + the recent-file walk) on a very large repository"),
    )
    for ext, cmd_fmt in flavours:
        for event, matcher, stem, old_timeout, shipped, why in timeout_rows:
            script = f"{stem}.{ext}"
            rows.append(PriorShippedShape(
                event=event, matcher=matcher, target=script,
                command_key=hook_command_key(cmd_fmt.format(script=script)),
                fields=(("timeout", old_timeout), ("type", "command")),
                shipped=shipped,
                retired_in="v0.2.102",
                reason=why,
                replacement=(
                    f"the current template's {script} registration ({event}, "
                    f"no explicit timeout: the harness default applies)"
                ),
            ))
    for ext, cmd_fmt in flavours:
        script = f"worktree-guard.{ext}"
        rows.append(PriorShippedShape(
            event="WorktreeCreate", matcher="", target=script,
            command_key=hook_command_key(cmd_fmt.format(script=script)),
            fields=(("timeout", 3), ("type", "command")),
            shipped="v0.2.71–v0.2.101",
            retired_in="v0.2.102",
            reason=(
                "a 3 s harness timeout can kill the worktree create (a "
                "checkout, plus a working-tree snapshot in a repository with "
                "no commits), and a failed create leaves the isolated agent "
                "unlaunchable"
            ),
            replacement=(
                f"the current template's {script} registration "
                f"(WorktreeCreate, no explicit timeout: the harness default "
                f"applies)"
            ),
        ))
    return tuple(rows)


#: v0.2.110 (lane HOOKS): the if-rules v0.2.101–v0.2.109 shipped, one
#: handler each. The rule sets only ever GREW across those releases, so the
#: v0.2.109 lists are every rule any of them shipped (pre-bash-context-inject
#: was matcher ``Bash`` in v0.2.101; the matcher migration moves such a group
#: to ``Bash|PowerShell`` before a row is matched).
_V02109_PRE_BASH_IF_RULES: Tuple[str, ...] = (
    "Bash(cat *)", "Bash(head *)", "Bash(tail *)", "Bash(sed *)",
    "Bash(grep *)", "Bash(rg *)", "Bash(git show*)", "Bash(git grep*)",
    "Bash(git diff*)", "Bash(git log*)", "Bash(less *)", "Bash(more *)",
    "Bash(diff *)", "Bash(bat *)", "Bash(nl *)", "Bash(awk *)", "Bash(ag *)",
    "Bash(ack *)", "Bash(egrep *)", "Bash(fgrep *)", "Bash(git blame*)",
    "Bash(perl *)", "Bash(ruby *)", "Bash(cd *)", "Bash(tee *)", "Bash(cp *)",
    "Bash(mv *)", "Bash(echo *)", "Bash(printf *)",
    "PowerShell(Get-Content *)", "PowerShell(Select-String *)",
    "PowerShell(Set-Location *)", "PowerShell(Push-Location *)",
    "PowerShell(Copy-Item *)", "PowerShell(Move-Item *)",
    "PowerShell(Set-Content *)", "PowerShell(Add-Content *)",
    "PowerShell(Out-File *)", "PowerShell(Tee-Object *)",
    "PowerShell(Write-Output *)", "PowerShell(rg *)",
    "PowerShell(git show*)", "PowerShell(git grep*)", "PowerShell(git diff*)",
    "PowerShell(git log*)", "PowerShell(git blame*)",
)
_V02109_WAIT_GUARD_IF_RULES: Tuple[str, ...] = (
    "Bash(sleep *)", "Bash(watch *)", "Bash(tail *)", "Bash(while *)",
    "Bash(until *)", "Bash(timeout *)", "Bash(cat *)", "Bash(head *)",
    "Bash(ls *)", "Bash(wc *)", "Bash(grep *)", "Bash(bash *)", "Bash(sh *)",
    "Bash(source *)", "Bash(. *)", "Bash(./*)", "Bash(eval *)",
    "Bash(coproc *)", "Bash(case *)", "Bash(true)", "Bash(:)", "Bash(echo *)",
)


def _v02110_reshape_rows() -> Tuple[PriorShippedShape, ...]:
    """The v0.2.110 reshapes (lane HOOKS), per OS flavour.

    * ONE process per hook per tool call: every if-rule handler of
      ``pre-bash-context-inject`` (``Bash|PowerShell``) and of
      ``wait-guard`` (``Bash``) becomes the template's single if-less
      handler. Claude Code starts one process per MATCHING handler, so the
      groups started up to 29 + 21 processes for one compound command on a
      measured Windows machine; the hooks now prefilter the command
      themselves (``vco_lib.hook_prefilter``). The reshape pass delivers the
      template's handler once and drops every other rule handler (its
      replacement is empty once the handler is present).
    * Raised harness timeouts (shipped values are long by design; a cold
      PowerShell under load measured 3–22 s where the hooks were cancelled):
      the guards whose kill means an unchecked action to 15 s, the
      prompt-time hooks to 10 s.
    """
    rows = []
    flavours = (
        ("sh", 'bash "${{CLAUDE_PROJECT_DIR:-.}}/.claude/hooks/{script}"{args}'),
        ("ps1", 'powershell -NoProfile -ExecutionPolicy Bypass -File '
                '"${{CLAUDE_PROJECT_DIR}}/.claude/hooks/{script}"{args}'),
    )
    tool_args = ' "$CLAUDE_TOOL_NAME" "$CLAUDE_USER_MESSAGE"'
    groups = (
        ("pre-bash-context-inject", "Bash|PowerShell", "", 10,
         _V02109_PRE_BASH_IF_RULES),
        ("wait-guard", "Bash", " pretooluse", 10, _V02109_WAIT_GUARD_IF_RULES),
    )
    for ext, cmd_fmt in flavours:
        for stem, matcher, args, timeout, rules in groups:
            script = f"{stem}.{ext}"
            key = hook_command_key(cmd_fmt.format(script=script, args=args))
            for rule in rules:
                rows.append(PriorShippedShape(
                    event="PreToolUse", matcher=matcher, target=script,
                    command_key=key,
                    fields=(("if", rule), ("timeout", timeout),
                            ("type", "command")),
                    shipped="v0.2.101–v0.2.109",
                    retired_in="v0.2.110",
                    reason=(
                        "one handler per if rule made Claude Code start one "
                        "process per matching rule — dozens for one compound "
                        "command — and the security hook beside them was "
                        "cancelled for lack of CPU; the hook now filters the "
                        "command itself"
                    ),
                    replacement=(
                        f"the current template's single {script} handler "
                        f"(matcher {matcher}, no if rule)"
                    ),
                ))
    # (event, matcher, stem, args, old timeout, shipped-in, why)
    timeout_rows = (
        ("PreToolUse", "*", "pre-tool-use", tool_args, 3,
         "the security hook (SSRF guard, shell-injection scan, kill guard, "
         "Build Anchor) answers in ~0.3 s alone but was cancelled on 58% of "
         "the calls of a loaded Windows machine at 3 s; a cancelled run checks "
         "nothing"),
        ("PreToolUse", "Bash|PowerShell", "pre-vercel-token-guard", tool_args, 2,
         "a token guard cancelled at 2 s (measured median 5 s under load) "
         "checks nothing"),
        ("PreToolUse", "Bash|PowerShell", "lean-ctx-rewrite", "", 5,
         "the kill guard's runtime layer rides in this hook; cancelled at 5 s "
         "(measured median 8.6 s under load) it checks nothing"),
        ("PreToolUse", "PowerShell", "wait-guard", " pretooluse", 10,
         "a guard whose kill lets the wait it judges run"),
        ("PreToolUse", "ScheduleWakeup|CronCreate", "wait-guard", " pretooluse", 10,
         "a guard whose kill lets the wake-up it judges run"),
        ("UserPromptExpansion", "loop|schedule", "wait-guard", " record-expansion", 10,
         "the /loop or /schedule unlock is lost when this recorder is killed"),
        ("UserPromptSubmit", "", "user-prompt-submit-reminder", "", 2,
         "a cold PowerShell run measured ~1 s alone and was cancelled at 2 s "
         "under load"),
        ("UserPromptSubmit", "", "agent-skill-keyword-suggest", "", 2,
         "cancelled at 2 s under load (measured median 3.1 s)"),
        ("UserPromptSubmit", "", "diff-context-inject", "", 3,
         "cancelled at 3 s under load (measured median 4.1 s), losing the "
         "CONTEXT_STATE diff"),
        ("UserPromptSubmit", "", "kg-update-nudge", "", 4,
         "cancelled at 4 s under load (measured median 5.1 s)"),
        ("SessionStart", "compact", "kg-update-nudge", "", 4,
         "cancelled at 4 s under load (measured median 5.1 s)"),
        ("SessionStart", "startup", "context-size-check", "", 2,
         "a 2 s bound is below a cold PowerShell start under load"),
    )
    for ext, cmd_fmt in flavours:
        for event, matcher, stem, args, old, why in timeout_rows:
            script = f"{stem}.{ext}"
            rows.append(PriorShippedShape(
                event=event, matcher=matcher, target=script,
                command_key=hook_command_key(
                    cmd_fmt.format(script=script, args=args)),
                fields=(("timeout", old), ("type", "command")),
                shipped="through v0.2.109",
                retired_in="v0.2.110",
                reason=why,
                replacement=(
                    f"the current template's {script} registration ({event}, "
                    f"raised timeout)"
                ),
            ))
    # The wait-guard Read handler keeps its `Read(*)` rule; only its timeout
    # moves.
    for ext, cmd_fmt in flavours:
        script = f"wait-guard.{ext}"
        rows.append(PriorShippedShape(
            event="PreToolUse", matcher="Read", target=script,
            command_key=hook_command_key(
                cmd_fmt.format(script=script, args=" pretooluse")),
            fields=(("if", "Read(*)"), ("timeout", 10), ("type", "command")),
            shipped="v0.2.102–v0.2.109",
            retired_in="v0.2.110",
            reason="a guard whose kill lets the repeat it judges run",
            replacement=(
                f"the current template's {script} Read registration "
                f"(same if rule, raised timeout)"
            ),
        ))
    return tuple(rows)


def _v02113_reshape_rows() -> Tuple[PriorShippedShape, ...]:
    """The v0.2.113 reshapes, per OS flavour (owner, 2026-12-23: raised
    timeouts must reach every existing project, from any earlier version).

    * The seven context-injection hooks go from 10 s to 30 s: Claude Code's
      own ``hook_cancelled`` records show them killed at 8-10 s on a busy
      machine, where the 5 s query-slot wait and a slow interpreter start
      add up.
    * Shapes earlier raises left undeclared, so projects kept the old bound:
      ``pre-vercel-token-guard`` with the ``if`` rule v0.2.0-v0.2.79 shipped
      (2 s), the v0.1.x spellings (an extra ``$CLAUDE_TOOL_ARGS`` argument),
      and the six registrations v0.2.102-v0.2.106 shipped without a timeout.
      Without one Claude Code applies 600 s, but only 30 s on
      UserPromptSubmit (measured on 2.1.355).
    * ``stop-failure-notify`` goes from 5 s to 60 s: it also files the record
      of a stopped subagent, and a cold interpreter on a loaded machine does
      not start twice in 5 s.
    * Three shapes whose timeout never moved but whose ``if`` rule kept the
      hook from running where the template registers it: a multi-rule ``if``
      never matches, and ``Write(*.py)`` skips every Edit.

    ``tests/test_v02113_hook_timeouts_reach_projects.py`` merges every shape
    in the shipped history, so a raise whose old shape is not declared here
    turns red.
    """
    user_args = ' "$CLAUDE_TOOL_NAME" "$CLAUDE_USER_MESSAGE"'
    tool_args = user_args + ' "$CLAUDE_TOOL_ARGS"'
    edit_args = ' "$CLAUDE_TOOL_NAME" "$CLAUDE_TOOL_ARGS"'
    path_arg = ' "$CLAUDE_TOOL_ARG_FILE_PATH"'
    slow = ("killed at 8-10 s on a busy machine (the 5 s query-slot wait plus "
            "a slow interpreter start), losing the injection")
    unbounded = ("registered without a timeout, so it ran on Claude Code's "
                 "default, which the template states as 600 s since v0.2.107 "
                 "(on UserPromptSubmit the default is only 30 s)")
    vercel = ("a token guard cancelled at 2 s checks nothing; the raise to "
              "15 s did not reach this shape")
    early = ("the first releases' spelling of this registration, which no "
             "later timeout raise reached")
    one_rule = ("Claude Code reads one permission rule per `if`, so the "
                "two-rule form never matched and the hook never ran")
    vercel_if = "Bash(*vercel*--token*)"
    shell = "Bash|PowerShell"
    # (event, matcher, stem, arguments, fields besides `type`, shipped-in, why)
    table: Tuple[Tuple[str, str, str, str, dict, str, str], ...] = (
        ("PreToolUse", shell, "pre-bash-context-inject", "",
         {"timeout": 10}, "v0.2.110–v0.2.112", slow),
        ("PreToolUse", "Edit", "pre-edit-context-inject", "",
         {"timeout": 10, "if": "Edit(*)"}, "v0.2.101–v0.2.112", slow),
        ("PreToolUse", "Write", "pre-write-context-inject", "",
         {"timeout": 10, "if": "Write(*)"}, "v0.2.101–v0.2.112", slow),
        ("PreToolUse", "Grep", "grep-context-inject", "",
         {"timeout": 10}, "v0.2.101–v0.2.112", slow),
        ("PreToolUse", "Agent|Task", "agent-brief-kg-inject", "",
         {"timeout": 10}, "v0.2.101–v0.2.112", slow),
        ("PostToolUse", "Read", "read-context-inject", "",
         {"timeout": 10}, "v0.2.101–v0.2.112", slow),
        ("UserPromptSubmit", "", "prompt-context-inject", "",
         {"timeout": 10}, "v0.2.102–v0.2.112", slow),
        ("PreCompact", "*", "pre-compact-save", "", {},
         "v0.2.102–v0.2.106", unbounded),
        ("UserPromptSubmit", "", "agent-alerts-deliver", "", {},
         "v0.2.102–v0.2.106", unbounded),
        ("PostToolUse", "*", "agent-alerts-deliver", "", {},
         "v0.2.102–v0.2.106", unbounded),
        ("SubagentStart", "", "subagent-start-kg-inject", "", {},
         "v0.2.102–v0.2.106", unbounded),
        ("SubagentStop", "", "subagent-stop-reconcile", "", {},
         "v0.2.102–v0.2.106", unbounded),
        ("WorktreeCreate", "", "worktree-guard", "", {},
         "v0.2.102–v0.2.106", unbounded),
        ("PreToolUse", shell, "pre-vercel-token-guard", user_args,
         {"timeout": 2, "if": vercel_if}, "v0.2.0–v0.2.79", vercel),
        ("PreToolUse", shell, "pre-vercel-token-guard", tool_args,
         {"timeout": 2, "if": vercel_if}, "2026-05-08 (main)", vercel),
        ("PreToolUse", shell, "pre-vercel-token-guard", "",
         {"timeout": 2, "if": vercel_if},
         "v0.2.0–v0.2.10 (the root's own settings.json)", vercel),
        ("PreToolUse", shell, "pre-vercel-token-guard", tool_args,
         {"timeout": 2}, "v0.1.6", vercel),
        ("PreToolUse", "*", "pre-tool-use", tool_args,
         {"timeout": 3}, "v0.1.0–v0.1.6", early),
        ("PreToolUse", "Edit", "pre-edit-context-inject", edit_args,
         {"timeout": 8}, "v0.1.0–v0.1.6", early),
        ("PreToolUse", "Edit", "pre-edit-context-inject", "",
         {"timeout": 8}, "v0.1.x, command healed by a later update", early),
        ("PreToolUse", "Edit", "pre-edit-context-inject", edit_args,
         {"timeout": 8, "if": "Edit(*)"}, "2026-05-08 (main)", early),
        ("PostToolUse", "Edit|Write", "post-file-edit", path_arg,
         {"timeout": 5}, "v0.1.0–v0.1.6", early),
        ("PostToolUse", "Edit|Write", "post-tool-security", path_arg,
         {"timeout": 5}, "v0.1.0–v0.1.6", early),
        ("PostToolUse", "Edit|Write", "post-file-edit", path_arg,
         {"timeout": 5, "if": "Edit(*)|Write(*)"}, "2026-05-08 (main)", one_rule),
        ("PostToolUse", "Edit|Write", "post-tool-security", path_arg,
         {"timeout": 5, "if": "Edit(*)|Write(*)"}, "2026-05-08 (main)", one_rule),
        ("PostToolUse", "Edit|Write", "post-file-edit", "",
         {"timeout": 5, "if": "Edit(*)|Write(*)"}, "v0.2.0", one_rule),
        ("PostToolUse", "Edit|Write", "post-tool-security", "",
         {"timeout": 5, "if": "Edit(*)|Write(*)"}, "v0.2.0", one_rule),
        ("PostToolUse", "Edit|Write", "py-compile-check", "",
         {"timeout": 10, "if": "Write(*.py)"}, "v0.2.75–v0.2.79",
         "the rule keeps the syntax check from running after an Edit"),
        ("StopFailure", "", "stop-failure-notify", "",
         {"timeout": 5, "async": True}, "through v0.2.112",
         "the hook now also files the record of a subagent that died on a "
         "provider error; killed at 5 s, that record is lost"),
        ("StopFailure", "", "stop-failure-notify", "",
         {"timeout": 5}, "v0.1.0–v0.1.6", early),
    )
    flavours = (
        ("sh", 'bash "${{CLAUDE_PROJECT_DIR:-.}}/.claude/hooks/{script}"{args}'),
        ("ps1", 'powershell -NoProfile -ExecutionPolicy Bypass -File '
                '"${{CLAUDE_PROJECT_DIR}}/.claude/hooks/{script}"{args}'),
    )
    rows = []
    for ext, cmd_fmt in flavours:
        for event, matcher, stem, args, fields, shipped, why in table:
            script = f"{stem}.{ext}"
            rows.append(PriorShippedShape(
                event=event, matcher=matcher, target=script,
                command_key=hook_command_key(
                    cmd_fmt.format(script=script, args=args)),
                fields=tuple(sorted({"type": "command", **fields}.items())),
                shipped=shipped,
                retired_in="v0.2.113",
                reason=why,
                replacement=(
                    f"the current template's {script} registration ({event})"
                ),
            ))
    return tuple(rows)


#: The table. One row per (event, matcher, script) shape VCO shipped and
#: has since reshaped. ``tests/test_v02101_settings_reshape.py`` pins every
#: row to BOTH settings templates: the template must still ship the script
#: under the row's matcher (else the row is dead), and its shape must differ
#: from the row (else there is nothing to reshape).
PRIOR_SHIPPED_SHAPES: Tuple[PriorShippedShape, ...] = (
    _v02101_reshape_rows() + _v02102_reshape_rows() + _v02110_reshape_rows()
    + _v02113_reshape_rows())


# ── MIGRATED matchers (v0.2.102 W5-D) ──────────────────────────────────────
#
# A shipped hook whose registration keeps its script, command and keys but
# whose GROUP MATCHER widened. v0.2.102 moves every shell-inspecting hook
# from ``Bash`` to ``Bash|PowerShell``: Claude Code on Windows without Git
# Bash has no Bash tool (the shell tool is ``PowerShell``), so a ``Bash``
# registration never fires there (vendor hooks doc, "PowerShell" tool).
# Neither table above can express that — the scrub needs a retired script,
# a reshape row an exact old shape — and the supersede pass compares
# commands only, so without this table an upgraded install would keep the
# ``Bash`` group forever (and gain no PowerShell twin rules).


@dataclass(frozen=True)
class MatcherMigration:
    """One group-matcher widening, as DATA.

    Attributes:
        event: the settings.json hook event.
        old: the matcher VCO shipped the group under (verbatim).
        new: the matcher the current template ships it under.
        targets: the hook-script BASENAMES (both OS flavours) whose groups
            move. A user group moves only when EVERY command in it is one
            of these — a group that also carries the user's own hook is
            theirs and is left exactly as it is.
        retired_in: the release that widened the matcher.
        reason: why, for readers of the table.
    """

    event: str
    old: str
    new: str
    targets: frozenset
    retired_in: str
    reason: str


def _matcher_migrations() -> Tuple[MatcherMigration, ...]:
    reason = (
        "Claude Code on Windows without Git Bash registers no Bash tool — "
        "its shell tool is PowerShell — so a hook matched on Bash alone "
        "never fired there; v0.2.102 matches Bash|PowerShell (vendor hooks "
        "doc) and the decision modules read PowerShell syntax"
    )

    def both(*stems: str) -> frozenset:
        return frozenset(f"{st}.{ext}" for st in stems for ext in ("sh", "ps1"))

    return (
        MatcherMigration(
            event="PreToolUse", old="Bash", new="Bash|PowerShell",
            # wait-guard is NOT here (review W5D-2): its Bash group keeps
            # matcher Bash with its if rules, and the PowerShell tool gets a
            # SEPARATE if-less `PowerShell` group, which the merge appends
            # like any new registration.
            targets=both("pre-vercel-token-guard", "pre-bash-context-inject"),
            retired_in="v0.2.102", reason=reason),
        MatcherMigration(
            event="PostToolUse", old="Bash", new="Bash|PowerShell",
            targets=both("post-bash-file-sync"),
            retired_in="v0.2.102", reason=reason),
        # v0.2.102 W6-D: PreCompact fires on BOTH triggers, but the `auto`
        # matcher never matched a manual /compact -- so after every manual
        # compact the reinject hook replayed a stale pre-compact snapshot
        # (measured: three manual compacts re-injected a snapshot dated
        # 2026-09-29). The vendor hooks doc gives PreCompact exactly two
        # matcher values, `manual` and `auto`; an omitted or `*` matcher
        # activates on every occurrence of the event.
        MatcherMigration(
            event="PreCompact", old="auto", new="*",
            targets=both("pre-compact-save"),
            retired_in="v0.2.102",
            reason=(
                "PreCompact has two matcher values, manual and auto (vendor "
                "hooks doc); `auto` alone never fired on a manual /compact, "
                "so the pre-compact snapshot went stale and the reinject "
                "hook replayed it after every manual compaction"
            )),
        # v0.2.105: the kill guard's runtime layer rides in lean-ctx-rewrite
        # (the ONE updatedInput emitter for shell tools — two rewriters for
        # one call conflict), so that hook must now also see PowerShell-tool
        # calls (Stop-Process / kill / spps / taskkill). Its lean-ctx stage
        # still steps aside for any tool but Bash.
        MatcherMigration(
            event="PreToolUse", old="Bash", new="Bash|PowerShell",
            targets=both("lean-ctx-rewrite"),
            retired_in="v0.2.105",
            reason=(
                "the kill guard's runtime rewrite lives in lean-ctx-rewrite "
                "(one updatedInput emitter per shell call) and must also see "
                "PowerShell-tool kills; compression itself stays Bash-only"
            )),
        # v0.2.104: Monitor left the wait-loop guard's self-wake group (it is
        # Claude Code's sanctioned streaming tool); an installed group keeps
        # the old matcher unless this row moves it.
        MatcherMigration(
            event="PreToolUse", old="ScheduleWakeup|CronCreate|Monitor",
            new="ScheduleWakeup|CronCreate",
            targets=both("wait-guard"),
            retired_in="v0.2.104",
            reason=(
                "Monitor is the sanctioned streaming tool, event-delivered "
                "rather than polled, so the wait-loop guard no longer "
                "registers on it"
            )),
        # v0.2.106 (review C-M1): py-compile-check also checks an Edit of a
        # .py file — edit_post_check names it the Edit checker, so a project
        # still on the v0.2.105 `Write` group would poll for a status record
        # no hook writes. Without this row an updated install kept `Write`.
        MatcherMigration(
            event="PostToolUse", old="Write", new="Edit|Write",
            targets=both("py-compile-check"),
            retired_in="v0.2.106",
            reason=(
                "an Edit can break a Python file as surely as a Write, and "
                "edit_post_check reports py_compile as the Edit checker; the "
                "Write-only group never ran it on an Edit"
            )),
        # v0.2.113: the matchers v0.1.x shipped. Claude Code matches a group
        # by tool name or regular expression; these are permission rules, and
        # as regular expressions they are invalid ("nothing to repeat"), so
        # the group never fired — and the merge, seeing the script registered,
        # never added the working one beside it.
        *(
            MatcherMigration(
                event=event, old=old, new=new, targets=both(*stems),
                retired_in="v0.2.113",
                reason=(
                    "v0.1.x wrote a permission rule where Claude Code expects "
                    "a tool-name matcher, so the hook never ran"
                ))
            for event, old, new, stems in (
                ("PreToolUse", "Bash(*vercel*--token*)", "Bash|PowerShell",
                 ("pre-vercel-token-guard",)),
                ("PreToolUse", "Edit(*)", "Edit", ("pre-edit-context-inject",)),
                ("PostToolUse", "Edit(*)|Write(*)", "Edit|Write",
                 ("post-file-edit", "post-tool-security")),
            )
        ),
    )


#: The table. ``tests/test_v02102_powershell_hooks.py`` pins every row to
#: BOTH settings templates (each target ships under ``new``, none under
#: ``old``).
MATCHER_MIGRATIONS: Tuple[MatcherMigration, ...] = _matcher_migrations()


def migrated_matcher(event: str, matcher: str, target: Optional[str]) -> str:
    """The matcher a ``(event, matcher, script)`` registration is migrated
    to — ``matcher`` itself when no row covers it. Never raises."""
    for row in MATCHER_MIGRATIONS:
        if row.event == event and row.old == matcher and target in row.targets:
            return row.new
    return matcher


def migration_sources(event: str, matcher: str, target: Optional[str]) -> Tuple[str, ...]:
    """The OLD matchers a :data:`MATCHER_MIGRATIONS` row moves a ``target``
    script's group FROM into ``matcher`` (its new matcher) in ``event`` —
    ``()`` when no row does. The inverse of :func:`migrated_matcher`, for the
    merge's append pass: a user group :func:`migrate_group_matcher` left
    under the old matcher (it carries the user's own hook too) still
    registers the script, so the template's group under the new matcher must
    not register it a second time (review R18 LOW-1). Never raises."""
    return tuple(row.old for row in MATCHER_MIGRATIONS
                 if row.event == event and row.new == matcher and target in row.targets)


def migrate_group_matcher(event: str, group: Any, template_matchers: Any) -> Optional[str]:
    """The new matcher for a user ``group`` of ``event``, or ``None`` when it
    must stay as it is.

    Moves only when (a) a :data:`MATCHER_MIGRATIONS` row covers the group's
    matcher, (b) EVERY inner hook is a command whose script identity is one
    of the row's targets (a group carrying anything else is the user's),
    and (c) ``template_matchers`` — identity → the matchers the CURRENT
    template ships it under in this event — has each identity under the new
    matcher (an older template is never "upgraded" past what it ships).
    Never raises."""
    if not isinstance(group, dict):
        return None
    matcher = group.get("matcher")
    inner = group.get("hooks")
    if not isinstance(matcher, str) or not isinstance(inner, list) or not inner:
        return None
    for row in MATCHER_MIGRATIONS:
        if row.event != event or row.old != matcher:
            continue
        idents = []
        for h in inner:
            cmd = hook_command_text(h) if isinstance(h, dict) else ""
            ident = vco_hook_script_identity(h) if cmd else None
            if ident is None or ident not in row.targets:
                idents = []
                break
            idents.append(ident)
        if idents and all(row.new in (template_matchers.get(i) or ()) for i in idents):
            return row.new
    return None


# ── SIBLING matchers (v0.2.104) ────────────────────────────────────────────
#
# A shipped hook that gained a SECOND registration of the same script, under
# a new matcher of the same event, beside the one it already had. The merge
# delivers the new group by itself (a script the template ships under several
# matchers is identified per (script, matcher)); what it cannot know is that
# a user who DISABLED the hook under the old matcher meant the new one too.
# This table says so, and :func:`vco_lib.parked_hooks.find_parked_match`
# reads it: a row parked under the sibling covers the added registration.
#
# The table is also the ONE home of "these registrations are one hook" for
# the launcher's Hooks tab (review R29): ``vco_lib.hooks_settings`` disables
# and restores a registration together with its declared siblings as ONE
# parked entry, and its ``list`` verb tells the tab which row an added
# registration folds into (``unit_of``). The Rust side reads those answers;
# it holds no copy of this table. The added registration is a verbatim twin
# of its sibling's inner hook (pinned by the template tests), which is what
# lets a restore re-create a missing twin from the sibling it mirrors.


@dataclass(frozen=True)
class MatcherSibling:
    """One added registration that mirrors an existing one, as DATA.

    Attributes:
        event: the settings.json hook event.
        matcher: the matcher of the ADDED group (verbatim).
        sibling: the matcher the same script already shipped under.
        targets: the hook-script BASENAMES (both OS flavours) concerned.
        added_in: the release that added the group.
        reason: why, for readers of the table.
    """

    event: str
    matcher: str
    sibling: str
    targets: frozenset
    added_in: str
    reason: str


MATCHER_SIBLINGS: Tuple[MatcherSibling, ...] = (
    MatcherSibling(
        event="SessionStart", matcher="resume|clear|compact", sibling="startup",
        targets=frozenset(f"session-start-ensure-hub.{ext}" for ext in ("sh", "ps1")),
        added_in="v0.2.104",
        reason=(
            "VS Code restores existing chats after a reboot and a restored "
            "chat fires SessionStart with source `resume`, so a hub ensure "
            "registered under `startup` alone never ran after a reboot "
            "(owner 2026-10-22)"
        )),
)


def sibling_matchers(event: str, matcher: str, target: Optional[str]) -> Tuple[str, ...]:
    """The matchers a :data:`MATCHER_SIBLINGS` row says the ``(event,
    matcher, target)`` registration mirrors — ``()`` when none. Never raises."""
    return tuple(row.sibling for row in MATCHER_SIBLINGS
                 if row.event == event and row.matcher == matcher and target in row.targets)


def added_sibling_matchers(event: str, matcher: str, target: Optional[str]) -> Tuple[str, ...]:
    """The inverse of :func:`sibling_matchers`: the matchers of the
    registrations :data:`MATCHER_SIBLINGS` ADDED beside the ``(event,
    matcher, target)`` one — ``()`` when none. Never raises."""
    return tuple(row.matcher for row in MATCHER_SIBLINGS
                 if row.event == event and row.sibling == matcher and target in row.targets)


def unit_matchers(event: str, matcher: str, target: Optional[str]) -> Tuple[str, ...]:
    """Every OTHER matcher whose registration of ``target`` under ``event``
    forms one user-visible hook with the ``matcher`` one, in either
    direction of a :data:`MATCHER_SIBLINGS` row — ``()`` when none. Never
    raises."""
    out = list(sibling_matchers(event, matcher, target))
    out += [m for m in added_sibling_matchers(event, matcher, target) if m not in out]
    return tuple(out)


def vco_shipped_hook_scripts() -> frozenset:
    """Every hook-script BASENAME this table knows VCO once shipped — the
    script targets of :data:`RETIRED_REGISTRATIONS` (``KIND_HOOK_SCRIPT``
    rows only) and of :data:`PRIOR_SHIPPED_SHAPES`.

    v0.2.105. The settings merge folds duplicate hook groups that survived
    an update, and it may only fold a group whose every command is a
    VCO-shipped hook. The CURRENT template supplies the live half of that
    set; this supplies the half that no longer ships — a registration the
    scrub has not removed yet (a script retired in this very release, or a
    group whose shape the scrub does not match) is still VCO's, never the
    user's. Read by ``vco_lib.settings_merge`` alone; parsed from the one
    table, so a new retirement row needs no second edit.
    """
    scripts = {row.target for row in RETIRED_REGISTRATIONS
               if row.kind == KIND_HOOK_SCRIPT}
    scripts |= {row.target for row in PRIOR_SHIPPED_SHAPES}
    return frozenset(scripts)


def match_prior_shipped_shape(
    event: str, matcher: str, hook: Any,
) -> Optional[PriorShippedShape]:
    """The :data:`PRIOR_SHIPPED_SHAPES` row ``hook`` equals, or ``None``.
    ``matcher`` is the group's ``normalize_matcher`` value. Never raises."""
    for row in PRIOR_SHIPPED_SHAPES:
        if row.matches(event, matcher, hook):
            return row
    return None


# ── the identity walk + the scrub (extracted from project_init, v0.2.95) ───
#
# Both moved here so the retirement TABLE, the MATCHERS it is matched with,
# and the SCRUB that applies them have ONE home — and so ``project_init``
# (under a line-count ratchet) keeps only a thin call site. The walk is
# unchanged from its v0.2.70 form; only its import of the anchor-walk
# primitive moved with it.

# A bare `.claude/hooks/<name>.{sh,ps1}` token (with optional `${VAR}/` /
# `%VAR%/` / path prefix ahead of `.claude/`, no embedded whitespace), with the
# capture group on the basename. Anchored to the FULL token (the token has
# already been split on whitespace + de-quoted by the caller).
_HOOK_TOKEN_RE = re.compile(
    r"^(?:[^\s]*/)?\.claude/hooks/([A-Za-z0-9][A-Za-z0-9._-]*\.(?:sh|ps1))$"
)


def vco_hook_script_identity(command: Any) -> Optional[str]:
    """Extract the canonical IDENTITY of a VCO-shipped hook command: the hook
    SCRIPT basename under `.claude/hooks/` (e.g. `ensure-containers.ps1`,
    `pre-tool-use.sh`), normalized across path-separator (`\\` vs `/`),
    `${...}` / `%...%` variable expansion, and quoting. Returns `None` when the
    command does NOT *invoke* a script under `.claude/hooks/` — i.e. it is a
    user's OWN custom hook, which must never be rewritten/dropped.

    v0.2.70 (Stream G): two commands with the SAME identity are the SAME VCO
    hook (one may be a stale form of the other, e.g. a backslash path
    pre-v0.2.70 vs the forward-slash form shipped now). This is the conservative
    matcher behind the supersede-not-stack merge.

    BLOCKER G-1 fix: the identity is resolved ONLY when `.claude/hooks/<name>`
    is the *invoked script*, NOT when it appears anywhere in the command string.
    A user command that merely *references* a VCO hook path as an ARGUMENT or a
    pipe/cat operand (e.g. `bash my-wrapper.sh --target .claude/hooks/x.sh` or
    `cat .claude/hooks/x.sh | grep foo`) is a CUSTOM user hook and returns
    `None` (never superseded/destroyed). A token is the invoked script iff it is
    (a) the first command-start token, (b) immediately follows a shell
    interpreter token (`bash`/`pwsh`/...), or (c) immediately follows a
    PowerShell `-File`/`-Command` flag. Tokens appearing later as arguments or
    after a pipe (without one of those anchors) are NOT invocations.
    """
    # The anchor-walk itself (which token is the script actually being RUN,
    # normalized across `\`/`/`, quoting and var-expansion) lives in
    # `vco_lib.hooks_settings.invoked_script_tokens` — imported at the top of
    # this module. Identity = the FIRST invocation-anchored token that is a
    # `.claude/hooks/<name>.{sh,ps1}` path; a command whose only such path sits
    # at an ARGUMENT position yields no anchored match and returns None, which
    # is the conservative "this is the user's own hook, never touch it" answer.
    for tok in invoked_script_tokens(command):
        m = _HOOK_TOKEN_RE.match(tok)
        if m:
            return m.group(1)
    return None


#: Leading ``NAME=value`` environment assignments at the start of a shell
#: command segment (start, or after ``&&`` / ``||`` / ``;`` / ``|``). Only an
#: unquoted value without whitespace is recognised; anything else is left as
#: it is, so the walk below simply does not see a run there (it under-reports,
#: never over-reports).
_ENV_PREFIX_RE = re.compile(
    r"(^|&&|\|\||;|\|)(\s*)(?:[A-Za-z_][A-Za-z0-9_]*=[^\s'\"]*\s+)+")
#: Shell control operators, longest first.
_CONTROL_OP_RE = re.compile(r"(&&|\|\||;|\|)")


def vco_hook_scripts_run(command: Any) -> list[str]:
    """Every ``.claude/hooks/<name>.{sh,ps1}`` script ``command`` actually
    RUNS — each one at an invocation anchor of the same walk as
    :func:`vco_hook_script_identity` (first token, after a control operator,
    after an interpreter or a PowerShell ``-File`` / ``-Command``), with a
    segment's leading ``NAME=value`` assignments skipped
    (``MY_FLAG=1 bash …/x.sh`` runs ``x.sh``). A path that is only an
    ARGUMENT (``test -x …/x.sh``, ``cat …/x.sh``, ``chmod +x …/x.sh``) is not
    a run and is not returned.

    For REPORTING only (the duplicate-group "runs twice" warning, v0.2.106):
    unlike the identity, a wrapped form here does count, but no fold or
    rewrite decision may use this — a wrapped command is the user's."""
    text = hook_command_text(command)
    if not text:
        return []
    # Shell reading, not the identity's: quotes JOIN their neighbours
    # (``"$CLAUDE_PROJECT_DIR"/.claude/hooks/x.sh`` is one word), and a
    # control operator glued to a word (``notify-me; bash …``) still ends
    # the segment.
    shellish = _CONTROL_OP_RE.sub(r" \1 ", text.replace('"', "").replace("'", ""))
    stripped = _ENV_PREFIX_RE.sub(lambda m: m.group(1) + m.group(2), shellish)
    out: list[str] = []
    for tok in invoked_script_tokens(stripped):
        m = _HOOK_TOKEN_RE.match(tok)
        if m and m.group(1) not in out:
            out.append(m.group(1))
    return out


def vco_hook_script_arguments(command: Any) -> Optional[Tuple[str, ...]]:
    """The tokens that FOLLOW the invoked ``.claude/hooks/<name>.{sh,ps1}``
    script in ``command`` — its trailing ARGUMENTS — or ``None`` when the
    command invokes no such script at an anchor position.

    v0.2.105 (review R1 SB-1). A user who adds an argument to a shipped hook
    command (``…/ensure-containers.sh --strict``) has edited it: the argument
    is theirs, so the settings merge must keep the command verbatim rather
    than replace it with the shipped spelling. Everything else about the
    command (the interpreter, the path spelling, the disable guard, a
    different number of spaces) is the SHIPPED form's business and still
    heals — only these post-script tokens decide "the user changed it".

    Same walk and same anchoring rule as :func:`vco_hook_script_identity`,
    so the two answers always describe the same script token."""
    for tok, args in invoked_script_arguments(command):
        if _HOOK_TOKEN_RE.match(tok):
            return args
    return None


def scrub_retired_registrations(user_hooks: dict) -> Tuple[dict, list]:
    """Drop every registration this module's table declares dead.

    v0.2.95. Retiring a hook has two halves — the SCRIPT stops shipping (the
    manifest reconcile deletes it) and the REGISTRATION stops firing. Only the
    first was ever done, because ``settings_merge.merge_hooks_block``
    recognises a VCO hook by its presence in the CURRENT template: the moment
    a hook stops being shipped, its stale registration stops being recognised
    as VCO's and is preserved byte-for-byte as "the user's own", forever. Two
    ``sync_knowledge_graph.py`` registrations VCO wrote in 2026-04/05 were
    still firing — and failing behind a `|| true` — on a live install a year
    later.

    So the retirement is DECLARED (the table in this module) and matched
    against what is on disk RIGHT NOW (ruling R26: state-keyed, never "what
    changed since the previous release").

    Walks EVERY user event, not only the events the template ships: a
    registration under an event VCO no longer ships would otherwise be
    unreachable — and unreachable is exactly the state this fixes.

    Removal shape: the matching inner hook is dropped; a group left with no
    inner hooks is pruned; an event left with no groups loses its key (the
    caller's merge re-creates it from the template when the template still
    ships that event, which is the correct current wiring).

    Conservative by construction: matching is delegated to
    :func:`match_retired_registration` with the identity from
    :func:`vco_hook_script_identity`, so a user command that merely mentions
    a retired path as an argument — or embeds a retired snippet inside a
    larger command — resolves to no match and is preserved verbatim.

    Returns ``(new_mapping, removals)``: a NEW dict (the input is never
    mutated) plus one ``{"event", "command", "retirement"}`` record per
    removal, for the caller's audit trail. Idempotent: a second run finds
    nothing to remove and returns an equal mapping, so the settings merge
    reports ``unchanged``.
    """
    out: dict = {}
    removals: list = []
    for event, entries in user_hooks.items():
        if not isinstance(entries, list):
            # Not the array shape this scrub understands — leave it exactly as
            # found (the same posture the merge takes for a malformed block).
            out[event] = entries
            continue
        kept_entries: list = []
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("hooks"), list):
                kept_entries.append(entry)
                continue
            kept_hooks: list = []
            dropped_any = False
            for h in entry["hooks"]:
                cmd = hook_command_text(h) if isinstance(h, dict) else ""
                match = None
                if cmd:
                    _async = h.get("async") if isinstance(h, dict) else None
                    # v0.2.113: until v0.2.0 the same registrations shipped
                    # with ``"background": true``, the key Claude Code never
                    # read. It is the same positive evidence of VCO's own
                    # async shape; without it these copies ran synchronously
                    # beside the dispatcher that runs the script too.
                    if _async is None and h.get("background") is True:
                        _async = True
                    match = match_retired_registration(
                        event, cmd,
                        hook_identity=vco_hook_script_identity(h),
                        # SF-3: the scrub SEES the inner-hook dict, so the
                        # async-only rows get their positive evidence here.
                        is_async=None if not isinstance(_async, bool) else _async,
                        # W6-K: the scrub walks GROUPS, so matcher-scoped
                        # rows get their evidence here too.
                        group_matcher=entry.get("matcher"),
                    )
                if match is None:
                    kept_hooks.append(h)
                    continue
                dropped_any = True
                removals.append(
                    {"event": event, "command": cmd, "retirement": match}
                )
            if not dropped_any:
                kept_entries.append(entry)
                continue
            if not kept_hooks:
                continue        # group is now empty → prune it
            new_entry = dict(entry)
            new_entry["hooks"] = kept_hooks
            kept_entries.append(new_entry)
        if kept_entries or not entries:
            out[event] = kept_entries
        # else: every group under this event was pruned → drop the event key.
    return out, removals


def removal_envelope_rows(removals: list) -> list:
    """The per-removal summary the bundle engine surfaces in its envelope.

    Built on BOTH paths (a dry-run reports what it WOULD remove); the
    caller writes the audit rows themselves only after a real write.
    """
    return [
        {
            "event": r["event"],
            "command": r["command"],
            "retired_in": r["retirement"].retired_in,
            "replacement": r["retirement"].audit_replacement,
        }
        for r in removals
    ]


def emit_removal_audit_rows(
    folder: Path, removals: list, *, log_auto: Any, log: Any,
) -> None:
    """One ``record_auto_resolution`` row per removal, then the count log.

    ``folder``, ``log_auto`` and ``log`` are the bundle engine's, passed in:
    the audit row needs the project FOLDER, which the pure merge helpers
    deliberately do not take, and both log channels are the engine's own
    closures. Bookkeeping only — a failure to record is logged as a warning
    and never fails the update.
    """
    from vco_lib import deferral_emit as _de
    # Lazy, to keep the module-load graph acyclic — the
    # ``vco_lib.bundle_skip_deferral`` precedent.
    try:
        for removal in removals:
            retirement = removal["retirement"]
            _de.record_auto_resolution(
                folder,
                # An auto-resolution-only condition id (no deferral row):
                # nothing was ever deferred here — the same shape
                # `codegraph_entity_rows_reconciled` already ships with.
                "bundle_retired_hook_registration",
                "removed_retired_hook_registration",
                f"removed the retired {removal['event']} registration "
                f"`{removal['command']}` from .claude/settings.json "
                f"(retired in {retirement.retired_in}: {retirement.reason}); "
                f"replaced by {retirement.audit_replacement}",
                log=log_auto,
            )
    except Exception as _exc:  # noqa: BLE001 — bookkeeping only
        log("4.bundle.settings", "warn",
            f"retired-registration auto-resolution record failed: {_exc}")
    log("4.bundle.settings", "info",
        f"removed {len(removals)} retired hook "
        f"registration(s) from settings.json",
        data={"count": len(removals)})


def carry_parked_async_disables(
    folder: Path,
    parked: Any,
    *,
    dry_run: bool = False,
    log_auto: Any = None,
    log: Any = None,
) -> list:
    """Carry the user's DISABLED retired async registrations across the
    v0.2.101 merge (review SF-2, the migration half).

    Pre-merge, disabling an async PostToolUse hook from the launcher parked
    its registration (bytes in ``launcher.db``). The merge retires that
    registration — and a retired registration the dispatcher replaces would
    otherwise come back ON: the routed sub-hook runs unless something says
    otherwise. So the bundle update reads the parked state it ALREADY holds
    for the merge (``parked`` is the caller's
    :class:`vco_lib.parked_hooks.ParkedHooksState`, duck-typed to keep this
    module's import graph acyclic) and unions the stem of every parked row
    that matches an ``async_only`` retirement into the per-project
    ``DISABLED_STEMS_ENV_KEY`` in ``<folder>/.claude/env`` — the same key
    both dispatcher siblings read and the Hooks tab writes, so a disable
    that predates the merge keeps working through it with ONE channel.

    Conservative throughout: an unreadable parked state carries nothing
    (the caller's merge already warns about it); a row without positive
    ``is_async`` evidence carries nothing (a user's own sync registration
    of a shipped script stays theirs — SF-3); a failed env write is a
    logged warning, never a failed update. Idempotent: stems already in
    the key are not re-added, the writer skips a no-op rewrite, and the
    return value is the list of NEWLY carried stems (empty on a repeat
    run). ``dry_run`` reports what WOULD be carried without writing —
    the envelope on both paths, same rule as the removals.

    Returns the newly-carried stems, in parked-row order.

    FAILURE (re-review SF-A): when the env-file write (or read) fails, the
    owed work is RECORDED — a :data:`CARRY_FAILED_CID` deferral row — and
    the classifier's ``carry_pending`` answer keeps the launcher's prune
    from releasing the parked bytes while that row is open, so a failed
    carry can never silently re-enable a sub-hook the user had turned off.
    The next update retries (this function runs on every update); a
    successful run closes the row, and the registry probe
    ``async_subhook_disable_carry_still_owed`` closes it on the hand-fix
    path too (same computation, one home — it can never clear an entry the
    next update would re-emit).
    """
    if parked is None or not getattr(parked, "readable", False):
        return []

    stems = _carry_candidate_stems(parked)
    existing = _read_disabled_stems(folder)
    if existing is None:
        # The env file exists but cannot be read — the same owed-work class
        # as a failed write. No evidence, no guess: record and keep.
        if stems:
            if log is not None:
                log("4.bundle.settings", "warn",
                    f"cannot read .claude/env to carry the parked async-hook "
                    f"disables ({DISABLED_STEMS_ENV_KEY}); the owed work is "
                    f"deferred")
            if not dry_run:
                _emit_carry_failed(
                    folder, stems,
                    "<project>/.claude/env cannot be read", log,
                )
        return []
    new = [s for s in stems if s not in existing]
    if dry_run:
        return new
    if new:
        from vco_lib import envfile  # lazy: keeps the module graph acyclic
        try:
            envfile.upsert_env_key(
                folder / ".claude" / "env",
                DISABLED_STEMS_ENV_KEY, ",".join(existing + new),
            )
        except OSError as exc:
            if log is not None:
                log("4.bundle.settings", "warn",
                    f"could not carry the parked async-hook disables into "
                    f".claude/env ({DISABLED_STEMS_ENV_KEY}): {exc}")
            _emit_carry_failed(folder, new, str(exc), log)
            return []
    # Landed (or nothing was owed): close our own owed-work row. Cheap read
    # first — the resolve cycle rewrites the ledger, and an update on a
    # healthy project must not churn it.
    if _carry_deferral_open(folder):
        try:
            from vco_lib import deferral_emit as _de
            _de.resolve_conditions(folder, [CARRY_FAILED_CID], log=log_auto)
        except Exception as _exc:  # noqa: BLE001 — bookkeeping only
            if log is not None:
                log("4.bundle.settings", "warn",
                    f"could not close the {CARRY_FAILED_CID} deferral: {_exc}")
    if not new:
        return []
    if log_auto is not None:
        try:
            from vco_lib import deferral_emit as _de
            _de.record_auto_resolution(
                folder,
                # The same auto-resolution-only condition id the retired-
                # registration removals use: nothing was deferred here.
                "bundle_retired_hook_registration",
                "carried_parked_async_disable",
                f"carried the parked (user-disabled) retired async "
                f"PostToolUse registration(s) for {', '.join(new)} into "
                f"{DISABLED_STEMS_ENV_KEY} in .claude/env, so the merged "
                f"post-tool-use-async dispatcher keeps them switched off "
                f"(retired in v0.2.101; the launcher's Hooks tab toggles "
                f"the same key)",
                log=log_auto,
            )
        except Exception as _exc:  # noqa: BLE001 — bookkeeping only
            if log is not None:
                log("4.bundle.settings", "warn",
                    f"async-disable carry auto-resolution record failed: {_exc}")
    if log is not None:
        log("4.bundle.settings", "info",
            f"carried {len(new)} parked async-hook disable(s) into "
            f".claude/env {DISABLED_STEMS_ENV_KEY}",
            data={"stems": new})
    return new


def _carry_candidate_stems(parked: Any) -> list:
    """The stems of parked rows matching an ``async_only`` retirement — the
    ONE computation shared by the carry writer, its owed-work probe and (via
    them) the prune gate, so the probe can never clear an entry the next
    update would re-emit. Duck-typed :class:`~vco_lib.parked_hooks.ParkedHooksState`."""
    stems: list = []
    for ph in getattr(parked, "hooks", ()) or ():
        command = getattr(ph, "command", "")
        if not command:
            continue
        match = match_retired_registration(
            getattr(ph, "event", ""), command,
            hook_identity=vco_hook_script_identity(command),
            is_async=getattr(ph, "is_async", None),
        )
        if match is None or not match.async_only:
            continue
        stem = match.target.rsplit(".", 1)[0]
        if stem not in stems:
            stems.append(stem)
    return stems


def _read_disabled_stems(folder: Path) -> Optional[list]:
    """The current ``DISABLED_STEMS_ENV_KEY`` list for ``folder``.

    ``[]`` when the file or the key is absent; ``None`` when the file
    exists but cannot be read — no evidence, and every caller treats that
    as "keep / still owed", never as a guess. LAST occurrence wins (the
    semantics the .sh dispatcher's `source` and the launcher's `read_key`
    give the key).
    """
    from vco_lib import envfile  # lazy: keeps the module graph acyclic

    env_path = Path(folder) / ".claude" / "env"
    try:
        text = env_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError:
        return None
    value = envfile.env_value(text, DISABLED_STEMS_ENV_KEY, last_wins=True)
    if not value:
        return []
    return [s.strip() for s in value.split(",") if s.strip()]


def _carry_deferral_open(folder: Path) -> bool:
    """True when the project's UPDATE_DEFERRED ledger holds an open
    :data:`CARRY_FAILED_CID` row. Used by the carry's success path to close
    its own row without churning a healthy project's ledger (the prune GATE
    keys on :func:`carry_still_owed`, not on this row — re-review-2 nit 3:
    a row that failed to write cannot be the evidence). Any doubt (an
    unreadable ledger) answers True — the conservative direction, which
    here only means "run the idempotent resolve"."""
    try:
        from vco_lib.deferral_report import DeferralReport
        return any(
            getattr(e, "condition_id", None) == CARRY_FAILED_CID
            for e in DeferralReport.read(Path(folder)).entries
        )
    except Exception:  # noqa: BLE001 — unreadable is not "cleared"
        return True


def _emit_carry_failed(
    folder: Path, stems: list, error: str, log: Any,
) -> None:
    """Record the owed carry as an UPDATE_DEFERRED row (SF-A). Best-effort
    like every ledger write here: a failure to record is logged, never
    raised — the update itself must not fail."""
    try:
        from vco_lib.deferral_emit import emit
        from vco_lib.deferral_report import DeferralEntry

        emit(folder, DeferralEntry(
            condition_id=CARRY_FAILED_CID,
            title=(
                "A hook you disabled could not be carried into the async "
                "dispatcher's disable list"
            ),
            detected=(
                f"the bundle update tried to carry the parked (user-disabled) "
                f"retired async PostToolUse registration(s) for "
                f"{', '.join(stems)} into {DISABLED_STEMS_ENV_KEY} in "
                f".claude/env, and the env file could not be used: {error}"
            ),
            why_deferred=(
                "until the key is written, the merged post-tool-use-async "
                "dispatcher would run the sub-hook(s) you had switched off, "
                "and the launcher keeps your parked disable bytes protected "
                "while this row is open — releasing them now would destroy "
                "the only record of your choice"
            ),
            command_to_apply=(
                "make <project>/.claude/env writable as a regular FILE "
                "(permission bit / immutable flag / a directory in the way), "
                "then re-run the bundle update — it retries the carry and "
                f"clears this row. Or write the key by hand: "
                f"{DISABLED_STEMS_ENV_KEY}={','.join(stems)} in "
                "<project>/.claude/env (the launcher's Hooks tab toggles the "
                "same key)."
            ),
        ), log=log)
    except Exception as _exc:  # noqa: BLE001 — best-effort ledger
        if log is not None:
            log("4.bundle.settings", "warn",
                f"could not record the {CARRY_FAILED_CID} deferral: {_exc}")


def carry_still_owed(folder: Path) -> Optional[bool]:
    """``async_subhook_disable_carry_failed`` probe semantics (registered in
    :mod:`vco_lib.deferral_probes`).

    True  — at least one parked candidate stem is still missing from the key
            (the next update would re-emit; the entry must stand);
    False — the key holds every candidate (or there is no parked evidence
            left): the owed work is done;
    None  — the parked state or the env file cannot be read: no verdict,
            keep the entry (positive evidence only, the house probe rule).
    """
    try:
        from vco_lib.parked_hooks import read_parked_hooks  # lazy: import cycle
        state = read_parked_hooks(Path(folder))
    except Exception:  # noqa: BLE001 — a probe defect is not a verdict
        return None
    if not getattr(state, "readable", False):
        return None
    stems = _carry_candidate_stems(state)
    if not stems:
        return False
    have = _read_disabled_stems(Path(folder))
    if have is None:
        return None
    return any(s not in have for s in stems)


# ── the machine interface (v0.2.95 F7, the eager-prune half) ──────────────
#
# The scrub above walks a project's ``settings.json``. A PARKED entry is, by
# construction, not in that file: disabling a hook MOVES its entry into
# ``launcher.db``'s ``project_hooks.disabled_entry_json``. So a hook the user
# disabled BEFORE its retirement keeps a launcher row labelled "Disabled
# (restorable)" for a script the same update deleted — a control offering an
# action that can never succeed.
#
# The refusal half of that is already closed Python-side
# (``hooks_settings.insert_hook`` raises ``hook_retired``, so every restore
# path — the Hooks tab, the hub's two PATCH routes, the ``vct-cli hooks enable``
# CLI — refuses through ONE decision). This CLI closes the EAGER half: the
# launcher asks, at Hooks-tab load, which of its parked rows are dead, and
# releases those bytes before the user clicks anything.
#
# Batched by design: a tab load holds N parked rows, and N interpreter starts
# is not a load. One call, one answer per pair, in input order.
#
# Why a CLI and not a table Rust could read (A>B>C, the A leg): matching needs
# `normalize_command` AND the anchored invoked-script walk. A Rust copy of the
# TABLE alone would be useless, and a Rust copy of the MATCHERS is how a
# near-miss eventually deletes a user's own hook. The subprocess is paid once
# per tab load — a user action, not a hot loop.


def _dispatcher_registration_present(project_folder: Any) -> bool:
    """True when the project's settings.json already carries the merged
    ``post-tool-use-async`` registration — the positive signal that the
    bundle update (and with it :func:`carry_parked_async_disables`) has
    run. False on ANY doubt (absent folder, unreadable or unparseable
    settings, no PostToolUse array, no dispatcher identity): an answer
    that cannot be positive keeps the launcher's eager prune OFF a parked
    row, which is the conservative direction — releasing the bytes is
    irreversible, keeping them costs one honest row in the Hooks tab.
    """
    if not isinstance(project_folder, str) or not project_folder:
        return False
    try:
        raw = (
            Path(project_folder) / ".claude" / "settings.json"
        ).read_text(encoding="utf-8", errors="replace")
        data = json.loads(raw)
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    hooks = data.get("hooks")
    post = hooks.get("PostToolUse") if isinstance(hooks, dict) else None
    if not isinstance(post, list):
        return False
    for group in post:
        if not isinstance(group, dict):
            continue
        for h in group.get("hooks") or []:
            cmd = hook_command_text(h) if isinstance(h, dict) else ""
            if not cmd:
                continue
            if vco_hook_script_identity(h) in (
                "post-tool-use-async.sh", "post-tool-use-async.ps1",
            ):
                return True
    return False


def _match_pairs(pairs: Any, project_folder: Any = None) -> list:
    """One verdict per input pair, in input order.

    Every pair gets a row, retired or not, so the caller can zip the answer
    against what it sent instead of re-deriving identity on its side. The three
    descriptive fields are ``""`` on a non-retired row rather than absent: a
    stable shape is what lets a typed consumer parse the answer without
    branching.

    v0.2.101 (review SF-2/SF-3) extension, optional and additive: the
    request may carry a top-level ``project_folder``. It enables BOTH
    halves the ``async_only`` rows need, and it keeps the launcher's
    side of the contract unchanged — pairs stay identity-level
    ``(event, matcher?, command)``; the parked BYTES never travel (the
    Rust-side pin ``the_request_carries_every_parked_pair_and_nothing_else``
    stays true). With the folder, this process:

      * resolves the ``async`` evidence ITSELF, by reading the project's
        parked rows through :func:`vco_lib.parked_hooks.read_parked_hooks`
        (read-only) — the entry blob's shape stays owned by Python, one
        home. No folder / no parked row / unreadable DB ⇒ no positive
        evidence ⇒ ``async_only`` rows answer not-retired (conservative:
        the launcher keeps the row, and the refusal half in
        ``insert_hook`` — which DOES hold the blob — still catches it at
        click time);
      * answers ``carry_pending`` on a matched ``async_only`` row: True
        unless the carry has POSITIVE evidence of success (re-review SF-A,
        hardened by re-review-2 nit 3) — the project's settings.json holds
        the dispatcher registration AND :func:`carry_still_owed` answers
        exactly ``False`` (the key holds every parked stem; the same
        one-home computation the deferral probe uses). Still-owed (True —
        including a double failure whose ledger row never landed) and
        unreadable evidence (None) both keep the launcher's eager prune
        OFF the row's bytes: they are the user's only disable evidence
        until the carry lands. ``carry_pending`` is always present (False
        when not applicable) — stable shape.

    Raises:
        ValueError: if ``pairs`` is not a list of objects. A malformed request
            is REFUSED, never silently read as "nothing is retired" — that
            answer would look identical to a successful call and would leave
            dead rows parked forever.
    """
    if not isinstance(pairs, list):
        raise ValueError("`pairs` must be a list of {event, command} objects")
    out: list = []
    carry_gate_open: Optional[bool] = None
    parked_index: Optional[dict] = None
    _MISSING = object()

    def _parked_is_async(event: str, matcher: Any, command: str) -> Optional[bool]:
        """The parked blob's async flag for this identity, or None.

        Lazy (one read-only DB open per request, only when an async_only
        candidate exists) and keyed (event, matcher, command) with an
        (event, command) fallback for callers on the pre-matcher shape."""
        nonlocal parked_index
        if parked_index is None:
            parked_index = {}
            if isinstance(project_folder, str) and project_folder:
                try:
                    from vco_lib.parked_hooks import read_parked_hooks
                    state = read_parked_hooks(Path(project_folder))
                    if state.readable:
                        for ph in state.hooks:
                            parked_index[(ph.event, ph.matcher, ph.command)] = ph.is_async
                            # (event, command) fallback for a pre-matcher
                            # request shape: True when ANY parked row for
                            # that command is positively async, else the
                            # last non-True evidence seen.
                            prev = parked_index.get((ph.event, ph.command))
                            parked_index[(ph.event, ph.command)] = (
                                True if (prev is True or ph.is_async is True)
                                else ph.is_async
                            )
                except Exception:  # noqa: BLE001 — no evidence, conservative
                    parked_index = {}
        if isinstance(matcher, str):
            # A row FOUND with is_async None (blob without the flag) is the
            # answer for that exact row — it must not fall through to the
            # any-positive (event, command) fallback and borrow a twin's
            # evidence. Sentinel distinguishes "absent" from "None".
            keyed = parked_index.get((event, matcher, command), _MISSING)
            if keyed is not _MISSING:
                return keyed  # type: ignore[return-value]
        return parked_index.get((event, command))

    for index, pair in enumerate(pairs):
        if not isinstance(pair, dict):
            raise ValueError(f"pairs[{index}] is not an object")
        event = pair.get("event")
        command = pair.get("command")
        if not isinstance(event, str) or not isinstance(command, str):
            raise ValueError(
                f"pairs[{index}] needs string `event` and `command` fields"
            )
        identity = vco_hook_script_identity(command)
        is_async: Optional[bool] = None
        if identity and any(
            e.async_only and e.event == event and e.target == identity
            for e in RETIRED_REGISTRATIONS
        ):
            is_async = _parked_is_async(event, pair.get("matcher"), command)
        match = match_retired_registration(
            event, command, hook_identity=identity, is_async=is_async,
        )
        carry_pending = False
        if match is not None and match.async_only:
            if carry_gate_open is None:
                # SF-A, hardened by re-review-2 nit 3: the gate requires
                # POSITIVE EVIDENCE of carry success — the dispatcher
                # registration present AND the owed computation (the carry
                # deferral probe's OWN one-home rule) answering exactly
                # False ("the key holds every parked stem"). True (still
                # owed — including the DOUBLE-failure case where the carry's
                # own failure row could not be recorded either) and None
                # (unreadable evidence) both KEEP the bytes: the absence of
                # a failure row cannot distinguish "carry landed" from
                # "recording the failure failed too". The
                # `async_subhook_disable_carry_failed` ledger row remains —
                # for user visibility and the update-retry trail — but is no
                # longer a gate input.
                try:
                    owed = carry_still_owed(Path(project_folder))
                except Exception:  # noqa: BLE001 — no verdict is a keep
                    owed = None
                carry_gate_open = (
                    _dispatcher_registration_present(project_folder)
                    and owed is False
                )
            carry_pending = not carry_gate_open
        out.append(
            {
                "event": event,
                "command": command,
                "retired": match is not None,
                "retired_in": match.retired_in if match else "",
                "replacement": match.audit_replacement if match else "",
                "reason": match.reason if match else "",
                "carry_pending": carry_pending,
            }
        )
    return out


def _emit(payload: dict) -> None:
    """One JSON object on stdout and nothing else — the house machine contract
    (``stdout is a machine contract``, v0.2.84)."""
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


def _cmd_match(_args: "argparse.Namespace") -> int:
    raw = read_stdin_utf8()
    try:
        request = json.loads(raw) if raw.strip() else None
    except ValueError as exc:
        _emit(
            {
                "ok": False,
                "code": "bad_request",
                "error": f"stdin is not valid JSON: {exc}",
            }
        )
        return 2
    if not isinstance(request, dict):
        _emit(
            {
                "ok": False,
                "code": "bad_request",
                "error": 'stdin must be a JSON object of the form {"pairs": [...]}',
            }
        )
        return 2
    try:
        matches = _match_pairs(
            request.get("pairs", []),
            project_folder=request.get("project_folder"),
        )
    except ValueError as exc:
        _emit({"ok": False, "code": "bad_request", "error": str(exc)})
        return 2
    _emit({"ok": True, "matches": matches})
    return 0


def build_parser() -> "argparse.ArgumentParser":
    parser = argparse.ArgumentParser(
        prog="python -m vco_lib.hook_retirements",
        description=(
            "Ask the retirement table about hook registrations. Machine "
            "interface: one JSON object on stdout, on every path."
        ),
    )
    sub = parser.add_subparsers(dest="op", required=True)
    p_match = sub.add_parser(
        "match",
        help=(
            "Classify a batch of (event, command) pairs read from stdin as "
            'retired or not. Request: {"pairs":[{"event":..,"command":..,'
            '"matcher":..?}],"project_folder":..?}. The optional '
            "project_folder lets the classifier resolve the v0.2.101 "
            "async-only rows' evidence itself (read-only, from the "
            "project's parked rows) and adds the carry_pending answer that "
            "gates the launcher's eager prune until the bundle update has "
            "carried a parked disable into .claude/env. Pairs stay "
            "identity-level: parked bytes never travel."
        ),
    )
    p_match.add_argument(
        "--json",
        action="store_true",
        help=(
            "Accepted for symmetry with the other vco_lib machine CLIs. "
            "Output is JSON either way — this command has no human mode, so "
            "the flag can never change the contract a caller depends on."
        ),
    )
    p_match.set_defaults(func=_cmd_match)
    return parser


def main(argv: "Optional[list]" = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


__all__ = [
    "DISABLED_STEMS_ENV_KEY",
    "KIND_COMMAND",
    "KIND_HOOK_SCRIPT",
    "MATCHER_MIGRATIONS",
    "MATCHER_SIBLINGS",
    "MatcherMigration",
    "MatcherSibling",
    "migration_sources",
    "PRIOR_SHIPPED_SHAPES",
    "PriorShippedShape",
    "UNREAD_HOOK_KEYS",
    "RETIRED_REGISTRATIONS",
    "RetiredRegistration",
    "build_parser",
    "carry_parked_async_disables",
    "emit_removal_audit_rows",
    "hook_command_key",
    "hook_fields",
    "main",
    "match_prior_shipped_shape",
    "match_retired_registration",
    "migrate_group_matcher",
    "migrated_matcher",
    "normalize_command",
    "removal_envelope_rows",
    "scrub_retired_registrations",
    "sibling_matchers",
    "added_sibling_matchers",
    "unit_matchers",
    "vco_hook_script_arguments",
    "vco_hook_script_identity",
    "vco_hook_scripts_run",
]


if __name__ == "__main__":  # pragma: no cover — exercised via subprocess
    sys.exit(main())
