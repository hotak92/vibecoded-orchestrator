# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.110 (lane HOOKS) — a timing log that NAMES the hook.

``_lib/hook-timing.{sh,ps1}`` append to ``<metrics dir>/hook_timing.jsonl``:
``hook_slow`` when a run ends past its threshold (half its budget, or
``VCO_HOOK_TIMING_LOG_MS``), and ``hook_no_end`` for a run the harness
killed — read from the start marker it left, by the NEXT instrumented run.

Both directions are pinned (log / no log; claim a dead marker / leave a live
one), the exit code of the hook survives the instrumentation, and the real
order is exercised: a hook process is SIGKILLed mid-run and the next run
reports it by name. The prefiltered hooks start timing only AFTER the
prefilter, so a routine command writes nothing (observable proof that the
prefilter exits before the work).
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.common.pwsh import PWSH_BASE_FLAGS

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOKS = REPO_ROOT / "templates" / "hooks"
LIB = HOOKS / "_lib"
PWSH = shutil.which("pwsh")


def _env(tmp_path: Path, **extra) -> dict:
    env = dict(os.environ)
    env["VCT_STATE_DIR"] = str(tmp_path / "vct")
    env["VCT_CLAUDE_DIR"] = str(tmp_path / "claude")
    env.pop("VCO_HOOK_TIMING_LOG_MS", None)
    env.pop("VCT_DISABLE_HOOKS", None)
    env.update(extra)
    return env


def _metrics(tmp_path: Path) -> Path:
    return tmp_path / "vct" / "metrics"


def _lines(tmp_path: Path) -> list[dict]:
    f = _metrics(tmp_path) / "hook_timing.jsonl"
    if not f.exists():
        return []
    return [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x]


def _markers(tmp_path: Path) -> list[str]:
    d = _metrics(tmp_path) / "hook_runs"
    return sorted(p.name for p in d.glob("*.run")) if d.exists() else []


def _sh(tmp_path, body: str, **env) -> subprocess.CompletedProcess:
    script = f'. "{LIB}/hook-timing.sh"\n{body}\n'
    return subprocess.run(["bash", "-c", script], env=_env(tmp_path, **env),
                          capture_output=True, text=True, timeout=60)


def _ps(tmp_path, body: str, **env) -> subprocess.CompletedProcess:
    script = tmp_path / "hook.ps1"
    script.write_text(f'. "{LIB}/hook-timing.ps1"\n{body}\n', encoding="utf-8")
    assert PWSH is not None
    return subprocess.run([PWSH, *PWSH_BASE_FLAGS, "-NonInteractive", "-File",
                           str(script)], env=_env(tmp_path, **env),
                          capture_output=True, text=True, timeout=60)


SH_BODIES = {
    "slow": "vco_hook_timing_begin my-hook 1; sleep 0.6; exit 7",
    "fast": "vco_hook_timing_begin my-hook 10; exit 3",
    "always": "vco_hook_timing_begin my-hook 10; exit 0",
}
PS_BODIES = {
    "slow": ("Start-VcoHookTiming -Hook 'my-hook' -BudgetS 1\n"
             "try { Start-Sleep -Milliseconds 600; exit 7 } finally { Complete-VcoHookTiming }"),
    "fast": ("Start-VcoHookTiming -Hook 'my-hook' -BudgetS 10\n"
             "try { exit 3 } finally { Complete-VcoHookTiming }"),
    "always": ("Start-VcoHookTiming -Hook 'my-hook' -BudgetS 10\n"
               "try { exit 0 } finally { Complete-VcoHookTiming }"),
}

FLAVOURS = [pytest.param("sh", id="sh"),
            pytest.param("ps1", id="ps1", marks=pytest.mark.skipif(
                PWSH is None, reason="pwsh not installed: .ps1 helper not run"))]


def _run(flavour, tmp_path, kind, **env):
    if flavour == "sh":
        return _sh(tmp_path, SH_BODIES[kind], **env)
    return _ps(tmp_path, PS_BODIES[kind], **env)


@pytest.mark.parametrize("flavour", FLAVOURS)
class TestSlowRuns:
    def test_a_slow_run_is_logged_by_name_and_keeps_its_exit_code(self, flavour, tmp_path):
        r = _run(flavour, tmp_path, "slow")
        assert r.returncode == 7, r.stderr
        (line,) = _lines(tmp_path)
        assert line["event"] == "hook_slow"
        assert line["hook"] == "my-hook"
        assert line["elapsed_ms"] >= 500
        assert line["budget_s"] == 1
        assert line["os"] in ("linux", "macos", "windows", "other")
        assert line["running"] >= 1
        assert "free_mb" in line
        assert _markers(tmp_path) == [], "the marker of a run that ended stays"

    def test_a_fast_run_logs_nothing(self, flavour, tmp_path):
        r = _run(flavour, tmp_path, "fast")
        assert r.returncode == 3
        assert _lines(tmp_path) == []
        assert _markers(tmp_path) == []

    def test_threshold_zero_logs_every_run(self, flavour, tmp_path):
        _run(flavour, tmp_path, "always", VCO_HOOK_TIMING_LOG_MS="0")
        assert [x["event"] for x in _lines(tmp_path)] == ["hook_slow"]


@pytest.mark.parametrize("flavour", FLAVOURS)
class TestMarkers:
    def test_a_dead_marker_is_reported_once_and_claimed(self, flavour, tmp_path):
        runs = _metrics(tmp_path) / "hook_runs"
        runs.mkdir(parents=True)
        (runs / "pre-tool-use.15.4242.1000.run").write_text("")
        _run(flavour, tmp_path, "fast")
        _run(flavour, tmp_path, "fast")
        lines = _lines(tmp_path)
        assert len(lines) == 1
        assert lines[0]["event"] == "hook_no_end"
        assert lines[0]["hook"] == "pre-tool-use"
        assert lines[0]["pid"] == 4242
        assert lines[0]["budget_s"] == 15
        assert _markers(tmp_path) == []

    def test_a_live_marker_is_left_and_counted(self, flavour, tmp_path):
        runs = _metrics(tmp_path) / "hook_runs"
        runs.mkdir(parents=True)
        now_ms = int(time.time() * 1000)
        live = f"wait-guard.15.4243.{now_ms}.run"
        (runs / live).write_text("")
        _run(flavour, tmp_path, "always", VCO_HOOK_TIMING_LOG_MS="0")
        (line,) = _lines(tmp_path)
        assert line["event"] == "hook_slow"
        assert line["running"] == 2, "the live sibling run is counted"
        assert _markers(tmp_path) == [live], "a live run's marker is never claimed"


@pytest.mark.skipif(sys.platform == "win32", reason="bash .sh leg; Windows runs the .ps1 sibling: "
                    "tests/test_v02110_hook_timing.py::TestMarkers")
def test_real_order_a_killed_hook_is_named_by_the_next_run(tmp_path):
    """The harness kills a hook on its timeout: the killed process cannot
    log, its marker stays, and the next instrumented run names it."""
    env = _env(tmp_path)
    victim = subprocess.Popen(
        ["bash", "-c", f'. "{LIB}/hook-timing.sh"; vco_hook_timing_begin '
                       f'slow-hook 1; sleep 30'],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.time() + 10
    while not _markers(tmp_path) and time.time() < deadline:
        time.sleep(0.05)
    assert _markers(tmp_path), "the run never left its start marker"
    victim.send_signal(signal.SIGKILL)
    victim.wait(timeout=10)
    time.sleep(3.2)  # past the dead run's 1 s budget + the 2 s margin
    _sh(tmp_path, SH_BODIES["fast"])
    (line,) = _lines(tmp_path)
    assert line["event"] == "hook_no_end"
    assert line["hook"] == "slow-hook"
    assert line["pid"] == victim.pid
    assert _markers(tmp_path) == []


# ── wired into the prefiltered hooks: timing starts after the prefilter ──

def _hook(tmp_path, script: str, payload: dict, *args,
          flavour: str = "sh") -> subprocess.CompletedProcess:
    env = _env(tmp_path, VCO_HOOK_TIMING_LOG_MS="0", VCO_INJECT_PROFILE="off",
               CLAUDE_PROJECT_DIR=str(tmp_path / "proj"),
               WEAVIATE_URL="http://127.0.0.1:9",
               PYTHONPATH=str(REPO_ROOT), VCT_VENV=str(Path(sys.executable).parents[1]))
    (tmp_path / "proj" / ".claude" / "state").mkdir(parents=True, exist_ok=True)
    if flavour == "sh":
        argv = ["bash", str(HOOKS / script), *args]
    else:
        assert PWSH is not None
        argv = [PWSH, *PWSH_BASE_FLAGS, "-NonInteractive", "-File",
                str(HOOKS / script.replace(".sh", ".ps1")), *args]
    return subprocess.run(argv, input=json.dumps(payload), env=env,
                          capture_output=True, text=True, timeout=120)


def _bash_payload(cmd: str) -> dict:
    return {"session_id": "s-v02110", "tool_name": "Bash", "cwd": "/",
            "tool_input": {"command": cmd}}


@pytest.mark.parametrize("flavour", FLAVOURS)
@pytest.mark.parametrize("script,args,routine,candidate", [
    ("pre-bash-context-inject.sh", (), "git status", "cat README.md"),
    ("wait-guard.sh", ("pretooluse",), "git status", "ls -la"),
])
def test_prefiltered_hooks_time_only_candidate_commands(tmp_path, script, args,
                                                        routine, candidate,
                                                        flavour):
    stem = script[:-3]
    _hook(tmp_path, script, _bash_payload(routine), *args, flavour=flavour)
    assert _lines(tmp_path) == [], (
        "a routine command must exit in the prefilter, before the timing "
        "(and before any Python)")
    _hook(tmp_path, script, _bash_payload(candidate), *args, flavour=flavour)
    assert [x["hook"] for x in _lines(tmp_path)] == [stem]
    assert _markers(tmp_path) == []


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_wait_guard_still_denies_through_the_prefilter(tmp_path, flavour):
    r = _hook(tmp_path, "wait-guard.sh", _bash_payload("sleep 60"), "pretooluse",
              flavour=flavour)
    assert '"permissionDecision": "deny"' in r.stdout


# ── H-2: atomic stale-marker claim (no duplicate hook_no_end) & clean catch ──

def _sweep(tmp_path):
    done = subprocess.run(["bash", "-c", f'. "{LIB}/hook-timing.sh"\nvco_hook_timing_begin sweeper 10\n'],
                          env=_env(tmp_path), capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr


def test_a_claim_is_respected_and_a_left_over_one_does_not_block_for_good(tmp_path):
    runs = _metrics(tmp_path) / "hook_runs"
    runs.mkdir(parents=True)
    marker = runs / "pre-tool-use.15.5000.1000.run"
    claim = runs / f"{marker.name}.claim"
    marker.write_text("")
    claim.write_text("")
    _sweep(tmp_path)
    assert marker.exists() and claim.exists(), "another run is handling it"
    old = time.time() - 3600
    os.utime(claim, (old, old))
    _sweep(tmp_path)  # clears the claim of a run that was killed
    _sweep(tmp_path)
    assert not marker.exists() and not claim.exists()
    assert [x["pid"] for x in _lines(tmp_path) if x["event"] == "hook_no_end"] == [5000]


@pytest.mark.parametrize("flavour", [*FLAVOURS, "sh-both-deletes-succeed"])
def test_concurrent_sweepers_claim_each_stale_marker_once(flavour, tmp_path):
    """H-2: 6 concurrent sweepers racing on 12 stale markers must emit
    EXACTLY 12 hook_no_end lines (never duplicates) and leave no markers or
    .claim files behind."""
    runs = _metrics(tmp_path) / "hook_runs"
    runs.mkdir(parents=True)
    n_markers = 12
    for idx in range(n_markers):
        (runs / f"pre-tool-use.15.{5000 + idx}.1000.run").write_text("")
    n_workers = 6
    ready_dir = tmp_path / "ready"
    ready_dir.mkdir()
    go_file = tmp_path / "go"
    env = _env(tmp_path)
    procs = []
    for w in range(n_workers):
        if flavour != "ps1":
            body = (
                f'. "{LIB}/hook-timing.sh"\n'
                # Git Bash: two runs delete one file and both are told it worked.
                + ('rm() { command rm -f "$@"; }\n' if flavour != "sh" else "") +
                f': > "{ready_dir}/{w}"\n'
                f'while [ ! -f "{go_file}" ]; do :; done\n'
                'vco_hook_timing_begin sweeper 10\n'
                'exit 0\n'
            )
            p = subprocess.Popen(["bash", "-c", body], env=env,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 text=True)
        else:
            assert PWSH is not None
            script = tmp_path / f"sweeper_{w}.ps1"
            script.write_text(
                f'. "{LIB}/hook-timing.ps1"\n'
                f'[System.IO.File]::WriteAllText("{ready_dir}/{w}", "")\n'
                f'while (-not [System.IO.File]::Exists("{go_file}")) {{ [System.Threading.Thread]::Sleep(1) }}\n'
                "Start-VcoHookTiming -Hook 'sweeper' -BudgetS 10\n"
                "try { exit 0 } finally { Complete-VcoHookTiming }\n",
                encoding="utf-8",
            )
            p = subprocess.Popen(
                [PWSH, *PWSH_BASE_FLAGS, "-NonInteractive", "-File", str(script)],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
        procs.append(p)
    deadline = time.time() + 30
    while len(list(ready_dir.iterdir())) < n_workers and time.time() < deadline:
        time.sleep(0.02)
    assert len(list(ready_dir.iterdir())) == n_workers, "workers did not reach barrier"
    go_file.write_text("go")
    for p in procs:
        _out, err = p.communicate(timeout=30)
        assert p.returncode == 0, err
    lines = _lines(tmp_path)
    no_end = [x for x in lines if x["event"] == "hook_no_end"]
    assert len(no_end) == n_markers, (
        f"expected {n_markers} unique hook_no_end lines, got {len(no_end)} "
        f"(pids={[x['pid'] for x in no_end]})"
    )
    assert sorted(x["pid"] for x in no_end) == [5000 + i for i in range(n_markers)]
    assert _markers(tmp_path) == []
    assert list(runs.glob("*.claim")) == [], "stale .claim leftovers"


@pytest.mark.skipif(PWSH is None, reason="pwsh not installed: .ps1 helper not run")
def test_ps1_timing_has_single_metrics_init_and_never_throws_from_catch(tmp_path):
    """H-2: metrics-dir.ps1 dot-source must not be pasted inside functions or
    catch blocks, and Start-VcoHookTiming must swallow exceptions cleanly."""
    ps_text = (LIB / "hook-timing.ps1").read_text(encoding="utf-8")
    assert ps_text.count("metrics-dir.ps1") == 1, (
        "duplicate metrics-dir.ps1 init block pasted inside hook-timing.ps1")
    # Force an exception inside Start-VcoHookTiming after Resolve-VcoMetricsDirs
    # is removed/broken: Start-VcoHookTiming must never throw into the caller.
    body = (
        "function Resolve-VcoMetricsDirs { throw 'boom' }\n"
        "Start-VcoHookTiming -Hook 'my-hook' -BudgetS 10\n"
        "try { Write-Output 'ALIVE'; exit 0 } finally { Complete-VcoHookTiming }\n"
    )
    r = _ps(tmp_path, body)
    assert r.returncode == 0, r.stderr
    assert "ALIVE" in r.stdout


# ── H-3: hook_timing.jsonl size cap with single .1 rotation (both siblings) ─

def test_log_cap_constant_parity_between_siblings():
    import re
    sh_text = (LIB / "hook-timing.sh").read_text(encoding="utf-8")
    ps_text = (LIB / "hook-timing.ps1").read_text(encoding="utf-8")
    m_sh = re.search(r"_VHT_LOG_MAX_BYTES=([0-9]+)", sh_text)
    m_ps = re.search(r"\$script:VhtLogMaxBytes\s*=\s*([0-9]+)", ps_text)
    assert m_sh and m_ps, "both siblings must declare a named size cap"
    assert int(m_sh.group(1)) == int(m_ps.group(1))
    assert int(m_sh.group(1)) > 0


@pytest.mark.parametrize("flavour", FLAVOURS)
def test_log_rotates_once_at_cap_and_keeps_below_cap(flavour, tmp_path):
    """H-3: when hook_timing.jsonl reaches the cap it rotates to .1 (keeping
    at most one backup); below the cap it appends without rotating."""
    metrics = _metrics(tmp_path)
    metrics.mkdir(parents=True)
    log = metrics / "hook_timing.jsonl"
    bak = metrics / "hook_timing.jsonl.1"

    def _run_capped(cap: int) -> None:
        if flavour == "sh":
            body = (f"_VHT_LOG_MAX_BYTES={cap}\n"
                    "vco_hook_timing_begin rot-hook 10; exit 0")
            r = _sh(tmp_path, body, VCO_HOOK_TIMING_LOG_MS="0")
        else:
            body = (f"$script:VhtLogMaxBytes = {cap}\n"
                    "Start-VcoHookTiming -Hook 'rot-hook' -BudgetS 10\n"
                    "try { exit 0 } finally { Complete-VcoHookTiming }")
            r = _ps(tmp_path, body, VCO_HOOK_TIMING_LOG_MS="0")
        assert r.returncode == 0, r.stderr

    # Leave-alone: below cap, appends without creating .1
    _run_capped(10000)
    _run_capped(10000)
    assert not bak.exists()
    assert len(_lines(tmp_path)) == 2

    # First rotation: file >= cap rotates to .1, new log holds only the fresh line
    batch1 = ('{"event":"batch1"}\n' * 15)
    log.write_text(batch1, encoding="utf-8")
    _run_capped(200)
    assert bak.exists()
    assert bak.read_text(encoding="utf-8") == batch1
    fresh = _lines(tmp_path)
    assert len(fresh) == 1 and fresh[0]["hook"] == "rot-hook"

    # Second rotation: replaces .1 (still at most ONE backup, no .2)
    batch2 = ('{"event":"batch2"}\n' * 15)
    log.write_text(batch2, encoding="utf-8")
    _run_capped(200)
    assert bak.read_text(encoding="utf-8") == batch2
    assert not (metrics / "hook_timing.jsonl.2").exists()
    fresh2 = _lines(tmp_path)
    assert len(fresh2) == 1 and fresh2[0]["hook"] == "rot-hook"


def test_a_marker_that_cannot_be_removed_keeps_the_hooks_exit_code(tmp_path):
    """v0.2.113: under ``set -e`` a failing ``rm`` in the EXIT trap made a
    successful hook exit 127 (or 1, for a file Windows holds open)."""
    done = _sh(tmp_path, "rm() { return 1; }\nvco_hook_timing_begin probe 10\n"
                         "set -euo pipefail\nexit 0")
    assert _markers(tmp_path), "the marker was made and stayed"
    assert done.returncode == 0, done.stderr
