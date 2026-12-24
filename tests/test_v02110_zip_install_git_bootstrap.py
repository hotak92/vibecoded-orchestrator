# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.110 — a release-archive install becomes a git checkout.

The published zip is a ``git archive`` tree with no ``.git``; the launcher's
update check gates its whole remote probe on ``p.join(".git").exists()``
(``installer.rs::check_for_updates`` / ``update_run::tree_refusal``), so such
an install stays NotApplicable forever.
``vco_lib.git_bootstrap.bootstrap_git_checkout`` initialises a checkout at the
release tag, and these tests prove — with LOCAL temporary repositories only,
never the network — that:

  * the tree gains ``.git``, an ``origin`` remote and the release tag ref;
  * ``HEAD`` is the tag commit on branch ``main`` and the archive's
    deliberate exclusions stay out of the working tree;
  * the launcher's update probe (the exact git commands it runs: branch
    resolve + ``rev-list HEAD..<upstream>/<main>`` + ``pull --ff-only``)
    now sees an applicable update and applies it;
  * the sparse exclusion set is derived from the TREE, so a host outside the
    three shipped targets does not delete the archive's own dist binaries on
    the first update (M1);
  * a tree that is not the tag — ``metadata.json`` aside — falls back to a
    snapshot instead of being mislabelled and having its binaries replaced
    (M3);
  * the snapshot commit is hermetic against a failing global gpg signer
    (M4);
  * an unreachable upstream falls back to a local snapshot commit instead of
    breaking the install;
  * an existing git clone is left untouched;
  * the exclusion set matches ``scripts/stage-release-archive.sh`` and
    ``main()`` actually calls the step below argparse (parity + wiring).

The Rust selector is not mirrored here as code: the test asserts the shell
facts that selector reads — ``.git`` exists and the fetch/branch/rev-list
chain succeeds — which is what makes it "applicable".
"""
from __future__ import annotations

import ast
import importlib.util
import re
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
STAGE_SCRIPT = REPO_ROOT / "scripts" / "stage-release-archive.sh"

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


def _all_candidate_roots() -> list[str]:
    """Every root ``sparse_exclude_roots`` may consider, both categories."""
    roots: list[str] = list(git_bootstrap.ALWAYS_EXCLUDED)
    for t in git_bootstrap.CANONICAL_TARGETS:
        roots.append(f"launcher/dist/{t}")
        roots.append(f"vendor/lean-ctx/{t}")
    return roots


def _build_upstream(root: Path, target: str = "linux-x64") -> tuple[Path, str, str]:
    """A local repo with ``v0.2.109`` at c1 and two later commits on main.

    Returns (repo, tag_commit, main_commit). No network: ``file``-path remote.
    A tracked file exists under EVERY candidate root, so whatever the archive
    stags out is "tracked-but-not-materialised" rather than missing from the
    tag; the shipped target's dist binaries are real so a later update can be
    shown to preserve (or wrongly delete) them.
    """
    src = root / "upstream"
    src.mkdir()
    _git(src, "init", "-q")
    _git(src, "config", "user.email", "t@example.invalid")
    _git(src, "config", "user.name", "t")

    files = {
        "install.py": "# install\n",
        "f.txt": "TAG\n",
        "vct-module.json": '{"version": "0.2.109"}\n',
        "keep/only-at-tag.txt": "kept\n",
    }
    for rel in _all_candidate_roots():
        files[f"{rel}/fixture.txt"] = "excluded\n"
    files[f"launcher/dist/{target}/vct-launcher"] = "tag launcher\n"
    files[f"launcher/dist/{target}/metadata.json"] = '{"version": "0.2.109"}\n'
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


def _safe_extractall(tar: tarfile.TarFile, dest: Path) -> None:
    """Extract a git-archive tarball safely on every supported Python (>=3.11).

    The fixture is a ``git archive`` of a controlled tag (clean relative paths),
    but tar members are never trusted blindly. On 3.12+ (and 3.11.4+, where PEP
    706 was backported) the built-in ``data`` filter strips traversal, links and
    unsafe permissions. On older 3.11 we validate each member's resolved path
    stays under ``dest`` and write regular files through ``extractfile`` (not the
    ``extractall`` sink), skipping links and unsafe names — defence in depth that
    also keeps the tar-extraction path free of an unfiltered ``extractall``.
    """
    try:
        tar.extractall(dest, filter="data")  # type: ignore[call-arg]
        return
    except TypeError:  # Python < 3.11.4 has no filter argument
        pass
    dest_real = dest.resolve()
    for m in tar.getmembers():
        name = m.name.replace("\\", "/")
        if name.startswith("/") or ".." in name.split("/"):
            continue
        target = (dest / m.name).resolve()
        if not target.is_relative_to(dest_real):
            continue
        if m.isdir():
            target.mkdir(parents=True, exist_ok=True)
        elif m.isfile():
            target.parent.mkdir(parents=True, exist_ok=True)
            src = tar.extractfile(m)
            if src is None:
                continue
            with src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)
        # symlinks / hardlinks / special files: skipped (a git-archive fixture
        # of this tree has none; refusing them is the safe default).


def _extract_archive(upstream: Path, dest: Path, target: str = "linux-x64") -> None:
    """Mirror the release zip: the tag tree minus the STAGING exclusions.

    ``staging_excluded_roots`` (not ``sparse_exclude_roots``) is what the
    script removes, so the fixture is built from the script's rule rather
    than from the function under test.
    """
    dest.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:  # git cannot write a file Windows has open
        archive = str(Path(td) / "tree.tar")
        _git(upstream, "archive", "--format=tar", "-o", archive, TAG)
        with tarfile.open(archive) as tar:
            _safe_extractall(tar, dest)
    for rel in git_bootstrap.staging_excluded_roots(target):
        shutil.rmtree(dest / rel, ignore_errors=True)


@pytest.fixture()
def upstream(tmp_path: Path) -> tuple[Path, str, str]:
    return _build_upstream(tmp_path)


def _archive_tree(
    tmp_path: Path, upstream: Path, name: str = "inst", target: str = "linux-x64"
) -> Path:
    dest = tmp_path / name
    _extract_archive(upstream, dest, target)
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
        # exactly like the zip. The shipped target's files stay present.
        for rel in git_bootstrap.staging_excluded_roots("linux-x64"):
            assert not (inst / rel).exists(), f"{rel} should stay excluded"
            assert _git(inst, "ls-files", "--", rel).stdout.strip(), (
                f"{rel} should be tracked in the index (so it is excluded, "
                f"not missing)"
            )
        assert (inst / "launcher/dist/linux-x64/vct-launcher").exists()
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
        # launcher pins ``vco_upstream`` at the public URL. The bootstrap
        # already created it (main-only refspec), so it is present here.
        assert (inst / ".git").exists()  # update_run::tree_refusal gate
        assert _git_out(inst, "remote", "get-url", "vco_upstream") == str(src)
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

        # The launcher's exact fast-forward command: pull --ff-only.
        _git(inst, "pull", "--ff-only", "vco_upstream", branch)
        assert _git_out(inst, "rev-parse", "HEAD") == main_commit
        assert (inst / "f.txt").read_text() == "MAIN2\n"
        # The sparse exclusions were NOT materialised by the update.
        for rel in git_bootstrap.staging_excluded_roots("linux-x64"):
            assert not (inst / rel).exists()
        assert _git_out(inst, "status", "--porcelain") == ""

    def test_host_outside_shipped_targets_keeps_the_present_dist_root(
        self, tmp_path: Path
    ) -> None:
        """M1: a windows-x64 archive (run on a linux host) keeps its binaries.

        The exclusion set is derived from disk, so a dist root the archive
        shipped is never a sparse exclusion — an update must not delete it.
        """
        src, _tag, _main = _build_upstream(tmp_path, target="windows-x64")
        inst = _archive_tree(tmp_path, src, target="windows-x64")
        result = git_bootstrap.bootstrap_git_checkout(inst, repo_url=str(src), tag=TAG)
        assert result.status == git_bootstrap.STATUS_READY, result.detail

        # The present root is NOT excluded (this is the fix; the host here is
        # linux, which would have excluded windows-x64 under the old rule).
        assert "launcher/dist/windows-x64" not in git_bootstrap.sparse_exclude_roots(inst)
        assert (inst / "launcher/dist/windows-x64/vct-launcher").exists()

        # An upstream binary refresh must reach the present root, not delete
        # it. Without the fix the first update rmtree's launcher/dist/windows-x64.
        (src / "launcher/dist/windows-x64/vct-launcher").write_text("NEW LAUNCHER\n")
        _git(src, "commit", "-qam", "refresh windows launcher")
        _git(inst, "pull", "--ff-only", "vco_upstream", "main")

        assert (inst / "launcher/dist/windows-x64").is_dir(), (
            "the first update deleted the shipped dist root"
        )
        assert (
            inst / "launcher/dist/windows-x64/vct-launcher"
        ).read_text() == "NEW LAUNCHER\n"

    def test_a_tree_that_is_not_the_tag_falls_back_to_a_snapshot(
        self, tmp_path: Path, upstream: tuple[Path, str, str]
    ) -> None:
        """M3: a QA build sharing the version number must not be labelled the tag.

        Its freshly built binary differs from the tag's committed one; if the
        bootstrap adopted the tag, the dist-repair leg would replace it.
        """
        src, tag_commit, _main = upstream
        inst = _archive_tree(tmp_path, src)
        (inst / "launcher/dist/linux-x64/vct-launcher").write_text("QA BUILD\n")

        result = git_bootstrap.bootstrap_git_checkout(inst, repo_url=str(src), tag=TAG)

        assert result.status == git_bootstrap.STATUS_SNAPSHOT, result.detail
        assert "does not match" in result.detail
        head = _git_out(inst, "rev-parse", "HEAD")
        assert head != tag_commit, "HEAD must not be the tag for a different tree"
        # The QA binary is preserved (committed into the snapshot).
        assert (
            inst / "launcher/dist/linux-x64/vct-launcher"
        ).read_text() == "QA BUILD\n"
        assert _git_out(inst, "status", "--porcelain") == ""

    def test_stale_metadata_and_archive_additions_still_adopt_the_tag(
        self, tmp_path: Path, upstream: tuple[Path, str, str]
    ) -> None:
        """The real zip ships a stale per-dir metadata.json + generated files.

        The metadata difference is the one tracked divergence tolerated; the
        untracked vct-cli / vct-config.toml the staging script adds are
        ignored (and preserved), so the archive still adopts the tag.
        """
        src, tag_commit, _main = upstream
        inst = _archive_tree(tmp_path, src)
        dist = inst / "launcher" / "dist" / "linux-x64"
        (dist / "metadata.json").write_text('{"version": "0.2.108"}\n')  # stale
        (dist / "vct-cli").write_text("cli\n")  # untracked addition
        (dist / "vct-config.toml").write_text("# cfg\n")  # untracked addition

        result = git_bootstrap.bootstrap_git_checkout(inst, repo_url=str(src), tag=TAG)

        assert result.status == git_bootstrap.STATUS_READY, result.detail
        assert _git_out(inst, "rev-parse", "HEAD") == tag_commit
        # The generated, untracked files are not deleted by the bootstrap.
        assert (dist / "vct-cli").is_file()
        assert (dist / "vct-config.toml").is_file()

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
        # The snapshot commit captured the tree (gitignored files aside).
        assert (inst / "install.py").read_text() == "# install\n"

    def test_snapshot_survives_a_failing_global_gpg_signer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M4: a global ``commit.gpgsign=true`` whose signer fails must not
        leave HEAD unborn. The snapshot commit is made hermetic."""
        inst = tmp_path / "inst"
        inst.mkdir()
        (inst / "install.py").write_text("# install\n")
        (inst / "vct-module.json").write_text('{"version": "0.2.109"}\n')

        home = tmp_path / "home"
        home.mkdir()
        (home / ".gitconfig").write_text(
            "[commit]\n\tgpgsign = true\n[gpg]\n\tprogram = /bin/false\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / ".gitconfig"))

        result = git_bootstrap.bootstrap_git_checkout(
            inst, repo_url=str(tmp_path / "no-such-remote"), tag=TAG
        )

        assert result.status == git_bootstrap.STATUS_SNAPSHOT, result.detail
        # A valid HEAD exists despite the failing signer (would be unborn
        # without `-c commit.gpgsign=false --no-verify`).
        assert result.commit is not None
        assert _git_out(inst, "rev-parse", "HEAD") == result.commit
        assert _git_out(inst, "rev-parse", "--abbrev-ref", "HEAD") == "main"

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
        # No origin / vco_upstream was added to a pre-existing clone.
        assert _git(root, "remote", "get-url", "origin", check=False).returncode != 0
        assert _git(root, "remote", "get-url", "vco_upstream", check=False).returncode != 0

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
# Exclusion parity + tree-derived set
# ---------------------------------------------------------------------------


class TestExclusionSet:
    def test_sparse_exclude_roots_is_tree_derived(self, tmp_path: Path) -> None:
        root = tmp_path / "t"
        (root / "launcher" / "dist" / "windows-x64").mkdir(parents=True)
        (root / "launcher/dist/windows-x64/vct-launcher").write_text("bin")
        roots = git_bootstrap.sparse_exclude_roots(root)
        assert "launcher/dist/windows-x64" not in roots, "a present root must never be excluded"
        assert "launcher/dist/linux-x64" in roots  # absent on disk
        assert "launcher/dist/macos-arm64" in roots
        assert "tests" in roots and ".github" in roots

    def test_exclusions_match_the_staging_script(self) -> None:
        """Parity with ``stage-release-archive.sh`` — read the script, not a copy."""
        text = STAGE_SCRIPT.read_text(encoding="utf-8")
        targets_m = re.search(r"^ALL_TARGETS=\(([^)]*)\)", text, re.MULTILINE)
        assert targets_m is not None, "ALL_TARGETS not found in the staging script"
        script_targets = targets_m.group(1).split()
        assert tuple(script_targets) == git_bootstrap.CANONICAL_TARGETS, (
            "CANONICAL_TARGETS drifted from the staging script's ALL_TARGETS"
        )

        base_m = re.search(r"^EXCLUDES=\(([^)]*)\)", text, re.MULTILINE)
        assert base_m is not None, "EXCLUDES not found in the staging script"
        base = base_m.group(1).split()

        for target in git_bootstrap.CANONICAL_TARGETS:
            expected = list(base)
            for t in script_targets:
                if t != target:
                    expected.append(f"launcher/dist/{t}")
                    expected.append(f"vendor/lean-ctx/{t}")
            assert git_bootstrap.staging_excluded_roots(target) == expected, (
                f"staging_excluded_roots({target!r}) drifted from the script"
            )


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

    def test_main_calls_the_step_below_argparse(self) -> None:
        """Deleting the main() call site (or moving it above argparse) breaks this."""
        tree = ast.parse(INSTALL_PY.read_text(encoding="utf-8"))
        main_fn = next(
            n
            for n in tree.body
            if isinstance(n, ast.FunctionDef) and n.name == "main"
        )
        boot_calls = [
            n
            for n in ast.walk(main_fn)
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Name)
            and n.func.id == "_run_git_checkout_bootstrap_step"
        ]
        assert boot_calls, "main() must call _run_git_checkout_bootstrap_step()"

        parse_args_lines = [
            n.lineno
            for n in ast.walk(main_fn)
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute)
            and n.func.attr == "parse_args"
        ]
        assert parse_args_lines, "main() no longer calls parser.parse_args()"
        assert min(c.lineno for c in boot_calls) > max(parse_args_lines), (
            "the git-bootstrap step must run BELOW argparse (L2): it must not "
            "git-init the tree for --help or a bad argument"
        )