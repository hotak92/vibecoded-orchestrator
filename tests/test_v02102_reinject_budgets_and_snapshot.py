# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.102 lane W6-D — the pre-compact snapshot covers MANUAL compacts too,
and the compact re-inject keeps every section inside the injection cap.

Item 1 (measured defect: three manual compacts re-injected a pre-compact
snapshot dated 2026-09-29 — ``pre-compact-save`` was registered under
PreCompact matcher ``auto``, which never matches a manual ``/compact``):

* both settings templates register ``pre-compact-save`` under matcher ``*``
  (the vendor hooks doc gives PreCompact exactly two matcher values,
  ``manual`` and ``auto``; an omitted or ``*`` matcher fires on both);
* the hook itself saves a fresh snapshot when the payload says
  ``trigger: "manual"``;
* defence in depth: the re-inject does NOT replay a snapshot older than the
  current session's compaction (one line saying so instead);
* the settings merge migrates an installed ``auto`` registration to ``*``
  exactly once (idempotent), leaving the user's own hooks alone.

Item 2 (measured: a 20.7 KB CONTEXT_STATE.md made the whole-stream cap cut
the re-inject inside section 1, so the plan / commits / snapshot sections
never reached the model):

* every section gets a CHARACTER budget from the one committed table
  ``templates/hooks/_lib/reinject-budgets.txt`` (A>B>C tier B — one table
  both OS siblings parse), truncating WITHIN a section with a pointer
  naming its file; CONTEXT_STATE is the flex section;
* oversize CONTEXT_STATE => all sections present, total <= cap, each
  truncated section names its file;
* small inputs => no cut markers, full content (unchanged behaviour).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tests.common.pwsh import PWSH_BASE_FLAGS
from vco_lib.bundle_globs import hook_lib_data_globs
from vco_lib.hook_retirements import MATCHER_MIGRATIONS
from vco_lib import settings_merge

REPO = Path(__file__).resolve().parents[1]
HOOKS = REPO / "templates" / "hooks"
LINUX = REPO / "templates" / "settings.json.linux.template"
WINDOWS = REPO / "templates" / "settings.json.windows.template"
TPLS = [LINUX, WINDOWS]
BUDGETS = HOOKS / "_lib" / "reinject-budgets.txt"
PWSH = shutil.which("pwsh") or "pwsh"
HAVE_PWSH = shutil.which("pwsh") is not None
_SHELLS = [pytest.param("sh", marks=pytest.mark.skipif(
    sys.platform == "win32",
    reason="bash .sh leg; Windows runs the .ps1 sibling: this test's [ps1] param")), pytest.param("ps1", marks=pytest.mark.skipif(
    not HAVE_PWSH, reason="pwsh not installed"))]
MARKER = "[VCO: output cut at "
DEFAULT_CAP = 9500


def _env(project: Path, **extra: str) -> dict:
    env = dict(os.environ)
    for key in ("VCT_DISABLE_HOOKS", "VCO_HOOK_CONTEXT_CAP",
                "VCO_SNAPSHOT_MAX_AGE", "VCO_SNAPSHOT_FILELIST_N"):
        env.pop(key, None)
    env["CLAUDE_PROJECT_DIR"] = str(project)
    env["VCT_VENV"] = sys.prefix  # the snapshot's file list runs vco_lib
    env.update(extra)
    return env


def _hook(impl: str, name: str, project: Path, payload: str,
          timeout: int = 120, **extra: str) -> str:
    argv = (["bash", str(HOOKS / f"{name}.sh")] if impl == "sh" else
            [PWSH, *PWSH_BASE_FLAGS, "-NonInteractive", "-File",
             str(HOOKS / f"{name}.ps1")])
    res = subprocess.run(argv, input=payload, capture_output=True, text=True,
                         timeout=timeout, env=_env(project, **extra),
                         cwd=str(project))
    assert res.returncode == 0, res.stderr
    return res.stdout


def _project(tmp_path: Path) -> Path:
    proj = tmp_path / "proj"
    (proj / ".claude" / "context" / "plans").mkdir(parents=True)
    (proj / ".claude" / "state").mkdir(parents=True)
    (proj / ".claude" / "CONTEXT_STATE.md").write_text(
        "# State\n\n## Current Status\nshort\n", encoding="utf-8")
    return proj


def _big(chars: int) -> str:
    line = "- a progress note long enough to fill the section budget nicely\n"
    return "# State\n" + line * (chars // len(line) + 1)


# ═══════════════════════════════════════════════════════════════════════
# Item 1 — registration, hook behaviour, staleness guard, migration
# ═══════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("tpl", TPLS, ids=["linux", "windows"])
def test_precompact_registered_for_every_trigger(tpl: Path):
    from vco_lib.hooks_settings import hook_command_text

    doc = json.loads(tpl.read_text(encoding="utf-8"))
    groups = doc["hooks"]["PreCompact"]
    stems = {hook_command_text(h).split("/")[-1].rstrip('"')
             .removesuffix(".sh").removesuffix(".ps1")
             for g in groups for h in g["hooks"]}
    assert "pre-compact-save" in stems
    matchers = {g.get("matcher") for g in groups}
    # "*" fires on BOTH PreCompact triggers (manual and auto); "auto" alone
    # never fires on a manual /compact — the measured defect.
    assert matchers == {"*"}, matchers


def test_migration_row_covers_precompact():
    row = next(r for r in MATCHER_MIGRATIONS if r.event == "PreCompact")
    assert (row.old, row.new) == ("auto", "*")
    assert row.targets == frozenset({"pre-compact-save.sh", "pre-compact-save.ps1"})


@pytest.mark.parametrize("impl", _SHELLS)
def test_manual_compact_saves_a_fresh_snapshot(impl, tmp_path):
    proj = _project(tmp_path)
    payload = json.dumps({
        "hook_event_name": "PreCompact", "trigger": "manual",
        "session_id": "s1", "custom_instructions": None,
    })
    _hook(impl, "pre-compact-save", proj, payload)
    snap = proj / ".claude" / "context" / "pre-compact-snapshot.md"
    assert snap.is_file(), "a manual /compact must save the snapshot too"
    saved = next(ln for ln in snap.read_text(encoding="utf-8-sig").splitlines()
                 if ln.startswith("Saved: "))
    stamp = datetime.fromisoformat(saved[len("Saved: "):])
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    assert abs(datetime.now(timezone.utc) - stamp) < timedelta(minutes=2)


@pytest.mark.parametrize("impl", _SHELLS)
def test_stale_snapshot_is_not_replayed(impl, tmp_path):
    proj = _project(tmp_path)
    snap = proj / ".claude" / "context" / "pre-compact-snapshot.md"
    stale_body = ("# Pre-Compaction Snapshot\n"
                  "Saved: 2026-09-29T03:27:47+02:00\n\n"
                  "## Modified Files (git status, top 30)\n"
                  "M src/ancient-file.cpython.py\n")
    snap.write_text(stale_body, encoding="utf-8")
    # Age the file past the default 30-minute freshness window.
    if impl == "sh":
        old = datetime.now() - timedelta(days=11)
        subprocess.run(["touch", "-d", "@%d" % int(old.timestamp()), str(snap)],
                       check=True)
    else:
        subprocess.run(
            [PWSH, *PWSH_BASE_FLAGS, "-NonInteractive", "-Command",
             f"(Get-Item -LiteralPath '{snap}').LastWriteTime = "
             f"(Get-Date).AddDays(-11)"],
            check=True, capture_output=True)
    out = _hook(impl, "compact-context-reinject", proj,
                json.dumps({"session_id": "s1"}),
                VCO_SNAPSHOT_MAX_AGE="1800")
    assert "stale -- NOT replayed" in out
    assert "2026-09-29T03:27:47" in out, "the notice names when it was saved"
    assert "ancient-file" not in out, "stale git status must not be replayed"


@pytest.mark.parametrize("impl", _SHELLS)
def test_fresh_snapshot_is_replayed(impl, tmp_path):
    proj = _project(tmp_path)
    snap = proj / ".claude" / "context" / "pre-compact-snapshot.md"
    snap.write_text("# Pre-Compaction Snapshot\nSaved: now\n\n"
                    "## Modified Files (git status, top 30)\nM src/fresh.py\n",
                    encoding="utf-8")
    out = _hook(impl, "compact-context-reinject", proj,
                json.dumps({"session_id": "s1"}))
    assert "## Pre-Compaction Snapshot" in out
    assert "src/fresh.py" in out
    assert "stale" not in out


@pytest.mark.parametrize("tpl", TPLS, ids=["linux", "windows"])
def test_precompact_auto_registration_migrates_once(tpl: Path):
    template = json.loads(tpl.read_text(encoding="utf-8"))
    ext = "sh" if tpl is LINUX else "ps1"
    # An installed v0.2.101-shaped file: pre-compact-save under matcher "auto".
    user = {"hooks": {"PreCompact": [{
        "matcher": "auto",
        "hooks": [{
            "type": "command",
            "command": (f'bash "${{CLAUDE_PROJECT_DIR:-.}}/.claude/hooks/'
                        f'pre-compact-save.{ext}"' if ext == "sh" else
                        f'powershell -NoProfile -ExecutionPolicy Bypass -File '
                        f'"${{CLAUDE_PROJECT_DIR}}/.claude/hooks/'
                        f'pre-compact-save.{ext}"'),
            "timeout": 5,
        }],
    }]}}
    once = settings_merge.smart_merge_settings(user, template)
    groups = [g for g in once["hooks"]["PreCompact"]
              if "pre-compact-save" in json.dumps(g)]
    assert [g.get("matcher") for g in groups] == ["*"], groups
    assert len(groups) == 1, "migration must not stack a second group"
    # Idempotent: a second pass over its own output changes nothing.
    twice = settings_merge.smart_merge_settings(once, template)
    assert twice["hooks"]["PreCompact"] == once["hooks"]["PreCompact"]


@pytest.mark.parametrize("tpl", TPLS, ids=["linux", "windows"])
def test_precompact_user_hook_is_untouched(tpl: Path):
    template = json.loads(tpl.read_text(encoding="utf-8"))
    own = {"type": "command", "command": "bash ~/my-own-precompact.sh",
           "timeout": 5}
    user = {"hooks": {"PreCompact": [{"matcher": "auto", "hooks": [dict(own)]}]}}
    merged = settings_merge.smart_merge_settings(user, template)
    assert {"matcher": "auto", "hooks": [own]} in merged["hooks"]["PreCompact"]
    # the shipped registration was still added under "*"
    shipped = [g for g in merged["hooks"]["PreCompact"]
               if "pre-compact-save" in json.dumps(g)]
    assert [g.get("matcher") for g in shipped] == ["*"]


# ═══════════════════════════════════════════════════════════════════════
# Item 2 — per-section budgets inside the cap
# ═══════════════════════════════════════════════════════════════════════


def test_budget_table_is_wellformed_and_ships():
    rows = {}
    for line in BUDGETS.read_text(encoding="utf-8").splitlines():
        t = line.strip()
        if not t or t.startswith("#"):
            continue
        key, val, *_ = t.split()
        rows[key] = int(val)
    assert {"session_state", "plan", "commits", "snapshot",
            "overhead"} <= set(rows)
    # v0.2.102 W6-K: the pruned section was removed with precompact_prune.py
    assert "pruned" not in rows, "the retired pruned row must not return"
    assert sum(v for k, v in rows.items() if k != "overhead") + \
        rows["overhead"] < 10000
    # hook_lib_data_globs must cover it, or it never reaches installs.
    import fnmatch
    assert any(fnmatch.fnmatch("reinject-budgets.txt", g)
               for g in hook_lib_data_globs())


def _oversize_project(tmp_path: Path) -> Path:
    """A project whose every reinject section is oversize (pure ASCII, so
    the .sh (characters) and .ps1 (UTF-16 units) length computations agree
    and byte parity is achievable)."""
    proj = _project(tmp_path)
    (proj / ".claude" / "CONTEXT_STATE.md").write_text(_big(30000),
                                                       encoding="utf-8")
    (proj / ".claude" / "context" / "CONTEXT_STATE_s1.md").write_text(
        _big(5000), encoding="utf-8")
    plan = proj / ".claude" / "context" / "plans" / "PLAN-big.md"
    # head -30 caps the plan at 30 lines, so the LINES must be long enough
    # that the section still exceeds its 1200-char budget (a cut must occur).
    plan.write_text(
        "# Plan\n" + ("plan step line padded out past sixty characters wide\n" * 200),
        encoding="utf-8")
    (proj / ".claude" / "context" / "pre-compact-snapshot.md").write_text(
        "# Pre-Compaction Snapshot\nSaved: now\n\n"
        "## Modified Files\nM src/snapshot-file.py\n", encoding="utf-8")
    return proj


@pytest.mark.parametrize("impl", _SHELLS)
def test_oversize_context_state_keeps_every_section(impl, tmp_path):
    proj = _oversize_project(tmp_path)
    out = _hook(impl, "compact-context-reinject", proj,
                json.dumps({"session_id": "s1"}))
    # every section is represented
    for header in ("## Current Task State", "## This Session's Task State",
                   "## Active Plan", "## Recent Commits",
                   "## Pre-Compaction Snapshot"):
        assert header in out, header
    assert "snapshot-file.py" in out, "the snapshot section reached the model"
    # total stays inside the cap
    assert len(out.rstrip("\n")) <= DEFAULT_CAP
    # each truncated section names its file
    assert out.count(MARKER) >= 2
    assert "Read .claude/CONTEXT_STATE.md" in out
    assert "Read .claude/context/plans/PLAN-big.md" in out
    # the flex section actually yielded room: the plan section is present
    # AFTER the context-state section was cut
    assert out.index(MARKER) < out.index("## Active Plan")


@pytest.mark.parametrize("impl", _SHELLS)
def test_small_inputs_are_unchanged(impl, tmp_path):
    proj = _project(tmp_path)
    (proj / ".claude" / "context" / "CONTEXT_STATE_s1.md").write_text(
        "## RL Task\nthis session only\n", encoding="utf-8")
    plan = proj / ".claude" / "context" / "plans" / "PLAN-small.md"
    plan.write_text("# Plan\nship it\n", encoding="utf-8")
    (proj / ".claude" / "context" / "pre-compact-snapshot.md").write_text(
        "# Pre-Compaction Snapshot\nSaved: now\n\nM src/fresh.py\n",
        encoding="utf-8")
    out = _hook(impl, "compact-context-reinject", proj,
                json.dumps({"session_id": "s1"}))
    assert MARKER not in out, "nothing was oversize; nothing may be cut"
    for needle in ("short", "this session only", "ship it", "src/fresh.py"):
        assert needle in out, needle


# ═══════════════════════════════════════════════════════════════════════
# Review fixes 2026-10-10 (F1-F4, review MERGE-AFTER-FIXES round)
# ═══════════════════════════════════════════════════════════════════════


def _age_snapshot(snap: Path, impl: str, *, days: float = 0, seconds: float = 0):
    """Back-date a snapshot deterministically for both siblings."""
    if impl == "sh":
        epoch = datetime.now().timestamp() - days * 86400 - seconds
        subprocess.run(["touch", "-d", "@%.3f" % epoch, str(snap)], check=True)
    else:
        back = f"(Get-Date).AddDays(-{days}).AddSeconds(-{seconds})" \
            if days else f"(Get-Date).AddSeconds(-{seconds})"
        subprocess.run(
            [PWSH, *PWSH_BASE_FLAGS, "-NonInteractive", "-Command",
             f"(Get-Item -LiteralPath '{snap}').LastWriteTime = {back}"],
            check=True, capture_output=True)


@pytest.mark.parametrize("impl", _SHELLS)
@pytest.mark.parametrize(
    "maxage,days,seconds,expect_stale",
    [("0", 11, 0, True),      # an old snapshot is refused even at 0
     ("0", 0, 2, True),       # a FRESH-ENOUGH snapshot (2 s old) is refused at 0
     ("2000000", 11, 0, False),  # a huge window replays an 11-day-old snapshot
     ("garbage", 11, 0, True)],  # garbage falls back to the 1800 default
    ids=["zero-old", "zero-fresh", "huge-replays", "garbage-default"])
def test_snapshot_max_age_knob_changes_the_outcome(
        impl, tmp_path, maxage, days, seconds, expect_stale):
    """F1 (MEDIUM): the VCO_SNAPSHOT_MAX_AGE knob is pinned with NON-default
    values on both siblings — a future refactor that hardcodes 1800 (or
    breaks the 0 edge the docs promise) goes red here."""
    proj = _project(tmp_path)
    snap = proj / ".claude" / "context" / "pre-compact-snapshot.md"
    snap.write_text("# Pre-Compaction Snapshot\n"
                    "Saved: 2026-09-29T03:27:47+02:00\n\n"
                    "M src/ancient-file.py\n", encoding="utf-8")
    _age_snapshot(snap, impl, days=days, seconds=seconds)
    out = _hook(impl, "compact-context-reinject", proj,
                json.dumps({"session_id": "s1"}),
                VCO_SNAPSHOT_MAX_AGE=maxage)
    if expect_stale:
        assert "stale -- NOT replayed" in out, (impl, maxage)
        assert "ancient-file" not in out, (impl, maxage)
    else:
        assert "stale" not in out, (impl, maxage)
        assert "ancient-file" in out, (impl, maxage)


@pytest.mark.parametrize("impl", _SHELLS)
@pytest.mark.parametrize("cap,at_min", [(4000, False), (1000, True)],
                         ids=["scaled-4000", "clamp-minimum-1000"])
def test_lowered_cap_scales_budgets_and_keeps_sections(
        impl, tmp_path, cap, at_min):
    """F2 (LOW): a user-lowered VCO_HOOK_CONTEXT_CAP scales the fixed
    budgets down (each floored at 300 chars) so every section stays
    represented. 1000 is the shared cap helper's clamp MINIMUM (values below
    are clamped up), and even there the scaled floors keep every section
    tail, which is the documented below-1650 degradation (W6-K: five
    sections since the pruned row was removed with precompact_prune.py)."""
    proj = _oversize_project(tmp_path)
    out = _hook(impl, "compact-context-reinject", proj,
                json.dumps({"session_id": "s1"}),
                VCO_HOOK_CONTEXT_CAP=str(cap))
    assert len(out.rstrip("\n")) <= cap
    if at_min:
        # 1000 is the cap helper's clamp MINIMUM — below the 1650 all-
        # oversize floor (W6-K: five sections). The scaled floors keep every
        # section HEADER as long as the section's real content is not itself
        # over its floor (this fixture's commits/snapshot are small), and
        # the whole-stream backstop stays idle; with every section oversize
        # the backstop would cut inside the later sections instead.
        for header in ("## Current Task State", "## This Session's Task State",
                       "## Active Plan", "## Recent Commits",
                       "## Pre-Compaction Snapshot"):
            assert header in out, (impl, header)
        assert f"output cut at {cap} of" not in out, (impl, cap)
        return
    for header in ("## Current Task State", "## This Session's Task State",
                   "## Active Plan", "## Recent Commits",
                   "## Pre-Compaction Snapshot"):
        assert header in out, (impl, header)
    # the scaled budgets FIT: the whole-stream backstop must stay idle
    # (without scaling the unfloored table sums past this cap and the
    # backstop cuts the stream)
    assert f"output cut at {cap} of" not in out, (impl, cap)


def _hook_from_dir(impl: str, hook_dir: Path, project: Path,
                   payload: str, **extra: str) -> tuple[str, str]:
    """Run the reinject hook from a COPIED hook dir (so its _lib table can
    be edited) and return (stdout, stderr)."""
    argv = (["bash", str(hook_dir / "compact-context-reinject.sh")]
            if impl == "sh" else
            [PWSH, *PWSH_BASE_FLAGS, "-NonInteractive", "-File",
             str(hook_dir / "compact-context-reinject.ps1")])
    res = subprocess.run(argv, input=payload, capture_output=True, text=True,
                         timeout=120, env=_env(project, **extra),
                         cwd=str(project))
    assert res.returncode == 0, res.stderr
    return res.stdout, res.stderr


@pytest.mark.parametrize("impl", _SHELLS)
def test_zero_budget_row_is_rejected_identically(impl, tmp_path):
    """F3 (LOW): a table row of 0 is REJECTED at parse (one stderr line) in
    BOTH siblings and its section runs uncapped — the semantics the table
    documents. Before the fix the .sh treated 0 as a zero cap (marker-only
    output) while the .ps1 treated it as uncapped."""
    hook_dir = tmp_path / "hooks"
    shutil.copytree(HOOKS / "_lib", hook_dir / "_lib")
    shutil.copy(HOOKS / ("compact-context-reinject.sh" if impl == "sh"
                         else "compact-context-reinject.ps1"), hook_dir)
    table = hook_dir / "_lib" / "reinject-budgets.txt"
    table.write_text(table.read_text(encoding="utf-8").replace(
        "\nplan 1200\n", "\nplan 0\n"), encoding="utf-8")
    proj = _oversize_project(tmp_path)
    out, err = _hook_from_dir(impl, hook_dir, proj,
                              json.dumps({"session_id": "s1"}))
    assert "non-positive budget row 'plan 0'" in err, (impl, err)
    assert "rows must be positive integers" in err, impl
    # the plan section runs UNCAPPED: its full (line-capped) content is
    # present and carries no cut marker of its own
    plan_section = out.split("## Active Plan", 1)[1].split("## Recent Commits", 1)[0]
    assert MARKER not in plan_section, (impl, "a rejected row must not cap")
    assert plan_section.rstrip().endswith(
        "plan step line padded out past sixty characters wide"), impl


@pytest.mark.skipif(not HAVE_PWSH, reason="pwsh not installed")
def test_sh_ps1_byte_parity_on_a_fixed_oversize_input(tmp_path):
    """F4 (LOW): the two siblings' output is BYTE-IDENTICAL for the same
    fixture (all sections oversize, pure ASCII so the .sh character counts
    and the .ps1 UTF-16 unit counts agree), normalising CRLF only."""
    proj_sh = _oversize_project(tmp_path / "sh")
    proj_ps = _oversize_project(tmp_path / "ps")
    payload = json.dumps({"session_id": "s1"})
    out_sh = _hook("sh", "compact-context-reinject", proj_sh, payload)
    out_ps = _hook("ps1", "compact-context-reinject", proj_ps, payload)
    a, b = out_sh.replace("\r\n", "\n"), out_ps.replace("\r\n", "\n")
    assert a == b


# ═══════════════════════════════════════════════════════════════════════
# v0.2.102 W6-K — precompact_prune.py removed; snapshot file list rebuilt
# ═══════════════════════════════════════════════════════════════════════


def test_precompact_prune_no_longer_ships():
    """Item 6 (owner-approved removal): the script is gone from the shipped
    tree — the bundle update's orphan pass then deletes the installed copy
    (manifest case b: hash matches prior-shipped, never user-touched)."""
    assert not (REPO / "templates" / "scripts" / "precompact_prune.py").exists()


@pytest.mark.parametrize("impl", _SHELLS)
def test_precompact_save_does_not_invoke_a_prune_script(impl, tmp_path):
    """Behavioural pin (no source scan): a planted canary
    .claude/scripts/precompact_prune.py must NOT run — the hook call was
    removed with the script, and an upgraded install's leftover copy (until
    the orphan pass deletes it) stays inert."""
    proj = _project(tmp_path)
    canary = proj / ".claude" / "scripts" / "precompact_prune.py"
    canary.parent.mkdir(parents=True, exist_ok=True)
    probe = proj / "prune-canary-ran"
    canary.write_text(
        "open(r'%s', 'w').close()\n" % probe.as_posix(), encoding="utf-8")
    _hook(impl, "pre-compact-save", proj,
          json.dumps({"session_id": "s1", "trigger": "manual"}))
    assert not probe.exists(), "pre-compact-save still invokes precompact_prune.py"


def _snapshot_filelist(snapshot: Path) -> "list[str]":
    text = snapshot.read_text(encoding="utf-8")
    section = text.split("## Recently Modified Files", 1)[1]
    lines = section.splitlines()
    # drop the heading's remainder (" (newest first, ...)") on the first line
    if lines and not lines[0].startswith("/"):
        lines = lines[1:]
    return [ln for ln in lines if ln.strip()]


@pytest.mark.parametrize("impl", _SHELLS)
def test_snapshot_filelist_newest_first_capped_at_n(impl, tmp_path):
    """Item 5: newest-first order, capped at VCO_SNAPSHOT_FILELIST_N; no
    boundary exists yet (no marker, no transcript) so every file qualifies
    by age and only N bounds the list."""
    proj = _project(tmp_path)
    # _project() wrote CONTEXT_STATE.md just now — back-date it so only the
    # f*.py files (deterministic mtimes below) populate the list.
    os.utime(proj / ".claude" / "CONTEXT_STATE.md", (1700000000, 1700000000))
    files = []
    for i in range(8):
        f = proj / ("f%d.py" % i)
        f.write_text("x", encoding="utf-8")
        os.utime(f, (1700000000 + i, 1700000000 + i))
        files.append(f)
    _hook(impl, "pre-compact-save", proj,
          json.dumps({"session_id": "s1", "trigger": "manual"}),
          VCO_SNAPSHOT_FILELIST_N="5")
    listed = _snapshot_filelist(proj / ".claude" / "context" / "pre-compact-snapshot.md")
    assert len(listed) == 5, (impl, listed)
    names = [Path(ln).name for ln in listed]
    assert names == ["f7.py", "f6.py", "f5.py", "f4.py", "f3.py"], (impl, names)


@pytest.mark.parametrize("impl", _SHELLS)
def test_snapshot_filelist_boundary_is_the_last_compact(impl, tmp_path):
    """Item 5: after a first compaction wrote the marker, the SECOND run
    lists only files modified since that marker."""
    proj = _project(tmp_path)
    old = proj / "old.py"
    old.write_text("x", encoding="utf-8")
    # The marker is epoch SECONDS (truncated): back-date everything that
    # predates the first compaction by a wide margin so the boundary is
    # unambiguous.
    _past = datetime.now(timezone.utc).timestamp() - 3600
    os.utime(old, (_past, _past))
    os.utime(proj / ".claude" / "CONTEXT_STATE.md", (_past, _past))
    _hook(impl, "pre-compact-save", proj,
          json.dumps({"session_id": "s1", "trigger": "manual"}))
    marker = proj / ".claude" / "context" / "last-compact-marker"
    assert marker.exists()
    fresh = proj / "fresh.py"
    fresh.write_text("x", encoding="utf-8")
    # The marker is integer epoch SECONDS: pin fresh.py safely past it so
    # the assertion cannot flake on a same-second boundary.
    _after = float(marker.read_text().strip()) + 10
    os.utime(fresh, (_after, _after))
    _hook(impl, "pre-compact-save", proj,
          json.dumps({"session_id": "s1", "trigger": "manual"}))
    listed = _snapshot_filelist(proj / ".claude" / "context" / "pre-compact-snapshot.md")
    names = [Path(ln).name for ln in listed]
    assert "fresh.py" in names, (impl, names)
    assert "old.py" not in names, (impl, names)


@pytest.mark.parametrize("impl", _SHELLS)
def test_snapshot_filelist_boundary_is_chat_start_without_marker(impl, tmp_path):
    """Item 5: with NO compact marker, the boundary is the chat's start —
    the transcript's first-entry timestamp. Files older than the first
    transcript entry are excluded even on the FIRST compaction."""
    proj = _project(tmp_path)
    older = proj / "older.py"
    older.write_text("x", encoding="utf-8")
    start = datetime.now(timezone.utc) + timedelta(seconds=5)
    os.utime(older, (start.timestamp() - 3600, start.timestamp() - 3600))
    newer = proj / "newer.py"
    newer.write_text("x", encoding="utf-8")
    os.utime(newer, (start.timestamp() + 60, start.timestamp() + 60))
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(
        json.dumps({"type": "user", "timestamp": start.isoformat(),
                    "message": "first"}) + "\n", encoding="utf-8")
    _hook(impl, "pre-compact-save", proj,
          json.dumps({"session_id": "s1", "trigger": "manual",
                      "transcript_path": str(transcript)}))
    names = [Path(ln).name for ln in _snapshot_filelist(
        proj / ".claude" / "context" / "pre-compact-snapshot.md")]
    assert "newer.py" in names, (impl, names)
    assert "older.py" not in names, (impl, names)


def test_sh_filelist_says_so_when_no_python_resolves(tmp_path):
    """W6-K review F3 (LOW): a python-less machine must get an EXPLICIT
    notice — in the snapshot section AND on stderr — not a silently empty
    section under a heading that promised a file list."""
    proj = _project(tmp_path)
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    # A PATH with everything the hook itself needs but NO python3/python/py;
    # VCO_FIND_PYTHON_PATH_ONLY=1 keeps the venv ladder out of the decision.
    for name in ("bash", "dirname", "git", "date", "mkdir", "cat", "touch",
                 "head"):
        src = shutil.which(name)
        assert src, name
        os.symlink(src, stub_bin / name)
    env = _env(proj, VCO_FIND_PYTHON_PATH_ONLY="1", PATH=str(stub_bin),
               VCT_VENV=str(tmp_path / "none"), HOME=str(tmp_path),
               VCT_STATE_DIR=str(tmp_path / "vct"))
    env.pop("VCT_ORCHESTRATOR_ROOT", None)
    res = subprocess.run(
        ["bash", str(HOOKS / "pre-compact-save.sh")],
        input=json.dumps({"session_id": "s1", "trigger": "manual"}),
        capture_output=True, text=True, timeout=120, env=env,
        cwd=str(proj))
    assert res.returncode == 0, res.stderr
    snap = proj / ".claude" / "context" / "pre-compact-snapshot.md"
    text = snap.read_text(encoding="utf-8")
    assert "(file list unavailable" in text, text
    assert "no Python interpreter resolved" in res.stderr, res.stderr
