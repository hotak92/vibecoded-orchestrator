# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The ``.claude/settings.json`` merge ALGORITHM — one home (v0.2.95).

Two pure functions, extracted from ``vco_lib.project_init``:

  * :func:`smart_merge_settings` — the recursive, USER-WINS dict merge that
    decides what a bundle update is allowed to change in a project's
    ``settings.json``;
  * :func:`merge_hooks_block` — the per-event hook-array merge underneath it
    (scrub retired registrations, supersede stale VCO commands, append
    genuinely-new ones at per-command granularity).

WHY IT LIVES HERE. ``project_init`` is under a line-count ratchet
(``tests/test_v0292_wp4_delivery_and_promises.py``) that refuses further
growth, and the v0.2.95 retired-registration work added threading to exactly
this pair. The pair is also the best-shaped thing in that module to move: it
is pure — dicts in, a new dict out, no filesystem, no project state, no
module-level mutable anything — and it has ONE production caller,
``project_init._merge_settings_template_for_bundle``. That caller keeps the
I/O (read the template, read the target, write atomically, report the
symlink redirect) and is the thin orchestration shim CLAUDE.md sanctions for
a split like this; the decision it delegates to is here.

A RETIRED PROMISE. Both functions carried "mirror of
``install.py:_smart_merge_settings`` / ``_merge_hooks``" in their docstrings,
plus a note that they were inlined so ``vco_lib`` would not have to import
``install.py``. Neither name exists in ``install.py`` any more: v0.2.85 (D2,
ruling R17) deleted the bespoke Steps 5b + 9b and routed the root install
through the ONE bundle engine (``vco_lib.self_install`` ->
``project_init.install_project_bundle``), which reaches this code the same way
every project install does. So there is no mirror to keep in step, and the
claim is retired here rather than carried forward: the name
``smart_merge_settings`` is reclaimed by the only implementation there is.

THE CONTRACT, in one line each:

  * ``smart_merge_settings(user, template)`` — a key the user does not have is
    ADDED from the template; a key both have is merged when BOTH sides are
    dicts, and otherwise the USER's value stands. There is no path on which a
    user scalar is overwritten.
  * ``merge_hooks_block(user_hooks, template_hooks)`` — see its own docstring;
    the short version is that a command VCO cannot positively identify as its
    own shipped hook is preserved byte-for-byte.

``retired_removed`` is an optional accumulator threaded from the caller down
to the hooks merge, which appends one record per retired registration it
removed. It is threaded through the RECURSION too: the hooks block is
top-level today, and a threading hole would be invisible until the day it
isn't. ``parked`` / ``kept_out`` (v0.2.97) ride the same way: the hooks the
user disabled from the launcher, which the merge must not put back, and the
accumulator of registrations it therefore left out — see
:mod:`vco_lib.parked_hooks` for where that state comes from and the rule when
it cannot be read.
"""
from __future__ import annotations

import json
import re
from typing import Any, Optional

from vco_lib.hook_retirements import (
    KIND_COMMAND,
    PRIOR_SHIPPED_SHAPES,
    RETIRED_REGISTRATIONS,
    UNREAD_HOOK_KEYS,
    hook_command_key,
    hook_fields,
    match_prior_shipped_shape,
    migrate_group_matcher,
    normalize_command,
    migration_sources,
    scrub_retired_registrations,
    vco_hook_script_identity,
    vco_hook_scripts_run,
    vco_shipped_hook_scripts,
)
from vco_lib.hooks_settings import hook_command_text, is_exec_form, normalize_matcher
from vco_lib.parked_hooks import (
    KEPT_OUT_PARKED,
    KEPT_OUT_UNREADABLE,
    ParkedHooksState,
    find_parked_match,
    live_hook_identities,
    live_hook_registrations,
)

__all__ = ["ADDED_DENY_RULES", "SUPERSEDED_PERMISSION_RULES", "merge_hooks_block", "smart_merge_settings",
           "strip_shipped_hooks"]

#: Permission rules VCO once shipped in the settings templates and has
#: superseded with another spelling of the same rule — ``{as shipped then:
#: as shipped now}``. The bundle merge is user-wins on a list, so this is the
#: one place an updated project's ``permissions`` lists pick the new spelling
#: up (``retired_allow`` below is the drop-only sibling, for retired MCPs).
#:
#: ``Write(./.env)`` / ``Write(./.env.*)`` (every release before the fix) are
#: never matched by Claude Code's file permission checks: only ``Edit(path)``
#: rules are, and an Edit rule covers every file-editing tool. Its ``/doctor``
#: says so for each of them ("Write(./.env) is not matched by file permission
#: checks — only Edit(path) rules are. Use Edit(./.env) instead (Edit rules
#: cover all file-editing tools)"), and the 2.1.285 build carries the same
#: normaliser. VCO's minimum supported Claude Code is ``2.1.139``
#: (``vco_lib.claude_cli.MIN_EXEC_FORM_CLAUDE_CODE_VERSION``); no build that
#: old was at hand to read, so the old spelling is not kept beside the new
#: one as a hedge: on a current Claude Code it only raises that warning, and
#: the Edit rule is the form the official settings reference documents
#: without a version gate ("Read and Edit deny rules apply to Claude's
#: built-in file tools").
#:
#: Pinned by ``tests/test_settings_deny_env_edit_rule.py``: a key is a rule
#: the CURRENT templates no longer ship, a value one they do.
SUPERSEDED_PERMISSION_RULES: dict[str, str] = {
    "Write(./.env)": "Edit(./.env)",
    "Write(./.env.*)": "Edit(./.env.*)",
}


#: ``permissions.deny`` rules a release ADDED to the templates that existing
#: projects must get too. The bundle merge is user-wins on a list, so a rule
#: listed only in the template reaches new projects alone. Appended when
#: absent, whatever else the user's list holds, ONCE per project: the bundle
#: manifest records the delivery (``settings_provenance.delivered_deny_rules``),
#: so a user who then deletes the rule does not get it back. A rule the user
#: already names in ``allow`` / ``ask`` is their decision and is not added.
#:
#: ``Read(~/.vct-secrets/**)`` (v0.2.113): the file store holds secret values
#: and the Read tool would put one in the chat. ``~`` is the home directory on
#: every OS in Claude Code's rule syntax.
ADDED_DENY_RULES: tuple[str, ...] = ("Read(~/.vct-secrets/**)",)


def _add_deny_rules(user: dict, template: dict, delivered: tuple[str, ...]) -> dict:
    """``user`` with the :data:`ADDED_DENY_RULES` this ``template`` ships
    appended to its ``permissions.deny`` list, except those already
    ``delivered`` to this project by an earlier update. A user file without the list
    gets the template's whole one from the ordinary merge. Returns ``user``
    itself when nothing is missing."""
    perms, shipped = user.get("permissions"), template.get("permissions")
    if not isinstance(perms, dict) or not isinstance(shipped, dict):
        return user
    deny, template_deny = perms.get("deny"), shipped.get("deny")
    if not isinstance(deny, list) or not isinstance(template_deny, list):
        return user
    decided = [*deny]
    for key in ("allow", "ask"):
        if isinstance(perms.get(key), list):
            decided += perms[key]
    missing = [r for r in ADDED_DENY_RULES
               if r in template_deny and r not in decided and r not in delivered]
    if not missing:
        return user
    return {**user, "permissions": {**perms, "deny": [*deny, *missing]}}


def _supersede_permission_rules(user: dict, superseded: dict[str, str]) -> dict:
    """``user`` with every ``permissions.deny`` entry whose exact string VCO
    superseded (:data:`SUPERSEDED_PERMISSION_RULES`) replaced, in place, by
    the current spelling — or dropped when the list already holds it.

    Only ``deny`` is rewritten. The same spelling in a user's ``allow`` or
    ``ask`` list is the user's own decision and stays byte-for-byte: carrying
    it forward there would newly permit (or newly prompt for) exactly the
    edits it names. An entry that is not byte-identical to a superseded rule
    is the user's and stays. Returns ``user`` itself when nothing changes."""
    perms = user.get("permissions")
    if not isinstance(perms, dict):
        return user
    entries = perms.get("deny")
    if not isinstance(entries, list):
        return user
    present = {e for e in entries if isinstance(e, str)}
    out: list = []
    for entry in entries:
        current = superseded.get(entry) if isinstance(entry, str) else None
        if current is None:
            out.append(entry)
        elif current not in present:
            out.append(current)
    if out == entries:
        return user
    return {**user, "permissions": {**perms, "deny": out}}


def _entry_cmds(entry: Any) -> list[str]:
    """The canonical command strings one hooks-array entry declares, in order
    (using :func:`hook_command_text` so exec-form items carry their ``args``).
    A non-dict entry, or an inner item with no non-empty string command,
    contributes nothing."""
    if not isinstance(entry, dict):
        return []
    cmds: list[str] = []
    for h in entry.get("hooks", []):
        cmd = hook_command_text(h) if isinstance(h, dict) else ""
        if cmd:
            cmds.append(cmd)
    return cmds


def _invocation_of(hook: dict) -> tuple[Any, Optional[tuple[Any, ...]]]:
    """The invocation identity of an inner hook dict: ``(command, args_tuple)``
    where ``args_tuple`` is ``None`` for shell form and a tuple of strings for
    exec form."""
    raw_args = hook.get("args")
    return (
        hook.get("command"),
        tuple(raw_args) if isinstance(raw_args, list) else None,
    )


def _apply_invocation(hook: dict, template_hook: dict) -> dict:
    """Copy ``hook`` with its invocation keys (``command`` and optional
    ``args``) replaced by ``template_hook``'s, preserving every other key
    (``type``, ``timeout``, ``async``, ``if``, ...) in its original order."""
    t_cmd = template_hook["command"]
    t_args = template_hook.get("args")
    out: dict[str, Any] = {}
    placed = False
    for k, v in hook.items():
        if k == "args":
            continue
        if k == "command":
            out["command"] = t_cmd
            if isinstance(t_args, list):
                out["args"] = list(t_args)
            placed = True
        else:
            out[k] = v
    if not placed:
        out["command"] = t_cmd
        if isinstance(t_args, list):
            out["args"] = list(t_args)
    return out


def smart_merge_settings(
    user: dict, template: dict, *, retired_removed: Optional[list] = None,
    parked: Optional[ParkedHooksState] = None, kept_out: Optional[list] = None,
    retired_allow: tuple[str, ...] = (), duplicate_groups: Optional[list] = None,
    delivered_deny: tuple[str, ...] = (),
) -> dict:
    """Recursive dict merge with a hooks-block special-case.

    USER-WINS on every leaf: the template can only ADD a key the user's file
    lacks, or merge deeper when both sides are dicts. A user scalar is never
    replaced — that is the whole reason a bundle update may touch a file the
    user edits.

    ``retired_removed`` (v0.2.95) is threaded down to the hooks-block merge,
    which appends one record per retired registration it removed. Recursion
    carries it too: the hooks block is top-level today, and a threading hole
    would be invisible until the day it isn't.

    ``parked`` / ``kept_out`` (v0.2.97) are threaded the same way. With
    ``parked`` set, a ``hooks`` block the user's file LACKS is no longer
    copied from the template wholesale: it goes through the hooks merge too,
    because the launcher deletes the whole key when the last hook is disabled,
    and copying it back would switch every one of them on again.

    ``retired_allow`` (v0.2.101): exact ``permissions.allow`` strings a
    retired MCP left behind (from
    ``mcp_scan_rules.retired_settings_allow_patterns`` — the ONE rule table
    the registration scrub also reads). They are dropped from the user's
    list before the merge; this is the single exception to user-wins, the
    same authority the retired-hooks scrub carries: VCO shipped the entry,
    VCO retired what it pointed at. A user's own allow entry is untouched
    unless it is byte-identical to a retired pattern.

    ``SUPERSEDED_PERMISSION_RULES`` (the same authority): a rule VCO shipped
    in a spelling Claude Code does not match is rewritten to the current
    spelling before the merge (:func:`_supersede_permission_rules`). Without
    this a project updated from an older release would keep the dead rule
    for good — the list is the user's, so the template cannot deliver the
    corrected one. :data:`ADDED_DENY_RULES` delivers a NEW deny rule the
    same way (:func:`_add_deny_rules`): appended, never replacing anything,
    and not again once ``delivered_deny`` says this project had it.

    ``duplicate_groups`` (v0.2.105): accumulator the hooks merge appends one
    record to per duplicate-group decision it took — folded, redundant, or
    left alone because it holds the user's own command. Threaded through the
    recursion for the same reason ``retired_removed`` is.
    """
    if retired_allow:
        perms = user.get("permissions")
        if isinstance(perms, dict) and isinstance(perms.get("allow"), list):
            kept = [e for e in perms["allow"] if e not in retired_allow]
            if len(kept) != len(perms["allow"]):
                user = {**user, "permissions": {**perms, "allow": kept}}
    user = _supersede_permission_rules(user, SUPERSEDED_PERMISSION_RULES)
    user = _add_deny_rules(user, template, delivered_deny)
    out = dict(user)
    for key, tval in template.items():
        if key not in out:
            if key == "hooks" and parked is not None and isinstance(tval, dict):
                merged_hooks = merge_hooks_block(
                    {}, tval, retired_removed=retired_removed,
                    parked=parked, kept_out=kept_out,
                    duplicate_groups=duplicate_groups,
                )
                if merged_hooks or not tval:
                    out[key] = merged_hooks
                continue
            out[key] = tval
            continue
        uval = out[key]
        if key == "hooks" and isinstance(uval, dict) and isinstance(tval, dict):
            out[key] = merge_hooks_block(
                uval, tval, retired_removed=retired_removed,
                parked=parked, kept_out=kept_out,
                duplicate_groups=duplicate_groups,
            )
        elif isinstance(uval, dict) and isinstance(tval, dict):
            out[key] = smart_merge_settings(
                uval, tval, retired_removed=retired_removed,
                parked=parked, kept_out=kept_out,
                duplicate_groups=duplicate_groups,
            )
        # else: user wins.
    return out


def merge_hooks_block(
    user_hooks: dict, template_hooks: dict,
    *, retired_removed: Optional[list] = None,
    parked: Optional[ParkedHooksState] = None, kept_out: Optional[list] = None,
    duplicate_groups: Optional[list] = None,
) -> dict:
    """Per-event hook array merge.

    v0.2.97 (no resurrection of launcher-disabled hooks): a template
    registration this merge would ADD — to an event the user already has, or
    as a whole event the user lacks — is first checked against ``parked``.
    Readable state: a registration a parked row covers
    (:func:`vco_lib.parked_hooks.find_parked_match`, identity-based) is left
    out. v0.2.102 (review R9 F3): that includes a registration on an event
    the hook NEWLY ships on, when the same script is parked under another
    event and runs on no event in the user's file — the disable carries
    (its kept-out record names ``carried_from_event``). Unreadable state: NO registration is added, since any of them could
    be one the user switched off. Either way one record per left-out
    registration goes to ``kept_out``. Only additions are filtered: a
    registration already present is superseded/kept exactly as before, and a
    user's own hooks are never consulted against ``parked`` at all.
    ``parked=None`` is the pre-v0.2.97 behaviour (no filter).

    v0.2.95 (retired registrations): before anything else, the user's block is
    run through ``hook_retirements.scrub_retired_registrations``, which drops
    the registrations VCO itself shipped and has since retired. That has to
    happen HERE rather than in the supersede pass below, because the supersede
    pass can only recognise a hook the template still ships — a retired one
    is, by definition, no longer in the template. ``retired_removed`` collects
    one record per removal for the caller's audit trail.

    v0.2.101 (review B2 — reshaped registrations): a user inner hook EQUAL to
    a shape VCO shipped and has since reshaped
    (``hook_retirements.PRIOR_SHIPPED_SHAPES``: same event, matcher, script,
    and exactly the shipped non-command keys) is REPLACED, in place, by the
    current template's registrations of that script under that matcher —
    e.g. the v0.2.100 single if-less ``pre-bash-context-inject`` handler
    becomes the v0.2.101 ``if``-filtered group. This is the one exception to
    user-wins on ``timeout``/``if``, and it is safe for the same reason the
    retired scrub is: a registration byte-equal to a shipped shape is VCO's,
    not a user edit. Anything that differs (a changed timeout, an added key,
    a different matcher or command) is preserved exactly as before. Template
    handlers the user's same matcher already carries verbatim are not
    duplicated. Each reshape is reported through ``retired_removed`` (its
    record's ``retirement`` is the shape row). Without this, the supersede
    pass below marks the old entry "already current" (same command string)
    and the append pass skips every template handler of the group — upgraded
    installs would never receive the new shape.

    v0.2.102 (S16-8 follow-up — a GROWN if-group): every rule of an
    if-filtered group shares ONE command string, so the append pass's
    bare-command dedupe (``existing_cmds``) marked the whole group
    "handled" as soon as ONE rule was present — a template that grows the
    group (v0.2.101's 21 read/search rules + the 6 write/chain rules)
    never delivered the new rules to an already-reshaped file. For an
    if-bearing template handler the append pass therefore dedupes on the
    RULE identity — ``(matcher, command, if)`` — instead of the command
    string: a rule the user's matcher already carries under that command
    is handled whatever its other keys (a user-tuned timeout is theirs, no
    shipped twin is appended beside it), and a rule that is genuinely new
    is appended. Non-if registrations keep the exact pre-v0.2.102
    behaviour.

    v0.2.70 (Stream G — supersede-not-stack): historically this was APPEND-ONLY
    by exact command-STRING identity, so when a VCO-shipped hook's command form
    changed (e.g. a path-separator fix `...\\hooks\\x.ps1` -> `.../hooks/x.ps1`,
    a flag change, or an interpreter change) bundle-update did NOT heal existing
    projects — it STACKED the new command next to the stale one, leaving the
    BROKEN command actively firing (and failing) at every event alongside the
    working one. That is worse than dead code: the stale invocation keeps
    running.

    Now: a template entry whose hook-script IDENTITY (the `.claude/hooks/<name>`
    basename, normalized across `\\`/`/`, var-expansion, quoting) matches an
    EXISTING user entry's identity but whose command STRING differs SUPERSEDES
    the stale one — the stale command is dropped and the template's current
    command installed, leaving exactly ONE invocation per VCO hook. Identity +
    string both match → left as-is (idempotent). Identity absent from the user's
    set → appended (genuinely new VCO hook; today's behavior).

    CONSERVATIVE GUARD (critical): a command is only treated as a VCO hook when
    `vco_hook_script_identity` resolves it to a `.claude/hooks/<name>` script
    VCO actually ships (i.e. the same identity appears in the TEMPLATE). A
    user's OWN custom hook (a script not under `.claude/hooks/`, or one VCO
    doesn't ship) returns `None` / has no template match and is PRESERVED
    byte-for-byte — never rewritten or dropped. When in doubt, fall back to the
    pre-v0.2.70 append behavior (a wrong replace that clobbers a user hook is
    worse than a missed supersede).

    v0.2.105 (duplicate groups — the fold pass, LAST): everything above works
    per COMMAND, so it can heal a stale command but never a whole GROUP. An
    install that received the shipped hooks across several releases therefore
    keeps them in several groups that share one matcher — one measured file
    carried FOUR `startup` SessionStart groups after the v0.2.104 update, so
    the container-ensure / kg-loader / context-size pair ran three times per
    session start. :func:`_fold_duplicate_shipped_groups` runs after the
    append pass and folds groups that are PROVABLY VCO's: same matcher, and
    every command's normalised spelling EQUALS one VCO ships or once shipped
    (the current template's, a prior shipped shape's, or a retired script's)
    — containing a shipped script is not enough. A group holding ANY other
    command is the user's and is left byte-for-byte, reported through
    ``duplicate_groups`` instead of changed — but only when it really doubles
    a VCO hook another group also runs (v0.2.106: a group of the project's own
    scripts shares a matcher without running anything twice, and is not
    reported). See that function's docstring for the fold, its ordering, and
    the redundant all-source (``*`` / absent matcher) legacy groups.
    """
    out, scrub_removals = scrub_retired_registrations(user_hooks)
    if retired_removed is not None:
        retired_removed.extend(scrub_removals)
    # v0.2.105: every command spelling VCO ships (or once shipped) — the
    # eligibility set the fold pass below matches a group's commands against.
    shipped_spellings = _shipped_spellings(template_hooks)
    # Review R9 F3: what runs in the user's file BEFORE anything is added, so
    # a disable parked under one event carries to an event the hook newly
    # ships on (find_parked_match, live_identities) — order-independent.
    live_idents = live_hook_identities(out)
    # FINAL4 NIT 3: and which registrations it holds, so a parked row whose
    # own line the user put back covers no sibling twin (find_parked_match).
    live_regs = live_hook_registrations(out)

    def _keep_out(event: str, group: Any, command: str) -> bool:
        """True (and recorded) when adding this registration must not happen."""
        if parked is None:
            return False
        matcher = normalize_matcher(group) if isinstance(group, dict) else ""
        record = {"event": event, "matcher": matcher, "command": command}
        if not parked.readable:
            record["reason"] = KEPT_OUT_UNREADABLE
        else:
            hit = find_parked_match(
                parked.hooks, event, matcher, command, template_hooks.get(event) or [],
                live_identities=live_idents, live_registrations=live_regs,
            )
            if hit is None:
                return False
            record.update(reason=KEPT_OUT_PARKED, parked_command=hit.command)
            if hit.event != event:
                record["carried_from_event"] = hit.event
        if kept_out is not None:
            kept_out.append(record)
        return True

    for event, t_entries in template_hooks.items():
        if event not in out:
            added = _without_kept_out(event, t_entries, _keep_out)
            if added or not t_entries:  # an event emptied by the filter is not added
                out[event] = added
            continue
        u_entries = out[event] if isinstance(out[event], list) else []

        # Exact command strings already present (idempotent skip).
        existing_cmds: set[str] = set()
        for entry in u_entries:
            for c in _entry_cmds(entry):
                existing_cmds.add(c)

        # Build the merged entry list. First pass: SUPERSEDE stale VCO hook
        # invocations in the USER entries whose identity matches a template
        # identity but whose invocation (command + optional exec-form args)
        # differs from the current template hook. Map identity -> current
        # template inner hook (first occurrence wins; the template ships at
        # most one invocation per identity per event). The KEYS of this map
        # ARE the set of VCO-shipped identities eligible to supersede — a user
        # command whose identity is absent here (e.g. a user's own hook, or a
        # hook this template doesn't ship) is never rewritten.
        template_hook_for_identity: dict[str, dict] = {}
        for t_entry in t_entries:
            if not isinstance(t_entry, dict):
                continue
            for h in t_entry.get("hooks", []):
                if not isinstance(h, dict) or not hook_command_text(h):
                    continue
                ident = vco_hook_script_identity(h)
                if ident and ident not in template_hook_for_identity:
                    template_hook_for_identity[ident] = h

        # v0.2.97: which matchers the template ships each identity under in
        # THIS event, and which (matcher, identity) / (matcher, command) pairs
        # the user's file already has. See `_cmd_handled` for why.
        template_matchers: dict[str, set[str]] = {}
        for t_entry in t_entries:
            for c in _entry_cmds(t_entry):
                ident = vco_hook_script_identity(c)
                if ident:
                    template_matchers.setdefault(ident, set()).add(normalize_matcher(t_entry))

        # v0.2.102 W5-D (MATCHER_MIGRATIONS): a group of shipped shell hooks
        # still under the old `Bash` matcher is moved to the template's
        # `Bash|PowerShell` BEFORE anything below keys on matchers — so the
        # reshape, supersede and append passes see it under the matcher the
        # template ships, and the append pass adds only the PowerShell twin
        # rules the group lacks (folded into this same group, below).
        # A group that also holds a user's own hook is left alone.
        u_entries = [
            {**entry, "matcher": new_m}
            if (new_m := migrate_group_matcher(event, entry, template_matchers))
            else entry
            for entry in u_entries
        ]
        present_idents: set[tuple[str, str]] = set()
        present_cmds: set[tuple[str, str]] = set()

        # v0.2.101 (B2): the template's inner hooks per (matcher, identity),
        # in template order — what a prior shipped shape is reshaped INTO —
        # and the exact inner hooks the user already carries per matcher, so
        # a reshape never duplicates a handler that is already there.
        template_hooks_for: dict[tuple[str, str], list[dict]] = {}
        for t_entry in t_entries:
            if not isinstance(t_entry, dict):
                continue
            t_matcher = normalize_matcher(t_entry)
            for h in t_entry.get("hooks", []):
                if isinstance(h, dict) and hook_command_text(h):
                    ident = vco_hook_script_identity(h)
                    if ident:
                        template_hooks_for.setdefault((t_matcher, ident), []).append(h)
        # v0.2.113: a VCO group with no matcher where the template ships `*`
        # (or the reverse) is the SAME registration — both forms fire on
        # every occurrence — so it takes the template's form, and the reshape
        # and fold passes below see one hook registered twice, not two hooks.
        u_entries = [_every_source_form(entry, template_hooks_for, shipped_spellings)
                     for entry in u_entries]
        present_hooks: set[tuple[str, str]] = {
            (normalize_matcher(entry), _hook_fingerprint(h))
            for entry in u_entries if isinstance(entry, dict)
            for h in entry.get("hooks", []) if isinstance(h, dict)
        }
        # v0.2.102: the template's if-RULES per (matcher, command) — the
        # group identity the append pass dedupes a grown if-group by.
        template_if_rules: dict[tuple[str, str], set[str]] = {}
        for t_entry in t_entries:
            if not isinstance(t_entry, dict):
                continue
            t_matcher = normalize_matcher(t_entry)
            for h in t_entry.get("hooks", []):
                h_cmd = hook_command_text(h) if isinstance(h, dict) else ""
                if (isinstance(h, dict) and h_cmd
                        and isinstance(h.get("if"), str)):
                    template_if_rules.setdefault(
                        (t_matcher, h_cmd), set()).add(h["if"])

        prior_keys_for_ident: dict[str, set[str]] = {}
        for row in PRIOR_SHIPPED_SHAPES:
            if row.event == event and row.target and row.command_key:
                prior_keys_for_ident.setdefault(row.target, set()).add(row.command_key)

        merged_entries: list = []
        superseded_identities: set[str] = set()
        for entry in u_entries:
            if not isinstance(entry, dict):
                merged_entries.append(entry)
                continue
            u_matcher = normalize_matcher(entry)
            new_entry = dict(entry)
            new_hooks: list = []
            for h in entry.get("hooks", []):
                cmd = hook_command_text(h) if isinstance(h, dict) else ""
                if not isinstance(h, dict) or not cmd:
                    new_hooks.append(h)
                    continue
                ident = vco_hook_script_identity(h)
                present_cmds.add((u_matcher, cmd))
                reshaped = _reshape_prior_shipped(
                    event, u_matcher, h, ident, template_hooks_for, present_hooks,
                )
                if reshaped is not None and ident is not None:
                    shape, replacement = reshaped
                    new_hooks.extend(replacement)
                    for t_h in replacement:
                        present_cmds.add((u_matcher, hook_command_text(t_h)))
                    superseded_identities.add(ident)
                    present_idents.add((u_matcher, ident))
                    # Re-review N-a: skip the audit record when the
                    # replacement is EMPTY — a duplicate prior-shape entry
                    # whose group already landed delivers nothing, and a
                    # record for it would be a second envelope row for one
                    # actual change. The first entry's record (the one that
                    # delivered the group) is the audit trail.
                    if retired_removed is not None and replacement:
                        retired_removed.append(
                            {"event": event, "command": cmd, "retirement": shape})
                    continue
                # CONSERVATIVE: only supersede when the identity is a VCO hook
                # the template ships AND its canonical spelling key matches the
                # current template key or a declared prior-shipped spelling
                # (path/quoting/disable-guard/shipped-PS-prefix variants
                # absorbed by `_spelling_key`). Any user customisation — a
                # wrapping command, a custom interpreter (`pwsh`), extra or
                # altered pre-`-File` flags (`-NoLogo`, `-ExecutionPolicy
                # RemoteSigned`), or custom trailing arguments (`--strict`) —
                # yields a distinct key and is preserved verbatim while still
                # counting as the hook's registration (no second copy appended).
                wrapped = bool(ident) and (not is_exec_form(h)) and _wraps_hook_command(cmd)
                t_hook = template_hook_for_identity.get(ident) if ident else None
                if (
                    ident
                    and t_hook is not None
                    and not wrapped
                    and _can_supersede_invocation(
                        h, t_hook, prior_keys_for_ident.get(ident, _EMPTY_STR_SET)
                    )
                ):
                    new_h = _apply_invocation(h, t_hook)
                    new_hooks.append(new_h)
                    present_cmds.add((u_matcher, hook_command_text(new_h)))
                    superseded_identities.add(ident)
                    present_idents.add((u_matcher, ident))
                else:
                    new_hooks.append(h)
                    if ident and t_hook is not None:
                        # Already current (or the user's own variant of it) —
                        # record so the append pass skips it.
                        superseded_identities.add(ident)
                        present_idents.add((u_matcher, ident))
            new_hooks = _dedupe_group_hooks(
                event, u_matcher, new_hooks, shipped_spellings, duplicate_groups
            )
            if entry.get("hooks") and not new_hooks:
                continue  # a duplicate shape whose replacement another group holds
            new_entry["hooks"] = new_hooks
            merged_entries.append(new_entry)

        # v0.2.102: the (matcher, command, if) rules the user's file already
        # carries AFTER the supersede/reshape pass above — computed from
        # ``merged_entries`` so a group a reshape just delivered also counts
        # (the append pass must not duplicate it rule by rule).
        present_if_rules: set[tuple[str, str, str]] = {
            (normalize_matcher(entry), hook_command_text(h), h["if"])
            for entry in merged_entries if isinstance(entry, dict)
            for h in entry.get("hooks", [])
            if isinstance(h, dict)
            and hook_command_text(h)
            and isinstance(h.get("if"), str)
        }

        # Second pass: APPEND genuinely-new template hooks at PER-COMMAND
        # (inner-hook) granularity. A template command is "handled" (so it
        # must NOT be re-appended) when EITHER its exact string is already
        # present verbatim OR its VCO-hook identity was just superseded/
        # confirmed-current in a user entry above.
        #
        # WHY per-command, not per-entry (pre-existing bug, A3): the template
        # ships several inner-hooks in ONE event group (e.g. the `Stop` group
        # carries notify-stop + stop-drain-citations + the two codegraph stop
        # hooks together). Appending the WHOLE group whenever ANY one
        # inner-hook is new would re-introduce the already-present
        # notify-stop/stop-drain-citations commands as a second entry → a
        # double desktop notification and a second citation drain at every
        # turn-end. Adding a new Stop hook makes this fire on every existing
        # project's next bundle update. So append only the inner-hooks that are
        # NOT already handled, preserving their per-hook config
        # (timeout/async).
        #
        # v0.2.97 (multi-matcher gap): the template ships a few scripts under
        # SEVERAL matchers in one event (`pre-diagram-path-validation.sh`
        # under `Write|Edit` and the diagram MCP matchers; until v0.2.101
        # also `kg-summary-generator.sh` under `Edit`, `Write` and a store
        # tool — those merged into the `post-tool-use-async` dispatcher).
        # Deduplicating those event-wide
        # meant a lost `Edit` registration was never re-added, because the
        # `Write` one carried the same command string. For such a script the
        # identity is (script, matcher), the same key the parked-hook matching
        # uses. A script the template ships under ONE matcher keeps the
        # event-wide rule, so a user who regrouped it under their own matcher
        # does not get a second, duplicate invocation.
        def _cmd_handled(c: str, t_matcher: str, t_hook: Optional[dict] = None) -> bool:
            # v0.2.102: an if-bearing registration's identity is its RULE —
            # (matcher, command, if) — not the bare command string every
            # rule of the group shares. Per-rule dedupe applies ONLY when
            # the user's matcher already carries (at least one rule of) the
            # shipped group under the same command: a user carrying some
            # rules is a partially-updated shipped group and gains the rest;
            # a user whose same-command registration is NOT a shipped rule
            # (an if-less handler, their own filter, another matcher, a
            # custom command spelling) keeps the exact pre-v0.2.102
            # behaviour — the group is theirs and nothing is appended.
            # See the docstring's v0.2.102 note.
            if isinstance(t_hook, dict) and isinstance(t_hook.get("if"), str):
                group_rules = template_if_rules.get((t_matcher, c), set())
                if any((t_matcher, c, r) in present_if_rules for r in group_rules):
                    return (t_matcher, c, t_hook["if"]) in present_if_rules
            ident = vco_hook_script_identity(c)
            if ident is not None and len(template_matchers.get(ident, ())) > 1:
                # A user group the matcher migration left under its OLD
                # matcher (it also holds the user's own hook — theirs, kept
                # as it is) already registers the script: no second copy
                # under the new matcher (review R18 LOW-1).
                return ((t_matcher, ident) in present_idents or (t_matcher, c) in present_cmds
                        or any((old, ident) in present_idents
                               for old in migration_sources(event, t_matcher, ident)))
            if c in existing_cmds:
                return True
            return ident is not None and ident in superseded_identities

        for t_entry in t_entries:
            if not isinstance(t_entry, dict):
                continue
            # Carry forward only the template inner-hooks whose command is not
            # already present (a command-less hook item, if any, is dropped on
            # the append path — it has no identity to dedup and the user's
            # existing group already covers any structural hooks).
            new_inner = [
                h
                for h in t_entry.get("hooks", [])
                if isinstance(h, dict)
                and (h_cmd := hook_command_text(h))
                and not _cmd_handled(h_cmd, normalize_matcher(t_entry), h)
                and not _keep_out(event, t_entry, h_cmd)
            ]
            if not new_inner:
                continue
            # v0.2.102: rules of an if-group the user's file already carries
            # (same matcher, same command) JOIN that group instead of
            # opening a second one — a grown group (or the PowerShell twins
            # of a migrated one) then has the fresh-install shape.
            host = _if_group_host(merged_entries, normalize_matcher(t_entry), new_inner)
            if host is not None:
                host["hooks"] = list(host.get("hooks", [])) + new_inner
                continue
            appended = dict(t_entry)
            appended["hooks"] = new_inner
            merged_entries.append(appended)

        # v0.2.105: the GROUP-granularity pass, last — see the docstring.
        merged_entries = _fold_duplicate_shipped_groups(
            event, merged_entries, t_entries, shipped_spellings, duplicate_groups)

        out[event] = merged_entries
    return out


#: A shipped command with no trailing argument, in the anchored form
#: :func:`hook_command_key` produces: group 1 is the launch prefix (``bash `` /
#: ``powershell -NoProfile -ExecutionPolicy Bypass -File ``), group 2 the
#: script extension. Read off the CURRENT template so a retired script's
#: spelling is built with the interpreter VCO actually shipped for that
#: extension, never a guessed one.
_LAUNCH_PREFIX_RE = re.compile(
    r'^(.*?)"\$\{CLAUDE_PROJECT_DIR(?::-\.)?\}/\.claude/hooks/'
    r'[A-Za-z0-9][A-Za-z0-9._-]*\.(sh|ps1)"$')


def _spelling_key(command: Any) -> str:
    """The key two spellings of ONE shipped command share
    (:func:`vco_lib.hook_retirements.hook_command_key`: whitespace collapsed,
    the pre-v0.2.97 disable guard dropped, the relative hook path anchored,
    exec-form / shell-form Windows spellings unified).
    ``""`` for a non-string / non-hook command, which matches nothing.
    Anything else in the command — a ``my-backup.sh &&`` before the script,
    an env assignment, a flag after it — survives into the key, so it never
    equals a shipped spelling."""
    text = hook_command_text(command)
    if not text:
        return ""
    return hook_command_key(text)


def _fields_signature(hook: Any) -> str:
    """Exact-equality key for the settings of an inner hook that change how it
    runs (:func:`vco_lib.hook_retirements.hook_fields`: ``type``,
    ``timeout``, ``async``, ``if`` …), key order ignored."""
    if not isinstance(hook, dict):
        return ""
    return json.dumps(hook_fields(hook), sort_keys=True, default=str)


def _only_a_shorter_timeout(hook: dict, other: dict) -> bool:
    """True when ``hook`` is ``other`` with a SHORTER stated timeout and
    nothing else different. A registration without a timeout is never the
    shorter one: Claude Code's default applies to it."""
    mine, theirs = hook_fields(hook), hook_fields(other)
    a, b = mine.pop("timeout", None), theirs.pop("timeout", None)
    return (isinstance(a, (int, float)) and isinstance(b, (int, float))
            and a < b and mine == theirs)


def _every_source_form(
    entry: Any, template_hooks_for: dict, spell: dict[str, set[str]],
) -> Any:
    """``entry`` under the template's spelling of "every occurrence".

    To Claude Code a group with ``"matcher": "*"``, with an empty matcher and
    with none at all are the same group. When every hook of a provably-VCO
    group (:func:`_entry_is_shipped`) is one the template ships under the
    OTHER of the two forms, with nothing but the timeout different, the group
    is returned under that form; anything else — a hook with a setting of the
    user's such as ``async`` — is returned as it is. No hook starts or stops
    running."""
    if not isinstance(entry, dict):
        return entry
    matcher = normalize_matcher(entry)
    if matcher not in ("", "*") or not _entry_is_shipped(entry, spell):
        return entry
    other = "" if matcher else "*"

    def but_timeout(h: dict) -> dict:
        return {k: v for k, v in hook_fields(h).items() if k != "timeout"}

    for h in entry["hooks"]:
        ident = vco_hook_script_identity(h)
        if (matcher, ident) in template_hooks_for or not any(
                but_timeout(h) == but_timeout(t)
                for t in template_hooks_for.get((other, ident), ())):
            return entry
    if other:
        return {**entry, "matcher": other}
    return {k: v for k, v in entry.items() if k != "matcher"}


def fold_event_groups(event: str, entries: list, template_hooks: dict) -> list:
    """The merge's group-fold pass (:func:`_fold_duplicate_shipped_groups`)
    for ONE event, reporting nothing — for a caller that must place a
    registration exactly where the merge would leave it
    (:func:`vco_lib.parked_hooks.carried_registrations`). Pure."""
    if not isinstance(template_hooks, dict):
        return entries
    return _fold_duplicate_shipped_groups(
        event, entries, template_hooks.get(event) or [],
        _shipped_spellings(template_hooks), None)


def _shipped_spellings(template_hooks: dict) -> dict[str, set[str]]:
    """Every command spelling VCO ships or once shipped, as
    ``{spelling key: {field signatures it shipped with}}``.

    Three sources, each EXACT (H2, review R1 of v0.2.105: a command that
    merely CONTAINS a shipped script — ``my-backup.sh && bash …/x.sh`` — is
    the user's, so eligibility is spelling equality, never script identity):

    * every command of the CURRENT template, any event, with its keys;
    * every :data:`vco_lib.hook_retirements.PRIOR_SHIPPED_SHAPES` row's
      ``command_key``, with the keys it shipped with;
    * every script a retirement row declares VCO's
      (:func:`vco_lib.hook_retirements.vco_shipped_hook_scripts`), spelled
      with the template's own launch prefix for its extension and no
      argument. Its shipped keys are not recorded anywhere, so its signature
      set is EMPTY: such a handler may sit in a foldable group, but its keys
      never count as provably VCO's.
    * (v0.2.106) every WHOLE COMMAND a retirement row declares VCO's
      (``KIND_COMMAND`` rows — inline one-liners with no hook script to key
      on, e.g. the retired inline ``py_compile`` entry). Its target is
      already ``normalize_command`` form; it is re-keyed through
      :func:`_spelling_key` so both sides share one normalisation. This is
      what lets the unregister path
      (:func:`strip_shipped_hooks`) take such a registration out through the
      SAME table the update's scrub reads — no second list.
    """
    spell: dict[str, set[str]] = {}
    prefixes: dict[str, set[str]] = {}
    for entries in template_hooks.values():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            for h in entry.get("hooks", []):
                key = _spelling_key(h if isinstance(h, dict) else None)
                if not key:
                    continue
                spell.setdefault(key, set()).add(_fields_signature(h))
                launch = _LAUNCH_PREFIX_RE.match(key)
                if launch:
                    prefixes.setdefault(launch.group(2), set()).add(launch.group(1))
    for row in PRIOR_SHIPPED_SHAPES:
        spell.setdefault(row.command_key, set()).add(
            json.dumps(dict(row.fields), sort_keys=True, default=str))
    for name in vco_shipped_hook_scripts():
        for prefix in prefixes.get(name.rsplit(".", 1)[-1], ()):
            spell.setdefault(_spelling_key(f"{prefix}.claude/hooks/{name}"), set())
    for row in RETIRED_REGISTRATIONS:
        if row.kind == KIND_COMMAND:
            key = _spelling_key(row.target)
            if key:
                spell.setdefault(key, set())
    return spell


def _entry_is_shipped(entry: Any, spell: dict[str, set[str]]) -> bool:
    """True when EVERY inner hook of the group is a command whose spelling
    equals one VCO ships or once shipped (:func:`_shipped_spellings`), else
    False (the group holds something of the user's)."""
    if not isinstance(entry, dict):
        return False
    inner = entry.get("hooks")
    if not isinstance(inner, list) or not inner:
        return False
    return all(
        isinstance(h, dict) and _spelling_key(h) in spell
        for h in inner)


def _registration_key(hook: Any) -> Optional[tuple]:
    """What makes two inner hooks THE SAME registration: their spelling key
    and their ``if`` filter. An if-filtered group shares one command across
    many rules, so the ``if`` keeps each rule distinct; a different trailing
    argument is a different spelling key. ``None`` for a non-command item."""
    if not isinstance(hook, dict):
        return None
    key = _spelling_key(hook)
    return (key, hook.get("if")) if key else None


def _template_positions(template_entries: Any) -> dict:
    """``(matcher, spelling key) -> index`` over the template's handlers for
    ONE event, in template order — the order a fresh install runs them in."""
    pos: dict = {}
    n = 0
    for entry in template_entries or []:
        if not isinstance(entry, dict):
            continue
        matcher = normalize_matcher(entry)
        for h in entry.get("hooks", []):
            key = _spelling_key(h if isinstance(h, dict) else None)
            if not key:
                continue
            pos.setdefault((matcher, key), n)
            n += 1
    return pos


def _in_template_order(handlers: list, matcher: str, pos: dict) -> list:
    """A folded group's handlers in the template's own order for ``matcher``
    (so an upgraded file and a fresh install have the same shape). A handler
    the template does not ship under this matcher sorts after those it does,
    in first-seen order."""
    def key(item: tuple) -> tuple:
        i, h = item
        p = pos.get((matcher, _spelling_key(h)))
        return (0, p, i) if p is not None else (1, i, i)

    return [h for _, h in sorted(enumerate(handlers), key=key)]


def _survivor(handlers: list, spell: dict[str, set[str]]) -> Optional[dict]:
    """The ONE handler a set of duplicate registrations folds into, or
    ``None`` when folding would lose a setting of the user's.

    Duplicates with identical keys: the first. Otherwise a handler whose keys
    are not ones VCO shipped for that spelling (a user-edited ``timeout``) is
    the user's setting: when exactly one such key set exists it survives and
    the shipped-valued copies go; when two DIFFERENT non-shipped key sets
    exist, no single survivor keeps both, so the caller does not fold.

    v0.2.113: a copy that only shortens a shipped copy's timeout is not a
    setting worth keeping over it — Claude Code runs the command once and
    applies the timeout of the LAST copy, so such a copy could only get the
    hook killed early. It goes first. Among equal copies, one free of keys
    Claude Code does not read is kept."""
    shipped_sigs = spell.get(_spelling_key(handlers[0]), set())
    shipped = [h for h in handlers if _fields_signature(h) in shipped_sigs]
    handlers = [h for h in handlers
                if not any(_only_a_shorter_timeout(h, s) for s in shipped)]
    handlers.sort(key=lambda h: bool(UNREAD_HOOK_KEYS & h.keys()))
    sigs = [_fields_signature(h) for h in handlers]
    if len(set(sigs)) == 1:
        return handlers[0]
    custom = [(h, s) for h, s in zip(handlers, sigs) if s not in shipped_sigs]
    if len({s for _, s in custom}) > 1:
        return None
    return custom[0][0] if custom else handlers[0]


def _command_run_keys(
    command: Any, shipped_scripts: set, spell: dict[str, set[str]],
) -> set:
    """The run keys of ONE hook command for the duplicate REPORT (v0.2.106).

    A key is an identity VCO itself owns — a shipped hook-script basename the
    command actually RUNS (:func:`vco_hook_scripts_run`: the identity's anchor
    walk, which also sees a wrapped form such as ``MY_FLAG=1 bash …/x.sh`` or
    ``my-wrap.sh && bash …/x.sh``, but never a path that is only an argument —
    ``test -x …/x.sh`` runs nothing), or, for a retired inline registration
    with no script, the whole-command spelling (:func:`_spelling_key`). A
    command of the user's own yields nothing, which is what keeps their
    groups out of the report. Never used by a fold decision (those stay
    spelling-exact)."""
    if not isinstance(command, str) or not command:
        return set()
    ran = {name for name in vco_hook_scripts_run(command) if name in shipped_scripts}
    if ran:
        return {("script", name) for name in ran}
    key = _spelling_key(command)
    return {("command", key)} if key and key in spell else set()


def _group_run_keys(entry: Any, shipped_scripts: set, spell: dict[str, set[str]]) -> set:
    """Every run key a group's commands contribute (see
    :func:`_command_run_keys`)."""
    keys: set = set()
    if not isinstance(entry, dict):
        return keys
    for h in entry.get("hooks", []):
        cmd = hook_command_text(h) if isinstance(h, dict) else ""
        keys |= _command_run_keys(cmd, shipped_scripts, spell)
    return keys


def _fold_duplicate_shipped_groups(
    event: str, entries: list, template_entries: Any,
    spell: dict[str, set[str]], records: Optional[list],
) -> list:
    """Fold duplicate hook groups that are provably VCO's (v0.2.105).

    The merge's other passes work per COMMAND: they heal a stale command, they
    never notice that the SAME shipped hooks sit in several groups. A project
    that received the shipped hooks across several releases therefore keeps
    several groups sharing one matcher — the reported case was four `startup`
    SessionStart groups in one settings.json, so the container-ensure,
    kg-loader and context-size hooks each ran three extra times per session
    start. Nothing was wrong with any single registration; the group COUNT was.

    "Provably VCO's" is EXACT: every command of the group, normalised
    (:func:`_spelling_key`), equals a spelling VCO ships or once shipped
    (:func:`_shipped_spellings`). A command that merely RUNS a shipped script
    — ``my-backup.sh && bash …/ensure-containers.sh``, ``MY_FLAG=1 bash …`` —
    is the user's, and its group is never folded or trimmed (owner rule: a
    user's hook command is never deleted).

    Three decisions, all conservative:

    1. FOLD — groups of ONE event with the SAME matcher are merged into the
       first of them when every one of them is provably VCO's. Duplicate
       registrations collapse to one (:func:`_survivor`): the surviving
       handler keeps its own bytes, a user-edited key (``timeout``) survives
       over a shipped-valued copy unless it only SHORTENS the timeout
       (:func:`_only_a_shorter_timeout`: the longer copy stays), and when two copies carry DIFFERENT
       non-shipped keys the matcher is not folded at all (``kept_user_setting``).
       The group is ordered by the template's own order for that matcher, so
       an upgraded file and a fresh install end up the same shape. The first
       group's other keys (its ``matcher``) are kept.
    2. REDUNDANT ALL-SOURCE GROUPS — a group under `*`, or under no matcher at
       all, in an event where the CURRENT template ships neither form, is a
       legacy "every firing source" group. When it is provably VCO's, each of
       its handlers that another group already runs under the matcher the
       template registers it under — with the same keys, or keys VCO shipped —
       is removed; the group is dropped when nothing is left. A handler with
       keys of the user's stays (``kept_user_setting``). After this, those
       hooks run only on the matcher the template ships them under (e.g.
       SessionStart `startup`), no longer on every resume / clear / compact.
    3. NEVER the user's — a group holding ANY other command is left
       byte-for-byte, and reported through ``records`` (``kept_user_command``)
       ONLY when it really doubles a VCO hook: one of its commands runs a
       hook script VCO ships or once shipped (or is a retired inline
       registration) that ANOTHER group in the same firing context also runs
       (v0.2.106, :func:`_command_run_keys`). A group holding nothing but the
       user's own scripts shares a matcher but runs nothing twice — it is
       left alone and NOT reported, because the report drives a "those hooks
       now run twice" warning the user must be able to trust. Every
       decision taken is appended to ``records`` (``None`` = report nothing).

    Inputs are not mutated: a folded group is a new dict, and a trimmed legacy
    group is a new dict with a new hooks list. Nothing is returned changed when
    no duplicate exists, so the caller's ``merged == existing`` short-circuit
    still holds and a second run is a fixed point.
    """
    if not isinstance(entries, list):
        return entries
    # A matcher the template ships ONE group for is a matcher whose registrations
    # belong in one group. A matcher it ships SEVERAL groups for is a deliberate
    # split (PreToolUse ships two `Bash|PowerShell` and two `Bash` groups;
    # PostToolUse two `Edit|Write` and two `*`) — folding those would make an
    # upgraded file differ from the shipped shape, so they are left alone.
    template_groups: dict[str, int] = {}
    for t in template_entries or []:
        if isinstance(t, dict):
            m = normalize_matcher(t)
            template_groups[m] = template_groups.get(m, 0) + 1
    foldable = {m for m, n in template_groups.items() if n == 1}
    # `*` (every occurrence) and an ABSENT matcher both select every firing
    # source. They are legacy shapes only in an event whose template ships
    # neither — PreCompact deliberately ships `*`, and Stop/SubagentStop ship
    # absent-matcher groups, so those events keep them.
    legacy_forms = {m for m in ("", "*") if m not in template_groups}
    pos = _template_positions(template_entries)

    def _record(action: str, matcher: str, **extra: Any) -> None:
        if records is not None:
            records.append({"action": action, "event": event,
                            "matcher": matcher, **extra})

    # ── 1. same matcher, N shipped groups -> one ───────────────────────────
    slots: dict[str, list[int]] = {}
    for i, entry in enumerate(entries):
        if _entry_is_shipped(entry, spell) and normalize_matcher(entry) in foldable:
            slots.setdefault(normalize_matcher(entry), []).append(i)
    out: list = list(entries)
    dropped: set[int] = set()
    for matcher, idxs in slots.items():
        if len(idxs) < 2:
            continue  # untouched: the original entry object, byte for byte
        order: list = []
        by_key: dict = {}
        for i in idxs:
            for h in entries[i].get("hooks", []):
                key = _registration_key(h)
                if key not in by_key:
                    by_key[key] = []
                    order.append(key)
                by_key[key].append(h)
        survivors = {k: _survivor(by_key[k], spell) for k in order}
        conflicts = [k for k in order if survivors[k] is None]
        if conflicts:
            _record("kept_user_setting", matcher,
                    commands=[hook_command_text(by_key[k][0]) for k in conflicts])
            continue
        collapsed = sorted({hook_command_text(h) for k in order
                            for h in by_key[k] if h is not survivors[k]}, key=str)
        out[idxs[0]] = {**entries[idxs[0]], "hooks": _in_template_order(
            [survivors[k] for k in order], matcher, pos)}
        dropped.update(idxs[1:])
        _record("folded", matcher, groups=len(idxs), duplicate_commands=collapsed)
    out = [e for i, e in enumerate(out) if i not in dropped]

    # ── 1b. multi-group matchers: dedupe identical shipped registrations ───
    # Matchers the template deliberately splits (e.g. PreToolUse Bash|PowerShell)
    # are never merged across distinct hooks, so their separate groups stay
    # intact; if two shipped groups under the same matcher carry the SAME
    # registration key (e.g. a migrated shell-form twin and an exec-form twin),
    # collapse via `_survivor` and drop any emptied group.
    split_slots: dict[str, list[int]] = {}
    for i, entry in enumerate(out):
        if _entry_is_shipped(entry, spell) and normalize_matcher(entry) not in foldable:
            split_slots.setdefault(normalize_matcher(entry), []).append(i)
    split_dropped: set[int] = set()
    for matcher, idxs in split_slots.items():
        if len(idxs) < 2:
            continue
        by_reg: dict[tuple, list[tuple[int, dict]]] = {}
        for i in idxs:
            for h in out[i].get("hooks", []):
                reg = _registration_key(h)
                if reg is not None:
                    by_reg.setdefault(reg, []).append((i, h))
        if not any(len(occ) > 1 for occ in by_reg.values()):
            continue
        survivors_split: dict[tuple, Optional[dict]] = {}
        conflicts_split: list[str] = []
        for reg, occ in by_reg.items():
            if len(occ) < 2:
                continue
            surv = _survivor([h for _, h in occ], spell)
            survivors_split[reg] = surv
            if surv is None:
                conflicts_split.append(hook_command_text(occ[0][1]))
        if conflicts_split:
            _record("kept_user_setting", matcher, commands=conflicts_split)
        resolved_regs = {r for r, s in survivors_split.items() if s is not None}
        if not resolved_regs:
            continue
        emitted_split: set[tuple] = set()
        collapsed_cmds: set[str] = set()
        for i in idxs:
            orig_hooks = out[i].get("hooks", [])
            kept_hooks: list = []
            changed = False
            for h in orig_hooks:
                reg = _registration_key(h)
                if reg not in resolved_regs:
                    kept_hooks.append(h)
                    continue
                if reg in emitted_split:
                    collapsed_cmds.add(hook_command_text(h))
                    changed = True
                    continue
                emitted_split.add(reg)
                surv = survivors_split[reg]
                if surv is not h:
                    changed = True
                kept_hooks.append(surv)
            if changed:
                if kept_hooks:
                    out[i] = {**out[i], "hooks": kept_hooks}
                else:
                    split_dropped.add(i)
        if collapsed_cmds:
            _record("folded", matcher, groups=len(idxs),
                    duplicate_commands=sorted(collapsed_cmds, key=str))
    if split_dropped:
        out = [e for i, e in enumerate(out) if i not in split_dropped]

    # ── 2. legacy all-source groups that duplicate a shipped registration ──
    present: dict = {}
    for entry in out:
        if isinstance(entry, dict) and normalize_matcher(entry) not in legacy_forms:
            for h in entry.get("hooks", []):
                reg = _registration_key(h)
                if reg is not None:
                    present.setdefault((normalize_matcher(entry), reg), []).append(h)
    trimmed: list = []
    for entry in out:
        matcher = normalize_matcher(entry) if isinstance(entry, dict) else ""
        if matcher not in legacy_forms or not _entry_is_shipped(entry, spell):
            trimmed.append(entry)
            continue
        kept: list = []
        removed: list = []
        user_set: list = []
        for h in entry.get("hooks", []):
            reg = _registration_key(h)
            spelled = _spelling_key(h)
            runs_elsewhere = [
                (m, reg) for (m, k) in pos
                if k == spelled and m not in legacy_forms and (m, reg) in present]
            sig = _fields_signature(h)
            if runs_elsewhere and (
                    sig in spell.get(spelled, set())
                    or any(sig == _fields_signature(o) or _only_a_shorter_timeout(h, o)
                           for p in runs_elsewhere for o in present[p])):
                removed.append(hook_command_text(h))
                continue
            if runs_elsewhere:
                user_set.append(hook_command_text(h))
            kept.append(h)
        if user_set:
            _record("kept_user_setting", matcher, commands=user_set)
        if not removed:
            trimmed.append(entry)
            continue
        _record("redundant_all_sources_removed" if not kept
                else "redundant_all_sources_trimmed", matcher, commands=removed)
        if kept:
            trimmed.append({**entry, "hooks": kept})
    out = trimmed

    # ── 3. duplicates that hold a command of the user's: kept, reported ────
    per_matcher: dict[str, int] = {}
    for entry in out:
        if isinstance(entry, dict):
            m = normalize_matcher(entry)
            per_matcher[m] = per_matcher.get(m, 0) + 1
    # v0.2.106 (F2): what each group RUNS, in the module's own identity — a
    # hook-script basename VCO ships or once shipped (current template, prior
    # shipped shape, retired script), or a retired inline command's whole
    # spelling. This is what separates a REAL double run from two groups that
    # merely share a matcher while one of them holds only the user's scripts.
    shipped_scripts = set(vco_shipped_hook_scripts())
    for key in spell:
        ident = vco_hook_script_identity(key)
        if ident:
            shipped_scripts.add(ident)
    group_runs = [_group_run_keys(entry, shipped_scripts, spell) for entry in out]

    def _fires_with(a: str, b: str) -> bool:
        """Two groups share a firing context: same matcher, or one of them is
        the legacy every-source form (``*`` / absent)."""
        return a == b or a in legacy_forms or b in legacy_forms

    for i, entry in enumerate(out):
        if not isinstance(entry, dict) or _entry_is_shipped(entry, spell):
            continue
        matcher = normalize_matcher(entry)
        # Only a matcher whose registrations belong in ONE group (see
        # `foldable`), or a legacy all-source form, can hold a duplicate.
        if matcher not in foldable and matcher not in legacy_forms:
            continue
        looks_duplicate = per_matcher.get(matcher, 0) > 1 or (
            matcher in legacy_forms and len(out) > 1)
        if not looks_duplicate:
            continue
        # v0.2.106 (F2): report a group only when it contains a command that
        # RUNS a VCO-shipped hook another group also runs — i.e. that hook
        # really would run twice. The v0.2.105 report listed every group that
        # merely shoved the same matcher; measured on the owner's v0.2.105
        # "Update all" report most of the named groups held ONLY the
        # project's own scripts (`memory-consolidation-trigger.sh`, …), which
        # VCO never shipped and which run once. Those are not reported.
        others: set = set()
        for j, other in enumerate(out):
            if j != i and isinstance(other, dict) \
                    and _fires_with(matcher, normalize_matcher(other)):
                others |= group_runs[j]
        doubled = group_runs[i] & others
        if not doubled:
            continue
        user_cmds = [
            c for c in _entry_cmds(entry)
            if _command_run_keys(c, shipped_scripts, spell) & doubled]
        if user_cmds:
            _record("kept_user_command", matcher, commands=user_cmds)
    return out


def _if_group_host(entries: list, matcher: str, new_inner: list) -> Optional[dict]:
    """The merged entry an appended batch of ``if`` rules should join, or
    ``None``. Only when EVERY appended hook carries an ``if`` and an entry
    under the same matcher is an if-group (every hook has an ``if``) of the
    same command — never for if-less registrations, whose append behaviour
    is unchanged."""
    if not new_inner or not all(isinstance(h.get("if"), str) for h in new_inner):
        return None
    cmds = {hook_command_text(h) for h in new_inner}
    for entry in entries:
        if not isinstance(entry, dict) or normalize_matcher(entry) != matcher:
            continue
        inner = entry.get("hooks")
        if not isinstance(inner, list) or not inner:
            continue
        if all(isinstance(h, dict) and isinstance(h.get("if"), str) for h in inner) \
                and any(hook_command_text(h) in cmds for h in inner):
            return entry
    return None


_EMPTY_STR_SET: frozenset[str] = frozenset()


def _can_supersede_invocation(
    hook: dict,
    template_hook: dict,
    prior_shipped_keys: set[str] | frozenset[str],
) -> bool:
    """True when ``hook``'s invocation is provably a VCO-shipped spelling of
    ``template_hook`` (canonical :func:`_spelling_key` equals the current
    template key or a declared prior-shipped spelling, with path/quoting,
    pre-v0.2.97 disable-guard, shipped PowerShell launch prefix, and retired
    dummy-arg variants absorbed by :func:`hook_command_key`) and its raw
    ``(command, args)`` actually differs.

    Anything else — a custom interpreter (``pwsh``), extra or altered flags
    before ``-File`` (``-NoLogo``, ``-ExecutionPolicy RemoteSigned``), a
    wrapping shell command, or custom trailing arguments (``--strict``) —
    produces a distinct canonical key and is preserved verbatim as the user's
    own invocation.
    """
    if _invocation_of(hook) == _invocation_of(template_hook):
        return False
    key = _spelling_key(hook)
    t_key = _spelling_key(template_hook)
    if not key or not t_key:
        return False
    return key == t_key or key in prior_shipped_keys


def _dedupe_group_hooks(
    event: str,
    matcher: str,
    hooks: list,
    spell: dict[str, set[str]],
    records: Optional[list],
) -> list:
    """Collapse duplicate shipped registrations inside ONE hook group after
    supersede/reshape (v0.2.110).

    Two handlers collide when they share :func:`_registration_key` (canonical
    invocation ``_spelling_key`` + ``if`` filter) and that spelling is provably
    VCO-shipped (``in spell``). Byte-equivalent / same-field duplicates
    collapse to one; differing non-invocation fields (``timeout``, ``async``,
    ...) delegate to the conservative :func:`_survivor` logic so a single user
    setting survives over a shipped copy and conflicting user settings are both
    kept (recording ``kept_user_setting``). Of two copies that differ only in
    their timeout the longer stays: a leftover short one must not cut a guard.
    """
    by_key: dict[tuple, list[dict]] = {}
    for h in hooks:
        reg = _registration_key(h)
        if reg is not None and reg[0] in spell:
            by_key.setdefault(reg, []).append(h)
    if not any(len(dups) > 1 for dups in by_key.values()):
        return hooks

    survivor_for: dict[tuple, Optional[dict]] = {}
    conflicts: list[str] = []
    for reg, dups in by_key.items():
        if len(dups) < 2:
            continue
        surv = _survivor(dups, spell)
        survivor_for[reg] = surv
        if surv is None:
            conflicts.append(hook_command_text(dups[0]))
    if conflicts and records is not None:
        records.append({
            "action": "kept_user_setting",
            "event": event,
            "matcher": matcher,
            "commands": conflicts,
        })

    out: list = []
    emitted: set[tuple] = set()
    for h in hooks:
        reg = _registration_key(h)
        if reg is None or reg not in survivor_for:
            out.append(h)
            continue
        surv = survivor_for[reg]
        if surv is None:
            out.append(h)
            continue
        if reg in emitted:
            continue
        emitted.add(reg)
        out.append(surv)
    return out


def _wraps_hook_command(command: str) -> bool:
    """True when ``command`` does more than run one hook script: it holds a
    shell control operator outside quotes (``&&``, ``||``, ``;``, ``|``,
    ``&``, a redirect, a newline) or a command substitution, or it starts
    with an environment assignment (``MY_FLAG=1 bash …``).

    v0.2.105 (review R1 H2). The pre-v0.2.97 disable guard VCO itself
    prefixed (``[ -n "$VCT_DISABLE_HOOKS" ] || ``) is stripped first
    (:func:`vco_lib.hook_retirements.normalize_command`), so that shipped
    spelling is still a plain invocation. Conservative by construction: a
    command this cannot read as plain is reported as wrapped, so the merge
    keeps it verbatim instead of replacing it.
    """
    if "\n" in command or "\r" in command:
        return True  # two command lines; normalize_command would join them
    text = normalize_command(command)
    if re.match(r"[A-Za-z_][A-Za-z0-9_]*=", text):
        return True
    quote = ""
    for i, ch in enumerate(text):
        if quote == "'":
            if ch == "'":
                quote = ""
            continue
        if ch == "`" or (ch == "$" and text[i + 1:i + 2] == "("):
            return True
        if quote == '"':
            if ch == '"':
                quote = ""
            continue
        if ch in "'\"":
            quote = ch
        elif ch in "&|;<>":
            return True
    return False


def _hook_fingerprint(hook: dict) -> str:
    """Exact-equality key for one inner hook dict (key order ignored)."""
    return json.dumps(hook, sort_keys=True, default=str)


def _reshape_prior_shipped(
    event: str, matcher: str, hook: dict, ident: Optional[str],
    template_hooks_for: dict, present_hooks: set,
) -> Optional[tuple[Any, list]]:
    """v0.2.101 (B2): ``(shape_row, replacement_hooks)`` when ``hook`` is a
    prior shipped shape the CURRENT template reshaped, else ``None``.

    ``None`` — and the caller's pre-v0.2.101 handling — whenever the reshape
    cannot be positively justified: no row matches; the template no longer
    ships the script under this matcher (nothing to reshape into); or the
    template's registration IS this shape already (a supersede, not a
    reshape). The replacement is copies of the template's handlers minus
    any the user's same matcher already carries verbatim; ``present_hooks``
    is updated so a second prior-shape duplicate collapses instead of
    inserting the group twice.
    """
    if not ident:
        return None
    shape = match_prior_shipped_shape(event, matcher, hook)
    if shape is None:
        return None
    template_hooks = template_hooks_for.get((matcher, ident)) or []
    if not template_hooks:
        return None
    if len(template_hooks) == 1:
        only = template_hooks[0]
        if {k: v for k, v in only.items() if k not in ("command", "args")} == \
                {k: v for k, v in hook.items() if k not in ("command", "args")}:
            return None
    replacement: list = []
    for t_h in template_hooks:
        key = (matcher, _hook_fingerprint(t_h))
        if key in present_hooks:
            continue
        present_hooks.add(key)
        replacement.append(dict(t_h))
    return shape, replacement


def _without_kept_out(event: str, t_entries: Any, keep_out: Any) -> list:
    """A whole template event the user lacks, minus the registrations
    ``keep_out`` rejects. Groups left with no hooks are dropped; groups that
    lose nothing are the template's own objects, exactly as before v0.2.97.
    """
    if not isinstance(t_entries, list):
        return list(t_entries)
    result: list = []
    for t_entry in t_entries:
        inner = t_entry.get("hooks") if isinstance(t_entry, dict) else None
        if not isinstance(inner, list):
            result.append(t_entry)
            continue
        kept = [
            h for h in inner
            if not (
                isinstance(h, dict)
                and (h_cmd := hook_command_text(h))
                and keep_out(event, t_entry, h_cmd)
            )
        ]
        if len(kept) == len(inner):
            result.append(t_entry)
        elif kept:
            result.append({**t_entry, "hooks": kept})
    return result


def strip_shipped_hooks(
    user_hooks: Any, template_hooks: list, *, keep: Any = None,
) -> tuple[Any, list[dict]]:
    """``user_hooks`` without the registrations VCO shipped — the unregister's
    half of the hooks merge (v0.2.106, "Remove project").

    A handler goes only when its command's spelling EQUALS one VCO ships or
    once shipped (:func:`_shipped_spellings` over every ``template_hooks``
    block passed — the current templates; the prior shapes, retired scripts
    and retired inline commands come with it). That is the same exact
    identity the merge folds on, so a command that merely RUNS a shipped
    script (``my-backup.sh && bash …/x.sh``), a shipped command with an
    argument of the user's, and every command of the user's own stay
    byte-for-byte, in their groups. A group left with no handler goes, and an
    event left with no group.

    ``keep(command) -> bool`` keeps a shipped handler anyway — the caller
    keeps the registration of a hook script it did not delete (the user
    changed it), so the script still runs.

    Returns ``(new_hooks, removed)`` — ``removed`` is one ``{"event",
    "matcher", "command"}`` record per handler taken out. Inputs are not
    mutated; a non-dict ``user_hooks`` comes back as it is.
    """
    if not isinstance(user_hooks, dict):
        return user_hooks, []
    spell: dict[str, set[str]] = {}
    for block in template_hooks:
        if isinstance(block, dict):
            for key, sigs in _shipped_spellings(block).items():
                spell.setdefault(key, set()).update(sigs)
    removed: list[dict] = []
    out: dict = {}
    for event, entries in user_hooks.items():
        if not isinstance(entries, list):
            out[event] = entries
            continue
        kept_entries: list = []
        for entry in entries:
            inner = entry.get("hooks") if isinstance(entry, dict) else None
            if not isinstance(inner, list):
                kept_entries.append(entry)
                continue
            kept = []
            for h in inner:
                cmd = hook_command_text(h) if isinstance(h, dict) else ""
                if (cmd and _spelling_key(cmd) in spell
                        and not (keep is not None and keep(cmd))):
                    removed.append({"event": event, "matcher": normalize_matcher(entry),
                                    "command": cmd})
                    continue
                kept.append(h)
            if len(kept) == len(inner):
                kept_entries.append(entry)
            elif kept:
                kept_entries.append({**entry, "hooks": kept})
        if kept_entries:
            out[event] = kept_entries
    return out, removed
