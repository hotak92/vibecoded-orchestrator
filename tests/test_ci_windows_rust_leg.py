# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""CI (v0.2.112): the Windows-native Rust leg, and it is blocking.

``ci.yml :: rust-windows`` runs ``cargo test --lib`` of ``vct-launcher-core``,
``vct-hub`` and (v0.2.113) the launcher crate ``vct-launcher-temp`` on
``windows-latest``. Nothing ran ``cargo test`` on Windows before it, which is
how 20 tests of the first two and 42 of the third were red there while every
CI run was green.

This file pins the four properties that make the leg worth its minutes:

1. it exists, on ``windows-latest``, with the three crates and ``--lib``;
2. it is BLOCKING — no ``continue-on-error`` on the job or any step;
3. it gives the tests the environment the Linux ``rust`` job gives them:
   a checkout venv with ``vco_lib`` installed, named by ``VCT_VENV`` —
   without it the interpreter ladder answers None and every test that
   spawns ``python -m vco_lib.*`` refuses;
4. it does NOT set ``VCT_STATE_DIR``: the ``[env]`` row of
   ``launcher/src-tauri/.cargo/config.toml`` is the test-isolation floor.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CI = REPO_ROOT / ".github" / "workflows" / "ci.yml"

JOB = "rust-windows"
CRATES = ("vct-launcher-core", "vct-hub", "vct-launcher-temp")


def _doc() -> dict:
    import yaml

    return yaml.safe_load(CI.read_text(encoding="utf-8"))


def _job() -> dict:
    return _doc()["jobs"][JOB]


def _run_lines(job: dict) -> list[str]:
    """The `run:` bodies of every step, each as one string."""
    return [step["run"] for step in job["steps"] if "run" in step]


def _normalized_bash(lines: list[str]) -> list[list[str]]:
    """Per step: the pip / python commands with the venv's bin directory
    spelled one way (`.venv/<BIN>/…` → `.venv/<BIN>/…`)."""
    out = []
    for body in lines:
        cmds = [
            re.sub(r"\.venv/(?:bin|Scripts)/", ".venv/<BIN>/", line.strip())
            for line in body.splitlines()
            if line.strip().startswith((".venv/", "python "))
        ]
        if cmds:
            out.append(cmds)
    return out


def test_the_windows_leg_exists_on_windows_latest():
    job = _job()
    assert job["runs-on"] == "windows-latest"
    assert job["name"] == "Rust (cargo test --lib, windows-latest)"
    assert not job.get("continue-on-error"), "the Windows leg must be blocking"
    assert job["defaults"]["run"]["working-directory"] == "launcher/src-tauri"
    assert job["defaults"]["run"]["shell"] == "bash"


def test_the_windows_leg_runs_the_lib_suites_of_the_three_crates():
    job = _job()
    tests = [line for line in _run_lines(job) if "cargo test" in line]
    assert len(tests) == 1, f"expected one cargo test step, got {tests!r}"
    command = " ".join(tests[0].split())
    # --no-fail-fast: one red crate must not hide what the next ones report.
    expected = "cargo test " + " ".join(f"-p {c}" for c in CRATES) + " --lib --no-fail-fast"
    assert command == expected


def test_the_front_end_placeholder_is_written_before_the_tests():
    """Tauri reads ``frontendDist`` (``../build``) when the launcher crate is
    compiled, and this job builds no front end."""
    runs = _run_lines(_job())
    placeholder = [i for i, run in enumerate(runs) if "../build/index.html" in run]
    tests = [i for i, run in enumerate(runs) if "cargo test" in run]
    assert len(placeholder) == 1 and placeholder[0] < tests[0], runs


def test_no_step_of_the_windows_leg_is_allowed_to_fail():
    for index, step in enumerate(_job()["steps"]):
        assert not step.get("continue-on-error"), f"step {index} ({step.get('name') or step.get('uses')})"
        assert step.get("if") != "always()", "a step that runs after a failure hides it"


def test_the_windows_leg_gives_the_tests_the_same_venv_as_the_linux_rust_job():
    linux = _normalized_bash(_run_lines(_doc()["jobs"]["rust"]))
    windows = _normalized_bash(_run_lines(_job()))
    assert len(linux) == 1 and len(windows) == 1, f"one venv step each: {linux!r} / {windows!r}"
    assert windows == linux, (
        "the Windows venv step drifted from the Linux `rust` job's — the two "
        "must install the same thing (requirements.txt, then `-e .`)"
    )
    joined = "\n".join(windows[0])
    for needed in ("python -m venv .venv", "-r requirements.txt", "--no-deps -e .", "import vco_lib"):
        assert needed in joined, f"{needed!r} missing from the venv step"
    cargo = [step for step in _job()["steps"] if "cargo test" in step.get("run", "")]
    assert len(cargo) == 1, "one cargo test step"
    assert cargo[0]["env"]["VCT_VENV"] == "${{ github.workspace }}/.venv"


def test_the_windows_leg_does_not_override_the_state_dir_floor():
    """`VCT_STATE_DIR` set at job or step level would WIN over the config row
    (`force = false`) and hide a broken floor."""
    job = _job()
    assert "VCT_STATE_DIR" not in (job.get("env") or {})
    for step in job["steps"]:
        assert "VCT_STATE_DIR" not in (step.get("env") or {}), step.get("name")


def test_the_config_floor_the_windows_leg_relies_on_is_there():
    config = (REPO_ROOT / "launcher" / "src-tauri" / ".cargo" / "config.toml").read_text(
        encoding="utf-8"
    )
    row = re.search(r'^VCT_STATE_DIR\s*=\s*\{([^}]*)\}$', config, re.M)
    assert row, "the `[env] VCT_STATE_DIR` row of .cargo/config.toml is gone"
    fields = row.group(1)
    assert "force = false" in fields, fields
    assert "relative = true" in fields, fields


def test_the_windows_leg_uses_the_linux_crate_cache():
    caches = [
        step for step in _job()["steps"] if str(step.get("uses", "")).startswith("Swatinem/rust-cache@")
    ]
    assert len(caches) == 1, "one rust-cache step"
    assert caches[0]["with"] == {"workspaces": "launcher/src-tauri"}, caches[0].get("with")
    assert caches[0]["with"] == _next_rust_cache(_doc()["jobs"]["rust"])


def _next_rust_cache(job: dict) -> dict:
    for step in job["steps"]:
        if str(step.get("uses", "")).startswith("Swatinem/rust-cache@"):
            return step["with"]
    raise AssertionError("the Linux rust job lost its rust-cache step")


def test_the_windows_leg_needs_no_linux_only_setup():
    """What the Linux job needs for Tauri (apt packages, the keychain-safe
    bash wrapper) must not be copied here: `--lib` of these crates needs
    none of it, and `sudo apt-get` does not exist on the runner."""
    for step in _job()["steps"]:
        run = step.get("run", "")
        assert "apt-get" not in run
        assert "test-keychain-safe" not in run

