# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""``child_env()`` — the ONE way a test builds the environment for a child
Python process (v0.2.92 duplication-merge, PLAN-EXTENSION §3.16).

Why this exists: a test that spawns ``[sys.executable, "-m", "vco_lib.x"]``
(or ``install.py``, or a ``templates/scripts/*.py`` that imports ``vco_lib``)
inherits whatever ``sys.path`` the CHILD computes — not pytest's. On a machine
whose venv holds a non-editable COPY of ``vco_lib`` in ``site-packages``
(the documented dogfood shadow on this repo's dev box), the child imports
the STALE copy and the test measures code that is not in the tree. That is
the "six residual failures" mechanism the plan names: green in one venv,
red in another, and neither result about the checkout.

The fix is to put the repo root FIRST on ``PYTHONPATH`` **and** to pin
``$VCT_ORCHESTRATOR_ROOT`` at it — but a two-liner copied into forty tests is
forty places to forget it. So it lives here, and every subprocess-spawning
test calls it::

    from tests.common.child_env import child_env
    subprocess.run([sys.executable, "-m", "vco_lib.doctor"], env=child_env())

or, as a pytest fixture (``tests/conftest.py`` registers ``child_env``)::

    def test_x(child_env):
        subprocess.run([...], env=child_env)

``PYTHONPATH`` keeps any value the caller's environment already had, AFTER
the repo root, so an outer harness that pins something else still sees it —
but the checkout wins. ``overrides`` are applied last.

**``PYTHONPATH`` alone is not enough** (v0.2.92, found live). Several shipped
scripts resolve their ``vco_lib`` parent from ``$VCT_ORCHESTRATOR_ROOT`` and
insert it at ``sys.path[0]`` — *ahead* of ``PYTHONPATH``, which is exactly what
that ordering is for in production. A child inheriting the developer's value
therefore imports a DIFFERENT CHECKOUT no matter what we put on ``PYTHONPATH``:
on this repo's dev box that variable names the dogfood fork, which lags the
public tree. So it is pinned here too.

The loud version is a ``ModuleNotFoundError`` for a module that plainly exists
in the tree. The quiet version is worse and has already happened twice this
cycle: when the two checkouts merely DISAGREE — a constant retuned in one and
not the other — nothing raises, and the test simply measures the wrong tree.
An audit read a stale 13 500-token chunk budget through this leak and nearly
filed a defect against code that was already fixed.

**``$VCT_INSTALL_ROOT`` is pinned to the same value** (v0.2.97 review round
7). It is the first rung of every install-root reader — ahead of
``$VCT_ORCHESTRATOR_ROOT`` — and it also picks the child's venv
(``<root>/.venv`` in ``vco_lib.python_exe`` and ``resolve-vco-venv.{sh,ps1}``).
A launcher-started shell exports it, CI never does; unpinned, the same test ran
children against another checkout and ITS venv locally and against this one on
CI. Pinned, the child's ladder is CI's everywhere.

A test that deliberately wants the inherited value passes it explicitly:
``child_env(VCT_ORCHESTRATOR_ROOT=os.environ["VCT_ORCHESTRATOR_ROOT"])`` —
overrides are applied last, so opting out is possible but must be written down.

**``KG_BASE_DIR`` is pinned at a throwaway directory** (v0.2.94), for a
DIFFERENT reason, and it is a containment fix rather than a correctness one.
``$VCT_ORCHESTRATOR_ROOT`` above is read by shipped code for two unrelated
purposes: locating ``vco_lib`` (why we pin it) and answering "which project
root is this?" — and the second answer decides which project's deferral ledger
gets reconciled. ``EmbeddingService.for_project()`` reconciles that ledger on
BOTH its paths (``_clear_failure_deferral`` on success,
``_write_failure_deferral`` on failure), and a reconcile REWRITES
``<root>/CLAUDE.md``: the ``vco-deferral-reminder`` block is spliced in when
an entry is actionable and stripped when none is. So every child that touched an
embedding backend was editing this checkout's TRACKED ``CLAUDE.md`` — measured
at four such children per full-suite run, which is where the stray
``M CLAUDE.md`` in a mid-run ``git status`` came from.

``KG_BASE_DIR`` is the precise lever: ``embedding_service._detect_project_root``
consults it BEFORE ``$VCT_ORCHESTRATOR_ROOT``, so pinning it reroutes the
project-root answer while leaving the import pin — the whole point of this
helper — untouched. The directory is per-process and empty; a child that
resolves a KG file path relative to it writes into the throwaway dir instead of
the working tree, which is the same containment by a second route.

Unlike ``$VCT_ORCHESTRATOR_ROOT``, this key is pinned ONLY when ``base`` is
omitted — i.e. only when we are handing the child THIS process's environment,
which is the case that leaks. A caller that BUILT the mapping owns what is in
it: ``tests/test_v0289_kg_sync_project_root.py`` passes ``_base_env(...)`` to
assert the sync script's root-precedence ladder, and two of its cases depend on
the child seeing a specific ``KG_BASE_DIR`` — or none at all, for the
"script location fallback" rung. Pinning over that made both untestable. As
always, ``overrides`` wins last.

Tests that deliberately exercise the UNPINNED case (e.g. "does the shim find
the venv on its own?") must say so at the call site with a comment; the
§3.16 straggler grep lists every ``sys.executable`` spawn that bypasses this
helper, and each one needs that justification.

**Inherited credentials are dropped** (v0.2.111). A failing test that spawned
the ``vct`` secrets CLI printed its child's environment in a pytest traceback,
and the developer's real ``ANTHROPIC_AUTH_TOKEN`` value reached an agent
transcript. When ``base`` is omitted — the case that hands the child THIS
process's environment — every credential-shaped variable name is removed
before the child sees it, so no failure output can print a real credential.
The name decision comes from the ONE env-key-name predicate,
:func:`vco_lib.secrets_audit.is_secret_shaped_env_key` (needle data:
``vco_lib/mcp_scan_rules.toml`` ``[env].secret_shaped_needles`` plus the
trailing-``_KEY`` rule) — never a second pattern list here. A test that needs
a credential in the child passes an obviously FAKE one explicitly:
``overrides`` are applied last, and an explicit ``base`` is the caller's own
mapping, so both stay the caller's choice.

The ONE home of the scrub is the session-start pass in ``tests/conftest.py``,
which deletes every credential-shaped name from the test process's OWN
``os.environ`` before any test module is imported — so every child, however
spawned (``dict(os.environ)``, ``os.environ.copy()``, ``env=None``), and every
in-process assertion already inherits a clean environment. This helper's
scrub of the inherited case stays as defence in depth (and covers a child
built from an ambient mapping this process did not scrub).

Known edges of the shared predicate (parity-locked to the rule table; noted
here, not re-decided here): it DROPS ``SSH_AUTH_SOCK`` (the ``AUTH`` part), so
a child that uses git over ssh loses the agent socket; it also drops ``PWD``
(the ``MYSQL_PWD`` needle) and credential-FILE paths such as
``GOOGLE_APPLICATION_CREDENTIALS``. It KEEPS ``DATABASE_URL`` (``URL`` is not
a needle: it would flag every service URL), so a credential exported under
that name is scrubbed by neither leg. A caller that must not hand such a name
to its child builds its own ``base``.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Mapping, Optional

from vco_lib.secrets_audit import is_secret_shaped_env_key

REPO_ROOT = Path(__file__).resolve().parents[2]

#: Lazily-created, one per test process. Module-level rather than per call:
#: ``child_env`` is called thousands of times in a full run and a temp dir per
#: call would be thousands of directories.
_KG_BASE_SENTINEL: Optional[str] = None


def _kg_base_sentinel() -> str:
    """An empty throwaway directory to stand in as the child's project root."""
    global _KG_BASE_SENTINEL
    if _KG_BASE_SENTINEL is None:
        _KG_BASE_SENTINEL = tempfile.mkdtemp(prefix="vco-child-kg-base-")
    return _KG_BASE_SENTINEL


def child_env(
    base: Optional[Mapping[str, str]] = None, /, **overrides: str,
) -> dict[str, str]:
    """``base`` (default ``os.environ``) with the checkout's import roots FIRST
    on ``PYTHONPATH``, then ``overrides``. Returns a fresh dict every call.

    When ``base`` is omitted, credential-shaped names inherited from
    ``os.environ`` are DROPPED (see the module docstring): a test child never
    receives the developer's real credentials. ``overrides`` and an explicit
    ``base`` are the caller's choice and are never scrubbed."""
    env = dict(os.environ if base is None else base)
    if base is None:
        env = {k: v for k, v in env.items() if not is_secret_shaped_env_key(k)}
        # A nested pytest probe is a complete suite, not part of the outer CI shard.
        env.pop("VCO_TEST_SHARD", None)
        # Set by Claude Code for every command an agent runs, never on CI;
        # `vct get` behaves differently under it (v0.2.113).
        env.pop("CLAUDECODE", None)
    prior = env.get("PYTHONPATH", "")
    root = str(REPO_ROOT)
    # v0.2.94 W-SHADOW: `claude_mcp_servers` is the SECOND import root and it
    # was missing. `weaviate_mcp` lives inside it, not beside `vco_lib`, so the
    # repo-root pin above never covered it — and the dev venv's
    # `_editable_impl_weaviate_mcp.pth` puts ANOTHER checkout's
    # `claude_mcp_servers` on the child's path at interpreter start. Measured:
    # a child spawned with this env imported `vco_lib` from the checkout and
    # `weaviate_mcp` from `<VCO_dev>`, in the same process. Same rule, same
    # shape, one directory deeper; `tests/conftest.py` carries it for the
    # in-process side.
    roots = [root, str(REPO_ROOT / "claude_mcp_servers")]
    parts = roots + [
        p for p in prior.split(os.pathsep) if p and p not in roots
    ]
    env["PYTHONPATH"] = os.pathsep.join(parts)
    # Beats PYTHONPATH in the shipped scripts that read it — see the module
    # docstring. Set BEFORE `overrides` so a caller can still opt out.
    env["VCT_ORCHESTRATOR_ROOT"] = root
    # Its twin, pinned the same way (review round 7): `VCT_INSTALL_ROOT` is
    # the FIRST rung of every install-root reader (`vco_lib.python_exe`,
    # `resolve-vco-venv.{sh,ps1}`, `project_move`, `boot_service`,
    # `maintain_knowledge_graph.py`) — ahead of `VCT_ORCHESTRATOR_ROOT` — so a
    # developer shell that exports it (a launcher-started session does) made
    # children read ANOTHER checkout while CI, which never sets it, read this
    # one. With both pinned here the child's venv ladder is CI's: this
    # checkout has no `.venv`, so the Python ladder settles on the running
    # interpreter (its `sys.executable` rung) and the shell ladder on
    # `find-python`, exactly as on the hosted runner.
    env["VCT_INSTALL_ROOT"] = root
    # Keeps the child's project-root answer (and so its deferral-ledger writes,
    # and so this checkout's tracked CLAUDE.md) out of the working tree — see
    # the module docstring. Only for the inherited-environment case: a caller
    # that built `base` itself owns the root channels in it.
    if base is None:
        env["KG_BASE_DIR"] = _kg_base_sentinel()
    env.update(overrides)
    return env
