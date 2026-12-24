# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.110 (lane HOOKEXEC) — Windows hooks in Claude Code exec form.

Windows hooks previously ran as ``claude -> Git Bash -> powershell.exe`` because
``templates/settings.json.windows.template`` registered shell-form command
strings. Claude Code's documented **exec form** (``args: string[]``, introduced
in Claude Code **2.1.139**) resolves ``command`` directly as an executable and
spawns it with ``args`` as argv with no shell on any platform, substituting path
placeholders like ``${CLAUDE_PROJECT_DIR}`` into each element as plain strings.

Pinned here:
1. Every Windows template hook uses exec form (``"command": "powershell.exe"``,
   ``"args": ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
   "-File", "${CLAUDE_PROJECT_DIR}/.claude/hooks/<name>.ps1", ...]``), drops the
   dead ``"$CLAUDE_TOOL_NAME" "$CLAUDE_USER_MESSAGE"`` args, and preserves real
   args (``wait-guard.ps1`` ``record-expansion`` / ``pretooluse``). Linux stays
   in shell form.
2. Live ``pwsh`` execution with the exact template ``args`` (including a spaced
   project path) delivers stdin JSON, allows benign calls (exit 0), and blocks
   refused calls (exit 2).
3. Minimum Claude Code version gate (``vco_lib.claude_cli`` + ``vco_lib.doctor``
   + ``vco_lib.deferral_probes``): ``< 2.1.139`` on Windows (or any project
   declaring exec-form hooks) flags ``claude_code_below_min_version``;
   ``>= 2.1.139`` passes and self-resolves; unknown CLI version reports
   ``unknown`` without clearing an existing deferral.
4. Every consumer handles exec form: ``hooks_settings`` (list, disable/enable
   byte-for-byte round-trip across all Windows template hooks, no multi-hook
   collision on bare ``powershell.exe``, sibling units, relative-path anchor in
   ``args``, legacy shell-form parked dedupe, retired refusal),
   ``hook_retirements`` (``hook_command_key`` unification, scrub),
   ``settings_merge`` (v0.2.109 and v0.2.110-pre -> exec form, idempotency,
   user hooks and custom args/timeouts preserved, ``strip_shipped_hooks``),
   ``hook_relative_paths``, and ``edit_post_check``.
"""
from __future__ import annotations

import copy
import json
import shutil
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.common.pwsh import quiet_flags  # noqa: E402
from vco_lib import (  # noqa: E402
    claude_cli,
    deferral_probes,
    doctor,
    edit_post_check,
    hook_relative_paths,
    hook_retirements,
    hooks_settings,
    settings_merge,
)
from vco_lib.deferral_report import DeferralReport  # noqa: E402
from vco_lib.parked_hooks import ParkedHook, ParkedHooksState  # noqa: E402

LINUX_TPL = REPO_ROOT / "templates" / "settings.json.linux.template"
WINDOWS_TPL = REPO_ROOT / "templates" / "settings.json.windows.template"
V02109_WIN = REPO_ROOT / "tests" / "fixtures" / "settings_templates_v0.2.109" / "windows.json"
HOOKS_DIR = REPO_ROOT / "templates" / "hooks"
PWSH = shutil.which("pwsh")


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _iter_hooks(doc: dict):
    for event, groups in (doc.get("hooks") or {}).items():
        for g in groups:
            matcher = hooks_settings.normalize_matcher(g)
            for h in g.get("hooks") or []:
                yield event, matcher, h


# ═══════════════════════════════════════════════════════════════════════
# 1. Template contract: Windows exec form, Linux shell form
# ═══════════════════════════════════════════════════════════════════════


class TestWindowsTemplateExecForm:
    def test_every_windows_hook_is_exec_form_powershell_exe(self) -> None:
        doc = _load(WINDOWS_TPL)
        hooks = list(_iter_hooks(doc))
        assert len(hooks) >= 50
        for event, matcher, h in hooks:
            assert hooks_settings.is_exec_form(h), (event, matcher, h)
            assert h["command"] == "powershell.exe", (event, matcher, h)
            args = h["args"]
            assert args[:5] == [
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
            ], (event, matcher, args)
            script = args[5]
            assert script.startswith("${CLAUDE_PROJECT_DIR}/.claude/hooks/"), script
            assert script.endswith(".ps1"), script
            assert '"' not in script and ":-" not in script, script

    def test_dead_claude_env_args_are_dropped(self) -> None:
        raw = WINDOWS_TPL.read_text(encoding="utf-8")
        assert "CLAUDE_TOOL_NAME" not in raw
        assert "CLAUDE_USER_MESSAGE" not in raw

    def test_wait_guard_preserves_mode_arguments(self) -> None:
        doc = _load(WINDOWS_TPL)
        wg = [
            (event, matcher, h["args"][6:])
            for event, matcher, h in _iter_hooks(doc)
            if h["args"][5].endswith("/wait-guard.ps1")
        ]
        assert ("UserPromptExpansion", "loop|schedule", ["record-expansion"]) in wg
        pre_matchers = {
            matcher for event, matcher, tail in wg
            if event == "PreToolUse" and tail == ["pretooluse"]
        }
        assert pre_matchers == {"Bash", "PowerShell", "Read", "ScheduleWakeup|CronCreate"}
        # The only other hook with a mode: at SessionStart (v0.2.113) the alert
        # delivery repeats the stopped subagents; its other events pass none.
        extra = [
            (event, h["args"][5].rsplit("/", 1)[1], h["args"][6:])
            for event, _matcher, h in _iter_hooks(doc)
            if h["args"][6:] and not h["args"][5].endswith("/wait-guard.ps1")
        ]
        assert extra == [("SessionStart", "agent-alerts-deliver.ps1", ["session-start"])]

    def test_linux_template_remains_shell_form(self) -> None:
        doc = _load(LINUX_TPL)
        for event, matcher, h in _iter_hooks(doc):
            assert "args" not in h, (event, matcher, h)
            assert isinstance(h["command"], str) and h["command"].startswith("bash ")


@pytest.mark.skipif(not PWSH, reason="pwsh not installed")
class TestExecFormLivePwshExecution:
    """Exercise real `.ps1` hooks directly via argv (no shell) using the exact
    flags from `templates/settings.json.windows.template`, including a project
    path containing spaces."""

    def _stage_project(self, tmp_path: Path) -> Path:
        proj = tmp_path / "Project With Spaces"
        dst = proj / ".claude" / "hooks"
        shutil.copytree(HOOKS_DIR, dst)
        return proj

    def _run_template_hook(
        self, proj: Path, event: str, matcher: str, stem: str, payload: dict
    ) -> subprocess.CompletedProcess:
        doc = _load(WINDOWS_TPL)
        matched = [
            h for ev, m, h in _iter_hooks(doc)
            if ev == event and m == matcher and h["args"][5].endswith(f"/{stem}.ps1")
        ]
        assert len(matched) == 1, (event, matcher, stem)
        raw_args = matched[0]["args"]
        # Mirror Claude Code exec-form plain-string substitution (no shell!).
        # The template argv already carries ``-NoProfile``; prepend the
        # journal-silencing fragment so this LIVE POSIX spawn does not dump the
        # scriptblocks to syslog (tests/common/pwsh.py). Empty on Windows.
        argv = [
            PWSH,
            *quiet_flags(),
            *(a.replace("${CLAUDE_PROJECT_DIR}", str(proj)) for a in raw_args),
        ]
        assert PWSH is not None
        return subprocess.run(
            argv,
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    def test_pre_vercel_token_guard_delivers_stdin_and_exit_2_without_shell(
        self, tmp_path: Path
    ) -> None:
        proj = self._stage_project(tmp_path)
        allow = self._run_template_hook(
            proj, "PreToolUse", "Bash|PowerShell", "pre-vercel-token-guard",
            {"tool_name": "Bash", "tool_input": {"command": "git status"}},
        )
        assert allow.returncode == 0, allow.stderr

        deny = self._run_template_hook(
            proj, "PreToolUse", "Bash|PowerShell", "pre-vercel-token-guard",
            {"tool_name": "Bash", "tool_input": {"command": "vercel deploy --token=vcp_fake123"}},
        )
        assert deny.returncode == 2, (deny.returncode, deny.stderr)
        assert "BLOCKED" in deny.stderr

    def test_wait_guard_receives_mode_arg_and_emits_deny_json_on_stdout(
        self, tmp_path: Path
    ) -> None:
        proj = self._stage_project(tmp_path)
        allow = self._run_template_hook(
            proj, "PreToolUse", "Bash", "wait-guard",
            {"tool_name": "Bash", "tool_input": {"command": "git status"}},
        )
        assert allow.returncode == 0, allow.stderr
        assert allow.stdout.strip() == ""

        deny = self._run_template_hook(
            proj, "PreToolUse", "Bash", "wait-guard",
            {"tool_name": "Bash", "tool_input": {"command": "sleep 60"}, "session_id": "s-exec"},
        )
        assert deny.returncode == 0, (deny.returncode, deny.stderr)
        envelope = json.loads(deny.stdout)
        assert envelope["hookSpecificOutput"]["permissionDecision"] == "deny"


# ═══════════════════════════════════════════════════════════════════════
# 2. Minimum Claude Code version gate (>= 2.1.139)
# ═══════════════════════════════════════════════════════════════════════


class TestMinClaudeCodeVersionGate:
    def test_version_constant_and_parser(self) -> None:
        assert claude_cli.MIN_EXEC_FORM_CLAUDE_CODE_VERSION == "2.1.139"
        assert claude_cli.MIN_EXEC_FORM_CLAUDE_CODE_TUPLE == (2, 1, 139)
        assert claude_cli.parse_claude_version("2.1.312 (Claude Code)") == (2, 1, 312)
        assert claude_cli.parse_claude_version("2.1.138") == (2, 1, 138)
        assert claude_cli.parse_claude_version("") is None
        assert claude_cli.parse_claude_version(None) is None
        assert claude_cli.parse_claude_version("no-version") is None

        assert claude_cli.supports_hook_exec_form("2.0.0 (Claude Code)") is False
        assert claude_cli.supports_hook_exec_form("2.1.138 (Claude Code)") is False
        assert claude_cli.supports_hook_exec_form("2.1.139 (Claude Code)") is True
        assert claude_cli.supports_hook_exec_form("2.1.312 (Claude Code)") is True
        assert claude_cli.supports_hook_exec_form(None) is None

    def _stage_exec_settings(self, folder: Path) -> None:
        claude_dir = folder / ".claude"
        claude_dir.mkdir(exist_ok=True)
        (claude_dir / "settings.json").write_text(
            WINDOWS_TPL.read_text(encoding="utf-8"), encoding="utf-8"
        )

    def test_doctor_flags_below_min_on_windows_and_self_resolves_after_upgrade(
        self, tmp_path: Path
    ) -> None:
        self._stage_exec_settings(tmp_path)
        # Below minimum on Windows with exec-form hooks -> STATUS_PROBLEM + deferral emitted.
        old_res = doctor.DoctorResolvers(
            platform_name="win32",
            claude_version=lambda: "2.1.138 (Claude Code)",
        )
        findings = doctor.probe_claude_code_version(tmp_path, old_res, {})
        assert len(findings) == 1
        f = findings[0]
        assert f.status == doctor.STATUS_PROBLEM
        assert f.condition_id == doctor.CID_CLAUDE_CODE_BELOW_MIN
        assert f.fix == doctor.FIX_DEFER
        assert "2.1.138" in f.summary and "2.1.139" in f.summary
        assert "claude update" in f.command

        report = doctor.DoctorReport(folder=tmp_path, scope=doctor.SCOPE_FULL, findings=findings)
        emitted = doctor.emit_findings(tmp_path, report)
        assert emitted == [doctor.CID_CLAUDE_CODE_BELOW_MIN]
        ledger_cids = [e.condition_id for e in DeferralReport.read(tmp_path).entries]
        assert ledger_cids == [doctor.CID_CLAUDE_CODE_BELOW_MIN]

        # Upgraded to >= 2.1.139 -> STATUS_OK and self-resolves the deferral.
        new_res = doctor.DoctorResolvers(
            platform_name="win32",
            claude_version=lambda: "2.1.139 (Claude Code)",
        )
        ok_findings = doctor.probe_claude_code_version(tmp_path, new_res, {})
        assert len(ok_findings) == 1
        assert ok_findings[0].status == doctor.STATUS_OK
        assert ok_findings[0].condition_id == doctor.CID_CLAUDE_CODE_BELOW_MIN
        ok_report = doctor.DoctorReport(folder=tmp_path, scope=doctor.SCOPE_FULL, findings=ok_findings)
        assert doctor.healthy_condition_ids(ok_report) == [doctor.CID_CLAUDE_CODE_BELOW_MIN]
        doctor.emit_findings(tmp_path, ok_report)
        assert DeferralReport.read(tmp_path).entries == []

    def test_doctor_uses_bootstrap_envelope_when_present(self, tmp_path: Path) -> None:
        self._stage_exec_settings(tmp_path)
        called = False

        def _should_not_run() -> str:
            nonlocal called
            called = True
            return "2.1.300"

        res = doctor.DoctorResolvers(platform_name="win32", claude_version=_should_not_run)
        ctx = {"bootstrap_envelope": {"system": {"claude_cli": {"version": "2.1.120 (Claude Code)"}}}}
        findings = doctor.probe_claude_code_version(tmp_path, res, ctx)
        assert not called
        assert findings[0].status == doctor.STATUS_PROBLEM
        assert "2.1.120" in findings[0].summary

    def test_doctor_unknown_when_claude_cli_missing_on_windows(self, tmp_path: Path) -> None:
        self._stage_exec_settings(tmp_path)
        res = doctor.DoctorResolvers(platform_name="win32", claude_version=lambda: None)
        findings = doctor.probe_claude_code_version(tmp_path, res, {})
        assert len(findings) == 1
        assert findings[0].status == doctor.STATUS_UNKNOWN
        assert findings[0].condition_id == ""

    def test_doctor_on_linux_skips_when_no_exec_form_hooks_and_checks_when_present(
        self, tmp_path: Path
    ) -> None:
        # Plain Linux project (shell-form hooks only) -> OK even if fake CLI is 2.0.0.
        claude_dir = tmp_path / ".claude"
        claude_dir.mkdir()
        (claude_dir / "settings.json").write_text(
            LINUX_TPL.read_text(encoding="utf-8"), encoding="utf-8"
        )
        res = doctor.DoctorResolvers(platform_name="linux", claude_version=lambda: "2.0.0")
        findings = doctor.probe_claude_code_version(tmp_path, res, {})
        assert findings[0].status == doctor.STATUS_OK
        assert findings[0].condition_id == ""

        # Project with an exec-form hook on Linux + old Claude Code -> PROBLEM!
        (claude_dir / "settings.json").write_text(
            json.dumps({
                "hooks": {"Stop": [{"hooks": [
                    {"type": "command", "command": "${CLAUDE_PROJECT_DIR}/.claude/hooks/x.sh", "args": []}
                ]}]}
            }),
            encoding="utf-8",
        )
        findings = doctor.probe_claude_code_version(tmp_path, res, {})
        assert findings[0].status == doctor.STATUS_PROBLEM
        assert findings[0].condition_id == doctor.CID_CLAUDE_CODE_BELOW_MIN

    def test_clear_probe_tri_state(self, tmp_path: Path) -> None:
        ctx = deferral_probes.ProbeContext(folder=tmp_path)
        with mock.patch.object(deferral_probes.sys, "platform", "win32"):
            with mock.patch.object(claude_cli, "probe_claude_version", return_value="2.1.138"):
                assert deferral_probes.claude_code_below_min_version(ctx) is True
            with mock.patch.object(claude_cli, "probe_claude_version", return_value="2.1.139"):
                assert deferral_probes.claude_code_below_min_version(ctx) is False
            with mock.patch.object(claude_cli, "probe_claude_version", return_value=None):
                assert deferral_probes.claude_code_below_min_version(ctx) is None


# ═══════════════════════════════════════════════════════════════════════
# 3. Consumers: hooks_settings, hook_retirements, settings_merge,
#    hook_relative_paths, edit_post_check
# ═══════════════════════════════════════════════════════════════════════


class TestExecFormConsumers:
    def test_shipped_hook_scripts_includes_all_windows_ps1_hooks(self) -> None:
        scripts = hooks_settings.shipped_hook_scripts(REPO_ROOT)
        assert scripts is not None
        ps1_scripts = {s for s in scripts if s.endswith(".ps1")}
        sh_scripts = {s for s in scripts if s.endswith(".sh")}
        assert len(ps1_scripts) >= 30
        assert {s[:-4] for s in ps1_scripts} == {s[:-3] for s in sh_scripts}

    def test_hooks_settings_disable_enable_byte_for_byte_every_windows_entry(
        self, tmp_path: Path
    ) -> None:
        """Disable and re-enable EVERY entry in the shipped Windows exec-form
        template: removing ONE hook in a 12-hook startup group must NOT touch
        its 11 siblings (no collision on bare `powershell.exe`), and re-enable
        must restore the file byte-for-byte."""
        original = WINDOWS_TPL.read_text(encoding="utf-8")
        path = tmp_path / "settings.json"
        path.write_text(original, encoding="utf-8")

        doc = hooks_settings.load_settings(path)
        entries, skipped = hooks_settings.list_hooks(doc)
        assert skipped == []
        assert len(entries) >= 50
        # Every listed command carries the script path, never bare `powershell.exe`.
        assert all(".claude/hooks/" in e["command"] for e in entries)

        for entry in entries:
            path.write_text(original, encoding="utf-8")
            doc = hooks_settings.load_settings(path)
            parked = hooks_settings.remove_hook_unit(
                doc, entry["event"], entry["matcher"], entry["command"]
            )
            hooks_settings.write_settings(doc)
            # Disabling one startup hook must leave the other 11 in place.
            if entry["event"] == "SessionStart" and entry["matcher"] == "startup":
                remaining = doc.data["hooks"]["SessionStart"][0]["hooks"]
                assert len(remaining) == 11, entry["command"]

            doc2 = hooks_settings.load_settings(path)
            changed = hooks_settings.restore_hook_unit(
                doc2,
                json.loads(json.dumps(parked)),
                anchor_scripts=hooks_settings.shipped_hook_scripts(REPO_ROOT),
            )
            assert changed is True
            hooks_settings.write_settings(doc2)
            assert path.read_text(encoding="utf-8") == original, entry

    def test_hooks_settings_anchors_relative_exec_form_park_in_place(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "settings.json"
        path.write_text('{"hooks": {}}\n', encoding="utf-8")
        doc = hooks_settings.load_settings(path)
        parked = {
            "schema": hooks_settings.PARKED_SCHEMA_VERSION,
            "event": "Stop",
            "matcher": "",
            "group_index": 0,
            "hook_index": 0,
            "group_removed": True,
            "group_extra": {},
            "group_key_index": 0,
            "event_index": None,
            "hooks_key_index": None,
            "item": {
                "type": "command",
                "command": "powershell.exe",
                "args": [
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    ".claude/hooks/notify-stop.ps1",
                ],
                "timeout": 5,
            },
        }
        assert hooks_settings.insert_hook(
            doc, parked, anchor_scripts=hooks_settings.shipped_hook_scripts(REPO_ROOT)
        )
        restored = doc.data["hooks"]["Stop"][0]["hooks"][0]
        assert restored["command"] == "powershell.exe"
        assert restored["args"][5] == "${CLAUDE_PROJECT_DIR}/.claude/hooks/notify-stop.ps1"

    def test_hooks_settings_refuses_retired_exec_form_park(self, tmp_path: Path) -> None:
        path = tmp_path / "settings.json"
        path.write_text('{"hooks": {}}\n', encoding="utf-8")
        doc = hooks_settings.load_settings(path)
        parked = {
            "schema": hooks_settings.PARKED_SCHEMA_VERSION,
            "event": "Stop",
            "matcher": "",
            "group_index": 0,
            "hook_index": 0,
            "group_removed": True,
            "group_extra": {},
            "group_key_index": 0,
            "event_index": None,
            "hooks_key_index": None,
            "item": {
                "type": "command",
                "command": "powershell.exe",
                "args": ["-NoProfile", "-File", "${CLAUDE_PROJECT_DIR}/.claude/hooks/cost-tracker.ps1"],
            },
        }
        with pytest.raises(hooks_settings.HooksSettingsError) as exc:
            hooks_settings.insert_hook(doc, parked)
        assert exc.value.code == "hook_retired"

    def test_hooks_settings_legacy_shell_park_dedupes_against_live_exec_form(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "settings.json"
        path.write_text(WINDOWS_TPL.read_text(encoding="utf-8"), encoding="utf-8")
        doc = hooks_settings.load_settings(path)
        legacy_parked = {
            "schema": hooks_settings.PARKED_SCHEMA_VERSION,
            "event": "Stop",
            "matcher": "",
            "group_index": 0,
            "hook_index": 0,
            "group_removed": False,
            "group_extra": {},
            "group_key_index": None,
            "event_index": None,
            "hooks_key_index": None,
            "item": {
                "type": "command",
                "command": 'powershell -NoProfile -ExecutionPolicy Bypass -File "${CLAUDE_PROJECT_DIR}/.claude/hooks/notify-stop.ps1"',
                "timeout": 5,
                "async": True,
            },
        }
        assert hooks_settings.insert_hook(doc, legacy_parked) is False

    def test_hook_command_key_unifies_shell_and_exec_but_keeps_user_edits_distinct(
        self,
    ) -> None:
        exec_ptu = {
            "type": "command",
            "command": "powershell.exe",
            "args": [
                "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                "-File", "${CLAUDE_PROJECT_DIR}/.claude/hooks/pre-tool-use.ps1",
            ],
        }
        shell_ptu_v0109 = (
            'powershell -NoProfile -ExecutionPolicy Bypass -File '
            '"${CLAUDE_PROJECT_DIR}/.claude/hooks/pre-tool-use.ps1" '
            '"$CLAUDE_TOOL_NAME" "$CLAUDE_USER_MESSAGE"'
        )
        shell_ptu_rel = (
            'powershell -NoProfile -ExecutionPolicy Bypass -File '
            '.claude\\hooks\\pre-tool-use.ps1 "$CLAUDE_TOOL_NAME" "$CLAUDE_USER_MESSAGE"'
        )
        assert hook_retirements.hook_command_key(exec_ptu) == hook_retirements.hook_command_key(shell_ptu_v0109)
        assert hook_retirements.hook_command_key(exec_ptu) == hook_retirements.hook_command_key(shell_ptu_rel)
        # User custom arg or custom interpreter stays distinct.
        custom_arg = 'powershell -NoProfile -ExecutionPolicy Bypass -File "${CLAUDE_PROJECT_DIR}/.claude/hooks/pre-tool-use.ps1" --strict'
        custom_pwsh = 'pwsh -File "${CLAUDE_PROJECT_DIR}/.claude/hooks/pre-tool-use.ps1"'
        wrapped = 'my-prep.ps1 && powershell -NoProfile -ExecutionPolicy Bypass -File "${CLAUDE_PROJECT_DIR}/.claude/hooks/pre-tool-use.ps1"'
        assert hook_retirements.hook_command_key(custom_arg) != hook_retirements.hook_command_key(exec_ptu)
        assert hook_retirements.hook_command_key(custom_pwsh) != hook_retirements.hook_command_key(exec_ptu)
        assert hook_retirements.hook_command_key(wrapped) != hook_retirements.hook_command_key(exec_ptu)

    def test_bundle_merge_migrates_v02109_and_v02110_pre_to_exec_form_and_is_idempotent(
        self,
    ) -> None:
        tpl = _load(WINDOWS_TPL)
        # 1. v0.2.109 -> v0.2.110 exec form
        v109 = _load(V02109_WIN)
        m1 = settings_merge.smart_merge_settings(v109, tpl)
        for _ev, _m, h in _iter_hooks(m1):
            assert hooks_settings.is_exec_form(h), h
            assert h["command"] == "powershell.exe"
        # Idempotent on second run.
        m2 = settings_merge.smart_merge_settings(copy.deepcopy(m1), tpl)
        assert m2 == m1

        # 2. v0.2.110-pre (already has v0.2.110 timeouts and collapsed groups,
        #    still shell form with dead $CLAUDE_TOOL_NAME args on pre-tool-use
        #    and pre-vercel-token-guard) -> exact exec-form template!
        pre110 = copy.deepcopy(tpl)
        for _ev, _m, h in _iter_hooks(pre110):
            script = h["args"][5]
            extra = " ".join(h["args"][6:])
            if script.endswith(("/pre-tool-use.ps1", "/pre-vercel-token-guard.ps1")):
                extra = '"$CLAUDE_TOOL_NAME" "$CLAUDE_USER_MESSAGE"'
            suffix = f" {extra}" if extra else ""
            del h["args"]
            h["command"] = f'powershell -NoProfile -ExecutionPolicy Bypass -File "{script}"{suffix}'
        migrated = settings_merge.smart_merge_settings(pre110, tpl)
        assert migrated == tpl
        assert settings_merge.smart_merge_settings(copy.deepcopy(migrated), tpl) == tpl

    def test_bundle_merge_leaves_user_hooks_custom_args_and_tuned_timeouts_alone(
        self,
    ) -> None:
        tpl = _load(WINDOWS_TPL)
        user_shell = {"type": "command", "command": "powershell -File .claude/hooks/my-own.ps1", "timeout": 7}
        user_exec = {"type": "command", "command": "node", "args": ["${CLAUDE_PROJECT_DIR}/scripts/check.js"]}
        user_custom_args = {
            "type": "command",
            "command": 'powershell -NoProfile -ExecutionPolicy Bypass -File "${CLAUDE_PROJECT_DIR}/.claude/hooks/ensure-containers.ps1" --strict',
            "timeout": 15,
            "async": True,
        }
        user_tuned_timeout = {
            "type": "command",
            "command": 'powershell -NoProfile -ExecutionPolicy Bypass -File "${CLAUDE_PROJECT_DIR}/.claude/hooks/context-size-check.ps1"',
            "timeout": 42,
        }
        user = {
            "hooks": {
                "SessionStart": [{
                    "matcher": "startup",
                    "hooks": [user_custom_args, user_tuned_timeout],
                }],
                "Stop": [{"hooks": [user_shell, user_exec]}],
            }
        }
        merged = settings_merge.smart_merge_settings(user, tpl)
        stop_hooks = [h for g in merged["hooks"]["Stop"] for h in g["hooks"]]
        assert user_shell in stop_hooks
        assert user_exec in stop_hooks

        startup_hooks = [
            h for g in merged["hooks"]["SessionStart"]
            if g.get("matcher") == "startup"
            for h in g["hooks"]
        ]
        # Custom-args VCO hook preserved verbatim.
        assert user_custom_args in startup_hooks
        # Tuned-timeout VCO hook upgraded to exec form while preserving timeout=42.
        ctx = [h for h in startup_hooks if "context-size-check.ps1" in hooks_settings.hook_command_text(h)]
        assert len(ctx) == 1
        assert hooks_settings.is_exec_form(ctx[0])
        assert ctx[0]["timeout"] == 42

    def test_strip_shipped_hooks_removes_exec_form_vco_and_keeps_user_exec_form(
        self,
    ) -> None:
        tpl = _load(WINDOWS_TPL)
        user_node = {"type": "command", "command": "node", "args": ["check.js"]}
        # Crucial leave-alone: a user's OWN exec-form hook using powershell.exe
        # must NEVER be stripped just because its `command` is `powershell.exe`.
        user_ps = {
            "type": "command",
            "command": "powershell.exe",
            "args": ["-NoProfile", "-File", "scripts/my-stop.ps1"],
        }
        user_hooks = copy.deepcopy(tpl["hooks"])
        user_hooks["Stop"].append({"hooks": [user_node, user_ps]})
        new_hooks, removed = settings_merge.strip_shipped_hooks(user_hooks, [tpl["hooks"]])
        assert len(removed) >= 50
        assert new_hooks == {"Stop": [{"hooks": [user_node, user_ps]}]}

    def test_scrub_retired_registrations_drops_exec_form_retired_hook(self) -> None:
        user_hooks = {
            "Stop": [{
                "hooks": [
                    {
                        "type": "command",
                        "command": "powershell.exe",
                        "args": ["-NoProfile", "-File", "${CLAUDE_PROJECT_DIR}/.claude/hooks/cost-tracker.ps1"],
                    },
                    {
                        "type": "command",
                        "command": "node",
                        "args": ["my-stop.js"],
                    },
                ]
            }]
        }
        cleaned, removals = hook_retirements.scrub_retired_registrations(user_hooks)
        assert len(removals) == 1
        assert cleaned == {"Stop": [{"hooks": [{"type": "command", "command": "node", "args": ["my-stop.js"]}]}]}

    def test_hook_relative_paths_detects_and_anchors_exec_form_in_place(
        self, tmp_path: Path
    ) -> None:
        claude_dir = tmp_path / ".claude"
        claude_dir.mkdir()
        settings = claude_dir / "settings.json"
        settings.write_text(
            json.dumps({
                "hooks": {
                    "Stop": [{
                        "hooks": [{
                            "type": "command",
                            "command": "powershell.exe",
                            "args": ["-NoProfile", "-File", ".claude/hooks/my-project-hook.ps1"],
                        }]
                    }]
                }
            }, indent=2) + "\n",
            encoding="utf-8",
        )
        found = hook_relative_paths.scan(tmp_path)
        assert found is not None and ".claude/settings.json" in found
        outcome = hook_relative_paths.anchor_relative_hooks(tmp_path)
        assert not outcome["refused"]
        after = json.loads(settings.read_text(encoding="utf-8"))
        item = after["hooks"]["Stop"][0]["hooks"][0]
        assert item["command"] == "powershell.exe"
        assert item["args"] == [
            "-NoProfile", "-File", "${CLAUDE_PROJECT_DIR}/.claude/hooks/my-project-hook.ps1"
        ]
        assert hook_relative_paths.scan(tmp_path) == {}

    def test_edit_post_check_recognizes_exec_form_py_compile_check(
        self, tmp_path: Path
    ) -> None:
        claude_dir = tmp_path / ".claude"
        claude_dir.mkdir()
        (claude_dir / "settings.json").write_text(
            WINDOWS_TPL.read_text(encoding="utf-8"), encoding="utf-8"
        )
        assert edit_post_check.registered_for("py_compile", "Edit", str(tmp_path)) is True
        assert edit_post_check.registered_for("py_compile", "Write", str(tmp_path)) is True

    def test_parked_exec_form_hook_stays_out_on_bundle_update(self) -> None:
        tpl = _load(WINDOWS_TPL)
        cmd = "powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File ${CLAUDE_PROJECT_DIR}/.claude/hooks/notify-stop.ps1"
        parked = ParkedHooksState(
            readable=True,
            hooks=(ParkedHook(event="Stop", matcher="", command=cmd, is_async=True),),
        )
        kept_out: list = []
        merged = settings_merge.smart_merge_settings({}, tpl, parked=parked, kept_out=kept_out)
        stop_cmds = [hooks_settings.hook_command_text(h) for g in merged["hooks"]["Stop"] for h in g["hooks"]]
        assert not any("notify-stop.ps1" in c for c in stop_cmds)
        assert any("notify-stop.ps1" in r["command"] for r in kept_out)


# ═══════════════════════════════════════════════════════════════════════
# 4. Fix-round regressions (Findings 1–4 from Kimi review of 122144c7)
# ═══════════════════════════════════════════════════════════════════════


def _stage_bundle_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settings: dict | None
) -> tuple[Path, Path]:
    """Create a minimal orchestrator root + registered project for calling the
    real ``project_init.install_project_bundle`` entry point on Windows."""
    import platform as _platform
    from tests.common.launcher_db_fixture import make_launcher_db

    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    orch = tmp_path / "orch"
    (orch / "templates").mkdir(parents=True, exist_ok=True)
    (orch / "vct-module.json").write_text("{}\n", encoding="utf-8")
    shutil.copy(LINUX_TPL, orch / "templates" / LINUX_TPL.name)
    shutil.copy(WINDOWS_TPL, orch / "templates" / WINDOWS_TPL.name)

    folder = tmp_path / "proj"
    (folder / ".claude").mkdir(parents=True, exist_ok=True)
    if settings is not None:
        (folder / ".claude" / "settings.json").write_text(
            json.dumps(settings, indent=2) + "\n", encoding="utf-8"
        )
    db = make_launcher_db(
        tmp_path / "state",
        projects=[{"project_id": "p-win", "name": "ProjWin", "folder_path": folder}],
    )
    monkeypatch.setenv("VCT_LAUNCHER_DB_PATH", str(db))
    monkeypatch.setattr(_platform, "system", lambda: "Windows")
    return folder, orch


class TestFinding1BundleVersionPreflight:
    """Finding 1 (HIGH): ``install_project_bundle`` must preflight Claude Code
    before writing settings. Only ``>= 2.1.139`` writes exec form; ``2.1.138``
    and unknown keep shell form and emit ``claude_code_below_min_version``."""

    def test_bundle_update_2_1_138_keeps_shell_form_and_emits_deferral(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vco_lib import project_init

        folder, orch = _stage_bundle_env(tmp_path, monkeypatch, _load(V02109_WIN))
        monkeypatch.setattr(
            claude_cli, "probe_claude_version", lambda **_kw: "2.1.138 (Claude Code)"
        )
        result = project_init.install_project_bundle(
            folder, orchestrator_root=orch, update_mode=True
        )
        assert not result["errors"]
        written = _load(folder / ".claude" / "settings.json")
        hooks = list(_iter_hooks(written))
        assert len(hooks) >= 50
        for _ev, _m, h in hooks:
            assert not hooks_settings.is_exec_form(h), h
            assert "args" not in h, h
            assert '"${CLAUDE_PROJECT_DIR}/.claude/hooks/' in h["command"], h
        assert claude_cli.has_exec_form_hooks(folder) is False

        entries = DeferralReport.read(folder).entries
        matching = [e for e in entries if e.condition_id == doctor.CID_CLAUDE_CODE_BELOW_MIN]
        assert len(matching) == 1
        assert "2.1.138" in matching[0].detected
        assert "claude update" in matching[0].command_to_apply
        assert "npm install -g @anthropic-ai/claude-code@latest" in matching[0].command_to_apply

        # Idempotent while still on 2.1.138.
        result2 = project_init.install_project_bundle(
            folder, orchestrator_root=orch, update_mode=True
        )
        assert result2["settings_action"] == "unchanged"
        assert claude_cli.has_exec_form_hooks(folder) is False

        # Once upgraded to 2.1.139, the next bundle update converts to exec form
        # and clears the deferral.
        monkeypatch.setattr(
            claude_cli, "probe_claude_version", lambda **_kw: "2.1.139 (Claude Code)"
        )
        result3 = project_init.install_project_bundle(
            folder, orchestrator_root=orch, update_mode=True
        )
        assert result3["settings_action"] == "merged"
        assert claude_cli.has_exec_form_hooks(folder) is True
        upgraded = _load(folder / ".claude" / "settings.json")
        for _ev, _m, h in _iter_hooks(upgraded):
            assert hooks_settings.is_exec_form(h), h
        after_entries = [
            e for e in DeferralReport.read(folder).entries
            if e.condition_id == doctor.CID_CLAUDE_CODE_BELOW_MIN
        ]
        assert after_entries == []

    def test_the_same_unknown_version_does_not_rewrite_the_ledger(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The row says since WHEN: each update used to stamp it anew."""
        import dataclasses

        from vco_lib import bundle_settings_io as bsi

        monkeypatch.setattr(claude_cli, "probe_claude_version", lambda **_kw: None)
        real = bsi._exec_form_preflight_entry
        template = json.loads(
            (REPO_ROOT / "templates" / "settings.json.windows.template").read_text(encoding="utf-8"))
        seen = []
        for day in ("2026-01-01", "2026-01-02"):
            monkeypatch.setattr(bsi, "_exec_form_preflight_entry", lambda v, r, day=day: (
                dataclasses.replace(real(v, r), detected_at=f"{day}T00:00:00Z")))
            bsi._preflight_exec_form_template(template, root=tmp_path, dry_run=False)
            seen.append([e.detected_at for e in DeferralReport.read(tmp_path).entries])
        assert seen == [["2026-01-01T00:00:00Z"]] * 2

    def test_bundle_update_unknown_version_keeps_shell_form_and_emits_deferral(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vco_lib import project_init

        folder, orch = _stage_bundle_env(tmp_path, monkeypatch, _load(V02109_WIN))
        monkeypatch.setattr(claude_cli, "probe_claude_version", lambda **_kw: None)
        result = project_init.install_project_bundle(
            folder, orchestrator_root=orch, update_mode=True
        )
        assert not result["errors"]
        assert claude_cli.has_exec_form_hooks(folder) is False
        written = _load(folder / ".claude" / "settings.json")
        for _ev, _m, h in _iter_hooks(written):
            assert "args" not in h, h

        entries = [
            e for e in DeferralReport.read(folder).entries
            if e.condition_id == doctor.CID_CLAUDE_CODE_BELOW_MIN
        ]
        assert len(entries) == 1
        assert "claude update" in entries[0].command_to_apply
        assert "npm install -g @anthropic-ai/claude-code@latest" in entries[0].command_to_apply

    def test_bundle_update_2_1_139_writes_exec_form_without_deferral(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vco_lib import project_init

        folder, orch = _stage_bundle_env(tmp_path, monkeypatch, _load(V02109_WIN))
        monkeypatch.setattr(
            claude_cli, "probe_claude_version", lambda **_kw: "2.1.139 (Claude Code)"
        )
        result = project_init.install_project_bundle(
            folder, orchestrator_root=orch, update_mode=True
        )
        assert not result["errors"]
        assert result["settings_action"] == "merged"
        assert claude_cli.has_exec_form_hooks(folder) is True
        written = _load(folder / ".claude" / "settings.json")
        for _ev, _m, h in _iter_hooks(written):
            assert hooks_settings.is_exec_form(h), h
            assert h["command"] == "powershell.exe"
        entries = [
            e for e in DeferralReport.read(folder).entries
            if e.condition_id == doctor.CID_CLAUDE_CODE_BELOW_MIN
        ]
        assert entries == []

    def test_bundle_fresh_create_2_1_138_writes_shell_form_and_dry_run_writes_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vco_lib import project_init

        folder, orch = _stage_bundle_env(tmp_path, monkeypatch, None)
        monkeypatch.setattr(
            claude_cli, "probe_claude_version", lambda **_kw: "2.1.138 (Claude Code)"
        )
        # Dry run writes neither settings.json nor UPDATE_DEFERRED.md.
        dry = project_init.install_project_bundle(
            folder, orchestrator_root=orch, update_mode=False, dry_run=True
        )
        assert dry["settings_action"] == "would-create"
        assert not (folder / ".claude" / "settings.json").exists()
        assert DeferralReport.read(folder).entries == []

        # Real fresh create writes shell form and emits deferral.
        real = project_init.install_project_bundle(
            folder, orchestrator_root=orch, update_mode=False, dry_run=False
        )
        assert real["settings_action"] == "created"
        assert claude_cli.has_exec_form_hooks(folder) is False
        entries = [
            e for e in DeferralReport.read(folder).entries
            if e.condition_id == doctor.CID_CLAUDE_CODE_BELOW_MIN
        ]
        assert len(entries) == 1

    def test_bundle_update_unknown_version_keeps_exec_form_when_already_exec(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M2: a project ALREADY on exec-form hooks must NOT be downgraded to
        shell form by a version probe that merely failed/timed out (``None``).
        Only a positive ``< 2.1.139`` answer may downgrade (v0.2.110 review)."""
        from vco_lib import project_init

        # Existing settings ARE exec form (the current Windows template).
        folder, orch = _stage_bundle_env(tmp_path, monkeypatch, _load(WINDOWS_TPL))
        assert claude_cli.has_exec_form_hooks(folder) is True
        monkeypatch.setattr(claude_cli, "probe_claude_version", lambda **_kw: None)

        result = project_init.install_project_bundle(
            folder, orchestrator_root=orch, update_mode=True
        )
        assert not result["errors"]
        # Kept exec form: no downgrade on an unknown probe.
        assert claude_cli.has_exec_form_hooks(folder) is True
        written = _load(folder / ".claude" / "settings.json")
        for _ev, _m, h in _iter_hooks(written):
            assert hooks_settings.is_exec_form(h), h
            assert h["command"] == "powershell.exe", h
        # No below-min deferral was fabricated for an unknown version.
        entries = [
            e for e in DeferralReport.read(folder).entries
            if e.condition_id == doctor.CID_CLAUDE_CODE_BELOW_MIN
        ]
        assert entries == []


class TestFinding2PreFileAndInterpreterCustomisationsPreserved:
    """Finding 2 (MEDIUM): user customisations before ``-File`` (``-NoLogo``,
    non-Bypass ``-ExecutionPolicy``, ``pwsh``) in either shell form or exec
    form must be preserved verbatim, with no duplicate appended."""

    @pytest.mark.parametrize(
        "custom_hook",
        [
            {
                "type": "command",
                "command": 'powershell -NoProfile -NoLogo -ExecutionPolicy Bypass -File "${CLAUDE_PROJECT_DIR}/.claude/hooks/context-size-check.ps1"',
                "timeout": 42,
            },
            {
                "type": "command",
                "command": 'powershell -NoProfile -ExecutionPolicy RemoteSigned -File "${CLAUDE_PROJECT_DIR}/.claude/hooks/context-size-check.ps1"',
                "timeout": 42,
            },
            {
                "type": "command",
                "command": 'pwsh -NoProfile -ExecutionPolicy Bypass -File "${CLAUDE_PROJECT_DIR}/.claude/hooks/context-size-check.ps1"',
                "timeout": 42,
            },
            {
                "type": "command",
                "command": "powershell.exe",
                "args": [
                    "-NoProfile",
                    "-NonInteractive",
                    "-NoLogo",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    "${CLAUDE_PROJECT_DIR}/.claude/hooks/context-size-check.ps1",
                ],
                "timeout": 42,
            },
            {
                "type": "command",
                "command": "powershell.exe",
                "args": [
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "RemoteSigned",
                    "-File",
                    "${CLAUDE_PROJECT_DIR}/.claude/hooks/context-size-check.ps1",
                ],
                "timeout": 42,
            },
            {
                "type": "command",
                "command": "pwsh",
                "args": [
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    "${CLAUDE_PROJECT_DIR}/.claude/hooks/context-size-check.ps1",
                ],
                "timeout": 42,
            },
        ],
        ids=[
            "shell-nologo",
            "shell-remotesigned",
            "shell-pwsh",
            "exec-nologo",
            "exec-remotesigned",
            "exec-pwsh",
        ],
    )
    def test_custom_pre_file_flags_and_interpreter_survive_merge(
        self, custom_hook: dict
    ) -> None:
        tpl = _load(WINDOWS_TPL)
        user = {
            "hooks": {
                "SessionStart": [
                    {"matcher": "startup", "hooks": [copy.deepcopy(custom_hook)]}
                ]
            }
        }
        merged = settings_merge.smart_merge_settings(user, tpl)
        ctx = [
            h
            for g in merged["hooks"]["SessionStart"]
            if g.get("matcher") == "startup"
            for h in g["hooks"]
            if "context-size-check.ps1" in hooks_settings.hook_command_text(h)
        ]
        assert ctx == [custom_hook]


class TestFinding3DuplicateShellAndExecCollapse:
    """Finding 3 (MEDIUM): shell-form and exec-form twins of the same shipped
    hook in one group (or across groups of a multi-group matcher) collapse via
    the conservative survivor rule without silently dropping user settings."""

    def test_same_group_shell_and_exec_twins_collapse_to_one(self) -> None:
        tpl = _load(WINDOWS_TPL)
        shell_ptu = {
            "type": "command",
            "command": (
                "powershell -NoProfile -ExecutionPolicy Bypass -File "
                '"${CLAUDE_PROJECT_DIR}/.claude/hooks/pre-tool-use.ps1" '
                '"$CLAUDE_TOOL_NAME" "$CLAUDE_USER_MESSAGE"'
            ),
            "timeout": 15,
        }
        exec_ptu = {
            "type": "command",
            "command": "powershell.exe",
            "args": [
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                "${CLAUDE_PROJECT_DIR}/.claude/hooks/pre-tool-use.ps1",
            ],
            "timeout": 15,
        }
        user = {"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [shell_ptu, exec_ptu]}]}}
        merged = settings_merge.smart_merge_settings(user, tpl)
        ptu = [
            h
            for g in merged["hooks"]["PreToolUse"]
            if g.get("matcher") == "*"
            for h in g["hooks"]
            if "pre-tool-use.ps1" in hooks_settings.hook_command_text(h)
        ]
        assert ptu == [exec_ptu]

    def test_multi_group_matcher_same_group_and_cross_group_duplicates_collapse(
        self,
    ) -> None:
        """``PreToolUse`` / ``Bash|PowerShell`` is shipped as 3 separate groups
        in the Windows template (so it is NOT in ``foldable``). Both same-group
        and cross-group shell+exec duplicates must collapse while leaving
        sibling groups separate."""
        tpl = _load(WINDOWS_TPL)
        shell_vercel = {
            "type": "command",
            "command": (
                "powershell -NoProfile -ExecutionPolicy Bypass -File "
                '"${CLAUDE_PROJECT_DIR}/.claude/hooks/pre-vercel-token-guard.ps1" '
                '"$CLAUDE_TOOL_NAME" "$CLAUDE_USER_MESSAGE"'
            ),
            "timeout": 15,
        }
        exec_vercel = {
            "type": "command",
            "command": "powershell.exe",
            "args": [
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                "${CLAUDE_PROJECT_DIR}/.claude/hooks/pre-vercel-token-guard.ps1",
            ],
            "timeout": 15,
        }
        # 1. Same-group duplicate under multi-group matcher Bash|PowerShell.
        user_same = {
            "hooks": {
                "PreToolUse": [
                    {"matcher": "Bash|PowerShell", "hooks": [shell_vercel, exec_vercel]}
                ]
            }
        }
        m_same = settings_merge.smart_merge_settings(user_same, tpl)
        vercel_same = [
            h
            for g in m_same["hooks"]["PreToolUse"]
            if g.get("matcher") == "Bash|PowerShell"
            for h in g["hooks"]
            if "pre-vercel-token-guard.ps1" in hooks_settings.hook_command_text(h)
        ]
        assert vercel_same == [exec_vercel]

        # 2. Cross-group duplicate under multi-group matcher Bash|PowerShell.
        user_cross = {
            "hooks": {
                "PreToolUse": [
                    {"matcher": "Bash|PowerShell", "hooks": [copy.deepcopy(shell_vercel)]},
                    {"matcher": "Bash|PowerShell", "hooks": [copy.deepcopy(exec_vercel)]},
                ]
            }
        }
        m_cross = settings_merge.smart_merge_settings(user_cross, tpl)
        vercel_cross = [
            h
            for g in m_cross["hooks"]["PreToolUse"]
            if g.get("matcher") == "Bash|PowerShell"
            for h in g["hooks"]
            if "pre-vercel-token-guard.ps1" in hooks_settings.hook_command_text(h)
        ]
        assert vercel_cross == [exec_vercel]
        # Distinct shipped Bash|PowerShell hooks remain in their own groups.
        bp_groups = [
            g for g in m_cross["hooks"]["PreToolUse"]
            if g.get("matcher") == "Bash|PowerShell"
        ]
        assert len(bp_groups) == 3

    def test_duplicate_survivor_keeps_user_setting_and_never_discards_conflicts(
        self,
    ) -> None:
        tpl = _load(WINDOWS_TPL)
        shell_ptu_shipped = {
            "type": "command",
            "command": (
                "powershell -NoProfile -ExecutionPolicy Bypass -File "
                '"${CLAUDE_PROJECT_DIR}/.claude/hooks/pre-tool-use.ps1"'
            ),
            "timeout": 15,
        }
        exec_ptu_user = {
            "type": "command",
            "command": "powershell.exe",
            "args": [
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                "${CLAUDE_PROJECT_DIR}/.claude/hooks/pre-tool-use.ps1",
            ],
            "timeout": 42,
        }
        # One shipped + one user-tuned -> user setting survives, shipped drops.
        user_one_custom = {
            "hooks": {
                "PreToolUse": [
                    {"matcher": "*", "hooks": [shell_ptu_shipped, exec_ptu_user]}
                ]
            }
        }
        m1 = settings_merge.smart_merge_settings(user_one_custom, tpl)
        ptu1 = [
            h
            for g in m1["hooks"]["PreToolUse"]
            if g.get("matcher") == "*"
            for h in g["hooks"]
            if "pre-tool-use.ps1" in hooks_settings.hook_command_text(h)
        ]
        assert ptu1 == [exec_ptu_user]

        # Two conflicting user settings (timeout 42 vs async True) -> BOTH kept
        # and kept_user_setting recorded.
        shell_ptu_async = {
            "type": "command",
            "command": (
                "powershell -NoProfile -ExecutionPolicy Bypass -File "
                '"${CLAUDE_PROJECT_DIR}/.claude/hooks/pre-tool-use.ps1"'
            ),
            "timeout": 15,
            "async": True,
        }
        records: list = []
        user_conflict = {
            "hooks": {
                "PreToolUse": [
                    {"matcher": "*", "hooks": [shell_ptu_async, exec_ptu_user]}
                ]
            }
        }
        m2 = settings_merge.smart_merge_settings(
            user_conflict, tpl, duplicate_groups=records
        )
        ptu2 = [
            h
            for g in m2["hooks"]["PreToolUse"]
            if g.get("matcher") == "*"
            for h in g["hooks"]
            if "pre-tool-use.ps1" in hooks_settings.hook_command_text(h)
        ]
        assert len(ptu2) == 2
        assert {h.get("timeout") for h in ptu2} == {15, 42}
        assert any(r.get("action") == "kept_user_setting" for r in records)

    def test_duplicate_respects_if_filter_distinctness(self) -> None:
        tpl = _load(WINDOWS_TPL)
        shell_cat = {
            "type": "command",
            "command": (
                "powershell -NoProfile -ExecutionPolicy Bypass -File "
                '"${CLAUDE_PROJECT_DIR}/.claude/hooks/pre-bash-context-inject.ps1"'
            ),
            "if": "Bash(cat *)",
            "timeout": 15,
        }
        exec_cat = {
            "type": "command",
            "command": "powershell.exe",
            "args": [
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                "${CLAUDE_PROJECT_DIR}/.claude/hooks/pre-bash-context-inject.ps1",
            ],
            "if": "Bash(cat *)",
            "timeout": 15,
        }
        exec_grep = {**exec_cat, "if": "Bash(grep *)"}
        user = {
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "Bash|PowerShell",
                        "hooks": [shell_cat, exec_cat, exec_grep],
                    }
                ]
            }
        }
        merged = settings_merge.smart_merge_settings(user, tpl)
        rules = [
            h.get("if")
            for g in merged["hooks"]["PreToolUse"]
            if g.get("matcher") == "Bash|PowerShell"
            for h in g["hooks"]
            if "pre-bash-context-inject.ps1" in hooks_settings.hook_command_text(h)
        ]
        assert rules.count("Bash(cat *)") == 1
        assert rules.count("Bash(grep *)") == 1


class TestFinding4DoctorGatedOnActualExecFormHooks:
    """Finding 4 (LOW): ``doctor.probe_claude_code_version`` must gate the
    per-project finding on actual exec-form registrations
    (``has_exec_form_hooks``), not bare Windows platform."""

    def test_doctor_does_not_flag_windows_project_without_exec_form_hooks(
        self, tmp_path: Path
    ) -> None:
        old_res = doctor.DoctorResolvers(
            platform_name="win32",
            claude_version=lambda: "2.1.138 (Claude Code)",
        )
        # 1. Empty / nonexistent settings on Windows -> OK, no deferral.
        findings_empty = doctor.probe_claude_code_version(tmp_path, old_res, {})
        assert len(findings_empty) == 1
        assert findings_empty[0].status == doctor.STATUS_OK
        assert findings_empty[0].condition_id == ""

        # 2. Shell-form-only Windows settings (v0.2.109) -> OK, no deferral,
        #    and does NOT falsely clear an open preflight deferral.
        claude_dir = tmp_path / ".claude"
        claude_dir.mkdir()
        (claude_dir / "settings.json").write_text(
            V02109_WIN.read_text(encoding="utf-8"), encoding="utf-8"
        )
        findings_shell = doctor.probe_claude_code_version(tmp_path, old_res, {})
        assert len(findings_shell) == 1
        assert findings_shell[0].status == doctor.STATUS_OK
        assert findings_shell[0].condition_id == ""
        shell_report = doctor.DoctorReport(
            folder=tmp_path, scope=doctor.SCOPE_FULL, findings=findings_shell
        )
        assert doctor.healthy_condition_ids(shell_report) == []

        # 3. Once exec-form hooks ARE present on Windows -> PROBLEM + deferral.
        (claude_dir / "settings.json").write_text(
            WINDOWS_TPL.read_text(encoding="utf-8"), encoding="utf-8"
        )
        findings_exec = doctor.probe_claude_code_version(tmp_path, old_res, {})
        assert len(findings_exec) == 1
        assert findings_exec[0].status == doctor.STATUS_PROBLEM
        assert findings_exec[0].condition_id == doctor.CID_CLAUDE_CODE_BELOW_MIN
