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

Worktree safety (important): the tree the archive delivered is authoritative
for the installed files, so this module never writes the working tree. It
moves HEAD/index to the fetched release commit with ``update-ref`` +
``read-tree`` and relies on a sparse-checkout pattern to keep the archive's
deliberate exclusions (``tests/``, ``.github/``, the other targets' dist and
lean-ctx binaries) out of the index's checkout set on future updates — the
same exclusions ``stage-release-archive.sh`` applies.

Shared helpers, not copies: the OS -> ``launcher/dist/<arch>/`` slot comes
from :func:`vco_lib.hub_ensure.dist_arch_dir`, and the canonical target list
is the one the staging script ships. There is no second OS mapping here.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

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

#: The three targets the release ships, in stage-release-archive.sh order.
CANONICAL_TARGETS = ("linux-x64", "windows-x64", "macos-arm64")

#: Roots the archive drops from the tracked tree (see the staging script's
#: EXCLUDES). Kept out of the checkout set so an update never restores them.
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


@dataclass(frozen=True)
class GitBootstrapResult:
    """Outcome of :func:`bootstrap_git_checkout`.

    ``status`` is one of the ``STATUS_*`` constants. ``tag`` / ``commit`` /
    ``remote_url`` are populated once a checkout exists; ``detail`` carries a
    human-readable reason for the non-``ready`` outcomes (stderr tail, the
    skip switch, ...).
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


def _host_target() -> Optional[str]:
    """This host's ``launcher/dist/<arch>/`` slot, via the shared resolver."""
    try:
        from vco_lib.hub_ensure import dist_arch_dir

        return dist_arch_dir()
    except Exception:  # noqa: BLE001 — an unresolved host just means "no exclusions"
        return None


def sparse_exclude_roots(host_target: Optional[str] = None) -> list[str]:
    """Repo-relative directories the checkout set must NOT contain.

    Mirrors ``stage-release-archive.sh``: ``tests`` and ``.github`` always,
    plus ``launcher/dist/<t>/`` and ``vendor/lean-ctx/<t>/`` for every
    canonical target OTHER than this host's. When the host is not one of the
    shipped targets (e.g. an Intel Mac), no canonical target matches and all
    three are excluded — the release ships no archive for that host anyway.
    """
    if host_target is None:
        host_target = _host_target()
    roots: list[str] = list(ALWAYS_EXCLUDED)
    if host_target in CANONICAL_TARGETS:
        others = [t for t in CANONICAL_TARGETS if t != host_target]
    else:
        others = list(CANONICAL_TARGETS)
    for t in others:
        roots.append(f"launcher/dist/{t}")
        roots.append(f"vendor/lean-ctx/{t}")
    return roots


def _sparse_patterns(roots: list[str]) -> list[str]:
    """gitignore-style sparse patterns: include everything, drop ``roots``."""
    patterns = ["/*"]
    patterns.extend(f"!/{r.rstrip('/')}/" for r in roots)
    return patterns


def _run_git(
    root: Path, *args: str, timeout: float
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    # Never block an unattended install on a credential prompt: the upstream
    # is public, and an interactive prompt here would hang the install.
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(
        ["git", *args],
        cwd=str(root),
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
    )


def _git_ok(root: Path, *args: str, timeout: float) -> tuple[bool, str, str]:
    """Run git; return (ok, stdout, stderr). Never raises."""
    try:
        proc = _run_git(root, *args, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return (False, "", str(exc))
    return (proc.returncode == 0, proc.stdout.strip(), proc.stderr.strip())


def _skip_worktree(root: Path, roots: list[str], timeout: float) -> None:
    """Mark the excluded index paths skip-worktree WITHOUT touching the tree.

    ``read-tree`` populates the index straight from the commit and does not
    apply the sparse bit the way a checkout would, so without this the
    excluded paths would show as deleted in ``git status`` and could force
    the update pipeline's divergence modal. Best-effort: a failure only
    costs a dirty status, never a broken checkout.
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
            text=True,
            timeout=timeout,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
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

    The upstream history is unavailable (no network / tag not published), but
    an unborn HEAD would make the launcher's update path useless rather than
    merely diverged. A local snapshot commit at least gives the update
    surfaces a real HEAD to fast-forward/merge/reset against.
    """
    _git_ok(root, "checkout", "-B", "main", timeout=timeout)
    _git_ok(root, "add", "-A", timeout=timeout)
    identity = [
        "-c", "user.name=VCO Installer",
        "-c", "user.email=installer@vco.local",
    ]
    ok, _, _ = _git_ok(
        root, *identity, "commit", "-q", "-m",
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

    roots = sparse_exclude_roots()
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
            return GitBootstrapResult(
                STATUS_READY, tag=tag, commit=commit, remote_url=repo_url,
            )
        detail = f"read-tree failed: {err}"
    else:
        detail = f"could not fetch tag {tag!r}" if tag else "no release tag resolved"

    # Offline / tag-not-published fallback: keep the install working.
    snapshot = _snapshot_commit(root, timeout)
    if tag:
        _git_ok(root, "config", "vco.bootstrapTag", tag, timeout=timeout)
    return GitBootstrapResult(
        STATUS_SNAPSHOT, tag=tag, commit=snapshot, remote_url=repo_url,
        detail=detail,
    )