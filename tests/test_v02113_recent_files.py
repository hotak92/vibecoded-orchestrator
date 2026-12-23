"""v0.2.113 (A-078): one listing of recently modified files, which never enters
a directory it does not list (:mod:`vco_lib.recent_files`)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.common.pwsh import PWSH_BASE_FLAGS
from vco_lib import recent_files

REPO = Path(__file__).resolve().parents[1]
HOOKS = REPO / "templates" / "hooks"
PWSH = shutil.which("pwsh")
SHELLS = ["sh", pytest.param("ps1", marks=pytest.mark.skipif(not PWSH, reason="no pwsh"))]
SKIPPED = (".git", ".venv", "node_modules/pkg/deep", "target/debug", "sub/node_modules",
           ".claude/state/scratch/x", ".claude/logs", ".claude/worktrees/agent-1",
           ".claude/backups/b", "app.vco-lanes/fix")


@pytest.fixture
def project(tmp_path: Path) -> Path:
    proj = tmp_path / "proj"
    for rel in (*SKIPPED, "src/state", ".claude/context", "knowledge"):
        (proj / rel).mkdir(parents=True)
        (proj / rel / "f.json").write_text("{}", encoding="utf-8")
    (proj / "notes.txt").write_text("x", encoding="utf-8")
    return proj


def _rel(project: Path, paths: list[str]) -> set[str]:
    return {Path(p).relative_to(project).as_posix() for p in paths}


WANTED = {"src/state/f.json", ".claude/context/f.json", "knowledge/f.json"}


def test_skipped_directories_are_never_opened(project: Path, monkeypatch) -> None:
    opened: list[str] = []
    real = os.scandir
    monkeypatch.setattr(recent_files.os, "scandir",
                        lambda d: (opened.append(str(d)), real(d))[1])
    assert _rel(project, recent_files.recent_files(project, since=None, count=99)) == WANTED
    for rel in SKIPPED:
        assert str(project.joinpath(*rel.split("/"))) not in opened, rel


@pytest.mark.parametrize("impl", SHELLS)
def test_both_hooks_write_the_same_list(project: Path, impl: str) -> None:
    argv = (["bash", str(HOOKS / "pre-compact-save.sh")] if impl == "sh" else
            [str(PWSH), *PWSH_BASE_FLAGS, "-File", str(HOOKS / "pre-compact-save.ps1")])
    env = dict(os.environ, CLAUDE_PROJECT_DIR=str(project), VCT_VENV=sys.prefix)
    env.pop("VCT_DISABLE_HOOKS", None)
    res = subprocess.run(argv, input=json.dumps({"session_id": "s"}), capture_output=True,
                         text=True, encoding="utf-8", timeout=120, env=env, check=True)
    text = (project / ".claude/context/pre-compact-snapshot.md").read_text(encoding="utf-8")
    section = text.split("## Recently Modified Files", 1)[1].splitlines()[1:]
    assert _rel(project, [ln for ln in section if ln.strip()]) == WANTED, res.stderr
