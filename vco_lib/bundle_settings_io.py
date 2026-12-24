# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The I/O half of the bundle's ``.claude/settings.json`` merge.

Read the shipped template, read the project's file, hand both to
:func:`vco_lib.settings_merge.smart_merge_settings` (the pure DECISION half,
v0.2.95), write the answer. Moved out of ``vco_lib.project_init`` in v0.2.97
(size ratchet); ``project_init._merge_settings_template_for_bundle`` is the
thin shim every caller and test still uses.

v0.2.97 — a JSONC ``settings.json`` is no longer skipped. Until now a file
with a comment or a trailing comma was left alone SILENTLY, so newly shipped
hooks never reached it and nothing said so. It is now edited in place through
:mod:`vco_lib.jsonc_edit` (only the members the merge changed are rewritten;
every comment elsewhere is kept; the result is re-parsed and verified), and a
file that cannot be edited that way — or cannot be read at all — is refused
through :mod:`vco_lib.settings_refusal`: left byte-identical, with a
``settings_write_refused_bundle_claude_settings_json`` deferral naming it. The
next successful merge clears that entry. The surface key is the bundle's OWN,
distinct from the env projection's ``claude_settings_json``: the two writers
edit different members, so one's success must not clear the other's refusal.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Callable, Optional

from vco_lib import claude_cli, deferral_emit, settings_refusal
from vco_lib.deferral_report import DeferralEntry
from vco_lib.hooks_settings import render_settings_hooks_as_shell_form
from vco_lib.mcp_scan_rules import retired_settings_allow_patterns
from vco_lib.parked_hooks import ParkedHooksState
from vco_lib.settings_merge import smart_merge_settings
from vco_lib.settings_provenance import delivered_deny_rules

__all__ = ["CID_CLAUDE_CODE_BELOW_MIN", "REFUSAL_SURFACE", "STATUS_EDIT_REFUSED",
           "STATUS_UNPARSEABLE", "fresh_settings_from_template",
           "merge_settings_template", "retry_command", "settings_template_path"]

#: ``settings_write_refused_<surface>`` family member for this writer.
REFUSAL_SURFACE = "bundle_claude_settings_json"
STATUS_UNPARSEABLE = "unchanged (user file unparseable)"
STATUS_EDIT_REFUSED = "unchanged (JSONC edit refused)"
#: Shared with :data:`vco_lib.claude_cli.CID_CLAUDE_CODE_BELOW_MIN` and
#: :data:`vco_lib.doctor.CID_CLAUDE_CODE_BELOW_MIN`.
CID_CLAUDE_CODE_BELOW_MIN = "claude_code_below_min_version"

#: ``write(target, data) -> redirect`` — ``project_init._write_file_atomic``.
Writer = Callable[[Path, bytes], Optional[Path]]


def settings_template_path(orchestrator_root: Path) -> Path:
    """The OS-specific settings.json template the bundle merges — one home
    (moved from ``project_init`` in v0.2.102; the launcher's parked-hook
    carry check, ``vco_lib.parked_hooks carried``, reads the same file)."""
    import platform
    name = (
        "settings.json.windows.template"
        if platform.system() == "Windows"
        else "settings.json.linux.template"
    )
    return Path(orchestrator_root) / "templates" / name


def retry_command(project_root: Path) -> str:
    """The command that re-runs this writer for ``project_root``."""
    return (f"python -m vco_lib.project_init install-bundle "
            f"--folder '{project_root}' --update")


def _exec_form_preflight_entry(
    version_text: Optional[str], root: Path
) -> DeferralEntry:
    """Build the ``claude_code_below_min_version`` deferral emitted when a
    bundle install/update keeps Windows hooks in shell form because Claude Code
    is below :data:`vco_lib.claude_cli.MIN_EXEC_FORM_CLAUDE_CODE_VERSION` or
    its version could not be determined."""
    min_ver = claude_cli.MIN_EXEC_FORM_CLAUDE_CODE_VERSION
    parsed = claude_cli.parse_claude_version(version_text)
    if parsed is not None:
        installed = f"{parsed[0]}.{parsed[1]}.{parsed[2]}"
        title = f"Claude Code {installed} is below {min_ver} — Windows hooks kept in shell form"
        detected = (
            f"Claude Code {installed} is below the minimum {min_ver} required "
            "for exec-form hooks (`args: string[]`); VCO kept Windows hooks in "
            "shell form so existing sessions continue working."
        )
    else:
        title = f"Claude Code version could not be verified (>= {min_ver} required) — Windows hooks kept in shell form"
        detected = (
            "Claude Code CLI version could not be determined (`claude --version` "
            "unavailable or unparseable); VCO kept Windows hooks in shell form "
            f"because exec-form hooks (`args: string[]`) require Claude Code >= {min_ver}."
        )
    return DeferralEntry(
        condition_id=CID_CLAUDE_CODE_BELOW_MIN,
        title=title,
        detected=detected,
        why_deferred=(
            "Upgrading Claude Code changes the user's global installation, so "
            "VCO never does it unattended. Exec-form hooks (`command` + `args`, "
            f"introduced in Claude Code {min_ver}) remove the Git Bash hop on "
            "Windows, but an older Claude Code ignores `args` and hangs. VCO "
            "therefore rendered this update's hooks in shell form instead. "
            f"After upgrading Claude Code to >= {min_ver}, re-run the bundle "
            "update to switch hooks to exec form and clear this entry."
        ),
        command_to_apply=(
            f"{claude_cli.CLAUDE_CODE_UPGRADE_COMMAND}\n"
            "# Then re-run the bundle update to convert Windows hooks to exec form:\n"
            f"{retry_command(root)}"
        ),
        severity="warning",
        kg_node_refs=["docs/CLAUDE_CODE_COMPATIBILITY.md"],
    )


def _preflight_exec_form_template(
    template_data: dict, *, root: Optional[Path], dry_run: bool,
    existing_data: Optional[dict] = None,
) -> dict:
    """Preflight Claude Code version before writing a template that contains
    exec-form hooks (v0.2.110, lane HOOKEXEC).

    Templates without exec-form hooks (e.g. Linux/macOS) pass straight through
    without invoking ``claude --version``. When the template contains exec-form
    hooks:
      * Claude Code positively ``>= 2.1.139`` -> keep exec form and (on a real
        run) clear any open ``claude_code_below_min_version`` deferral.
      * Claude Code positively ``< 2.1.139`` -> render the template's hooks
        back to shell form via :func:`render_settings_hooks_as_shell_form` and
        (on a real run) emit ``claude_code_below_min_version`` with actionable
        upgrade instructions.
      * Probe UNKNOWN (``None`` — CLI absent, timed out, or unparseable): keep
        exec form when the project's CURRENT settings (``existing_data``) are
        ALREADY exec form — a failed/timed-out probe must never downgrade a
        working exec-form install back to shell form. Only a POSITIVE
        below-min answer may downgrade. With no existing exec-form settings (a
        fresh install) unknown falls back to shell form, the safe default that
        cannot hang an old Claude Code.
    """
    if not claude_cli.dict_has_exec_form_hooks(template_data):
        return template_data
    version_text = claude_cli.probe_claude_version()
    supported = claude_cli.supports_hook_exec_form(version_text)
    if supported is True:
        if not dry_run and root is not None:
            try:
                deferral_emit.resolve_conditions(root, [CID_CLAUDE_CODE_BELOW_MIN])
            except Exception:  # noqa: BLE001 — never block settings merge on ledger I/O
                pass
        return template_data
    if supported is None and claude_cli.dict_has_exec_form_hooks(existing_data):
        # Unknown version, but this project is already running exec-form hooks
        # (an earlier update landed them). Do NOT downgrade on a probe that
        # merely failed or timed out — only a positive below-min answer can.
        return template_data
    if not dry_run and root is not None:
        try:
            deferral_emit.emit(root, _exec_form_preflight_entry(version_text, root),
                                keep_first_detected=True)
        except Exception:  # noqa: BLE001 — never block settings merge on ledger I/O
            pass
    return render_settings_hooks_as_shell_form(template_data)


def fresh_settings_from_template(
    template_path: Path,
    *,
    parked: Optional[ParkedHooksState] = None,
    kept_out: Optional[list] = None,
    project_root: Optional[Path] = None,
    dry_run: bool = False,
    preflight_claude_version: bool = False,
    _template_data: Optional[dict] = None,
) -> dict:
    """The settings a project gets when it has no ``settings.json`` yet: the
    shipped template, minus the hooks the launcher has parked for it (only
    when that answer is readable). One home for "a fresh file from the
    template" — the bundle's create branch below and ``install.py
    --adopt-project-replace-all`` (v0.2.104) both start from it, so a
    whole-file rewrite can never drop a template key (``hooks``,
    ``skillOverrides``, ``idleCompaction``, the ``env`` block, the
    permission denies).

    Raises ``OSError`` / ``ValueError`` when the template cannot be read or
    parsed — a missing shipped template is a broken install, never a case to
    paper over.
    """
    if _template_data is None:
        raw_template = json.loads(template_path.read_text(encoding="utf-8"))
        template_data = (
            _preflight_exec_form_template(
                raw_template, root=project_root, dry_run=dry_run
            )
            if preflight_claude_version
            else raw_template
        )
    else:
        template_data = _template_data
    return smart_merge_settings(
        {}, template_data, kept_out=kept_out,
        parked=parked if parked is not None and parked.readable else None)


def merge_settings_template(
    template_path: Path,
    target_path: Path,
    *,
    dry_run: bool,
    write: Writer,
    retired_removed: Optional[list] = None,
    parked: Optional[ParkedHooksState] = None,
    kept_out: Optional[list] = None,
    duplicate_groups: Optional[list] = None,
    project_root: Optional[Path] = None,
    preflight_claude_version: bool = False,
) -> tuple[str, Optional[Path]]:
    """Merge the template into ``target_path``; see the shim's docstring in
    ``project_init`` for the full status contract.

    Returns ``(status, redirect)``; ``status`` is one of ``would-create`` /
    ``created`` / ``would-merge`` / ``merged`` / ``unchanged`` /
    :data:`STATUS_UNPARSEABLE` / :data:`STATUS_EDIT_REFUSED`. A refusal is
    recorded at ``project_root`` (default: the parent of the ``.claude``
    directory) on a real run only — a dry run reports, it never writes the
    ledger.

    ``preflight_claude_version`` (v0.2.110, lane HOOKEXEC): set to ``True`` by
    the bundle engine (``project_init.install_project_bundle``) so a template
    containing exec-form hooks is checked against ``claude --version`` before
    writing. A positive ``< 2.1.139`` renders the hooks back to shell form with
    a ``claude_code_below_min_version`` deferral; an UNKNOWN probe (timeout /
    unparseable) downgrades only when the project is NOT already exec-form, so
    a failed probe never breaks a working exec-form install.
    """
    root = project_root if project_root is not None else target_path.parent.parent
    raw_template = json.loads(template_path.read_text(encoding="utf-8"))

    if not target_path.exists():
        template_data = (
            _preflight_exec_form_template(raw_template, root=root, dry_run=dry_run)
            if preflight_claude_version
            else raw_template
        )
        created = fresh_settings_from_template(
            template_path, parked=parked, kept_out=kept_out,
            project_root=root, dry_run=dry_run, _template_data=template_data)
        if dry_run:
            return "would-create", None
        target_path.parent.mkdir(parents=True, exist_ok=True)
        return "created", write(
            target_path, (json.dumps(created, indent=2) + "\n").encode("utf-8"))

    loaded = settings_refusal.load_for_edit(target_path)
    if not isinstance(loaded, tuple):  # a Refusal — the file exists (checked above)
        if loaded is not None and not dry_run:
            settings_refusal.record(root, REFUSAL_SURFACE, loaded,
                                    retry_command=retry_command(root))
        return STATUS_UNPARSEABLE, None
    existing, raw = loaded

    # v0.2.110 M2: the merge path KNOWS the current settings, so a failed or
    # timed-out version probe must not downgrade an already-exec-form project
    # back to shell form (only a positive below-min answer may).
    template_data = (
        _preflight_exec_form_template(
            raw_template, root=root, dry_run=dry_run, existing_data=existing)
        if preflight_claude_version
        else raw_template
    )

    merged = smart_merge_settings(
        existing, template_data, retired_removed=retired_removed,
        parked=parked, kept_out=kept_out,
        duplicate_groups=duplicate_groups,
        # v0.2.101: the settings-merge arm of the MCP retirement scrub —
        # same one-home rule table (mcp_scan_rules.toml) the ~/.claude.json
        # registration scrub reads. Only the merge path can carry it: the
        # create path starts from the template, which no longer ships the
        # retired pattern.
        retired_allow=retired_settings_allow_patterns(),
        delivered_deny=delivered_deny_rules(root),
    )
    if merged == existing:
        if not dry_run:  # nothing is owed any more: a recorded refusal is over
            settings_refusal.clear_recorded(root, REFUSAL_SURFACE)
        return "unchanged", None
    if dry_run:
        return "would-merge", None

    text = settings_refusal.edit_text_or_record(
        root, REFUSAL_SURFACE, target_path, raw, merged,
        indent=2, retry_command=retry_command(root))
    if text is None:
        return STATUS_EDIT_REFUSED, None
    redirect = write(target_path, text.encode("utf-8"))
    settings_refusal.clear_recorded(root, REFUSAL_SURFACE)
    return "merged", redirect
