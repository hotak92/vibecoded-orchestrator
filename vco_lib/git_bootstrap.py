# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Turn a release-archive install into a git checkout (v0.2.110).

The published release assets are a ``git archive`` of the tag plus the
prebuilt launcher binaries (``scripts/stage-release-archive.sh``) — a tree
with NO ``.git``. An install performed from that archive therefore has no
git history, and the launcher's update surfaces report ``NotApplicable``
(``installer.rs::check_for_updates`` gates the whole remote check on
``p.join(".git").exists()``), so the install can never be updated in place.

This module closes that gap at INSTALL time: when the tree is not already a
git checkout, it initialises one pointed at the public upstream and at the
release tag the archive was built from, so from then on the ordinary
launcher git update path works. It is deliberately additive and soft-fail:

* a real ``git clone`` install already has ``.git`` and is left untouched
  (``already_git``);
* a host without git is left untouched (``git_missing``) — the launcher then
  keeps reporting NotApplicable, exactly as before;
* if the tag cannot be fetched (no network, tag not published yet) the
  standard-fail posture is a local snapshot commit (``snapshot``) so the
  checkout still has a valid HEAD; the next launcher update can converge via
  its ResetHard rescue. The install itself NEVER fails because of this step.
* if the fetched tag's tracked tree does not match the archive on disk (a QA
  build cut from a commit that merely shares the released version number), the
  checkout falls back to the same snapshot rather than silently relabelling a
  different tree as the tag — otherwise the dist-repair leg would replace the
  archive's freshly built binaries with the tag's committed ones.

Worktree safety (important): the tree the archive delivered is authoritative
for the installed files, so this module never writes the working tree. It
moves HEAD/index to the fetched release commit with ``update-ref`` +
``read-tree`` and relies on a sparse-checkout pattern to keep the archive's
deliberate exclusions (``tests/``, ``.github/``, the other targets' dist and
lean-ctx binaries) out of the index's checkout set on future updates — the
same exclusions ``stage-release-archive.sh`` applies. The exclusion set is
derived from WHAT IS ON DISK, not from the host OS: a dist root the archive
shipped (present on disk) is never excluded, so the first update cannot
delete the shipped launcher binaries on a host outside the three targets.
The exclusions themselves come from ``stage-release-archive.sh``'s
``ALL_TARGETS`` list; :func:`staging_excluded_roots` mirrors it and a parity
test reads the script to prove the mirror has not drifted.

Shared helpers, not copies: git runs through :func:`vco_lib.git_meta.run_git`
(one home, the v0.2.92 WP-G runner); there is no second git runner here.

Fetch cost (M2): at bootstrap the ``vco_upstream`` remote is created with an
explicit main-only refspec (``git remote add -t main``), so the launcher's
Quick ``git fetch vco_upstream`` pulls only ``main`` instead of walking the
full ancestry of every other branch (which, on a repo shallow at the tag,
meant a multi-gigabyte background download on the first check).
``ensure_upstream_remote`` in ``self_update.rs`` only compares the URL and
leaves this refspec alone. RESIDUAL: the Tags policy fetch
(``+refs/tags/*:refs/tags/*`` in ``upstream_fetch.rs``) is not covered by a
branch refspec and still fetches every tag; that cost remains.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from vco_lib import git_meta
from vco_lib.console_text import subprocess_text_kwargs as _text_kwargs

#: Canonical public AGPL upstream. Mirrors the launcher's
#: ``self_update::VCO_UPSTREAM_URL`` (one URL, two languages); the launcher
#: pins its own ``vco_upstream`` remote from that constant at update time.
DEFAULT_REPO_URL = "https://github.com/hotak92/vibecoded-orchestrator.git"

#: Env override for the remote URL, same name the launcher reads
#: (``self_update::VCO_UPSTREAM_URL_ENV``). Lets an enterprise mirror or a
#: test point the install-time fetch elsewhere.
ENV_REPO_URL = "VCO_UPSTREAM_URL"

#: Env override for the release tag (``v<version>`` by default).
ENV_RELEASE_TAG = "VCO_INSTALL_RELEASE_TAG"

#: Kill switch: set to a truthy value to skip the whole step.
ENV_SKIP = "VCO_SKIP_GIT_BOOTSTRAP"

#: The targets the release ships, in stage-release-archive.sh order (macos-x64
#: is best effort, v0.2.113: never committed to git, so only a zip has it).
CANONICAL_TARGETS = ("linux-x64", "windows-x64", "macos-arm64", "macos-x64")

#: Roots the archive always drops from the tracked tree (see the staging
#: script's EXCLUDES). Kept out of the checkout set so an update never
#: restores them.
ALWAYS_EXCLUDED = ("tests", ".github")

STATUS_ALREADY_GIT = "already_git"
STATUS_GIT_MISSING = "git_missing"
STATUS_SKIPPED = "skipped"
STATUS_INIT_FAILED = "init_failed"
STATUS_READY = "ready"
STATUS_SNAPSHOT = "snapshot"

#: A stalled transfer must end the attempt promptly (same rule the launcher's
#: serialized fetch applies): abort when git moves < 1000 B/s for 60 s. This
#: is per-second, not a total cap, so a slow-but-steady link still completes;
#: the subprocess timeout below is the outer bound.
_FETCH_GIT_CONFIG = (
    "-c", "http.lowSpeedLimit=1000",
    "-c", "http.lowSpeedTime=60",
)

#: Never block an unattended install on a credential prompt: the upstream is
#: public, and an interactive prompt here would hang the install. Passed to
#: :func:`vco_lib.git_meta.run_git` for the fetch (the only network leg).
_NO_PROMPT_ENV = {"GIT_TERMINAL_PROMPT": "0"}


@dataclass(frozen=True)
class GitBootstrapResult:
    """Outcome of :func:`bootstrap_git_checkout`.

    ``status`` is one of the ``STATUS_*`` constants. ``tag`` / ``commit`` /
    ``remote_url`` are populated once a checkout exists; ``detail`` carries a
    human-readable reason for the non-``ready`` outcomes (stderr tail, the
    skip switch, a tree/tag mismatch, ...).
    """

    status: str
    tag: Optional[str] = None
    commit: Optional[str] = None
    remote_url: Optional[str] = None
    detail: str = ""


def release_tag_for(root: Path) -> Optional[str]:
    """The release tag the archive was built from: ``v<vct-module version>``.

    Returns ``None`` when ``vct-module.json`` is absent or carries no
    version. An explicit ``VCO_INSTALL_RELEASE_TAG`` (=``v0.2.109``) wins;
    callers that already know the tag should pass it to
    :func:`bootstrap_git_checkout` instead.
    """
    override = (os.environ.get(ENV_RELEASE_TAG) or "").strip()
    if override:
        return override
    try:
        data = json.loads((root / "vct-module.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    version = data.get("version") if isinstance(data, dict) else None
    if not isinstance(version, str) or not version.strip():
        return None
    return f"v{version.strip()}"


def staging_excluded_roots(target: str) -> list[str]:
    """Exactly the roots ``stage-release-archive.sh`` drops for ``target``.

    Mirrors the script's ``EXCLUDES``: ``tests`` + ``.github`` always, plus
    ``launcher/dist/<t>/`` and ``vendor/lean-ctx/<t>/`` for every canonical
    target OTHER than ``target``. This is the list of what the zip does NOT
    contain, so tests/builders can recreate a faithful archive with it.
    """
    roots: list[str] = list(ALWAYS_EXCLUDED)
    for t in CANONICAL_TARGETS:
        if t != target:
            roots.append(f"launcher/dist/{t}")
            roots.append(f"vendor/lean-ctx/{t}")
    return roots


def sparse_exclude_roots(root: Path) -> list[str]:
    """Repo-relative directories the checkout set must NOT contain.

    Derived from the TREE, not the host OS (v0.2.110 fix M1): a candidate
    root is excluded only when it is ABSENT on disk. The archive drops
    ``tests/``, ``.github/`` and the other targets' dist/lean-ctx roots, so
    those are absent and get excluded; the current target's dist root (and
    any vendored binary it shipped) is PRESENT and is deliberately left in
    the checkout set, so the first update keeps it. Emitting a sparse pattern
    for a present root is what deleted the shipped launcher binaries on hosts
    outside the three targets — a sparse re-checkout removes paths matched by
    the exclusion, so a present root must never match one.
    """
    candidates: list[str] = list(ALWAYS_EXCLUDED)
    for t in CANONICAL_TARGETS:
        candidates.append(f"launcher/dist/{t}")
        candidates.append(f"vendor/lean-ctx/{t}")
    return [rel for rel in candidates if not (root / rel).exists()]


def _sparse_patterns(roots: list[str]) -> list[str]:
    """gitignore-style sparse patterns: include everything, drop ``roots``."""
    patterns = ["/*"]
    patterns.extend(f"!/{r.rstrip('/')}/" for r in roots)
    return patterns


def _git_ok(
    root: Path, *args: str, timeout: float
) -> tuple[bool, str, str]:
    """Run git via the one runner; return (ok, stdout, stderr). Never raises.

    ``rc is None`` (git could not run / timed out) maps to ``ok=False`` with
    the runner's own error string as stderr.
    """
    rc, out, err = git_meta.run_git(
        root, list(args), timeout=int(timeout), env=_NO_PROMPT_ENV
    )
    if rc is None:
        return (False, "", err)
    return (rc == 0, out, err)


def _skip_worktree(root: Path, roots: list[str], timeout: float) -> None:
    """Mark the excluded index paths skip-worktree WITHOUT touching the tree.

    ``read-tree`` populates the index straight from the commit and does not
    apply the sparse bit the way a checkout would, so without this the
    excluded paths would show as deleted in ``git status`` and could force
    the update pipeline's divergence modal. Best-effort: a failure only
    costs a dirty status, never a broken checkout.

    This is the one place a raw ``subprocess`` is used rather than
    :func:`git_meta.run_git`: it feeds a NUL-joined path list on stdin, which
    the argv-only runner cannot express. It is not a duplicated runner — it
    runs a single fixed command.
    """
    ok, out, _ = _git_ok(root, "ls-files", "-z", "--", *roots, timeout=timeout)
    if not ok or not out:
        return
    paths = [p for p in out.split("\0") if p]
    if not paths:
        return
    try:
        subprocess.run(
            ["git", "update-index", "--skip-worktree", "-z", "--stdin"],
            cwd=str(root),
            input="\0".join(paths) + "\0",
            capture_output=True,
            **_text_kwargs(),
            timeout=timeout,
            env={**os.environ, **_NO_PROMPT_ENV},
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


def _configure_sparse(root: Path, roots: list[str], timeout: float) -> None:
    """Best-effort sparse-checkout config so future updates honour ``roots``."""
    _git_ok(root, "sparse-checkout", "init", "--no-cone", timeout=timeout)
    _git_ok(
        root, "sparse-checkout", "set", "--no-cone", *_sparse_patterns(roots),
        timeout=timeout,
    )


def _set_origin(root: Path, repo_url: str, timeout: float) -> bool:
    ok, current, _ = _git_ok(root, "remote", "get-url", "origin", timeout=timeout)
    if ok and current == repo_url:
        return True
    if ok:
        ok, _, _ = _git_ok(root, "remote", "set-url", "origin", repo_url, timeout=timeout)
        return ok
    ok, _, _ = _git_ok(root, "remote", "add", "origin", repo_url, timeout=timeout)
    return ok


def _set_main_only_upstream(root: Path, repo_url: str, timeout: float) -> None:
    """Create ``vco_upstream`` with a main-only fetch refspec (M2 mitigation).

    The launcher's Quick check fetches ``vco_upstream`` with its default
    refspec. A plain ``git remote add`` gives the all-branches refspec
    (``+refs/heads/*:refs/remotes/vco_upstream/*``), which — from a repo
    shallow at the tag — makes git send the full ancestry of every other
    branch. ``-t main`` limits the refspec to ``main``, so the first check
    pulls only what it compares against. ``ensure_upstream_remote`` (Rust)
    only checks the URL and leaves this refspec in place. Best-effort: a
    failure leaves the launcher to create the remote as before.
    """
    ok, current, _ = _git_ok(root, "remote", "get-url", "vco_upstream", timeout=timeout)
    if ok:
        if current != repo_url:
            _git_ok(root, "remote", "set-url", "vco_upstream", repo_url, timeout=timeout)
        return
    _git_ok(root, "remote", "add", "-t", "main", "vco_upstream", repo_url, timeout=timeout)


def _tracked_divergences(root: Path, timeout: float) -> list[str]:
    """Repo-relative TRACKED paths whose working-tree bytes differ from the tag.

    Compared with ``git status --porcelain --untracked-files=no`` (untracked
    archive additions such as ``vct-cli`` / ``vct-config.toml`` are ignored;
    skip-worktree'd excluded paths are not reported). Read through the RAW
    byte runner: porcelain lines are ``XY<space>path`` where a leading space
    is part of the status code, and :func:`git_meta.run_git`'s whole-blob
    ``.strip()`` would shear it off. On a git failure the caller must treat
    the result as "cannot confirm" (a divergence), never as "clean".
    """
    rc, out_bytes, err_bytes = git_meta.run_git_binary(
        root, ["status", "--porcelain", "--untracked-files=no"], timeout=int(timeout)
    )
    if rc is None or rc != 0:
        reason = (err_bytes or b"").decode("utf-8", errors="replace").strip()
        return [f"<git status failed: {reason or 'could not run'}>"]
    paths: list[str] = []
    for line in out_bytes.decode("utf-8", errors="replace").splitlines():
        if len(line) < 4:
            continue
        code, path = line[:2], line[3:].strip()
        if code == "??":
            continue
        if " -> " in path:  # rename: the live path is the RHS
            path = path.split(" -> ", 1)[1]
        if path.startswith('"') and path.endswith('"') and len(path) >= 2:
            path = path[1:-1]
        if path:
            paths.append(path)
    return paths


def _is_persisted_metadata(rel: str) -> bool:
    """True for the per-dir ``metadata.json`` the zip legitimately ships stale.

    ``stage-release-archive.sh`` overlays the pre-refresh
    ``launcher/dist/<target>/metadata.json`` over the tag's committed copy;
    the dist-repair leg rewrites it from HEAD on the first install run. That
    one file is expected to differ from the tag and is NOT evidence the
    archive is a different commit.
    """
    return rel.startswith("launcher/dist/") and rel.endswith("/metadata.json")


def _fetch_tag(root: Path, tag: str, timeout: float) -> Optional[str]:
    """Fetch ``refs/tags/<tag>``; return the commit it points at, or None.

    Tries a depth-1 fetch first (small), then a plain fetch (a server that
    refuses shallow tag fetches still works). The local tag ref is created in
    both cases, which is what the launcher's tag listing reads.
    """
    refspec = f"refs/tags/{tag}:refs/tags/{tag}"
    for with_depth in (True, False):
        args = list(_FETCH_GIT_CONFIG) + ["fetch"]
        if with_depth:
            args += ["--depth", "1"]
        args += ["origin", refspec]
        ok, _, _ = _git_ok(root, *args, timeout=timeout)
        if not ok:
            continue
        ok, commit, _ = _git_ok(root, "rev-parse", f"refs/tags/{tag}^{{commit}}", timeout=timeout)
        if ok and commit:
            return commit
    return None


def _snapshot_commit(root: Path, timeout: float) -> Optional[str]:
    """Offline fallback: commit the current tree so HEAD is valid.

    The upstream history is unavailable (no network / tag not published) or
    the archive is not the tag, but an unborn HEAD would make the launcher's
    update path useless rather than merely diverged. A local snapshot commit
    at least gives the update surfaces a real HEAD to fast-forward/merge/reset
    against.

    The commit is made hermetic against the user's global git config: an
    explicit ``commit.gpgsign=false`` and ``--no-verify`` so a global
    ``commit.gpgsign=true`` with a failing signer (or a global
    ``core.hooksPath`` hook) cannot leave HEAD unborn — the same posture the
    launcher's own synthetic commit takes
    (``git_user_editable_merge.rs::take-upstream``). A repo with no user
    identity also gets one supplied, so the commit never depends on the
    machine's ``user.*`` config.
    """
    _git_ok(root, "checkout", "-B", "main", timeout=timeout)
    _git_ok(root, "add", "-A", timeout=timeout)
    identity = [
        "-c", "user.name=VCO Installer",
        "-c", "user.email=installer@vco.local",
        "-c", "commit.gpgsign=false",
    ]
    ok, _, _ = _git_ok(
        root, *identity, "commit", "--no-verify", "-q", "-m",
        "VCO install snapshot (release archive; upstream history unavailable)",
        timeout=timeout,
    )
    if not ok:
        return None
    ok, commit, _ = _git_ok(root, "rev-parse", "HEAD", timeout=timeout)
    return commit if ok and commit else None


def bootstrap_git_checkout(
    root: Path,
    *,
    repo_url: Optional[str] = None,
    tag: Optional[str] = None,
    timeout: float = 600.0,
) -> GitBootstrapResult:
    """Make ``root`` a git checkout of the public upstream at ``tag``.

    Parameters are explicit so tests can drive a local ``file://``-style
    remote; production passes none and resolves from the environment.

    Returns a :class:`GitBootstrapResult`. Never raises: every failure is a
    status the installer logs and moves past.
    """
    root = Path(root)
    if (root / ".git").exists():
        return GitBootstrapResult(STATUS_ALREADY_GIT)

    if (os.environ.get(ENV_SKIP) or "").strip().lower() in ("1", "true", "yes", "on"):
        return GitBootstrapResult(STATUS_SKIPPED, detail=f"{ENV_SKIP} is set")

    if shutil.which("git") is None:
        return GitBootstrapResult(STATUS_GIT_MISSING, detail="git not found on PATH")

    if repo_url is None:
        repo_url = (os.environ.get(ENV_REPO_URL) or "").strip() or DEFAULT_REPO_URL
    if tag is None:
        tag = release_tag_for(root)

    ok, _, err = _git_ok(root, "init", "-q", timeout=timeout)
    if not ok:
        return GitBootstrapResult(STATUS_INIT_FAILED, detail=err)

    if not _set_origin(root, repo_url, timeout):
        # No remote: still a valid (snapshot) repo, but nothing to fetch.
        commit = _snapshot_commit(root, timeout)
        return GitBootstrapResult(
            STATUS_SNAPSHOT, tag=tag, commit=commit, remote_url=None,
            detail="could not configure the origin remote",
        )

    # M2: bound the launcher's first check to main (tags fetch remains).
    _set_main_only_upstream(root, repo_url, timeout)

    roots = sparse_exclude_roots(root)
    _configure_sparse(root, roots, timeout)

    commit: Optional[str] = None
    if tag:
        commit = _fetch_tag(root, tag, timeout)

    if commit:
        _git_ok(root, "update-ref", "refs/heads/main", commit, timeout=timeout)
        _git_ok(root, "symbolic-ref", "HEAD", "refs/heads/main", timeout=timeout)
        ok, _, err = _git_ok(root, "read-tree", commit, timeout=timeout)
        if ok:
            _skip_worktree(root, roots, timeout)
            # M3: adopt the tag only if the archive IS that tag. A QA build cut
            # from another commit sharing the released version number would
            # otherwise get HEAD=v<version> and the dist-repair leg would
            # replace its freshly built binaries with the tag's.
            unexpected = [
                rel for rel in _tracked_divergences(root, timeout)
                if not _is_persisted_metadata(rel)
            ]
            if not unexpected:
                return GitBootstrapResult(
                    STATUS_READY, tag=tag, commit=commit, remote_url=repo_url,
                )
            detail = (
                f"archive does not match tag {tag!r}: tracked files differ "
                f"({', '.join(unexpected[:3])})"
            )
        else:
            detail = f"read-tree failed: {err}"
    else:
        detail = f"could not fetch tag {tag!r}" if tag else "no release tag resolved"

    # Offline / tag-not-published / tree-mismatch fallback: keep the install
    # working with a valid HEAD rather than mislabelling the tree.
    snapshot = _snapshot_commit(root, timeout)
    return GitBootstrapResult(
        STATUS_SNAPSHOT, tag=tag, commit=snapshot, remote_url=repo_url,
        detail=detail,
    )