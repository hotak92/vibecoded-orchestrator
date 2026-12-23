# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Windows skips of a bash ``.sh`` leg must name the ``.ps1`` test covering it.

Owner ruling 2026-10-15 (v0.2.103 Windows triage): a test that drives a
``.sh`` asset through bare ``bash`` cannot run on Windows (``bash`` there is
WSL's, which cannot open a Windows path), and is skipped there ONLY when a
passing ``.ps1``-sibling test covers the same behaviour. The skip's reason
names that sibling, in one convention::

    @pytest.mark.skipif(sys.platform == "win32",
                        reason="bash .sh leg; Windows runs the .ps1 sibling: <sibling>")

where ``<sibling>`` is ``tests/<file>.py::<Class>::<test>[<param>]`` (class
and param optional) or ``this test's [ps1] param`` for an sh/ps1-parametrized
test. This guard keeps the convention honest:

* every convention skip's sibling RESOLVES — the file exists, the test is
  defined there, a named param is among its parametrize values, and the
  sibling is not itself skipped on Windows (a skip pointing at a skip is no
  cover at all);
* the Windows skips that do NOT follow the convention — the POSIX-only
  primitives (flock, mode bits, signals, fake ``#!/bin/sh`` venvs) that have
  no sibling by nature — are frozen at their current count, so a new bash-leg
  skip cannot slip in under a free-form reason. Raising the baseline is a
  deliberate act in the same change that adds such a skip, and a reviewer
  sees it.

A fully general "every Windows skip names a sibling" rule is not feasible:
those POSIX-primitive skips guard behaviour that has no Windows counterpart
to point at.
"""

from __future__ import annotations

import ast
import itertools
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TESTS = REPO_ROOT / "tests"
PREFIX = "bash .sh leg; Windows runs the .ps1 sibling: "
SAME_TEST_PS1 = "this test's [ps1] param"

#: Windows skips WITHOUT the sibling convention (POSIX-only primitives) as of
#: v0.2.103. Lowering it is always fine; raising it needs a reason in review.
#: 76 -> 177 (R20 L3, 2026-10-15): not new skips — the scan used to see only
#: conditions spelled ``sys.platform == 'win32'``; it now also counts
#: ``os.name == 'nt'``, ``platform.system()``, module constants
#: (``IS_WINDOWS``, ``not POSIX``), ``skipUnless`` and imperative
#: ``if <windows>: pytest.skip(...)``, all of which were already there.
#: 177 -> 178 (Fable FINAL4, 2026-10-16): the uninstall stopper's live `-S`
#: test sends real POSIX signals and reads /proc — a POSIX-only primitive with
#: no .ps1 sibling; its Windows leg is unit-tested with a fake runner
#: (tests/test_v02103_uninstall_state.py::test_windows_listing_survives_*).
#: 178 -> 179 (v0.2.104 scratch dir): tests/test_v02104_scratch_dir.py's
#: POSIX_ONLY marker guards 0700 mode bits and unprivileged symlinks (the
#: sweep's never-follow arms) — POSIX-only primitives; the Windows ACL arm is
#: unit-tested with a fake runner (test_windows_arm_*) and its bash legs use
#: the sibling convention.
#: 179 -> 181 (v0.2.104 R27, claude-api-run review guard): two POSIX-only
#: primitives with no .ps1 sibling — the guard hook's POSIX-quoted command
#: run through ``bash -c`` (tests/test_v02104_claude_api_review_guard.py;
#: the Windows command shape is unit-tested by
#: test_the_windows_hook_command_shape) and a fake ``#!/bin/sh`` venv
#: interpreter driving the .ps1 wrapper's exit-code test
#: (tests/test_v02104_claude_api_run.py, which IS the .ps1 leg).
#: 181 -> 182 (v0.2.104 R30 NIT-1): tests/test_v02104_pre_tool_use_incomplete_warning.py's
#: ``posix_process_groups`` marker guards the tests that signal the hook's
#: process GROUP (os.killpg, SIGSTOP/SIGCONT) — POSIX-only primitives with no
#: Windows equivalent and no .ps1 sibling; the hook's ps1 leg runs in the
#: file's other tests.
#: 182 -> 187 (v0.2.105 fix round 3): five POSIX-only skips the cycle's new
#: guard suites added, none with a .ps1 sibling by nature — the kill guard's
#: ``bash + /proc end-to-end`` arm and its pwsh parity arm (both drive the
#: guard through POSIX /proc facts; tests/test_v02105_kill_guard.py), the
#: code-graph catch-up drain's pwsh leg, whose fake interpreter is a
#: ``#!/bin/sh`` shim script (tests/test_v02105_codegraph_head_catchup.py),
#: and two ``chmod 0`` permission-refusal arms — a mode-000 file still reads
#: on Windows, so the refusal cannot be reproduced there
#: (tests/test_v02105_gateway_oauth_rewrite_window.py,
#: tests/test_v02105_wait_guard_scripts_noop.py).
#: 187 -> 188 (v0.2.105 fix round 5): the login keeper's timeout test kills
#: the child's whole process GROUP (os.killpg) — a POSIX-only primitive with
#: no .ps1 sibling (tests/test_v02105_gateway_account_refresh.py; the Windows
#: spawn shape is unit-tested by test_windows_spawns_the_cli_without_a_console_window).
#: 188 -> 189 (v0.2.106 wave-1 fix round, recorded in the v0.2.106 fix2
#: round): the code-graph resync driver-claim skip test holds the claim from a
#: helper process through ``fcntl.flock`` — a POSIX-only primitive with no
#: .ps1 sibling (tests/test_v02102_codegraph_resync_convergence.py,
#: test_a_driver_claim_skip_closes_its_own_row_as_skipped).
#: 189 -> 191 (v0.2.106 perf lane): tests/test_v02106_mcp_stdio_lifetime.py's
#: two process tests SIGKILL a parent and wait for its reparented child /
#: read /proc zombie state — POSIX-only primitives with no .ps1 sibling; the
#: Windows parent-handle arm is unit-tested with a fake kernel32
#: (test_parent_watch_windows_arm_reads_the_parent_handle).
#: 191 -> 192 (v0.2.106 fix4): tests/test_v0292_wp4_orphan_fail_open.py now
#: installs a real bundle and stats pre-tool-use.sh's POSIX mode bits (0o700)
#: instead of scanning source — file modes do not exist on Windows.
#: 192 -> 193 (v0.2.106 rlgate): tests/rl_reranker/test_startup_weights_precedence.py
#: ::test_a_symlinked_checkpoint_is_managed creates a symlink, which needs a
#: privilege Windows runners lack — a POSIX-only primitive, no .ps1 sibling; the
#: marker/plain ownership classes were split out and run on Windows too.
#: 193 -> 194 (v0.2.107 audit): tests/test_v02105_hub_supervision.py
#: ::test_detached_hub_starter_is_reaped reads /proc for a zombie and uses a
#: `#!/bin/sh` starter — POSIX-only primitives, no .ps1 sibling; the reap itself
#: (`wait()` called on the starter) is asserted on every OS in
#: tests/test_v0292_hub_ensure.py::test_real_spawn_invokes_start_if_not_running.
#: 194 -> 195 (v0.2.107 wave 2): tests/test_v02107_ps1_hook_stdin_utf8.py
#: ::test_lean_ctx_command_file_holds_the_original_bytes puts a fake
#: ``#!/usr/bin/env bash`` lean-ctx binary on PATH for the .ps1 hook — a
#: POSIX-only primitive, and the test IS the .ps1 leg, so there is no sibling
#: to name. The file's other bash legs use the sibling convention.
#: 195 -> 196 (v0.2.107 wave 2): tests/test_v02107_rl_drain_single_flight.py
#: ::test_hook_spawns_exactly_when_the_rule_says drives BOTH hook flavours
#: (its own [sh]/[ps1] params) through a fake ``#!/bin/sh`` venv python that
#: records the drain argv — a POSIX-only primitive with no sibling to name. The
#: spawn rule itself (``session_may_drain``) runs on every OS in
#: ::test_session_may_drain_rule.
#: 196 -> 197 (v0.2.107 fix round): tests/test_v02107_fixcg_codegraph.py skips
#:   the checkout-lock pid-reuse test off Linux — it reads a process start token
#:   from /proc, a Linux-only primitive with no .ps1 sibling to name.
#: 197 -> 198 (v0.2.110 HOOKEXEC): tests/test_v02110_hook_prefilter.py skips its
#:   ``unreadable`` table case off non-root POSIX — it ``chmod 000``s the table
#:   to prove fail-open, a mode-bit primitive that has no effect on Windows; the
#:   prefilter's ps1 reader is covered by the same test's ``ps1`` param (which
#:   runs on Windows), so there is no sibling to name for the skip.
#: 198 -> 199 (v0.2.111 FINAL fix round): tests/test_v02111_local_model_provision.py's
#:   ``test_the_copy_never_writes_through_a_name_planted_after_the_link_attempt``
#:   skips off POSIX — it plants an unprivileged symlink in the freed temp name to
#:   prove the O_EXCL|O_NOFOLLOW copy fallback refuses it, a POSIX-only primitive
#:   with no Windows counterpart and no .ps1 sibling to name.
#: 199 -> 201 (v0.2.111 telemetry upload): tests/test_session_stop_telemetry_upload_hook.py's
#:   two pwsh legs run the new Stop hook's .ps1 under pwsh when pwsh is installed;
#:   they are skipped where it is not and on Windows itself (bash cannot drive the
#:   .sh leg there). The skip is conditioned on the TOOL being absent, not on the
#:   platform, so it is no bash-leg skip with a sibling to name; the .sh legs of
#:   the same scenarios run everywhere POSIX.
#: 201 -> 203 (v0.2.111 telemetry master switch): tests/test_v0111_telemetry_master_switch.py
#:   runs the shared VCT_TELEMETRY case table through the bash hook (POSIX only: the
#:   sandbox's fake venv is a ``#!/bin/sh`` stub) and through the .ps1 under pwsh
#:   (skipped where pwsh is absent and on Windows, as the two legs above). Neither
#:   has a running Windows sibling to name; the table's resolver leg runs everywhere.
#: 203 -> 206 (v0.2.111 local-model storage): POSIX-only primitives with no .ps1 sibling --
#: tests/test_v02111_local_model_provision.py (symlink escape; dir_fd unlink) and
#: tests/test_v02111_p8_models_guard.py (symlinked models dir). Windows has no dir_fd unlink and
#: unprivileged symlinks are not creatable there.
#: 206 -> 207 (v0.2.111 heavy-run): tests/test_heavy_run.py POSIX_ONLY (flock + exec slot
#: inheritance); the Windows twin is vco_lib/heavy_run_win32.py, tested by its WINDOWS_ONLY marks.
#: 207 -> 209 (v0.2.111 PN-3/PN-4 review fix 09d0b6e8): tests/test_v02111_gpu_verify.py -- the
#: doctor test load's process-group stop, exercised through a #!/bin/sh fixture and POSIX process
#: groups; no .ps1 sibling exists for that Python primitive.
#: 209 -> 213 (v0.2.112 stale-MCP containment, rounds F1e/F1f): tests/test_v02100_install_root_identity.py --
#: four POSIX-only probes of the install-root containment rule with no .ps1 sibling: two where a
#: backslash IS the host separator (``os.path`` is ``ntpath`` on Windows, so the POSIX-literal
#: expectation cannot be built there) and two symlink probes (a dangling leaf reached through a
#: trailing slash; a literal directory name) that need unprivileged symlinks. The Windows halves
#: of the same rule are pinned natively by the Rust tests of ``install_root.rs``.
#: 213 -> 216 (v0.2.113, Intel Macs): three markers on tests that run the
#: macOS-only shell (start-launcher.command, post-install-launcher.sh's macOS
#: leg, scripts/lib/launcher-arch.sh, install.sh's Podman hint) against
#: ``#!/bin/bash`` shims on PATH — nothing on Windows runs that code, so there
#: is no .ps1 sibling (tests/test_v02113_intel_mac_launcher_pick.py,
#: tests/test_v02113_intel_mac_podman.py, tests/test_macos_arm64_no_experimental_refs.py).
#: The Windows side of the package-manager rule is checked in first-install.bat
#: by test_first_install_bat_applies_the_same_lockfile_rule, which runs there.
#: 216 -> 217 (v0.2.113): tests/test_v02113_update_autostash.py's test of
#: executable bits and symlinks coming back from the git stash; POSIX file
#: modes have no Windows counterpart and no .ps1 sibling.
#: 217 -> 218 (v0.2.113): tests/test_remedy_shell_portability.py's ``on_posix`` fixture renders
#: commands with POSIX paths, which pathlib cannot spell on a Windows host; the ``on_windows``
#: half of the same emitters runs there.
#: 218 -> 219 (v0.2.113): tests/test_unit_reconcile.py covers systemd user
#: units, which exist on Linux only: the pass returns at once elsewhere, and a
#: unit file's ExecStart with a Windows path parses as another command.
NON_CONVENTION_BASELINE = 219


# -- which conditions skip on Windows --------------------------------------
#
# A Windows skip is recognised by what its condition DOES, not by how it is
# spelled: ``sys.platform == "win32"``, ``os.name == "nt"``,
# ``platform.system() == "Windows"``, ``sys.platform.startswith("win")``,
# ``not POSIX`` (``POSIX = os.name == "posix"``), a module constant such as
# ``IS_WINDOWS``, ``skipUnless(not IS_WINDOWS)`` and an imperative
# ``if os.name == "nt": pytest.skip(...)`` all count. A condition skips on
# Windows when, for some value of its non-platform parts (``BASH is None`` …),
# it is true on Windows and false on Linux.

_PLATFORM_VALUES = {
    "windows": {"sys.platform": "win32", "os.name": "nt", "platform.system()": "Windows"},
    "linux": {"sys.platform": "linux", "os.name": "posix", "platform.system()": "Linux"},
}
_SKIP_MARKS = ("skipif", "skipIf", "skipUnless")


def _module_env(tree: ast.Module) -> "dict[str, ast.expr]":
    """Module-level ``NAME = <expr>`` bindings, so a condition or a marks list
    spelled through a constant (``IS_WINDOWS``, ``FLAVOURS``) is followed."""
    env: dict[str, ast.expr] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 \
                and isinstance(node.targets[0], ast.Name):
            env[node.targets[0].id] = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) \
                and node.value is not None:
            env[node.target.id] = node.value
    return env


def _module_ref(node: ast.AST) -> "str | None":
    if isinstance(node, ast.Name):
        return node.id.lstrip("_")
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id == "__import__" and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)):
        return node.args[0].value
    return None


def _platform_key(node: ast.AST) -> "str | None":
    if isinstance(node, ast.Attribute):
        ref = _module_ref(node.value)
        if node.attr == "platform" and ref == "sys":
            return "sys.platform"
        if node.attr == "name" and ref == "os":
            return "os.name"
    if (isinstance(node, ast.Call) and not node.args and isinstance(node.func, ast.Attribute)
            and node.func.attr == "system" and _module_ref(node.func.value) == "platform"):
        return "platform.system()"
    return None


def _str_consts(node: ast.AST) -> "list[str] | None":
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)) and all(
            isinstance(e, ast.Constant) and isinstance(e.value, str) for e in node.elts):
        return [e.value for e in node.elts]  # type: ignore[attr-defined]
    return None


def _evaluate(node, env, values, leaf, seen=frozenset()) -> bool:
    """Truth of *node* on the platform described by *values*; anything that is
    not a platform test is a free leaf whose value *leaf* supplies."""
    if isinstance(node, ast.BoolOp):
        results = [_evaluate(v, env, values, leaf, seen) for v in node.values]
        return all(results) if isinstance(node.op, ast.And) else any(results)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return not _evaluate(node.operand, env, values, leaf, seen)
    if isinstance(node, ast.Compare) and len(node.ops) == 1:
        left, right, op = node.left, node.comparators[0], node.ops[0]
        key, other = _platform_key(left), right
        if key is None:
            key, other = _platform_key(right), left
        consts = _str_consts(other)
        if key is not None and consts is not None:
            actual = values[key]
            if isinstance(op, ast.Eq):
                return actual == consts[0]
            if isinstance(op, ast.NotEq):
                return actual != consts[0]
            if isinstance(op, ast.In) and other is right:
                return actual in consts
            if isinstance(op, ast.NotIn) and other is right:
                return actual not in consts
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr in ("startswith", "endswith") and len(node.args) == 1):
        key = _platform_key(node.func.value)
        consts = _str_consts(node.args[0])
        if key is not None and consts is not None:
            return getattr(values[key], node.func.attr)(tuple(consts))
    if isinstance(node, ast.Name) and node.id in env and node.id not in seen:
        return _evaluate(env[node.id], env, values, leaf, seen | {node.id})
    if isinstance(node, ast.Constant):
        if isinstance(node.value, str):  # pytest's string-condition form
            try:
                parsed = ast.parse(node.value, mode="eval").body
            except SyntaxError:
                return bool(node.value)
            return _evaluate(parsed, env, values, leaf, seen)
        return bool(node.value)
    return leaf(ast.dump(node))


def _skips_on_windows(cond: ast.AST, env: "dict[str, ast.expr]") -> bool:
    keys: list[str] = []

    def record(key: str) -> bool:
        if key not in keys:
            keys.append(key)
        return False

    _evaluate(cond, env, _PLATFORM_VALUES["windows"], record)
    if len(keys) <= 8:
        assignments = [dict(zip(keys, bits))
                       for bits in itertools.product((False, True), repeat=len(keys))]
    else:
        assignments = [dict.fromkeys(keys, False), dict.fromkeys(keys, True)]
    for a in assignments:
        def leaf(key: str, a=a) -> bool:
            return a.get(key, False)
        if (_evaluate(cond, env, _PLATFORM_VALUES["windows"], leaf)
                and not _evaluate(cond, env, _PLATFORM_VALUES["linux"], leaf)):
            return True
    return False


def _mark_name(call: ast.Call) -> "str | None":
    func = call.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def _skip_condition(call: ast.Call) -> "ast.expr | None":
    """The condition under which a skip mark SKIPS (``skipUnless`` inverted)."""
    name = _mark_name(call)
    if name not in _SKIP_MARKS:
        return None
    cond = call.args[0] if call.args else next(
        (kw.value for kw in call.keywords if kw.arg == "condition"), None)
    if cond is None:
        return None
    return ast.UnaryOp(op=ast.Not(), operand=cond) if name == "skipUnless" else cond


def _skip_reason(call: ast.Call) -> "str | None":
    for kw in call.keywords:
        if kw.arg in ("reason", "msg"):
            value = kw.value
            return value.value if isinstance(value, ast.Constant) \
                and isinstance(value.value, str) else None
    index = 0 if _mark_name(call) in ("skip", "skipTest") else 1
    if len(call.args) > index:
        arg = call.args[index]
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            return arg.value
    return None


def _is_win32_skip(node: ast.AST, env: "dict[str, ast.expr]") -> bool:
    if not isinstance(node, ast.Call):
        return False
    cond = _skip_condition(node)
    return cond is not None and _skips_on_windows(cond, env)


def _imperative_skips(stmt: ast.If) -> "list[ast.Call]":
    """``pytest.skip(...)`` / ``self.skipTest(...)`` directly in an if-body."""
    return [
        s.value for s in stmt.body
        if isinstance(s, ast.Expr) and isinstance(s.value, ast.Call)
        and _mark_name(s.value) in ("skip", "skipTest")
    ]


def _win32_skips(tree: ast.Module) -> "list[tuple[ast.Call, str | None]]":
    env = _module_env(tree)
    out = []
    for node in ast.walk(tree):
        if _is_win32_skip(node, env):
            out.append((node, _skip_reason(node)))  # type: ignore[arg-type]
        elif isinstance(node, ast.If) and _skips_on_windows(node.test, env):
            out.extend((call, _skip_reason(call)) for call in _imperative_skips(node))
    return out


def _test_files() -> "list[Path]":
    return sorted(p for p in TESTS.rglob("*.py") if "fixtures" not in p.parts)


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _string_constants(nodes) -> "set[str]":
    found: set[str] = set()
    for root in nodes:
        for node in ast.walk(root):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                found.add(node.value)
    return found


def _resolved(node: ast.AST, env: "dict[str, ast.expr]", depth: int = 0) -> ast.AST:
    while isinstance(node, ast.Name) and node.id in env and depth < 8:
        node, depth = env[node.id], depth + 1
    return node


def _marks_skip_on_windows(marks: "ast.AST | None", env: "dict[str, ast.expr]") -> bool:
    """A mark, a mark constant, or a list of either, that skips on Windows."""
    if marks is None:
        return False
    marks = _resolved(marks, env)
    if isinstance(marks, (ast.List, ast.Tuple)):
        return any(_marks_skip_on_windows(m, env) for m in marks.elts)
    return _is_win32_skip(marks, env)


def _pytestmark(body: "list[ast.stmt]") -> "ast.expr | None":
    return next((n.value for n in body if isinstance(n, ast.Assign)
                 and any(isinstance(t, ast.Name) and t.id == "pytestmark"
                         for t in n.targets)), None)


def _decorated_win32_skip(node: ast.AST, env: "dict[str, ast.expr]") -> bool:
    """A Windows skip on the WHOLE test/class (decorator or a class-level
    ``pytestmark``) — a skip nested in one ``pytest.param`` (another param's
    bash leg) does not count."""
    if any(_marks_skip_on_windows(d, env) for d in getattr(node, "decorator_list", [])):
        return True
    return isinstance(node, ast.ClassDef) and _marks_skip_on_windows(
        _pytestmark(node.body), env)


def _param_marks(func: ast.AST, env: "dict[str, ast.expr]") -> "dict[str, list[ast.AST | None]]":
    """Each parametrize value of *func* mapped to the marks of every
    occurrence (``None`` = a bare value with no marks), following module
    constants (``FLAVOURS``) into ``pytest.param(..., marks=...)``."""
    found: dict[str, list[ast.AST | None]] = {}
    for dec in getattr(func, "decorator_list", []):
        if not (isinstance(dec, ast.Call) and _mark_name(dec) == "parametrize"):
            continue
        argvalues = dec.args[1] if len(dec.args) > 1 else next(
            (kw.value for kw in dec.keywords if kw.arg == "argvalues"), None)
        argvalues = _resolved(argvalues, env) if argvalues is not None else None
        if not isinstance(argvalues, (ast.List, ast.Tuple)):
            continue
        for elt in argvalues.elts:
            elt = _resolved(elt, env)
            if isinstance(elt, ast.Call) and _mark_name(elt) == "param":
                marks = next((kw.value for kw in elt.keywords if kw.arg == "marks"), None)
                for value in _string_constants(elt.args):
                    found.setdefault(value, []).append(marks)
            else:
                for value in _string_constants([elt]):
                    found.setdefault(value, []).append(None)
    return found


def _resolve(sibling: str, root: Path = REPO_ROOT) -> "str | None":
    """``None`` when *sibling* resolves to a test that runs on Windows,
    else the reason it does not."""
    if "::" not in sibling:
        return f"{sibling!r} is not a test id (want tests/<file>.py::<test>)"
    rel, *names = sibling.split("::")
    path = root / rel
    if not path.is_file():
        return f"{rel} does not exist"
    param = None
    if names and names[-1].endswith("]") and "[" in names[-1]:
        names[-1], param = names[-1][:-1].split("[", 1)
    tree = _parse(path)
    env = _module_env(tree)
    if _marks_skip_on_windows(_pytestmark(tree.body), env):
        return f"{rel} is skipped on Windows as a whole (pytestmark)"
    scope: "list[ast.stmt]" = list(tree.body)
    chain: list[ast.AST] = []
    for name in names:
        match = next(
            (n for n in scope
             if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
             and n.name == name),
            None,
        )
        if match is None:
            return f"{name} is not defined in {rel}"
        chain.append(match)
        scope = list(getattr(match, "body", []))
    if any(_decorated_win32_skip(n, env) for n in chain):
        return f"{sibling} is itself skipped on Windows"
    if param is not None:
        values = _param_marks(chain[-1], env)
        if param not in values and param not in _string_constants(
                getattr(chain[-1], "decorator_list", [])):
            return f"[{param}] is not a parametrize value of {sibling}"
        occurrences = values.get(param, [])
        if occurrences and all(_marks_skip_on_windows(m, env) for m in occurrences):
            return f"{sibling} is itself skipped on Windows (its pytest.param marks)"
    return None


def _same_test_ps1_problem(tree: ast.Module, call: ast.Call) -> "str | None":
    """A ``this test's [ps1] param`` skip is cover only when the file has a
    ``ps1`` param that runs on Windows, and the skip sits on the bash param
    alone — a decorator-level skip removes the [ps1] param with it. Checked
    per parametrize list, so another test's [ps1] cannot vouch for this one."""
    env = _module_env(tree)
    for node in ast.walk(tree):
        decorators = list(getattr(node, "decorator_list", []))
        if any(d is call or _resolved(d, env) is call for d in decorators):
            return "names its [ps1] param, but skips the whole test, [ps1] included"

    def carries_call(marks: "ast.AST | None") -> bool:
        marks = _resolved(marks, env) if marks is not None else None
        if isinstance(marks, (ast.List, ast.Tuple)):
            return any(carries_call(m) for m in marks.elts)
        return marks is call

    def is_param(node: ast.AST, value: str) -> bool:
        return (isinstance(node, ast.Call) and _mark_name(node) == "param" and bool(node.args)
                and isinstance(node.args[0], ast.Constant) and node.args[0].value == value)

    def marks_of(node: ast.AST) -> "ast.AST | None":
        if not isinstance(node, ast.Call):
            return None
        return next((kw.value for kw in node.keywords if kw.arg == "marks"), None)

    # The parametrize list(s) whose bash param carries THIS skip: the [ps1]
    # beside it must exist and run on Windows.
    lists = [
        [_resolved(e, env) for e in n.elts] for n in ast.walk(tree)
        if isinstance(n, (ast.List, ast.Tuple))
        and any(is_param(_resolved(e, env), "sh") and carries_call(marks_of(_resolved(e, env)))
                for e in n.elts)
    ]
    if not lists:
        return ("names its [ps1] param, but it does not sit on an 'sh' pytest.param "
                "of a parametrize list")
    for elts in lists:
        running = [e for e in elts
                   if (isinstance(e, ast.Constant) and e.value == "ps1")
                   or (is_param(e, "ps1") and not _marks_skip_on_windows(marks_of(e), env))]
        if not running:
            if any(is_param(e, "ps1") for e in elts):
                return "names its [ps1] param, but that param is itself skipped on Windows"
            return "names its [ps1] param, but its parametrize list has no 'ps1' value"
    return None


def _convention_skips():
    for path in _test_files():
        tree = _parse(path)
        for call, reason in _win32_skips(tree):
            if isinstance(reason, str) and reason.startswith(PREFIX):
                yield path, tree, call, reason[len(PREFIX):].strip()


def test_every_bash_leg_skip_names_a_sibling_that_runs_on_windows():
    seen = 0
    problems = []
    for path, tree, call, sibling in _convention_skips():
        seen += 1
        where = f"{path.relative_to(REPO_ROOT)}:{call.lineno}"
        if sibling == SAME_TEST_PS1:
            why = _same_test_ps1_problem(tree, call)
            if why:
                problems.append(f"{where}: {why}")
            continue
        why = _resolve(sibling)
        if why:
            problems.append(f"{where}: {why}")
    assert seen, "no bash-leg skip found — the convention scan itself is broken"
    assert not problems, "bash-leg skips without a running sibling:\n" + "\n".join(problems)


def test_windows_skips_outside_the_convention_do_not_grow():
    loose = [
        f"{path.relative_to(REPO_ROOT)}:{call.lineno}"
        for path in _test_files()
        for call, reason in _win32_skips(_parse(path))
        if not (isinstance(reason, str) and reason.startswith(PREFIX))
    ]
    assert len(loose) <= NON_CONVENTION_BASELINE, (
        f"{len(loose)} Windows skips do not name a .ps1 sibling (baseline "
        f"{NON_CONVENTION_BASELINE}). A skipped bash leg must use the reason "
        f"prefix {PREFIX!r} and name the sibling that covers it; a skip for a "
        "POSIX-only primitive with no sibling raises the baseline in the same "
        "change, deliberately.\n" + "\n".join(loose)
    )


def test_the_resolver_rejects_a_missing_or_skipped_sibling():
    """Both arms of the resolver, so the guard cannot pass vacuously."""
    assert _resolve("tests/test_v02103_win_skip_sibling_guard.py::"
                    "test_the_resolver_rejects_a_missing_or_skipped_sibling") is None
    assert _resolve("tests/no_such_file.py::test_x")
    assert _resolve("tests/test_v02103_win_skip_sibling_guard.py::test_no_such_test")
    assert _resolve(
        "tests/test_v02103_win_skip_sibling_guard.py::"
        "test_the_resolver_rejects_a_missing_or_skipped_sibling[nope]")
    # A sibling that is itself skipped on Windows is no cover.
    assert "itself skipped" in (_resolve(
        "tests/test_v02102_w6c2_subagent_hook_census.py::"
        "test_edit_outcome_carries_agent_id") or "")


def _loose_and_convention(source: str) -> "list[str | None]":
    return [reason for _call, reason in _win32_skips(ast.parse(source))]


def test_a_windows_skip_is_recognised_however_it_is_spelled():
    """R20 L3: a skip spelled ``os.name == "nt"`` (or any other way) used to
    evade both the sibling convention and the baseline freeze."""
    spelled = [
        'import os, pytest\n@pytest.mark.skipif(os.name == "nt", reason="r")\ndef test_a(): pass',
        'import platform, pytest\n@pytest.mark.skipif(platform.system() == "Windows", reason="r")\n'
        'def test_a(): pass',
        'import sys, pytest\n@pytest.mark.skipif(sys.platform.startswith("win"), reason="r")\n'
        'def test_a(): pass',
        'import os, pytest\nIS_WINDOWS = os.name == "nt"\n'
        '@pytest.mark.skipif(IS_WINDOWS, reason="r")\ndef test_a(): pass',
        'import os, shutil, pytest\nPOSIX = os.name == "posix"\n'
        '@pytest.mark.skipif(not POSIX or shutil.which("bash") is None, reason="r")\n'
        'def test_a(): pass',
        'import sys, unittest\nclass T(unittest.TestCase):\n'
        '    @unittest.skipUnless(sys.platform != "win32", "r")\n    def test_a(self): pass',
        'import pytest\n@pytest.mark.skipif("sys.platform == \'win32\'", reason="r")\n'
        'def test_a(): pass',
        'import os, pytest\ndef test_a():\n    if os.name == "nt":\n        pytest.skip("r")',
        'import sys, pytest\n@pytest.mark.parametrize("x", [pytest.param("sh", marks='
        'pytest.mark.skipif(sys.platform == "win32", reason="r"))])\ndef test_a(x): pass',
    ]
    for source in spelled:
        assert _loose_and_convention(source) == ["r"], source
    not_windows = [
        'import sys, pytest\n@pytest.mark.skipif(sys.platform != "win32", reason="r")\n'
        'def test_a(): pass',
        'import os, pytest\n@pytest.mark.skipif(os.name == "posix", reason="r")\n'
        'def test_a(): pass',
        'import shutil, pytest\n@pytest.mark.skipif(shutil.which("bash") is None, reason="r")\n'
        'def test_a(): pass',
        'import os, pytest\ndef test_a():\n    if os.name != "nt":\n        pytest.skip("r")',
    ]
    for source in not_windows:
        assert _loose_and_convention(source) == [], source


def test_the_resolver_rejects_a_sibling_whose_named_param_is_skipped(tmp_path):
    """R20 L3: a sibling ``[ps1]`` whose ``pytest.param`` carries a Windows
    skip (directly or through a marks constant) is no cover."""
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_sib.py").write_text(
        "import os, pytest\n"
        "_WIN = pytest.mark.skipif(os.name == 'nt', reason='x')\n"
        "FLAVOURS = [pytest.param('ps1', marks=[_WIN]), 'sh']\n"
        "@pytest.mark.parametrize('f', FLAVOURS)\n"
        "def test_skipped_param(f): pass\n"
        "@pytest.mark.parametrize('f', ['ps1', pytest.param('sh', marks=_WIN)])\n"
        "def test_running_param(f): pass\n"
        "class TestK:\n"
        "    pytestmark = _WIN\n"
        "    def test_in_skipped_class(self): pass\n",
        encoding="utf-8")
    sib = "tests/test_sib.py::"
    assert "pytest.param marks" in (_resolve(sib + "test_skipped_param[ps1]", tmp_path) or "")
    assert _resolve(sib + "test_skipped_param[sh]", tmp_path) is None
    assert _resolve(sib + "test_running_param[ps1]", tmp_path) is None
    assert "itself skipped" in (_resolve(sib + "TestK::test_in_skipped_class", tmp_path) or "")
    (tests / "test_mod.py").write_text(
        "import sys, pytest\n"
        "pytestmark = pytest.mark.skipif(sys.platform == 'win32', reason='x')\n"
        "def test_a(): pass\n", encoding="utf-8")
    assert "as a whole" in (_resolve("tests/test_mod.py::test_a", tmp_path) or "")


def test_a_same_test_ps1_skip_must_leave_a_running_ps1_param():
    """The ``this test's [ps1] param`` form: a decorator-level skip takes the
    [ps1] param with it, and a [ps1] param skipped on Windows covers nothing."""
    reason = PREFIX + SAME_TEST_PS1

    def problem(source: str) -> "str | None":
        tree = ast.parse(source)
        call = next(c for c, r in _win32_skips(tree) if r == reason)
        return _same_test_ps1_problem(tree, call)

    good = ("import sys, pytest\n@pytest.mark.parametrize('f', [pytest.param('sh', marks="
            f"pytest.mark.skipif(sys.platform == 'win32', reason={reason!r})), 'ps1'])\n"
            "def test_a(f): pass")
    assert problem(good) is None
    whole = (f"import sys, pytest\n@pytest.mark.skipif(sys.platform == 'win32', reason={reason!r})\n"
             "@pytest.mark.parametrize('f', ['sh', 'ps1'])\ndef test_a(f): pass")
    assert "whole test" in (problem(whole) or "")
    ps1_skipped = (
        "import sys, pytest\n_W = pytest.mark.skipif(sys.platform == 'win32', reason='x')\n"
        "@pytest.mark.parametrize('f', [pytest.param('sh', marks="
        f"pytest.mark.skipif(sys.platform == 'win32', reason={reason!r})), "
        "pytest.param('ps1', marks=_W)])\ndef test_a(f): pass")
    assert "itself skipped" in (problem(ps1_skipped) or "")
