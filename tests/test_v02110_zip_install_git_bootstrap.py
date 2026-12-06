# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.110 — a release-archive install becomes a git checkout.

The published zip is a ``git archive`` tree with no ``.git``; the launcher's
update check gates its whole remote probe on ``p.join(".git").exists()``
(``launcher/src-tauri/src/commands/installer.rs::check_for_updates`` /
``update_run::tree_refusal``), so such an install stays NotApplicable forever.
``vco_lib.git_bootstrap.bootstrap_git_checkout`` initialises a checkout at the
release tag, and these tests prove — with LOCAL temporary repositories only,
never the network — that:

  * the tree gains ``.git``, an ``origin`` remote and the release tag ref;
  * ``HEAD`` is the tag commit on branch ``main`` and the archive's
    deliberate exclusions stay out of the working tree;
  * the launcher's update probe (the exact git commands it runs: branch
    resolve + ``rev-list HEAD..<upstream>/<branch>`` + a fast-forward pull)
    now sees an applicable update and applies it;
  * an unreachable upstream falls back to a local snapshot commit instead of
    breaking the install;
  * an existing git clone is left untouched.

The Rust selector is not mirrored here as code: the test asserts the two
shell facts that selector reads — ``.git`` exists and the fetch/branch/
rev-list chain succeeds — which is what makes it "applicable".
"""
from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
import tarfile
import tempfile
import types
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_PY = REPO_ROOT / "install.py"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from vco_lib import git_bootstrap  # noqa: E402

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None, reason="git is required for these tests"
)

TAG = "v0.2.109"


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr}"
        )
    return proc


def _git_out(cwd: Path, *args: str) -> str:
    return _git(cwd, *args).stdout.strip()


def _build_upstream(root: Path) -> tuple[Path, str, str]:
    """A local repo with ``v0.2.109`` at c1 and two later commits on main.

    Returns (repo, tag_commit, main_commit). No network: ``file``-path remote.
    """
    src = root / "upstream"
    src.mkdir()
    _git(src, "init", "-q")
    _git(src, "config", "user.email", "t@example.invalid")
    _git(src, "config", "user.name", "t")

    # Every sparse-excluded root gets a tracked file, so the checkout test
    # can prove they are tracked-but-not-materialised rather than simply
    # absent from the fixture.
    excluded_roots = git_bootstrap.sparse_exclude_roots()
    files = {
        "install.py": "# install\n",
        "f.txt": "TAG\n",
        "vct-module.json": '{"version": "0.2.109"}\n',
        "keep/only-at-tag.txt": "kept\n",
    }
    for rel in excluded_roots:
        files[f"{rel}/fixture.txt"] = "excluded\n"
    for rel, content in files.items():
        p = src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    _git(src, "add", "-A")
    _git(src, "commit", "-qm", "c1")
    _git(src, "tag", TAG)
    tag_commit = _git_out(src, "rev-parse", f"{TAG}^{{commit}}")

    (src / "f.txt").write_text("MAIN1\n")
    _git(src, "commit", "-qam", "c2")
    (src / "f.txt").write_text("MAIN2\n")
    _git(src, "commit", "-qam", "c3")
    _git(src, "branch", "-M", "main")
    main_commit = _git_out(src, "rev-parse", "HEAD")
    return src, tag_commit, main_commit


def _extract_archive(upstream: Path, dest: Path) -> None:
    """Mirror the release zip: the tag tree minus the staging exclusions."""
    dest.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(suffix=".tar") as tf:
        _git(upstream, "archive", "--format=tar", "-o", tf.name, TAG)
        with tarfile.open(tf.name) as tar:
            try:
                tar.extractall(dest, filter="data")  # type: ignore[call-arg]
            except TypeError:  # Python < 3.12 has no filter argument
                tar.extractall(dest)
    for rel in git_bootstrap.sparse_exclude_roots():
        shutil.rmtree(dest / rel, ignore_errors=True)


@pytest.fixture()
def upstream(tmp_path: Path) -> tuple[Path, str, str]:
    return _build_upstream(tmp_path)


def _archive_tree(tmp_path: Path, upstream: Path, name: str = "inst") -> Path:
    dest = tmp_path / name
    _extract_archive(upstream, dest)
    assert not (dest / ".git").exists()
    return dest


# ---------------------------------------------------------------------------
# The install step: zip tree -> git checkout at the release tag
# ---------------------------------------------------------------------------


class TestBootstrapGitCheckout:
    def test_zip_tree_becomes_a_git_checkout_at_the_release_tag(
        self, tmp_path: Path, upstream: tuple[Path, str, str]
    ) -> None:
        src, tag_commit, _main = upstream
        inst = _archive_tree(tmp_path, src)
        original_install_py = (inst / "install.py").read_text()

        result = git_bootstrap.bootstrap_git_checkout(
            inst, repo_url=str(src), tag=TAG
        )

        assert result.status == git_bootstrap.STATUS_READY, result.detail
        assert result.tag == TAG
        assert result.commit == tag_commit

        # .git + origin remote + tag ref — the three things the launcher
        # needs to stop reporting NotApplicable.
        assert (inst / ".git").exists()
        assert _git_out(inst, "remote", "get-url", "origin") == str(src)
        assert _git_out(inst, "rev-parse", f"{TAG}^{{commit}}") == tag_commit

        # HEAD is the tag commit, on branch main (so the update probe
        # compares against <upstream>/main, which exists).
        assert _git_out(inst, "rev-parse", "--abbrev-ref", "HEAD") == "main"
        assert _git_out(inst, "rev-parse", "HEAD") == tag_commit

        # The archive's exclusions are tracked but NOT in the working tree,
        # exactly like the zip. The current target's files are untouched.
        for rel in git_bootstrap.sparse_exclude_roots():
            assert not (inst / rel).exists(), f"{rel} should stay excluded"
            assert _git(inst, "ls-files", "--", rel).stdout.strip(), (
                f"{rel} should be tracked in the index (so it is excluded, "
                f"not missing)"
            )
        assert (inst / "install.py").read_text() == original_install_py
        # A clean status: nothing in the checkout set diverges from the tag.
        assert _git_out(inst, "status", "--porcelain") == ""

    def test_launcher_update_probe_sees_an_applicable_update_and_applies_it(
        self, tmp_path: Path, upstream: tuple[Path, str, str]
    ) -> None:
        src, tag_commit, main_commit = upstream
        inst = _archive_tree(tmp_path, src)
        git_bootstrap.bootstrap_git_checkout(inst, repo_url=str(src), tag=TAG)

        # What installer.rs::check_for_updates does once `.git` exists: the
        # launcher pins its own vco_upstream remote; we add it here too.
        assert (inst / ".git").exists()  # update_run::tree_refusal gate
        _git(inst, "remote", "add", "vco_upstream", str(src))
        _git(inst, "fetch", "vco_upstream", "main")

        branch = _git_out(inst, "rev-parse", "--abbrev-ref", "HEAD")
        assert branch == "main"
        assert (
            _git_out(inst, "rev-parse", "--verify", f"vco_upstream/{branch}")
            == main_commit
        )
        # remote_ahead: both commits after the tag are counted.
        count = int(
            _git_out(inst, "rev-list", "--count", f"HEAD..vco_upstream/{branch}")
        )
        assert count == 2
        assert _git_out(inst, "merge-base", "HEAD", f"vco_upstream/{branch}") == tag_commit

        # pull_to_upstream's ff path applies cleanly and advances the tree.
        _git(inst, "merge", "--ff-only", f"vco_upstream/{branch}")
        assert _git_out(inst, "rev-parse", "HEAD") == main_commit
        assert (inst / "f.txt").read_text() == "MAIN2\n"
        # The sparse exclusions were NOT materialised by the update.
        for rel in git_bootstrap.sparse_exclude_roots():
            assert not (inst / rel).exists()
        assert _git_out(inst, "status", "--porcelain") == ""

    def test_unreachable_upstream_falls_back_to_a_snapshot_without_failing(
        self, tmp_path: Path
    ) -> None:
        inst = tmp_path / "inst"
        inst.mkdir()
        (inst / "install.py").write_text("# install\n")
        (inst / "vct-module.json").write_text('{"version": "0.2.109"}\n')
        assert not (inst / ".git").exists()

        missing = tmp_path / "no-such-remote"
        result = git_bootstrap.bootstrap_git_checkout(
            inst, repo_url=str(missing), tag=TAG
        )

        assert result.status == git_bootstrap.STATUS_SNAPSHOT, result.detail
        # A valid checkout still exists so the launcher's update surfaces
        # have a HEAD to converge from (ResetHard rescue), not an unborn repo.
        assert (inst / ".git").exists()
        assert _git_out(inst, "remote", "get-url", "origin") == str(missing)
        assert _git_out(inst, "rev-parse", "--abbrev-ref", "HEAD") == "main"
        assert _git_out(inst, "rev-parse", "HEAD")
        assert _git_out(inst, "config", "vco.bootstrapTag") == TAG
        # The snapshot commit captured the tree (gitignored files aside).
        assert (inst / "install.py").read_text() == "# install\n"

    def test_existing_git_clone_is_left_untouched(self, tmp_path: Path) -> None:
        root = tmp_path / "clone"
        root.mkdir()
        (root / "f.txt").write_text("x\n")
        _git(root, "init", "-q")
        _git(root, "config", "user.email", "t@example.invalid")
        _git(root, "config", "user.name", "t")
        _git(root, "add", "-A")
        _git(root, "commit", "-qm", "c1")
        head_before = _git_out(root, "rev-parse", "HEAD")

        result = git_bootstrap.bootstrap_git_checkout(
            root, repo_url="https://example.invalid/x.git", tag="v9.9.9"
        )

        assert result.status == git_bootstrap.STATUS_ALREADY_GIT
        assert _git_out(root, "rev-parse", "HEAD") == head_before
        # No origin was added to a pre-existing clone.
        assert _git(root, "remote", "get-url", "origin", check=False).returncode != 0

    def test_git_missing_is_a_graceful_no_op(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "inst"
        root.mkdir()
        (root / "install.py").write_text("# install\n")
        monkeypatch.setattr(git_bootstrap.shutil, "which", lambda _name: None)

        result = git_bootstrap.bootstrap_git_checkout(
            root, repo_url="https://example.invalid/x.git", tag=TAG
        )

        assert result.status == git_bootstrap.STATUS_GIT_MISSING
        assert not (root / ".git").exists()


# ---------------------------------------------------------------------------
# install.py wiring: the step main() actually runs
# ---------------------------------------------------------------------------


def _load_install_py() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("install_py_zip_git", INSTALL_PY)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["install_py_zip_git"] = module
    spec.loader.exec_module(module)
    return module


class TestInstallStepWiring:
    def test_install_step_converts_a_zip_tree(
        self, tmp_path: Path, upstream: tuple[Path, str, str]
    ) -> None:
        src, tag_commit, _main = upstream
        inst = _archive_tree(tmp_path, src)
        install_py = _load_install_py()

        result = install_py._install_git_checkout_step(
            inst, repo_url=str(src), tag=TAG
        )

        assert result.status == git_bootstrap.STATUS_READY, result.detail
        assert (inst / ".git").exists()
        assert _git_out(inst, "rev-parse", "HEAD") == tag_commit
        assert _git_out(inst, "remote", "get-url", "origin") == str(src)
        assert _git_out(inst, "rev-parse", f"{TAG}^{{commit}}") == tag_commit