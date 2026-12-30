# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Pytest fixtures shared across the orchestrator test suite.

v0.2.46 KG-AUTO-HEAL-E + v0.2.47 RL-6c (paired ship): the autouse fixture
below forces ``VCT_DISABLE_HUB_RESOLVER=1`` for every test EXCEPT those
in the opt-out list (which explicitly exercise the hub-resolver path).

**Why this is needed**: on developer machines where the launcher's
``vct-hub`` is running (the maintainer box, every contributor's local
setup), tests that monkey-patch ``KG_COLLECTION`` /
``SHARED_KG_COLLECTION`` / ``VCT_KG_ACCESS_LIST`` env vars were silently
losing to the hub-resolved values — both ``_try_resolve_project_config()``
in ``claude_mcp_servers/weaviate_mcp/server.py`` AND
``vco_lib.project_config.resolve()`` itself were called BEFORE the env-
fallback chain, and the hub returned the project's REAL bindings. Tests
passed on CI (no hub running) but failed locally with confusing diff
messages like:

    AssertionError: '[peer:Alpha]' != '[self]'
    AssertionError: 'VibeCodedOrchestrator_KnowledgeGraph' != 'AcmeTeam_SharedKG'

The gate at ``vco_lib.project_config.resolve`` short-circuits to
``HubUnreachable`` when ``VCT_DISABLE_HUB_RESOLVER`` is truthy. The
calling script's try/except then falls through to its env-var
fallback path, which is what the tests have been setting up.

The opt-out list contains tests that EXPLICITLY exercise the resolver
path (they spawn a mock hub and want the production code path to
actually reach the mocked function). The opt-out is intentionally
explicit so an accidentally-broken hub-resolver test surfaces loudly
rather than silently picking up the live machine's hub config.

References:
- ``vco_lib/project_config.py::resolve`` — the gate (v0.2.46).
- ``claude_mcp_servers/weaviate_mcp/server.py::_try_resolve_project_config``
  — the same gate at the MCP layer (v0.2.47 RL-6c).
- ``knowledge/concepts/launcher-hub-single-writer-principle.md`` — why
  the hub is the production source of truth (but tests need a hatch).
- ``knowledge/concepts/parallel-pr-coordination-gotchas-2026-05-10.md``
  §14 — the lesson cluster this conftest closes.
"""
from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import shutil
import sys
import tempfile
import warnings
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent

def _requested_test_shard() -> tuple[int, int] | None:
    raw = os.environ.get("VCO_TEST_SHARD", "")
    if not raw:
        return None
    try:
        if not re.fullmatch(r"[0-9]+/[0-9]+", raw):
            raise ValueError
        shard_text, count_text = raw.split("/", 1)
        shard, count = int(shard_text), int(count_text)
        if count < 1 or not 0 <= shard < count:
            raise ValueError
    except ValueError:
        raise pytest.UsageError(
            f"VCO_TEST_SHARD must be i/N with 0 <= i < N; got {raw!r}"
        ) from None
    return shard, count


def pytest_collection_modifyitems(config, items) -> None:
    """Select one deterministic file-hash shard when VCO_TEST_SHARD=i/N."""
    requested = _requested_test_shard()
    if requested is None:
        return
    shard, count = requested
    selected, deselected = [], []
    for item in items:
        path = Path(str(item.path)).resolve()
        try:
            key = path.relative_to(_REPO_ROOT).as_posix()
        except ValueError:
            key = path.as_posix()
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        target = selected if int(digest, 16) % count == shard else deselected
        target.append(item)
    if deselected:
        config.hook.pytest_deselected(items=deselected)
        items[:] = selected


# ─── W-SHADOW (v0.2.94): every test imports THIS checkout, never another ─────
#
# The maintainer's venv holds `_editable_impl_weaviate_mcp.pth`, which puts
# `<VCO_dev>/claude_mcp_servers` on `sys.path` at interpreter start. `vco_lib`
# survives that (pytest prepends the rootdir, and the checkout wins), but
# `weaviate_mcp` lives one directory DEEPER — under `claude_mcp_servers/` —
# which nothing puts on the path. So from any worktree, and from the
# orchestrator root under a bare `pytest`, `import weaviate_mcp.server`
# resolved to the OTHER tree. Measured on this machine, from `/tmp` with
# `PYTHONPATH` unset:
#
#     vco_lib      : <checkout>/vco_lib/__init__.py
#     weaviate_mcp : <VCO_dev>/claude_mcp_servers/weaviate_mcp/__init__.py
#
# 62 test files import `weaviate_mcp`. Every one of them was measuring
# whatever that path handed over — which on a release branch is the code of
# the RUNNING install, not the code being released. `scripts/pre-ship-check.sh`
# pins `PYTHONPATH=$PWD:$PWD/claude_mcp_servers` and so is safe; nothing else
# is, and a gate that only some invocations satisfy is not a gate.
#
# Both roots are derived from `__file__`, never from cwd: a test run from
# outside the checkout must still measure the checkout.
#
# ONE home, and it must be here: conftest.py is imported before any test
# module, so the path is correct by the time the first `import weaviate_mcp`
# in a test file executes. `tests/common/child_env.py` carries the same rule
# for SPAWNED children (its PYTHONPATH pinned only the repo root, so children
# inherited the identical shadow).
_CHECKOUT_IMPORT_ROOTS = (_REPO_ROOT, _REPO_ROOT / "claude_mcp_servers")
for _root in reversed(_CHECKOUT_IMPORT_ROOTS):
    _root_str = str(_root)
    while _root_str in sys.path:
        sys.path.remove(_root_str)
    sys.path.insert(0, _root_str)

if sys.platform == "win32":
    # v0.2.113: a test that asks for `bash` gets Git's, never WSL's; a `#!`
    # fake can be started. Product calls are not touched (see the module).
    from tests.common import windows_shell as _windows_shell

    _windows_shell.install()

def _evict_modules_imported_outside(package: str, root: Path, modules=None) -> list[str]:
    """Drop cached ``package[.sub]`` modules whose file lives outside *root*.

    A module already imported from ANOTHER tree survives the path fix above —
    the ``sys.modules`` cache outranks ``sys.path``. Nothing has RUN at conftest
    import time (conftest is imported before every test module), so an eviction
    here cannot strand a live reference; the stderr line is what keeps that
    claim checkable if the ordering ever changes.

    Takes *modules* so both branches are testable without touching the real
    cache (``tests/test_v0294_weaviate_mcp_imports_from_the_checkout.py``): an
    eviction is a mutation, and a mutation gets a test for the act AND for the
    leave-alone case.
    """
    cache = sys.modules if modules is None else modules
    evicted: list[str] = []
    for name in [
        n for n in list(cache)
        if n == package or n.startswith(package + ".")
    ]:
        mod_file = getattr(cache[name], "__file__", None)
        if not isinstance(mod_file, str):
            continue
        # `is_relative_to`, not a string prefix: a sibling checkout named
        # `<repo>-old` IS a string prefix of `<repo>` and would read as
        # "inside".
        if Path(mod_file).resolve().is_relative_to(root):
            continue
        print(
            f"[conftest] evicting pre-imported {name} from {mod_file} — "
            f"tests must measure {root}",
            file=sys.stderr,
        )
        del cache[name]
        evicted.append(name)
    return evicted


_evict_modules_imported_outside("weaviate_mcp", _REPO_ROOT)


# ─── W-CREDS (v0.2.111): the suite's OWN environment carries no credentials ──
#
# Incident: a failing test that spawned the `vct` secrets CLI printed its
# child's environment in a pytest traceback, and the developer's real
# ANTHROPIC_AUTH_TOKEN value reached an agent transcript. Scrubbing only the
# children built through `tests/common/child_env.py` covered ONE call shape:
# every other spawn (`dict(os.environ)`, `os.environ.copy()`, `{**os.environ}`,
# `env=None`) still handed the child the real values, and every in-process
# `assert ... in os.environ` failure repr still printed them.
#
# One home, at the source: conftest.py is imported before any test module, so
# deleting every credential-shaped NAME from THIS process's `os.environ` here
# covers every child — however spawned — and every assertion at once. The name
# decision comes from the ONE env-key-name predicate,
# `vco_lib.secrets_audit.is_secret_shaped_env_key` (needle data:
# `vco_lib/mcp_scan_rules.toml` `[env].secret_shaped_needles` plus the
# trailing-`_KEY` rule) — never a second pattern list here.
#
# The removed VALUES are saved NOWHERE: not in a module global, not in a
# fixture, not in a variable a failure message could print — they are deleted,
# full stop. `tests/common/child_env.py` keeps its own scrub of the
# inherited-environment case as defence in depth.
#
# Opt-in for a deliberate live run against real credentials:
# `VCO_TEST_KEEP_CREDENTIALS=1` (same shape as `VCO_TEST_ALLOW_REAL_STATE`
# below). Never set in CI or in a normal local run. It keeps the values in
# THIS process's environment only; `child_env()` still scrubs the inherited
# case, so a live child receives a credential only through an explicit
# override or a caller-built `base`.
from vco_lib.secrets_audit import (  # noqa: E402
    is_secret_shaped_env_key as _is_secret_shaped_env_key,
)

_KEEP_CREDENTIALS = os.environ.get("VCO_TEST_KEEP_CREDENTIALS", "") not in (
    "", "0", "false",
)

if not _KEEP_CREDENTIALS:
    for _name in list(os.environ):
        if _is_secret_shaped_env_key(_name):
            del os.environ[_name]


# ─── P5 (v0.2.91): keep the suite out of the PRODUCTION telemetry streams ────
#
# The 2026-08-27 perf audit found two live leaks from this test suite into the
# user's real `~/.vct/`:
#
#   * 6065 rows with FIXTURE titles ("Foo", "SharedConcept") in
#     `~/.vct/logs/weaviate_mcp/<date>_tool_usage.jsonl` — the kg-search /
#     kg-info / kg-sync CLI telemetry stream;
#   * 17 `resync-TProj-*.log` spawn records a day in `~/.vct/logs/` from
#     fixtures reaching `spawn_background_resync`.
#
# Neither is cosmetic: a production metrics stream polluted with fixture traffic
# is a stream no future perf audit can trust (this one had to hand-filter it).
# The fix is the same hermeticity convention the RL-hub and hub-resolver gates
# already use — an env pin, set for the whole suite, with an explicit opt-out
# list for the tests that genuinely exercise the pinned behaviour.
#
# `VCT_QUERY_LOG_DIR` MUST be set at conftest IMPORT time, not in a fixture:
# `weaviate_mcp/query_logger.py` resolves `LOG_DIR` / `TOOL_USAGE_LOG` at MODULE
# import, so a fixture that ran after the first test module imported it would be
# too late. conftest.py is imported before any test module, so this is the one
# hook early enough.
_VCO_TEST_STATE = Path(tempfile.mkdtemp(prefix="vco-test-state-"))
os.environ.setdefault("VCT_QUERY_LOG_DIR", str(_VCO_TEST_STATE / "query_logs"))


# ─── W-STATE (v0.2.92): no test may reach the user's REAL ~/.vct ────────────
#
# 2026-09-01 incident. Four tests in `test_v0244_adversarial_fixes.py` drove
# `install._seed_weaviate_shared_kg_only` with `_is_orchestrator_root_install`
# faked True. They stubbed the two write paths that existed when they were
# written (`_write_app_state_key`, `_rebind_orchestrator_root_to_canonical`) —
# and then v0.2.76's R8 shim added a THIRD one underneath them
# (`_converge_orchestrator_root_kg_pointer`), which resolves the real
# `~/.vct/launcher.db` and UPSERTs `app_state.orchestrator_root_kg_collection`.
# Every local `pytest tests/` since has rewritten that row to the last fixture
# literal in file order: the maintainer's live pointer read `'NewKG'` for four
# days (2026-08-28T18:37 -> repaired 2026-09-01T22:37), and `NewKG` exists
# nowhere in shipped source — only in that test file.
#
# The lesson is NOT "those four tests were sloppy". They were correct when
# written. **A test's isolation is a claim about production code, and a
# production change can silently expire it.** So the guard cannot be another
# per-symbol stub (the next new write path expires that too) — it redirects
# the PATH RESOLUTION at its root, which every present and future consumer
# goes through:
#
#   `VCT_STATE_DIR` is the first tier of `vco_lib.paths.vct_root_dir`, and
#   `tests/test_vct_root_dir_consolidation.py` already forbids reconstructing
#   `~/.vct` inline outside that module. So redirecting it moves launcher.db,
#   hub.db, `~/.vct/logs/`, the hub token/port files and the update lockfile in
#   ONE place — including for the subprocess-spawning tests, which inherit it.
#
# This INVERTS the previous convention: the state-dir redirect used to be
# opt-IN (only `_RESYNC_SPAWN_OPT_OUT_FILES` got it), so ~63 test files reached
# the real `~/.vct` by default. It is now the DEFAULT, and standing aside from
# it is the thing you opt into (`_SELF_ISOLATED_STATE_DIR_FILES`, below).
#
# Safety of the inversion: CI already runs `pytest tests/ -q` on a runner with
# NO `~/.vct` at all, so every test must already tolerate an absent launcher.db
# — the redirect just makes a developer's local run match CI instead of
# silently reading (and, per above, writing) their live install.
#
# Set at conftest IMPORT time, not only in the fixture, because module-scope
# code resolves state paths during COLLECTION, before any function fixture can
# run: `tests/test_agent_secrets.py` decides its module-level skip by reading
# `~/.vct/hub.port` + `hub.token` at import. The autouse fixture below then
# RE-ESTABLISHES the redirect per test, which matters for the opposite reason:
# several suites set `VCT_STATE_DIR` themselves and `os.environ.pop` it in
# tearDown, which would otherwise delete the import-time redirect for every
# test that follows.
_VCO_STATE_REDIRECT = _VCO_TEST_STATE / "vct_root"
_VCO_SECRETS_REDIRECT = _VCO_TEST_STATE / "vct_secrets"
_VCO_STATE_REDIRECT.mkdir(parents=True, exist_ok=True)
_VCO_SECRETS_REDIRECT.mkdir(parents=True, exist_ok=True)

_REAL_VCT_ROOT = Path.home() / ".vct"

# Escape hatch for a deliberate run against the real state dir (debugging a
# live install). Never set in CI or in a normal local run. Covers BOTH the
# `~/.vct` redirect above and the `~/.claude` one below — one hatch for "run
# against my real user state", not one per resource.
_ALLOW_REAL_STATE = os.environ.get("VCO_TEST_ALLOW_REAL_STATE", "") not in (
    "", "0", "false",
)

if not _ALLOW_REAL_STATE:
    os.environ["VCT_STATE_DIR"] = str(_VCO_STATE_REDIRECT)
    os.environ["VCT_SECRETS_DIR"] = str(_VCO_SECRETS_REDIRECT)
    # `VCT_LAUNCHER_DB_PATH` OUTRANKS `VCT_STATE_DIR` in
    # `vco_lib.paths.launcher_db_path`, so an ambient one would defeat the
    # redirect. Drop it; tests that set it themselves still win (they set it
    # after this fixture, inside their own setUp).
    os.environ.pop("VCT_LAUNCHER_DB_PATH", None)


# ─── W-CLAUDE (v0.2.92): the same discipline for the user's real ~/.claude ───
#
# W-STATE (above) closed `~/.vct`. It did NOT cover `~/.claude`, and that one
# was leaking at the same time: `vco_lib.embedding_service._failure_jsonl_path`
# returned `Path.home()/".claude"/"metrics"/"embedding_failures.jsonl"` with no
# override anywhere in the chain, so two tests in
# `tests/test_maintain_kg_guards.py` appended fixture-shaped rows
# (`"attempted_backends": []`, `"message": "none"`, `"install_root": null`) to
# the maintainer's REAL telemetry stream on every `pytest tests/` — measured
# 1257 -> 1265 rows across one lane's runs, and +2 more in the run that
# produced this fix. Same shape as the W-STATE incident: a per-call-site
# `Path.home()` with no root anyone could steer.
#
# Two levers, because there are two resources:
#
#   * `VCT_CLAUDE_DIR` -> `vco_lib.paths.claude_user_dir()`, the new root of
#     every `~/.claude/**` consumer (the metrics writers in
#     `embedding_service` / `install.py` / `vco_lib.cli.verify`, the
#     `workflow/config/mcp-config.json` read in
#     `templates/scripts/query_code_graph.py`, the legacy
#     `workflow/scripts` sys.path entry in
#     `templates/scripts/detect_duplicates.py`).
#   * `VCT_USER_HOME_OVERRIDE` -> `install._user_home_for_install()`, which
#     already existed (v0.2.11 PR-16) and already resolves `~/.claude.json`
#     for `_check_ollama_mcp_remnants` (the search-MCP env check that also
#     hung off it was deleted with the search MCP in v0.2.101).
#     The lever was simply never pulled suite-wide, so four tests read the
#     developer's real global Claude config and branched on its contents —
#     de-hermeticising, since CI has no such file.
#
# `~/.claude.json` is a FILE beside `~/.claude/`, not inside it, which is why
# one env var cannot cover both. Do not add a third: teach a new consumer one
# of these two.
#
# Set at IMPORT time for the same reason as the others — module-scope code
# resolves these during COLLECTION (`query_code_graph.py` reads
# `mcp-config.json` at module import, and it is imported by 6 test files).
_VCO_CLAUDE_REDIRECT = _VCO_TEST_STATE / "claude_home"
_VCO_USER_HOME_REDIRECT = _VCO_TEST_STATE / "user_home"
_VCO_CLAUDE_REDIRECT.mkdir(parents=True, exist_ok=True)
_VCO_USER_HOME_REDIRECT.mkdir(parents=True, exist_ok=True)

_REAL_CLAUDE_DIR = Path.home() / ".claude"
_REAL_CLAUDE_JSON = Path.home() / ".claude.json"

if not _ALLOW_REAL_STATE:
    os.environ["VCT_CLAUDE_DIR"] = str(_VCO_CLAUDE_REDIRECT)
    os.environ["VCT_USER_HOME_OVERRIDE"] = str(_VCO_USER_HOME_REDIRECT)


# ─── W-WEAVIATE (v0.2.94): no test reaches a LIVE Weaviate by default ────────
#
# 2026-09 incident. The maintainer's live Weaviate held `Alpha_KnowledgeGraph`
# — 70 REAL `knowledge/concepts/*.md` nodes — and `Alpha` is not a project: it
# is THIS SUITE's fixture project name. Two ordinary leaks met.
#
#   * `test_kg_access_list.py::_fresh_server` applies its overrides with
#     `os.environ[k] = v` and documents that it does NOT restore them, so
#     `KG_COLLECTION=Alpha_KnowledgeGraph` survives into the rest of the
#     session.
#   * Nothing pinned `WEAVIATE_URL`. `scripts/pre-ship-check.sh`'s full-suite
#     leg and CI's `pytest tests/ -q` both run with the AMBIENT environment,
#     and every shipped resolver defaults to `http://localhost:8081` — on the
#     maintainer's box, the instance holding every project's data. (The
#     sentinel some lanes pass on the command line is an agent convention, not
#     something a shipped gate does.) `test_deferral_report.py` even sets that
#     URL explicitly and restores with `os.environ.update(env_backup)`, which
#     cannot REMOVE a key the backup did not have — so a plain run leaks the
#     live URL onward too.
#
# Any later test that spawns a real `sync_knowledge_graph.py` child — children
# inherit `os.environ` through `tests/common/child_env.py` — then synced the
# real `knowledge/` tree into the fixture's class on the real backend.
#
# Same shape as W-STATE above, same remedy: redirect the ROOT every consumer
# resolves through, BY DEFAULT, and make standing aside the thing you opt into.
# `http://127.0.0.1:9` is IANA discard — nothing listens, so a connect fails
# fast instead of hanging, and every live-gated test SKIPS exactly as it
# already does on a CI runner with no Weaviate.
#
# Set at IMPORT time (module-scope code resolves the URL during COLLECTION) and
# RE-ESTABLISHED per test by `_pin_weaviate_url` below — for the same reason
# the state-dir redirect is: a suite that sets `WEAVIATE_URL` itself and
# restores by `update(backup)` leaves the key behind for everyone after it.
#
# `VCT_ALLOW_FIXTURE_CLASS_WRITES` rides along: it is the DECLARATION half of
# `vco_lib.fixture_class_guard` — the suite owns the fixture-named classes it
# writes, so the guard must not refuse it. The two are independent legs of one
# containment: this pin means a plain `pytest` cannot REACH a live backend, and
# the guard means an unmarked non-pytest harness cannot WRITE a fixture-named
# class even where it can reach one. Neither leg is a reason to skip the other.
from vco_lib import fixture_class_guard as _fixture_guard  # noqa: E402

#: What `WEAVIATE_URL` was before this file touched it. `None` means the key
#: was absent — which the opt-out branch must reproduce exactly (a live test
#: reading `os.environ.get("WEAVIATE_URL", "http://localhost:8081")` needs the
#: ABSENCE, not an empty string, to reach its own default).
_AMBIENT_WEAVIATE_URL = os.environ.get("WEAVIATE_URL")

if not _ALLOW_REAL_STATE:
    os.environ["WEAVIATE_URL"] = _fixture_guard.UNROUTABLE_SENTINEL_URL
    # No test reaches the licensing backend either (v0.2.101): rendering the
    # root CLAUDE.md probes `feature_enabled("rl_retrieval")`, which validates a
    # licence key ONLINE whenever one exists on the machine and rewrites the
    # user's licence cache. The free-tier override short-circuits before any key
    # is read; the licence tests clear it themselves.
    os.environ["VIBECODED_TIER"] = "free"
os.environ[_fixture_guard.ALLOW_FIXTURE_WRITES_ENV] = "1"


# ─── W-CODE-EMBED (v0.2.96): no test reaches the LIVE code-embed service ─────
#
# Same containment as W-WEAVIATE above, for the OTHER backend a shipped
# resolver defaults to localhost on: `vco_lib.code_embed_image.service_base_url`
# resolves `CODE_EMBED_SERVICE_URL` → `http://localhost:<CODE_EMBED_PORT|11440>`,
# and `probe_health` / `code_embed_service_healthy` open it for real.
#
# It became load-bearing with the v0.2.96 ship-gate MAJOR-2 fix. Before it, a
# sourceless (per-project) tree short-circuited `code_embed_image_verdict` to
# `unknown` with no HTTP, and that accident was the only thing keeping the
# resync gates hermetic — the docstring of `test_v0296_code_embed_image_gate.py`
# says it outright: "no test contacts any real service — doubly important on
# THIS machine, whose real code-embed service IS the stale one". Now that a
# project tree is correctly judged against the INSTALL root (the machine has
# ONE service), every unpinned gate call would ask the developer's own service
# and branch on its answer: measured on the maintainer's box, 17 tests across
# 6 files flipped to "walk refused" purely because a real pre-v0.2.92 image was
# listening on :11440. A suite whose verdict depends on what happens to be
# running is not a suite.
#
# `http://127.0.0.1:9` (IANA discard) makes `probe_health` fail FAST, so
# `served_state` returns `unknown` deterministically — today's behaviour, on
# every machine, with or without a service. A test that needs another value
# sets it itself (`monkeypatch.setenv`/`delenv` restores afterwards), which is
# what `test_v0292_resolver_and_shared_url.py`'s `moved_port` fixture already
# does. No opt-out list: nothing in the suite is supposed to embed through a
# real code-embed service, and `VCO_TEST_ALLOW_REAL_STATE=1` remains the one
# hatch for "run against my real install".
#
# Set at IMPORT time (module-scope readers resolve it during COLLECTION —
# `weaviate_mcp/embeddings.py` and `templates/scripts/query_code_graph.py` both
# read it into a module constant) and RE-ESTABLISHED per test below.
#
# BOTH URL names the resolver reads are pinned (v0.2.97): lane Y added the
# `CODE_EMBED_URL` leg after `CODE_EMBED_SERVICE_URL`, so a test that pops the
# first name to exercise the `CODE_EMBED_PORT` leg would otherwise fall through
# to an AMBIENT `CODE_EMBED_URL` — on a developer's machine, the live service
# (measured: a hook test read the live :11440 `/health` and reported
# "predates v0.2.92").
_CODE_EMBED_URL_KEYS: tuple[str, ...] = ("CODE_EMBED_SERVICE_URL", "CODE_EMBED_URL")
_AMBIENT_CODE_EMBED_URL = os.environ.get("CODE_EMBED_SERVICE_URL")

if not _ALLOW_REAL_STATE:
    for _key in _CODE_EMBED_URL_KEYS:
        os.environ[_key] = _fixture_guard.UNROUTABLE_SENTINEL_URL


# ─── W-GPU (v0.2.107): the suite never allocates on the machine's GPU ─────────
#
# torch picks `cuda:0` for every `device="auto"` model when it sees a GPU
# (`rl_reranker.RLModel._resolve_device`, `RL_DEVICE` defaulting to `auto`).
# On a developer box that GPU is the one Ollama and code-embed are holding,
# and the tensors the RL suites create stay allocated in this process (CUDA's
# caching allocator keeps them): measured, ~7 MB per RLServer, 465 MB by the
# time `tests/test_v0279_code_embed_idle_unload.py` runs, whose unload path
# then reads a non-zero `torch.cuda.memory_allocated()` and keeps its mock
# model loaded — two failures that passed in isolation. CI runners have no GPU,
# so hiding it here makes every machine run the suite CI runs. Import time:
# CUDA reads the variable when it initialises, on first use. Children inherit
# it. A test that needs a device sets its own; `VCO_TEST_ALLOW_REAL_STATE=1`
# is the one hatch for "use my real install".
if not _ALLOW_REAL_STATE:
    os.environ["CUDA_VISIBLE_DEVICES"] = ""

# Parallel workers start many `pwsh` at once; without this they can damage the
# start-up profile they share, and every later `pwsh` start then crashes
# (reason and upstream issue: `tests/common/pwsh.py`).
from tests.common.pwsh import STARTUP_PROFILE_OFF_ENV as _PWSH_PROFILE_OFF  # noqa: E402

os.environ.update(_PWSH_PROFILE_OFF)


# ─── W-CODE-LADDER (v0.2.103 F1, pinned tighter by R41 M3/L1): the ───────────
# resolver's hardware tail and install-record rung are FIXED, at the
# resolver's OWN seams — never at vco_lib.host_probe's public probes.
#
# `vco_lib.code_embed_model.resolve_code_model_pick`'s last rung is no longer
# a constant: since v0.2.103 it is the hardware ladder over the live probes
# (`vco_lib.host_probe`), i.e. the SAME selector install uses. That is the
# fix — the old builtin answered `codesage-large-v2` on every host — but it
# means an unpinned test would branch on the machine the suite happens to
# run on (an 8 GB laptop answers qwen3, a CI container jina, this dev box
# codesage), and would SPAWN the GPU probe subprocesses (nvidia-smi /
# rocm-smi / lspci) on every resolution.
#
# R41 M3: the v0.2.103 pin replaced `host_probe.probe_*` THEMSELVES at
# conftest import — but `install.py` binds `probe_cpu_cores` /
# `probe_system_ram_gb` BY NAME at import (install.py:262-263), so the stubs
# leaked into every install-path test and the real probes were never
# exercised anywhere. The pin now targets the resolver's own entry points
# only: the ONE selected-card helper the resolver's hardware leg reads
# (`host_probe.selected_gpu_specs`, fixed at a 16 GB NVIDIA card, whose
# ladder answer is CodeSage — exactly what the pre-v0.2.103 builtin said, so
# the resync / spawn tests that stub the container-health leg keep their
# meaning) and the install-record rung (R41 L1: `recorded_code_model` →
# None, so the suite never answers from the MACHINE's
# `local_models_profile.json`; record-rung tests pass `roots` / the
# `install_record` seam explicitly, and `test_hardware_auto_selection.py`
# still drives the REAL cpu/ram probes).
# A test that needs another host stubs the seam itself
# (`monkeypatch.setattr` runs later and wins, and restores the pin).
# Re-established per test in `_redirect_user_state_dir` below, like the env
# pins.
from vco_lib import code_embed_model as _cem_for_ladder  # noqa: E402
from vco_lib import host_probe as _host_probe_for_ladder  # noqa: E402

#: The REAL functions the pins below replace — importable by tests that
#: need to drive the unpinned behaviour (`from tests import conftest`).
_REAL_CODE_HARDWARE_MODEL = _cem_for_ladder._hardware_code_model
_REAL_RECORDED_CODE_MODEL = _cem_for_ladder.recorded_code_model
_REAL_SELECTED_GPU_SPECS = _host_probe_for_ladder.selected_gpu_specs
_REAL_SELECTED_GPU = _host_probe_for_ladder.selected_gpu


class _PinnedGpuCard:
    """The card the ``selected_gpu`` pin answers — the SAME card the
    ``selected_gpu_specs`` pin describes (16 GB NVIDIA), so the two pins
    cannot tell two different stories about the host (R43 N4/N5)."""

    vendor = "nvidia"
    name = "pinned (16 GB NVIDIA)"
    vram_gb = 16.0
    is_integrated = False


_LADDER_PIN: "dict[tuple, object]" = {
    (_host_probe_for_ladder, "selected_gpu_specs"): lambda: (16.0, "nvidia"),
    (_host_probe_for_ladder, "selected_gpu"): lambda: _PinnedGpuCard(),
    (_cem_for_ladder, "recorded_code_model"): lambda: None,
}


def _apply_ladder_pin() -> None:
    for (module, name), stub in _LADDER_PIN.items():
        setattr(module, name, stub)
    # R43 N8: the once-per-process "ignoring CODE_EMBED_BACKEND=gpu" notice
    # flag is per-TEST — reset it so a test that expects the stderr line
    # does not depend on the order tests ran in.
    _cem_for_ladder._gpu_backend_ignore_notice_shown = False


if not _ALLOW_REAL_STATE:
    _apply_ladder_pin()


# ─── W-SESSION-RECONCILE (v0.2.97 SE-3): no hook test probes live ports ─────
#
# `ensure-containers.{sh,ps1}` runs `service_endpoints reconcile --phase
# session` (via `vco_lib.service_lifecycle session-reconcile`), and its
# detection PROBES the canonical/upstream ports (8081, 8080, 11434, 11435, …)
# regardless of any env — a hook test would touch whatever listens there on
# the developer's machine. Every subprocess the suite spawns inherits this
# pin: the runner executes this harmless stand-in instead (a test that needs
# another stand-in sets its own). Import-time, like the pins above.
if not _ALLOW_REAL_STATE:
    os.environ["VCO_SESSION_RECONCILE_ARGV"] = json.dumps(
        [sys.executable, "-c", 'print(\'{"schema": 1, "rows": {}, "entries": []}\')'])


# ─── W6-C2 (v0.2.102): the SubagentStop reconciler runs INLINE under pytest ──
#
# In production `subagent-stop-reconcile.{sh,ps1}` hands its work (diff,
# worktree reap, KG sync, credential scan) to a DETACHED job, so a slow
# reconcile is never killed by the harness timeout. A test asserting those
# effects right after the hook returns needs them done by then: every
# subprocess the suite spawns inherits this documented diagnostic switch. The
# test that proves the detached spawn deletes it from its own child env.
os.environ.setdefault("VCO_SUBAGENT_RECONCILE_INLINE", "1")


# ─── W-ENDPOINTS (v0.2.97): the machine resolvers answer an unroutable port ──
#
# The two pins above cover CLIENTS (they read `WEAVIATE_URL` /
# `CODE_EMBED_SERVICE_URL`). Since v0.2.97 the MACHINE resolvers
# (`vco_lib.service_endpoints`: the projection, `project_init`'s standalone
# env, install.py's settings defaults) read no env at all — they read the
# launcher.db `service_endpoints` rows, and with no row they answer the
# compiled default, `http://localhost:8081` / `:11435` / `:11440`: on a
# developer's machine, the LIVE services. So the redirected state dir gets a
# launcher.db (the real schema, every migration applied) whose three rows point
# at the unroutable sentinel port. A test that needs other endpoints seeds its
# own DB (`VCT_LAUNCHER_DB_PATH` / `db_path=`), exactly as before.
#
# Written through `vco_lib.service_endpoints.write_rows` — the one writer — so
# the seed is also a standing check that the writer accepts the rows it must.
# Re-established per test below when a suite removed it.
_UNROUTABLE_PORT = int(_fixture_guard.UNROUTABLE_SENTINEL_URL.rsplit(":", 1)[1])


def _seed_unroutable_service_endpoints(state_dir: Path) -> None:
    """Create ``<state_dir>/launcher.db`` (real schema) with all three
    ``service_endpoints`` rows at ``127.0.0.1:9``. No-op when it exists."""
    db = state_dir / "launcher.db"
    if db.is_file():
        return
    from tests.common.launcher_db_fixture import make_launcher_db
    from vco_lib import service_endpoints as _se

    make_launcher_db(db)
    _se.write_rows(
        [
            _se.EndpointRow(
                service=service, mode="vco_managed", host="127.0.0.1",
                port=_UNROUTABLE_PORT, source="install_probe",
                grpc_port=_UNROUTABLE_PORT if service == "weaviate" else None,
            )
            for service in _se.SERVICES
        ],
        db_path=db,
    )


if not _ALLOW_REAL_STATE:
    _seed_unroutable_service_endpoints(_VCO_STATE_REDIRECT)


# ─── W-TRANSPORT (v0.2.97 R7): the gRPC leg cannot bypass the URL pins ──────
#
# W-WEAVIATE pins the HTTP transport (`WEAVIATE_URL` → 127.0.0.1:9), but the
# weaviate-client v4 channel takes its gRPC port from `GRPC_PORT` /
# `WEAVIATE_GRPC_PORT` (`vco_lib/weaviate_helpers.py`, and
# `claude_mcp_servers/weaviate_mcp/server.py` the same way) — defaulting to
# 50052, the LIVE Weaviate gRPC on a developer's machine. A test whose code
# path opened a v4 connection would read real counts / write real data through
# gRPC while its HTTP assertions said "unroutable". Both keys are pinned to
# the same discard port, at import (module-scope readers snapshot during
# COLLECTION) and per test below — the same two moments W-WEAVIATE uses.
#
# ─── W-OLLAMA / W-HUB-PORT (v0.2.97 R7): the remaining localhost defaults ───
#
# Two more resolvers a shipped reader consults were the only localhost-default
# backends without a pin:
#
#   * `LOCAL_MODELS_URL` — `vco_lib/embedding_service.py` (and the KG-summary
#     fallbacks) default to `http://localhost:11435`, the live Ollama
#     container. Pinned to the unroutable sentinel like the other two
#     backends (W-WEAVIATE / W-CODE-EMBED).
#   * `VCT_HUB_PORT` — `vco_lib/hub_ensure.resolve_hub_port`'s 7700 default
#     is the LIVE hub. Every hub client that mattered already pinned it per
#     test; this is cheap suite-wide insurance so one forgotten pin cannot
#     reach the real hub (an unauthenticated 401 at worst, but still contact).
#     The state-dir redirect already moves `hub.token`, so a leaked request
#     carries no credential.
#
# A test that needs another value sets it itself (`monkeypatch.setenv`
# restores after); a child-process harness that builds an explicit env dict
# (`tests/integration/step22_multi_project/fixture.py`) overrides the pin in
# the dict, exactly as it does for `VCT_STATE_DIR`.
_UNROUTABLE_PORT_STR = str(_UNROUTABLE_PORT)
_PINNED_LOCALHOST_KEYS: tuple[tuple[str, str], ...] = (
    ("GRPC_PORT", _UNROUTABLE_PORT_STR),
    ("WEAVIATE_GRPC_PORT", _UNROUTABLE_PORT_STR),
    ("LOCAL_MODELS_URL", _fixture_guard.UNROUTABLE_SENTINEL_URL),
    ("VCT_HUB_PORT", _UNROUTABLE_PORT_STR),
    # v0.2.106: the RL reranker server (claude_mcp_servers/rl_reranker, now in
    # this repository) reaches the hub through its own full-URL default,
    # `http://127.0.0.1:7700` — the LIVE hub — read at import into
    # `rl_server._HUB_BASE_URL`, so it is pinned here at import too.
    ("VCT_HUB_BASE_URL", _fixture_guard.UNROUTABLE_SENTINEL_URL),
)

if sys.platform == "win32":
    from tests.common.ports import hold_closed as _hold_closed

    _SENTINEL_PORT_HELD = _hold_closed(_UNROUTABLE_PORT)

if not _ALLOW_REAL_STATE:
    for _key, _value in _PINNED_LOCALHOST_KEYS:
        os.environ[_key] = _value

# ─── W-INSTALL-ROOT (v0.2.97): in-process install-root readers see THIS checkout.
#
# `tests/common/child_env.py` has pinned `VCT_INSTALL_ROOT` for CHILD
# processes since review round 7 (see its docstring); the IN-PROCESS side was
# missing. `vco_lib.python_exe.resolve_install_root()` puts the env var FIRST
# on its ladder, and everything that rides it — `vco_lib.containers.
# runtime_pin()` reading `<root>/state/install/runtime.txt` foremost —
# followed an ambient `$VCT_INSTALL_ROOT` exported by a launcher-started
# shell (a session inside a real install is exactly how this suite runs on
# the dev box; measured: `runtime_pin()` answered the REAL install's `podman`
# pin locally and `None` on CI, where the var is unset and the ladder settles
# on `vco_lib/..` = this checkout). Pinned to the CHECKOUT — the same value
# child_env pins children to, and the same OUTCOME CI gets (the checkout has
# no `state/install/runtime.txt`, so no runtime pin) — so local and CI agree.
# A neutral temp root would NOT give that: it fails
# `looks_like_orchestrator_root`, the ladder skips it, and the var would point
# at a directory no rung ever uses. A test that sets its own value still wins
# (`monkeypatch.setenv` / `patch.dict` run after this fixture's setup, below).
# Set at import (module-scope readers resolve during COLLECTION) and
# RE-ESTABLISHED per test below, like the other W-* pins.
if not _ALLOW_REAL_STATE:
    os.environ["VCT_INSTALL_ROOT"] = str(_REPO_ROOT)

# ─── W-TOOL-DIRS (v0.2.97 R9 H1(b)): the suite never discovers this machine's
# container runtimes OUTSIDE PATH. `vco_lib.tool_search_dirs` makes "is podman
# installed?" look in the usual install locations too (`/usr/bin`, `~/bin`,
# `/opt/homebrew/bin`, ... — `vco_lib/tool_search_dirs.toml`), and a test that
# runs with `PATH=<fake bin>` to hide the host's runtimes would otherwise find
# the REAL `/usr/bin/podman` there and talk to it. Empty = no extra directories
# (the knob REPLACES the table's list). A test exercising the table sets its own
# value (`monkeypatch.setenv` / `delenv` run after this fixture's setup), and a
# child started with an explicit env must carry it (see the boot-wrapper tests).
# Set at import and RE-ESTABLISHED per test below, like the other W-* pins.
TOOL_SEARCH_DIRS_ENV = "VCT_TOOL_SEARCH_DIRS"
os.environ[TOOL_SEARCH_DIRS_ENV] = ""

# ─── W-MODEL-CLI (v0.2.103): no test reaches a REAL model CLI ───────────────
#
# 2026-10-15 incident. A test that put its own fake `claude` on PATH, and then
# removed only that fake, kept the INHERITED PATH — so the shipped code's
# `shutil.which("claude")` found the maintainer's real CLI and the suite
# launched two real `claude -p` Sonnet runs: paid model calls and a real
# headless session against the real account. W-WEAVIATE (above) closed the
# vector backend at its root; model CLIs had no equivalent.
#
# Same remedy, same shape: redirect the ROOT every consumer resolves through,
# by default. That root is PATH resolution — `shutil.which` in Python
# (`summary_backends`, `kg_reviewer_backend`, `vscode_settings`, install.py's
# bootstrap probe), `command -v` / `Get-Command` in the hooks and scripts. A
# REFUSING STUB directory goes FIRST on PATH at import and is RE-ESTABLISHED
# per test, so every lookup — including a child built from `os.environ`, a
# test that strips only its own fake directory, and a hook resolving via
# `command -v` — finds the stub before any real binary, wherever that real
# binary lives (`~/.local/bin`, `/usr/local/bin`, `/usr/bin`). Stripping the
# real binary's directory from PATH instead would not be robust: it cannot
# reach a test passing `env={"PATH": "/usr/bin:/bin"}`, and the directory
# holding the CLI usually holds tools the suite needs.
#
# The stub exits `MODEL_CLI_STUB_EXIT` with a loud stderr line AND appends one
# line per invocation to `_MODEL_CLI_HITS_LOG` (`PYTEST_CURRENT_TEST`, cwd,
# argv). The per-test fixture reds a test whose run hit the stub, because the
# shipped callers SOFT-FAIL on a non-zero CLI (a summary tier falls through, a
# detached `nohup claude -p` is never waited for) — a refusal nobody sees
# would leave the test green for the wrong reason, exactly the shape the
# `~/.vct` and `~/.claude` tripwires guard against.
#
# Which binaries: every model CLI the shipped code spawns BY NAME. A grep of
# `templates/`, `vco_lib/`, `claude_mcp_servers/`, `install.py` and the
# launcher finds `claude` only (Ollama is reached over HTTP; `ollama` the CLI
# is never spawned). A new model CLI joins `_BLOCKED_MODEL_CLIS` — one line.
#
# A test that installs its OWN fake keeps working: the existing fakes prepend
# their directory to `os.environ["PATH"]` (or build `env["PATH"]` as
# `<fakebin>:<inherited PATH>`) after this fixture's setup, so the fake sits
# before the stub. The per-test re-establish only PREPENDS the stub when it is
# missing from PATH entirely, so a module-scoped fake placed ahead of it is
# never shadowed.
#
# Opt-in for the rare test that genuinely needs the real binary:
# `@pytest.mark.allow_real_model_cli` (the stub directory is removed from PATH
# for that test only). Used nowhere by default — a test carrying it makes real,
# possibly paid, model calls on any machine with the CLI installed.
#
# Windows: `claude.cmd` covers `shutil.which` / `Get-Command` / `cmd /c`
# lookups (PATHEXT walks each directory in order, so the stub directory wins).
# A bare `CreateProcess("claude")` only resolves `.exe`, which a text stub
# cannot provide; every shipped Python caller resolves the full path through
# `shutil.which` first, which the `.cmd` stub does cover.
_BLOCKED_MODEL_CLIS: tuple = ("claude",)
MODEL_CLI_STUB_EXIT = 97
MODEL_CLI_STUB_MESSAGE = "real model CLI blocked in tests (VCO conftest)"
_MODEL_CLI_STUB_DIR = _VCO_TEST_STATE / "model_cli_stub_bin"
_MODEL_CLI_HITS_LOG = _VCO_TEST_STATE / "model_cli_stub_hits.log"


def _write_model_cli_stubs(stub_dir: Path, hits_log: Path) -> None:
    """Write one refusing stub per blocked CLI (POSIX script + Windows .cmd)."""
    import shlex

    stub_dir.mkdir(parents=True, exist_ok=True)
    hits_log.touch()
    for name in _BLOCKED_MODEL_CLIS:
        posix = stub_dir / name
        posix.write_text(
            "#!/bin/sh\n"
            f"printf '%s\\t%s\\t%s\\n' \"${{PYTEST_CURRENT_TEST:-?}}\" \"$PWD\" "
            f"\"{name} $*\" >> {shlex.quote(str(hits_log))}\n"
            f"echo \"{MODEL_CLI_STUB_MESSAGE}: {name} $*\" >&2\n"
            f"exit {MODEL_CLI_STUB_EXIT}\n",
            encoding="utf-8",
        )
        posix.chmod(0o755)
        (stub_dir / f"{name}.cmd").write_text(
            "@echo off\r\n"
            f'>>"{hits_log}" echo %PYTEST_CURRENT_TEST%	%CD%	{name} %*\r\n'
            f"echo {MODEL_CLI_STUB_MESSAGE}: {name} 1>&2\r\n"
            f"exit /b {MODEL_CLI_STUB_EXIT}\r\n",
            encoding="utf-8",
        )


def _path_without(path_value: str, entry: Path) -> str:
    """``path_value`` with every occurrence of ``entry`` removed."""
    target = os.path.normcase(os.path.abspath(str(entry)))
    return os.pathsep.join(
        p for p in path_value.split(os.pathsep)
        if p and os.path.normcase(os.path.abspath(p)) != target
    )


def _ensure_model_cli_stub_on_path() -> None:
    """Put the stub dir FIRST on PATH unless it is already somewhere on it.

    Already-present is left alone on purpose: a fake a module-scoped setup
    placed AHEAD of the stub must keep winning (see the block above)."""
    current = os.environ.get("PATH", "")
    stub = os.path.normcase(os.path.abspath(str(_MODEL_CLI_STUB_DIR)))
    if any(os.path.normcase(os.path.abspath(p)) == stub
           for p in current.split(os.pathsep) if p):
        return
    os.environ["PATH"] = (
        str(_MODEL_CLI_STUB_DIR) + (os.pathsep + current if current else "")
    )


def _read_model_cli_hits(offset: int) -> "tuple[list, int]":
    """Hit lines appended to the log since byte ``offset``, and the new end."""
    try:
        with open(_MODEL_CLI_HITS_LOG, "rb") as fh:
            fh.seek(offset)
            data = fh.read()
    except OSError:
        return [], offset
    lines = [ln for ln in data.decode("utf-8", "replace").splitlines() if ln]
    return lines, offset + len(data)


_write_model_cli_stubs(_MODEL_CLI_STUB_DIR, _MODEL_CLI_HITS_LOG)
_ensure_model_cli_stub_on_path()

#: Byte offset into the hits log up to which hits are already accounted for
#: (by the per-test check, or drained by a test through `model_cli_stub_hits`).
_model_cli_hits_seen = [0]


class _ModelCliStubHits:
    """Handle the `model_cli_stub_hits` fixture yields: ``drain()`` returns the
    stub invocations since the last drain and marks them accounted for, so a
    test that hits the stub ON PURPOSE (the guard's own tests) is not redded."""

    stub_dir = _MODEL_CLI_STUB_DIR
    exit_code = MODEL_CLI_STUB_EXIT
    message = MODEL_CLI_STUB_MESSAGE
    ensure_on_path = staticmethod(_ensure_model_cli_stub_on_path)
    path_without = staticmethod(_path_without)

    def drain(self) -> list:
        lines, _model_cli_hits_seen[0] = _read_model_cli_hits(
            _model_cli_hits_seen[0])
        return lines


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "allow_real_model_cli: W-MODEL-CLI opt-in — this test may spawn the "
        "REAL model CLI (e.g. `claude`); makes real, possibly paid, calls.",
    )
    config.addinivalue_line(
        "markers",
        "real_raft_guard: v0.2.106 — run the REAL "
        "vco_lib.weaviate_raft_guard.upgrade_check (every other test gets the "
        "stub from _stub_weaviate_raft_upgrade_check).",
    )
    config.addinivalue_line(
        "markers",
        "real_model_provisioning: v0.2.111 — build the REAL machine model "
        "provisioner (every other test gets the refusing stub from "
        "_block_real_model_provisioning).",
    )


@pytest.fixture(autouse=True)
def _block_real_model_provisioning(request):
    """v0.2.111 (P3): install step 7, the launcher's ensure and the deferral
    retry hand a missing model to the MACHINE provisioner, which downloads
    multi-gigabyte GGUFs from Hugging Face into the directory the install's
    ``infrastructure/.env`` names. Tests that drive those paths with a fake
    server describe a missing model, not a download: here the machine
    provisioner refuses every model (a failed row, as a real failure would be),
    so no test can reach the network or the developer's model directory.
    Tests of the wiring itself build :class:`ModelProvisioner` directly or
    carry the ``real_model_provisioning`` marker.

    Patches by hand, NOT via ``monkeypatch``: requesting the shared
    function-scoped ``monkeypatch`` here would keep it alive past the env-leak
    guards' teardown (they check the env AFTER monkeypatch has restored it),
    so a test that pins WEAVIATE_URL/GRPC_PORT would read as a leak. Manual
    setattr/restore leaves the monkeypatch teardown order untouched."""
    if request.node.get_closest_marker("real_model_provisioning") is not None:
        yield
        return
    from vco_lib.local_model_server import provision_wire as _pw

    def _refusing(*_a, **_kw):
        def provision(model: str) -> None:
            from vco_lib.local_models_ops import PullFailed

            raise PullFailed(f"{model}: model provisioning is blocked in tests (tests/conftest.py)")
        return provision

    original = _pw.machine_provisioner
    _pw.machine_provisioner = _refusing
    try:
        yield
    finally:
        _pw.machine_provisioner = original


@pytest.fixture
def model_cli_stub_hits() -> _ModelCliStubHits:
    """The W-MODEL-CLI stub's hit log, for tests that hit it deliberately."""
    return _ModelCliStubHits()


_FAKE_CLAUDE_CLI_PY = """\
import json, os, sys
with open(os.environ["VCO_FAKE_CLAUDE_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1:] == ["--version"]:
    print("2.1.312 (Claude Code)")
    sys.exit(0)
sys.stderr.write("fake claude (VCO conftest fake_claude_cli): only --version "
                 "is faked; give this test its own fake for %r\\n" % sys.argv[1:])
sys.exit(1)
"""


class _FakeClaudeCli:
    """Handle the `fake_claude_cli` fixture yields."""

    def __init__(self, bindir: Path, log: Path) -> None:
        self.bindir = bindir
        self.log = log

    def calls(self) -> list:
        """argv (without the program name) of every call, in order."""
        if not self.log.is_file():
            return []
        return [json.loads(ln) for ln in
                self.log.read_text(encoding="utf-8").splitlines() if ln]


@pytest.fixture
def fake_claude_cli(tmp_path, monkeypatch) -> _FakeClaudeCli:
    """A benign fake `claude` FIRST on PATH, for tests whose shipped code path
    merely PROBES the CLI (`claude --version` in install.py's bootstrap
    envelope / doctor). `--version` answers like an installed CLI; any other
    argv fails loudly — a test exercising a real `-p` turn needs a fake that
    knows what to answer. Every call is recorded (`.calls()`)."""
    bindir = tmp_path / "fake_claude_cli_bin"
    bindir.mkdir()
    script = bindir / "fake_claude.py"
    script.write_text(_FAKE_CLAUDE_CLI_PY, encoding="utf-8")
    posix = bindir / "claude"
    posix.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n',
                     encoding="utf-8")
    posix.chmod(0o755)
    (bindir / "claude.cmd").write_text(
        f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    log = tmp_path / "fake_claude_cli_calls.jsonl"
    monkeypatch.setenv("VCO_FAKE_CLAUDE_LOG", str(log))
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    return _FakeClaudeCli(bindir, log)


@pytest.fixture(autouse=True)
def _stub_weaviate_raft_upgrade_check(request, monkeypatch):
    """v0.2.106: every Weaviate recreate asks
    ``vco_lib.weaviate_raft_guard.upgrade_check`` whether it moves the data
    onto a release with the 1.37 orphan drop — which inspects (and may stop
    and run) containers through the injected ``run``. Tests about the OTHER
    recreate rules describe their machine with fakes that know nothing of
    that check, so they get a stub answering "not needed". The guard's own
    tests (tests/test_v02106_weaviate_raft_guard.py) carry the
    ``real_raft_guard`` marker and run the real function, including through
    every caller (data_identity, service_adoption)."""
    if request.node.get_closest_marker("real_raft_guard") is None:
        from vco_lib import weaviate_raft_guard as _rg

        monkeypatch.setattr(_rg, "upgrade_check", lambda **_kw: _rg.UpgradeVerdict(
            _rg.NOT_NEEDED, "stubbed by tests/conftest.py"))
    yield


@pytest.fixture(autouse=True)
def _block_real_model_cli(request):
    """W-MODEL-CLI per test: stub first on PATH; red the test that hit it."""
    allow_real = request.node.get_closest_marker("allow_real_model_cli")
    prev_path = os.environ.get("PATH")
    if allow_real is not None:
        os.environ["PATH"] = _path_without(prev_path or "", _MODEL_CLI_STUB_DIR)
    else:
        _ensure_model_cli_stub_on_path()
    _, _model_cli_hits_seen[0] = _read_model_cli_hits(_model_cli_hits_seen[0])
    try:
        yield
    finally:
        if allow_real is not None:
            if prev_path is None:
                os.environ.pop("PATH", None)
            else:
                os.environ["PATH"] = prev_path
        hits, _model_cli_hits_seen[0] = _read_model_cli_hits(
            _model_cli_hits_seen[0])
        if sys.platform == "win32":
            # A bundle update asks the CLI's version there (and only there);
            # that is no model call, and the refusal reads as "unknown".
            hits = [h for h in hits if not h.rstrip().endswith("\tclaude --version")]
        if hits:
            raise AssertionError(
                f"{len(hits)} spawn(s) of a model CLI reached the W-MODEL-CLI "
                "stub during this test (tests/conftest.py). Without the stub "
                "they would have run this machine's REAL CLI (`-p` = a real, "
                "possibly paid, model call). Give the test a fake — the "
                "`fake_claude_cli` fixture — or stub the caller. "
                "Hits (test, cwd, argv):\n  "
                + "\n  ".join(hits)
            )


# ─── W-PROJECT-DIR (v0.2.94): the suite never resolves THIS CHECKOUT as a project.
#
# `weaviate_mcp.server._resolution_context()` answers "whose project is this?"
# by (1) `CLAUDE_PROJECT_DIR`, (2) a cwd-ancestor walk, (3) its own module root
# — the checkout. With nothing pinned, every test that reached
# `store_knowledge_node` from a cwd outside a project took rung 3 and wrote its
# deferral rows into `<checkout>/.claude/context/UPDATE_DEFERRED.md` (found
# 2026-09-10: a `gate_skipped_no_project_id` row for `Alpha_KnowledgeGraph`,
# git-ignored so nobody saw it; the launcher boot smoke then rendered the
# reminder block into the TRACKED CLAUDE.md). The checkout is a repository, not
# an install and not a project. Pinned at import (any module snapshot taken
# during collection sees it) AND per test below (a suite that pops the key
# cannot un-pin the tests after it). Opt-outs see the key ABSENT:
# `test_project_resolution.py` asserts the MCP's fallback rungs, and three
# hook suites copy a shipped hook into a staged project and drive it through
# the hook's own fallback (`${CLAUDE_PROJECT_DIR:-<script-relative root>}`),
# which a pinned value would redirect to the scratch project.
_SCRATCH_PROJECT_DIR = _VCO_TEST_STATE / "scratch_project"
(_SCRATCH_PROJECT_DIR / ".claude").mkdir(parents=True, exist_ok=True)
_AMBIENT_CLAUDE_PROJECT_DIR = os.environ.get("CLAUDE_PROJECT_DIR")
_CLAUDE_PROJECT_DIR_OPT_OUT_FILES: frozenset = frozenset({
    "test_project_resolution.py",
    "test_pre_edit_hook_dedup_regression.py",
    "test_v0291_perf_quickwins.py",
})


def _claude_project_dir_pin_for(test_file: str) -> "str | None":
    """The value `CLAUDE_PROJECT_DIR` must carry for *test_file*; `None` = absent."""
    if test_file in _CLAUDE_PROJECT_DIR_OPT_OUT_FILES:
        return None
    return str(_SCRATCH_PROJECT_DIR)


if not _ALLOW_REAL_STATE:
    os.environ["CLAUDE_PROJECT_DIR"] = str(_SCRATCH_PROJECT_DIR)

# v0.2.106: the AMBIENT `KG_BASE_DIR` goes too, at import, so the suite sees
# what CI sees (no such key). A Claude Code chat exports it — its project's
# settings `env` — into every Bash command, pytest included, and the pending
# citation queue stages a retrieval made without `CLAUDE_PROJECT_DIR` under
# that project (`citation_pending._chat_project_root`): with the key left in
# place, a test that removes `CLAUDE_PROJECT_DIR` (the opt-out files above,
# or a `monkeypatch.delenv`) staged its fixture files into the developer's
# REAL project queue (found 2026-11-11). Tests that need the key set
# it themselves (monkeypatch / `child_env`, which pins its own sentinel).
if not _ALLOW_REAL_STATE:
    os.environ.pop("KG_BASE_DIR", None)


# Files that isolate the state dir THEMSELVES and must not have `VCT_STATE_DIR`
# pinned over the top of their own mechanism. The redirect is POPPED for these,
# so whatever they set up governs.
#
# Add a file here only with a written rationale, and only when it demonstrably
# cannot reach the real `~/.vct` — a file whose isolation covers SOME of its
# tests does not qualify. Preferred alternative: pin a fixture DB via
# `VCT_LAUNCHER_DB_PATH` (`tests/common/launcher_db_fixture.py`), which
# outranks `VCT_STATE_DIR` and needs no entry here.
#
#   * `test_launcher_db_reader.py` — its `isolated_env` fixture tests the
#     resolver's ``Path.home()`` FALLBACK, which it exercises by faking `$HOME`
#     to `tmp_path` and seeding `$HOME/.vct/launcher.db`. `VCT_STATE_DIR` is
#     an EARLIER tier of the same resolver, so pinning it hides the tier under
#     test. Verified safe: all 22 tests in the file take `isolated_env`, so
#     none can resolve the developer's real home. The sqlite tripwire (which
#     is session-scoped and unaffected by this list) still refuses a write.
_SELF_ISOLATED_STATE_DIR_FILES: frozenset = frozenset({
    "test_launcher_db_reader.py",
})


@pytest.fixture
def child_env() -> dict:
    """Environment for a child Python process with the repo root FIRST on
    ``PYTHONPATH`` (v0.2.92 §3.16). See ``tests/common/child_env.py`` — the
    function form is for unittest-style tests; this fixture is the same dict
    for pytest-style ones. A fresh copy per test: mutate freely."""
    from tests.common.child_env import child_env as _child_env

    return _child_env()


@pytest.fixture(autouse=True)
def _no_inherited_endpoint_down_marker():
    """v0.2.107 (A-063): the hook router skips every leg for 30 s after any
    client on the machine found Weaviate unreachable — a marker under
    ``$VCT_STATE_DIR/hook_endpoint_down/``. Every test shares the redirected
    state dir and the unroutable ``WEAVIATE_URL`` sentinel, so one test's
    refused connection would silence the router in the tests after it. Each
    test starts without a marker; a test that wants one writes it."""
    shutil.rmtree(_VCO_STATE_REDIRECT / "hook_endpoint_down", ignore_errors=True)
    yield


@pytest.fixture(autouse=True)
def _redirect_user_state_dir(request):
    """Re-establish the `~/.vct` redirect for EVERY test (see the block above).

    Re-establishing per test is the load-bearing part: a tearDown doing
    ``os.environ.pop("VCT_STATE_DIR", None)`` would otherwise strip the
    import-time redirect and silently un-protect the rest of the session.
    """
    if _ALLOW_REAL_STATE:
        yield
        return

    # NOTE `VCT_LAUNCHER_DB_PATH` is dropped ONCE at import (above) and NOT
    # re-dropped here. Per-test popping would defeat a MODULE-scoped pin —
    # `tests/test_detect_legacy_kg_collections.py::setUpModule` sets it via
    # `mock.patch.dict`, and pytest runs module-scoped setup BEFORE
    # function-scoped fixtures, so this fixture would clobber it. Safety does
    # not depend on it: `VCT_STATE_DIR` (re-established below) already moves
    # the default, and a leaked value from another test can only point at
    # another tmp path — never at the real DB, which the tripwire refuses.
    keys = {
        "VCT_STATE_DIR": str(_VCO_STATE_REDIRECT),
        "VCT_SECRETS_DIR": str(_VCO_SECRETS_REDIRECT),
    }
    # W-CLAUDE: the `~/.claude` levers are re-established UNCONDITIONALLY, and
    # are deliberately NOT part of the stand-aside set above. The one recorded
    # stand-aside (`test_launcher_db_reader.py`) exists because `VCT_STATE_DIR`
    # is an earlier TIER of the very `Path.home()` resolver that file tests —
    # a reason that is specific to the launcher-db resolver and says nothing
    # about `~/.claude`. Popping these two for it would open a hole in the new
    # guard to buy nothing.
    claude_keys = {
        "VCT_CLAUDE_DIR": str(_VCO_CLAUDE_REDIRECT),
        "VCT_USER_HOME_OVERRIDE": str(_VCO_USER_HOME_REDIRECT),
    }
    # W-INSTALL-ROOT: re-established UNCONDITIONALLY. It is deliberately NOT
    # part of the self-isolated stand-aside below — that list exists because
    # `VCT_STATE_DIR` is an earlier TIER of the launcher-db resolver those
    # files test, which says nothing about the install-root ladder. A test
    # that sets its own `VCT_INSTALL_ROOT` still wins: it runs after this
    # setup, and the `finally` below only restores what was there at setup.
    install_root_keys = {"VCT_INSTALL_ROOT": str(_REPO_ROOT)}
    # W-TOOL-DIRS: unconditional, like W-INSTALL-ROOT (see the block above).
    install_root_keys[TOOL_SEARCH_DIRS_ENV] = ""
    # W1-C (v0.2.102 R5) / W6-U: shorten the resync-driver slot wait period so
    # a slot left by a DEAD (or this-process) holder in a test is taken over in
    # seconds instead of after the 6 h production default (an apparent hang).
    # A live holder is still waited for. A test that cares about the wait sets
    # its own value after this fixture — monkeypatch.setenv runs later and wins.
    resync_keys = {"VCO_RESYNC_DRIVER_WAIT_S": "5"}
    self_isolated = (
        request.node.fspath.basename in _SELF_ISOLATED_STATE_DIR_FILES
    )
    prev = {
        k: os.environ.get(k)
        for k in (*keys, *claude_keys, *install_root_keys, *resync_keys)
    }
    if self_isolated:
        # Stand aside DETERMINISTICALLY (pop, don't restore the ambient value)
        # so the file's own isolation is what governs on every machine —
        # including a developer's shell that exports VCT_STATE_DIR.
        for key in keys:
            os.environ.pop(key, None)
    else:
        os.environ.update(keys)
        # W-ENDPOINTS: a suite that wiped the redirected state dir must not
        # leave the next test's machine resolvers on the live default ports.
        _seed_unroutable_service_endpoints(_VCO_STATE_REDIRECT)
    os.environ.update(claude_keys)
    os.environ.update(install_root_keys)
    os.environ.update(resync_keys)
    # W-CODE-LADDER: re-established per test — a raw (un-restored) setattr in
    # a test must not un-pin the hardware ladder for the rest of the session.
    _apply_ladder_pin()
    try:
        yield
    finally:
        for key, value in prev.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


# ═══════════════════════════════════════════════════════════════════════════
# W-HOME-SPELLING (v0.2.112): ONE answer for "a test fakes ``$HOME``"
# ═══════════════════════════════════════════════════════════════════════════
#
# On POSIX ``Path.home()`` / ``expanduser("~")`` read ``$HOME``, so the more
# than 80 test files that ``monkeypatch.setenv("HOME", ...)`` steer every
# home-derived path with one line. On Windows ``ntpath.expanduser`` never
# looks at ``HOME``:
# it reads ``USERPROFILE`` (then ``HOMEPATH``), so the SAME test resolves the
# developer's REAL profile there — the faked home steers nothing, and the
# audit-hook tripwires above (whose "real" roots are the real profile, as they
# must be) refuse the write and red the test.
#
# The one fixture-level answer: for the duration of every test, the Windows
# home resolver gets POSIX's precedence — ``$HOME`` first. It is evaluated at
# CALL time, so a ``setenv("HOME")`` in the test body is honoured too, and
# nothing changes when ``HOME`` is unset (the real resolver answers) or on
# POSIX (``posixpath`` is not touched). ``Path.home()``, ``Path.expanduser()``
# and a bare ``os.path.expanduser`` all go through this ONE function.
#
# Scope, stated so nobody reads more into it: THIS process only. A CHILD
# process computes its own home from the env it is handed; the suite's VCO
# levers (``VCT_STATE_DIR``, ``VCT_CLAUDE_DIR``, ``VCT_USER_HOME_OVERRIDE``)
# are re-established in ``os.environ`` per test above and so reach children,
# but a child that calls ``Path.home()`` directly on Windows still gets the
# real profile. The real roots the tripwires guard were captured at import
# (``_REAL_VCT_ROOT`` …), i.e. BEFORE this patch could exist, so a faked
# ``HOME`` can never move what "real" means.
#
# Pinned by tests/test_windows_home_spelling.py — which also refuses a test
# file that stubs the resolver itself (``patch.object(Path, "home", ...)``):
# that is the per-symbol bet this fixture replaces.
_real_expanduser = os.path.expanduser


def _expanduser_following_home(path):
    """``os.path.expanduser`` with ``$HOME`` consulted first.

    ``~``, ``~/x`` and ``~\\x`` expand under ``$HOME`` when it is set;
    everything else (an absolute path, ``~otheruser``, ``HOME`` unset) is the
    platform resolver's answer, unchanged.
    """
    text = os.fspath(path)
    home = os.environ.get("HOME")
    if home and (text == "~" or text[:2] in ("~/", "~\\")):
        return home + text[1:]
    return _real_expanduser(path)


@pytest.fixture(autouse=True)
def _home_follows_home_on_windows():
    """Windows parity for a faked ``$HOME`` (see the W-HOME-SPELLING block)."""
    if os.name != "nt":
        yield
        return
    saved = os.path.expanduser
    os.path.expanduser = _expanduser_following_home
    try:
        yield
    finally:
        os.path.expanduser = saved


def _is_inside(root: Path, candidate: Path) -> bool:
    """True when ``candidate`` IS ``root`` or lives under it. Never raises.

    ONE home for the containment test both tripwires make (the `~/.vct` sqlite
    guard and the `~/.claude` audit-hook guard). Both run inside code paths
    where an exception would surface as something other than a guard verdict,
    so a filesystem error answers "not inside" rather than propagating.
    """
    try:
        return candidate == root or root in candidate.parents
    except (OSError, ValueError):
        return False


def _drain_and_report(attempts: list, describe) -> None:
    """Drain ``attempts``; raise ``AssertionError`` if it was non-empty.

    The reporting half shared by the two guard fixtures below. Kept as one
    function because the property is identical and load-bearing in both: a
    refusal that production code SWALLOWED (these callers soft-fail on
    ``Exception`` / ``OSError``) must still red the test, or the near-miss
    looks green. Only the message differs, so only the message is a parameter.
    """
    recorded = list(attempts)
    del attempts[:]
    if recorded:
        raise AssertionError(describe(recorded))


class RealUserStateWriteBlocked(RuntimeError):
    """A test tried to open the user's real `~/.vct` DB read-WRITE."""


_real_sqlite3_connect = sqlite3.connect
_state_write_attempts: list = []


def consume_state_write_attempts() -> list:
    """Drain + return the recorded tripwire refusals.

    ONLY for the guard's own tests, which trip it on purpose and must not then
    be failed by ``_fail_test_that_tried_to_write_real_state``.
    """
    attempts = list(_state_write_attempts)
    del _state_write_attempts[:]
    return attempts


def _tripwire_sqlite_connect(database, *args, **kwargs):
    """`sqlite3.connect` wrapper that REFUSES a writable handle on real state.

    Second layer, deliberately independent of the env redirect above: it fires
    even for a path the env cannot steer — a future hardcoded
    ``Path.home() / ".vct" / "launcher.db"`` (that shape already exists, e.g.
    ``templates/scripts/summary_backends.py``), or any caller that bypasses
    ``vco_lib.paths``. Read-only URI handles (``file:...?mode=ro``) pass: they
    cannot corrupt anything, and forbidding them is not this guard's job.

    The refusal is recorded as well as raised, because most production callers
    soft-fail on ``Exception``; the autouse fixture below turns a swallowed
    refusal into a RED test rather than a silent near-miss.
    """
    target = database
    readonly = False
    if isinstance(target, (str, bytes, os.PathLike)):
        text = os.fspath(target)
        if isinstance(text, bytes):
            text = text.decode("utf-8", "replace")
        if text.startswith("file:"):
            body, _, query = text[5:].partition("?")
            readonly = "mode=ro" in query or "immutable=1" in query
            text = body
        try:
            resolved = Path(text).expanduser()
        except (OSError, ValueError):
            resolved = None
        if resolved is not None and not readonly:
            if _is_inside(_REAL_VCT_ROOT, resolved):
                _state_write_attempts.append(str(resolved))
                raise RealUserStateWriteBlocked(
                    f"test opened {resolved} read-WRITE; the suite must never "
                    f"write the user's real launcher state (see tests/conftest.py "
                    f"W-STATE)"
                )
    return _real_sqlite3_connect(database, *args, **kwargs)


@pytest.fixture(scope="session", autouse=True)
def _local_models_api_key_in_the_redirected_state():
    """v0.2.111 NETX: every install creates the local model server's API key
    (``vco_lib.local_model_server.api_key.ensure_key``) and every client of the
    server sends it, so the redirected state dir carries one too — created
    the same way, never the user's real key. The fake llama-server
    (``tests/common/fake_llama_server.py``) demands it by default."""
    from vco_lib.local_model_server import api_key

    if not _ALLOW_REAL_STATE:
        api_key.ensure_key(_VCO_STATE_REDIRECT)
    yield


@pytest.fixture(scope="session", autouse=True)
def _install_real_state_sqlite_tripwire():
    """Install the `sqlite3.connect` tripwire for the whole session."""
    if _ALLOW_REAL_STATE:
        yield
        return
    sqlite3.connect = _tripwire_sqlite_connect
    try:
        yield
    finally:
        sqlite3.connect = _real_sqlite3_connect


@pytest.fixture(autouse=True)
def _fail_test_that_tried_to_write_real_state():
    """Turn a SWALLOWED tripwire refusal into a red test.

    Without this, a production soft-fail (``except Exception: return False``)
    would absorb the block and the test would pass green while having tried to
    write the developer's live install — exactly the invisibility that let the
    2026-09-01 incident run for four days.
    """
    del _state_write_attempts[:]
    yield
    _drain_and_report(
        _state_write_attempts,
        lambda attempts: (
            "test attempted a read-WRITE connection to real user state: "
            + ", ".join(sorted(set(attempts)))
        ),
    )


class RealClaudeHomeWriteBlocked(RuntimeError):
    """A test tried to WRITE inside the user's real `~/.claude` (or
    `~/.claude.json`)."""


#: Recorded accesses to the real `~/.claude`, as ``(kind, path)`` where kind is
#: ``"write"`` or ``"read"``. Drained per test by the reporter fixture below.
_claude_access_attempts: list = []

_O_WRITE_MASK = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)

#: Audit events that MUTATE. ``open`` is classified per-call (read vs write).
_MUTATION_EVENTS = frozenset({
    "os.mkdir", "os.rmdir", "os.remove", "os.rename", "os.link", "os.symlink",
    "os.truncate", "os.chmod",
})
_WATCHED_EVENTS = frozenset({"open"}) | _MUTATION_EVENTS


def consume_claude_access_attempts() -> list:
    """Drain + return the recorded `~/.claude` accesses.

    ONLY for the guard's own tests, which trip it on purpose and must not then
    be failed by ``_fail_test_that_touched_real_claude_home``. Sibling of
    :func:`consume_state_write_attempts`.
    """
    attempts = list(_claude_access_attempts)
    del _claude_access_attempts[:]
    return attempts


def _under_real_claude(raw) -> "Path | None":
    """Resolved path if ``raw`` names the real `~/.claude` tree or
    `~/.claude.json`, else None. Never raises (it runs inside an audit hook)."""
    try:
        text = os.fspath(raw)
    except (TypeError, ValueError):
        return None
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    if not isinstance(text, str) or ".claude" not in text:
        return None  # fast path: the overwhelming majority of opens
    try:
        resolved = Path(text)
        if not resolved.is_absolute():
            resolved = Path(os.path.abspath(text))
    except (OSError, ValueError):
        return None
    if resolved == _REAL_CLAUDE_JSON or _is_inside(_REAL_CLAUDE_DIR, resolved):
        return resolved
    return None


def _under_real_vct(raw) -> "Path | None":
    """Resolved path if ``raw`` names something inside the real `~/.vct`,
    else None. Never raises (it runs inside an audit hook).

    Sibling of :func:`_under_real_claude`, same shape and same fast path.
    """
    try:
        text = os.fspath(raw)
    except (TypeError, ValueError):
        return None
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    if not isinstance(text, str) or ".vct" not in text:
        return None  # fast path: the overwhelming majority of opens
    try:
        resolved = Path(text)
        if not resolved.is_absolute():
            resolved = Path(os.path.abspath(text))
    except (OSError, ValueError):
        return None
    return resolved if _is_inside(_REAL_VCT_ROOT, resolved) else None


def _open_is_write(mode, flags) -> bool:
    """Classify an ``open`` audit event as a write.

    ``io.open`` supplies the string mode; ``os.open`` supplies ``mode=None``
    plus the real flags. Directory handles are excluded: opening a directory
    carries O_RDWR-ish flags on some paths and can never append a row.
    """
    if isinstance(flags, int) and flags > 0 and (flags & _O_DIRECTORY):
        return False
    if isinstance(mode, str):
        return any(ch in mode for ch in "wax+")
    if isinstance(flags, int) and flags > 0:
        return bool(flags & _O_WRITE_MASK)
    return False


# ─── W-CHECKOUT-STATE (v0.2.97): no test may write a checkout's own state/ ──
#
# 2026-09-22 incident. `install._log_install_event` appends to
# `<PROJECT_ROOT>/state/logs/install.jsonl`, and `PROJECT_ROOT` is the
# directory install.py was imported from — the checkout the suite runs in.
# In the public clone that directory has no `state/logs/`, so an unpatched
# call only BUFFERS (`_PENDING_EVENTS`) and nothing is written. In an INSTALLED
# orchestrator root (the maintainer's dogfood tree) the directory exists, and
# two tests in `test_v0284_identity_sweep.py` wrote "codegraph identity sweep
# raised: boom" into that install's REAL install log — where it reads as a
# field failure. The suite's behaviour depended on which tree it ran in.
#
# Two layers, the W-STATE shape:
#   1. Containment (`_contain_install_logs` below): every loaded copy of
#      install.py gets an `_install_log_path` that answers None — "no log dir
#      yet", exactly the public clone's answer — while `PROJECT_ROOT` is still
#      that copy's own checkout. A test that points `PROJECT_ROOT` at a tmp
#      dir gets the real function, so every log-asserting test is unchanged.
#   2. Tripwire (the audit-hook leg): a WRITE under `<checkout>/state/` is
#      refused and recorded, whatever the door — a copy of install.py loaded
#      after the fixture ran, a hard-coded path, a `mkdir` of `state/`.

def _install_checkouts() -> tuple:
    """The checkout(s) whose install.py this suite can import: this tree, plus
    wherever `import install` would resolve if `PYTHONPATH` names another."""
    roots = {_REPO_ROOT}
    try:
        import importlib.util

        spec = importlib.util.find_spec("install")
        if spec is not None and spec.origin:
            roots.add(Path(spec.origin).resolve().parent)
    except (ImportError, ValueError):
        pass
    return tuple(sorted(roots))


_CHECKOUT_STATE_DIRS: tuple = tuple(root / "state" for root in _install_checkouts())


def _under_checkout_state(raw) -> "Path | None":
    """Resolved path if ``raw`` is inside a checkout's ``state/``, else None.
    Never raises (it runs inside an audit hook); same fast path as its siblings."""
    try:
        text = os.fspath(raw)
    except (TypeError, ValueError):
        return None
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    if not isinstance(text, str) or "state" not in text:
        return None
    # ABSOLUTE paths only. install.py reaches its state through the absolute
    # PROJECT_ROOT; a relative name is ambiguous here — `shutil.rmtree` walks
    # with `os.rmdir("state", dir_fd=...)`, relative to a directory fd the
    # hook cannot see, and resolving it against the cwd flagged pytest's own
    # tmp-dir cleanup as a write into this checkout.
    if not os.path.isabs(text):
        return None
    try:
        resolved = Path(os.path.normpath(text))
    except (OSError, ValueError):
        return None
    for state_dir in _CHECKOUT_STATE_DIRS:
        if _is_inside(state_dir, resolved):
            return resolved
    return None


# ─── W-CHECKOUT-LEDGER (v0.2.97): no test renders a deferral ledger into a checkout
#
# 2026-09-24 incident. A checkout is a repository, not an install root and
# not a project — yet mid-suite something wrote `<checkout>/.claude/context/
# UPDATE_DEFERRED.{json,md}` and spliced the "Pending VCO action" reminder into
# the TRACKED `<checkout>/CLAUDE.md` (the v0.2.92 release shipped exactly that
# block). Every ledger writer goes through `vco_lib.deferral_emit.locked_report`
# → `DeferralReport.write`, which opens, in order: the lock
# `.claude/context/.update-deferred.lock`, the ledger's mkstemp siblings
# (`UPDATE_DEFERRED.json.<rand>.tmp` …), and `CLAUDE.md.<rand>.tmp`. The lock
# is watched too, deliberately: with no ledger on disk a writer that resolves
# the checkout renders NOTHING (empty report ⇒ no files), so it stays invisible
# until some stale JSON happens to be there — which is how this incident hid.
# The lock open is the one write every such writer makes, ledger or not.
#
# Same door as W-CHECKOUT-STATE (the audit hook below): refused AND recorded,
# because the deferral writers soft-fail on `Exception`.
_CHECKOUT_ROOTS: tuple = _install_checkouts()
_LEDGER_NAME_MARKERS = ("CLAUDE.md", "UPDATE_DEFERRED", ".update-deferred.lock")
#: Set ONLY while `_guard_repo_tracked_files_against_install_pollution` puts a
#: checkout back the way the session found it — the one legitimate writer.
_checkout_ledger_restoring: list = [False]


def _checkout_ledger_write(raw) -> "Path | None":
    """Resolved path if ``raw`` is a checkout's CLAUDE.md, deferral ledger
    (or one of their atomic-write temp files) or the ledger lock; else None.
    Never raises (runs inside an audit hook); absolute paths only, like
    :func:`_under_checkout_state`."""
    try:
        text = os.fspath(raw)
    except (TypeError, ValueError):
        return None
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    if not isinstance(text, str) or not any(m in text for m in _LEDGER_NAME_MARKERS):
        return None
    if not os.path.isabs(text):
        return None
    try:
        resolved = Path(os.path.normpath(text))
        parent, name = resolved.parent, resolved.name
    except (OSError, ValueError):
        return None
    for root in _CHECKOUT_ROOTS:
        if parent == root and (name == "CLAUDE.md" or name.startswith("CLAUDE.md.")):
            return resolved
        if parent == root / ".claude" / "context" and (
            name.startswith("UPDATE_DEFERRED.") or name == ".update-deferred.lock"
        ):
            return resolved
    return None


# The audit hook sees only THIS process. The 2026-09-24 writer was a
# SUBPROCESS (a shell wrapper whose venv ladder found a real interpreter and
# ran a real sync with the wrapper's script-relative root — the checkout), so
# the second leg compares the files themselves before and after every test.
# (inode, mtime_ns, size): an atomic replace changes the inode, an in-place
# write the mtime/size. Stats only — cheap enough for every test.
_CHECKOUT_LEDGER_FILES: tuple = tuple(
    path
    for root in _CHECKOUT_ROOTS
    for path in (
        root / "CLAUDE.md",
        root / ".claude" / "context" / "UPDATE_DEFERRED.md",
        root / ".claude" / "context" / "UPDATE_DEFERRED.json",
    )
)


def _ledger_fingerprint(path: Path) -> "tuple | None":
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


@pytest.fixture(autouse=True)
def _checkout_ledger_untouched():
    """W-CHECKOUT-LEDGER, subprocess leg: red the test during which a
    checkout's CLAUDE.md or deferral ledger changed, whoever changed it."""
    if _ALLOW_REAL_STATE:
        yield
        return
    before = {path: _ledger_fingerprint(path) for path in _CHECKOUT_LEDGER_FILES}
    yield
    changed = [p for p in _CHECKOUT_LEDGER_FILES if _ledger_fingerprint(p) != before[p]]
    if changed:
        raise AssertionError(
            "W-CHECKOUT-LEDGER: this test (or a process it spawned) changed "
            + ", ".join(str(p) for p in changed)
            + " — something resolved the checkout as its project/install root "
            "and rendered a deferral ledger / CLAUDE.md reminder into it. Give "
            "the writer a fixture root (see tests/conftest.py W-CHECKOUT-LEDGER)."
            + _checkout_ledger_evidence(changed)
        )


def _checkout_ledger_evidence(changed: "list[Path]") -> str:
    """What the writer left, for the failure message: each row of the
    changed checkout's UPDATE_DEFERRED.json (condition id, detection time,
    title). The condition id names the emitter, and the detection time
    dates the write. The writer may be a DETACHED child of a much earlier
    test (the test this guard reds can be an innocent bystander), so this
    is the only evidence a CI log carries (v0.2.104 PR #400: a pure parser
    test was red with nothing to go on). Never raises; "" when there is
    nothing to read."""
    try:
        sidecars = sorted({p.parent / ".claude" / "context" / "UPDATE_DEFERRED.json"
                           if p.name == "CLAUDE.md" else p.with_suffix(".json")
                           for p in changed})
        lines = []
        for sidecar in sidecars:
            try:
                payload = json.loads(sidecar.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            entries = payload.get("entries") if isinstance(payload, dict) else None
            for entry in (entries if isinstance(entries, list) else [])[:20]:
                if isinstance(entry, dict):
                    lines.append(f"  - {entry.get('condition_id')!s} "
                                 f"(detected_at {entry.get('detected_at')!s}): "
                                 f"{str(entry.get('title', ''))[:160]}")
        if not lines:
            return ""
        return "\nLedger rows now in the checkout (the condition id names the emitter):\n" + "\n".join(lines)
    except Exception:  # noqa: BLE001 — diagnostics must never mask the guard
        return ""


_CONTAINED_MARK = "_vco_contained_install_log"


def contain_install_module(module) -> bool:
    """Wrap ``module._install_log_path`` so its OWN checkout's log is invisible.

    Returns True when it wrapped, False when there was nothing to wrap or it
    already was. Public for the guard's own test.
    """
    original = getattr(module, "_install_log_path", None)
    if original is None or getattr(original, _CONTAINED_MARK, False):
        return False
    home = Path(module.__file__).resolve().parent

    def _contained_install_log_path():
        try:
            if Path(module.PROJECT_ROOT).resolve() == home:
                return None
        except (OSError, TypeError, ValueError):
            return None
        return original()

    setattr(_contained_install_log_path, _CONTAINED_MARK, True)
    _contained_install_log_path.__wrapped__ = original  # type: ignore[attr-defined]
    module._install_log_path = _contained_install_log_path
    return True


def _loaded_install_modules() -> list:
    """Every loaded copy of install.py — `install` and the spec-loaded aliases
    (`install_under_test`, `install_py_v47c`, …) several suites use."""
    found = []
    for name, module in list(sys.modules.items()):
        if module is None or not name.startswith("install"):
            continue
        origin = str(getattr(module, "__file__", "") or "")
        if origin.endswith("install.py") and hasattr(module, "_install_log_path"):
            found.append(module)
    return found


@pytest.fixture(scope="session", autouse=True)
def _preload_install_for_containment():
    """Import install.py once, up front, so the first test that uses it is
    contained too (a module first imported inside a test body would otherwise
    only meet the tripwire)."""
    if not _ALLOW_REAL_STATE:
        try:
            import install  # noqa: F401  # pyright: ignore[reportUnusedImport]
        except Exception:  # noqa: BLE001 — a suite that cannot import it has nothing to contain
            pass
    yield


@pytest.fixture(autouse=True)
def _contain_install_logs(_preload_install_for_containment):
    """Layer 1 of W-CHECKOUT-STATE, re-applied per test for newly loaded copies."""
    if not _ALLOW_REAL_STATE:
        for module in _loaded_install_modules():
            contain_install_module(module)
    yield


def _user_state_audit_hook(event: str, args) -> None:
    """Refuse WRITES into the real `~/.claude` or `~/.vct`; record reads of
    the former.

    ONE hook for two roots, because the resource is the same one — a file
    open — and an audit hook runs on EVERY open in the process, so a second
    hook would double that cost to answer a question this one already has
    the path for.

    Second layer for both, deliberately independent of the env redirects
    above — exactly as the `sqlite3.connect` tripwire is for `~/.vct`
    databases. It fires for a path the env cannot steer: a future hardcoded
    ``Path.home() / ".claude" / ...`` (that shape still exists in
    `vco_lib/doctor.py`, `vco_lib/cli/verify_diagrams.py`,
    `claude_mcp_servers/rl_client/rl_logger.py`) or ``Path.home() / ".vct"``
    (that shape exists in `templates/scripts/summary_backends.py`), or any
    caller that bypasses `vco_lib.paths`.

    **Why an audit hook and not monkeypatched symbols.** The thing to hook is
    the RESOURCE, and the file-open resource has several doors:
    ``builtins.open``, ``io.open``, ``pathlib.Path.open`` (which is what
    ``write_text`` / ``write_bytes`` go through and which does NOT see a
    patched ``builtins.open``), ``os.open``, ``os.mkdir``. Patching that set
    by name is the per-symbol bet whose expiry caused the W-STATE incident —
    and it would be re-placed every time CPython or a library adds a door.
    ``sys.addaudithook`` sits under all of them at the C level.

    **Why the `sqlite3.connect` tripwire below still exists.** `~/.vct` now
    has TWO guards, and they cover different doors rather than overlapping:
    launcher state is a SQLite handle that never passes through Python's
    ``open`` at all (sqlite opens the file in C), so only the
    ``sqlite3.connect`` wrapper can see it; everything ELSE under `~/.vct`
    — `hub.token`, `hub.port`, `hub.pid`, `logs/**.jsonl`, the update
    lockfile, `summary_backend_breaker.json` — is an ordinary file that
    only this hook can see. Before v0.2.92 WP-Q2 the second set had no
    guard at all: a hardcoded ``Path.home() / ".vct" / ...`` write would
    have landed in the developer's live install with the DB guard sitting
    right beside it, blind.

    The two SHARE what can be shared — the containment test
    (``_is_inside``), the redirect fixture, the escape hatch, the recorded-
    attempt list (``_state_write_attempts``, so ONE reporter fixture reds a
    swallowed refusal from either door) and the exception type.

    They COULD converge further: CPython also raises a ``sqlite3.connect``
    audit event, so this hook could absorb the DB door too. That means
    rewriting the shipped `~/.vct` tripwire (its own tests assert on the
    monkeypatched ``sqlite3.connect`` identity and on read-only URI
    handling), which is a restructure of a guard landed one lane earlier in
    this same cycle — recorded here as the recommendation, deliberately not
    taken mid-cycle.

    **Reads are recorded, not refused** — a deliberate asymmetry. A read
    cannot damage the user's install, and raising mid-read would send
    production code down a fallback branch, changing what the test proves
    while looking like a guard success. But a read of the real home still
    de-hermeticises (the same test then means something different on the
    maintainer's box and on CI), so it reds the test in teardown with the path
    named. Writes get both: refused AND recorded.

    The recording matters as much as the raising, for the reason W-STATE
    found: most production callers here soft-fail on ``Exception``
    (``_write_failure_jsonl`` catches ``OSError``, ``doctor`` catches
    ``Exception``), so a refusal that was only raised would be swallowed and
    the near-miss would look green.
    """
    if _ALLOW_REAL_STATE or event not in _WATCHED_EVENTS:
        return
    if not args:
        return
    if event in ("os.symlink", "os.link") and len(args) > 1:
        # (src, dst, ...): only ``dst`` is created. ``src`` is the link's
        # target and is neither written nor read — e.g. a test linking the
        # `rm` it found on PATH, which Claude Code may serve from
        # ``~/.claude/rm-guard/<id>/``. Judge the created path only.
        args = tuple(args[1:])
    mode = args[1] if event == "open" and len(args) > 1 else None
    flags = args[2] if event == "open" and len(args) > 2 else None
    is_write = event != "open" or _open_is_write(mode, flags)

    resolved = _under_real_claude(args[0])
    if resolved is not None:
        if not is_write:
            _claude_access_attempts.append(("read", str(resolved)))
            return
        _claude_access_attempts.append(("write", str(resolved)))
        raise RealClaudeHomeWriteBlocked(
            f"test tried to write {resolved}; the suite must never write the "
            f"user's real Claude Code state (see tests/conftest.py W-CLAUDE — "
            f"route the path through vco_lib.paths.claude_user_dir())"
        )

    # W-STATE-FILES (v0.2.92 WP-Q2): the same refusal for PLAIN FILES under
    # the real `~/.vct`. The sqlite tripwire below covers `launcher.db` and
    # `hub.db` — a handle sqlite opens in C, which never passes through
    # Python's `open` — but `~/.vct` is not only databases: `hub.token`,
    # `hub.port`, `hub.pid`, `logs/**.jsonl`, the update lockfile and
    # `summary_backend_breaker.json` are ordinary files, and a caller that
    # resolved one of those with a hardcoded `Path.home() / ".vct"` would
    # have written the developer's live install with nothing to stop it.
    # The env redirect (`VCT_STATE_DIR`) is the first layer and steers every
    # caller that goes through `vco_lib.paths`; this is the second layer,
    # for the ones that do not — exactly the two-layer shape W-STATE and
    # W-CLAUDE already use.
    #
    # WRITES ONLY, deliberately — the asymmetry is the OPPOSITE of the
    # `~/.claude` leg above and is not an oversight. `~/.claude` records
    # reads because a test that branches on the maintainer's real global
    # config means something different on CI. `~/.vct` reads are routine
    # and harmless by construction: conftest itself reads `hub.port` /
    # `hub.token` at import to decide a module-level skip, and the sqlite
    # guard already lets read-only DB handles through for the same reason.
    # Recording them would red dozens of tests for no incident.
    if is_write:
        # os.rename's destination is args[1]; the mkstemp source already
        # matches for the ledger writers, the destination covers a plain
        # rename onto CLAUDE.md.
        for raw in (args[:2] if event == "os.rename" else args[:1]):
            ledger = None if _checkout_ledger_restoring[0] else _checkout_ledger_write(raw)
            if ledger is not None:
                _state_write_attempts.append(str(ledger))
                raise RealUserStateWriteBlocked(
                    f"test tried to write {ledger}; the suite must never render "
                    f"a deferral ledger or CLAUDE.md reminder into a checkout "
                    f"(see tests/conftest.py W-CHECKOUT-LEDGER — the writer "
                    f"resolved the checkout as its project/install root; give "
                    f"it a fixture root)"
                )
        in_checkout = _under_checkout_state(args[0])
        if in_checkout is not None:
            _state_write_attempts.append(str(in_checkout))
            raise RealUserStateWriteBlocked(
                f"test tried to write {in_checkout}; the suite must never write "
                f"a checkout's own install state (see tests/conftest.py "
                f"W-CHECKOUT-STATE — the install log is contained by "
                f"_contain_install_logs; anything else under state/ needs "
                f"install.PROJECT_ROOT pointed at tmp_path)"
            )
    resolved = _under_real_vct(args[0])
    if resolved is None or not is_write:
        return
    _state_write_attempts.append(str(resolved))
    raise RealUserStateWriteBlocked(
        f"test tried to write {resolved}; the suite must never write the "
        f"user's real launcher state (see tests/conftest.py W-STATE-FILES — "
        f"route the path through vco_lib.paths.vct_root_dir())"
    )


# Installed at IMPORT, not from a fixture, for two reasons: collection-time
# module-scope code already resolves these paths (six test files import
# `query_code_graph.py`, which reads `mcp-config.json` at module import), and
# `sys.addaudithook` is one-way by design — CPython has no removal API,
# because an audit hook a caller could pop would not be a guard. The
# `_ALLOW_REAL_STATE` check therefore lives INSIDE the hook rather than around
# its installation.
sys.addaudithook(_user_state_audit_hook)


#: Test files whose READ of the real `~/.claude` is owned by an in-flight work
#: package in this same cycle, keyed to the reason and the exact fix. Same
#: idiom (and same rule) as ``PENDING_MIGRATION`` in
#: ``tests/test_v0291_no_bare_prints_in_rust_crates.py``: **MUST be empty at
#: release-tag time** — the no-deferred-fixes rule applies to this list like
#: any other backlog.
#:
#: WRITES are NEVER exempt: an entry here only downgrades a de-hermeticising
#: READ from red to reported. The audit hook still refuses every write.
_CLAUDE_READ_PENDING_OWNER: dict = {
    # EMPTY, and must stay empty at release-tag time.
    #
    # The one historical entry (test_v0291_dogfood_deferral_selfclear.py) was
    # owed by vco_lib/doctor.py, which read `Path.home() / ".claude.json"`
    # inline so the VCT_USER_HOME_OVERRIDE redirect could not steer it. That
    # fix has LANDED (doctor.py resolves via vco_lib.paths.user_home()), so the
    # entry was deleted exactly as its own text instructed.
    #
    # An entry here downgrades the REAL-`~/.claude` READ guard to a warning for
    # one test file. The WRITE leg is never downgraded. Add one only with the
    # exact fix and its owner named in the reason string, and delete it in the
    # same change that lands the fix.
}


@pytest.fixture(autouse=True)
def _fail_test_that_touched_real_claude_home(request):
    """Turn a swallowed refusal — or any read of the real `~/.claude` — red.

    Sibling of ``_fail_test_that_tried_to_write_real_state``; kept separate
    rather than generalised because the two report different resources with
    different remediations, and that fixture is driven by hand by its own test.
    They share the drain-and-raise half (``_drain_and_report``).
    """
    del _claude_access_attempts[:]
    yield
    pending = request.node.fspath.basename in _CLAUDE_READ_PENDING_OWNER
    if pending:
        # Reported, not raised: the write leg is untouched, so the leak this
        # guard exists for is still hard-blocked for these files too.
        leftover = [a for a in _claude_access_attempts if a[0] != "read"]
        reads = [a for a in _claude_access_attempts if a[0] == "read"]
        del _claude_access_attempts[:]
        if reads:
            warnings.warn(
                f"{request.node.nodeid} read the real ~/.claude "
                f"({', '.join(sorted({p for _k, p in reads}))}) — known "
                f"pending item, see _CLAUDE_READ_PENDING_OWNER in "
                f"tests/conftest.py",
                UserWarning, stacklevel=1,
            )
        _claude_access_attempts.extend(leftover)
    _drain_and_report(_claude_access_attempts, _describe_claude_accesses)


def _describe_claude_accesses(attempts: list) -> str:
    writes = sorted({p for kind, p in attempts if kind == "write"})
    reads = sorted({p for kind, p in attempts if kind == "read"})
    detail = []
    if writes:
        detail.append("wrote: " + ", ".join(writes))
    if reads:
        detail.append("read: " + ", ".join(reads))
    return (
        "test touched the user's real ~/.claude (" + "; ".join(detail)
        + ") — route the path through vco_lib.paths.claude_user_dir() "
        "(or vco_lib.paths.user_home() for ~/.claude.json) so the conftest "
        "redirect can steer it"
    )


# ─── W-RL (v0.2.92, register item 28): the RL corpus home is STEERABLE ───
#
# The two guards above are RUNTIME tripwires: they fire when a test opens a
# file. This one is STRUCTURAL, and it exists because the leak it closes could
# never have tripped them.
#
# `RLDataLogger.DEFAULT_DIR` was `Path.home() / ".claude" / "retrieval_rl_data"`
# evaluated in the CLASS BODY, i.e. once at import. Two consequences, both
# measured before the fix:
#
#   * no override steered it — with `VCT_CLAUDE_DIR` *and* `VCT_STATE_DIR` both
#     pointing at temp dirs, it still resolved to the maintainer's real
#     `~/.claude/retrieval_rl_data`; and
#   * constructing `RLDataLogger()` with no arguments `mkdir(parents=True)`s
#     that directory, so the first test (or MCP subprocess, or paid-module
#     caller) to take the default would have created it under the real home.
#
# The audit hook would have caught the mkdir, but only if something took the
# default — nothing in the tree does today, so the loaded gun sat there
# silently. A guard that only fires on use is not enough for a default; this
# one asserts the RESOLVED VALUE itself, once per session, whether or not any
# test constructs a logger.
#
# It must also survive the thing that made the original bug invisible: the
# value being frozen at import. Asserting containment is exactly what proves
# it is not — the conftest redirect is established at conftest import, which
# happens AFTER `rl_logger` may already have been imported by a test module,
# so a frozen value cannot be inside the redirect. That is why this assertion
# bites rather than being a tautology.


class RealRlDataHomeNotRedirected(AssertionError):
    """`RLDataLogger`'s default corpus dir escaped the suite's redirect."""


def assert_rl_data_home_is_redirected(resolved: Path) -> None:
    """Raise unless ``resolved`` is inside the suite's ``~/.vct`` redirect.

    Split out from the fixture as a pure decision so its own test can drive it
    with the pre-v0.2.92 value and prove it FAILS — a guard nobody has watched
    fail is a guard nobody can trust (the W-STATE lesson: an isolation claim
    that expired silently).

    Cross-OS: pure ``Path`` containment via ``_is_inside``; no separator
    literal, no ``~`` expansion, no ``os.sep``. It compares against the
    redirect the conftest itself created, so it is correct on Windows, macOS
    and Linux without a per-OS branch.
    """
    if _is_inside(_VCO_STATE_REDIRECT, resolved):
        return
    raise RealRlDataHomeNotRedirected(
        f"RLDataLogger's default RL-data directory resolved to {resolved}, "
        f"which is outside the suite redirect {_VCO_STATE_REDIRECT}. It must "
        f"resolve LAZILY through vco_lib.paths.vct_root_dir() (see "
        f"claude_mcp_servers/rl_client/rl_logger.py::default_rl_data_dir). A "
        f"value computed in the class body freezes at import and no redirect "
        f"can steer it — that was register item 28, and it created "
        f"~/.claude/retrieval_rl_data on the real home."
    )


@pytest.fixture(scope="session", autouse=True)
def _guard_rl_data_home_is_redirected():
    """Assert the RL corpus default is steerable, once per session.

    Session-scoped and lazily importing, rather than run at conftest import:
    `claude_mcp_servers.rl_client` pulls in `pydantic` via its package
    `__init__`, and a missing optional dependency should fail the tests that
    need it, not collection of the entire suite.
    """
    if _ALLOW_REAL_STATE:
        yield
        return
    from claude_mcp_servers.rl_client.rl_logger import RLDataLogger

    assert_rl_data_home_is_redirected(RLDataLogger.DEFAULT_DIR)
    assert_rl_data_home_is_redirected(RLDataLogger.DEFAULT_PATH.parent)
    yield


def _weaviate_importable(python_exe: str) -> bool:
    """True iff `python_exe -c 'import weaviate'` succeeds. Soft: any spawn
    error (missing interpreter, timeout) is treated as not-importable."""
    try:
        r = subprocess.run(
            [python_exe, "-c", "import weaviate"],
            capture_output=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


@functools.lru_cache(maxsize=None)
def _resolve_analyzer_python_cached(vct_venv: str, install_root: str) -> str | None:
    """Resolution body, memoized on the env inputs that steer it (so a test that
    manipulates ``$VCT_VENV`` / ``$VCT_INSTALL_ROOT`` gets a fresh resolution
    rather than a stale cached path). The subprocess ``import weaviate`` probe is
    the expensive part; caching per-env avoids re-spawning it across the several
    analyzer-spawning tests in one run."""
    candidates: list[str] = []

    def _venv_pythons(venv_dir: Path) -> list[str]:
        return [
            str(venv_dir / "bin" / "python"),
            str(venv_dir / "bin" / "python3"),
            str(venv_dir / "Scripts" / "python.exe"),
        ]

    if vct_venv:
        candidates.extend(_venv_pythons(Path(vct_venv)))
        candidates.append(vct_venv)  # in case $VCT_VENV is the python itself

    if install_root:
        candidates.extend(_venv_pythons(Path(install_root) / ".venv"))

    candidates.extend(_venv_pythons(_REPO_ROOT / ".venv"))

    for cand in candidates:
        if Path(cand).exists() and _weaviate_importable(cand):
            return cand

    # Last resort: the pytest runner's own interpreter, but ONLY if it can
    # import weaviate (the canonical case — the suite runs under the VCO venv).
    if _weaviate_importable(sys.executable):
        return sys.executable

    return None


def resolve_analyzer_python() -> str | None:
    """v0.2.84 PLAN-v0284 (review T-2, one-concern-one-home): resolve the Python
    interpreter that tests must use to spawn ``analyze_code_graph.py`` and other
    scripts that ``import weaviate`` at module load.

    Bare ``shutil.which("python3")`` resolves the SYSTEM python, which on most
    machines (and CI without a global weaviate-client) fails the analyzer's
    module-level ``import weaviate`` — the analyzer then exits 1 with
    "weaviate-client not installed" BEFORE reaching the G5 worktree guard, so the
    g5-guard tests observed the wrong exit/stderr (false red).

    Resolution order (mirrors ``templates/hooks/_lib/resolve-vco-venv.sh`` tiers
    1→2→4, the canonical VCO-venv chain), returning the FIRST candidate whose
    interpreter can ``import weaviate``:

      1. ``$VCT_VENV`` explicit override — ``$VCT_VENV/bin/python`` (POSIX) /
         ``$VCT_VENV/Scripts/python.exe`` (Windows).
      2. ``$VCT_INSTALL_ROOT/.venv`` — launcher-provided canonical venv.
      3. ``<repo>/.venv`` — orchestrator-clone fallback.
      4. ``sys.executable`` — the interpreter running pytest, IF it can import
         weaviate (the suite is meant to run under the VCO venv, so this is the
         common hit).

    Returns the resolved interpreter path, or ``None`` when NONE can import
    weaviate — callers must ``pytest.skip`` with a clear reason rather than
    spawn a python that will crash at import and yield a misleading result.
    """
    return _resolve_analyzer_python_cached(
        os.environ.get("VCT_VENV", "").strip(),
        os.environ.get("VCT_INSTALL_ROOT", "").strip(),
    )


@pytest.fixture(scope="session", autouse=True)
def _guard_repo_tracked_files_against_install_pollution():
    """Restore the repo's tracked ``CLAUDE.md`` + remove a repo-root
    ``UPDATE_DEFERRED.md`` after the test session.

    Several tests run the real ``install.py --update`` as a subprocess.
    install.py's orchestrator-self step materializes
    ``<install_root>/CLAUDE.md`` and the deferral flow writes
    ``<install_root>/.claude/context/UPDATE_DEFERRED.md`` — and ``install_root``
    resolves to the directory install.py LIVES in (this repo), regardless of
    the subprocess cwd. So those tests splice a ``vco-deferral-reminder`` block
    into the repo's TRACKED ``CLAUDE.md`` and drop a (gitignored)
    ``UPDATE_DEFERRED.md``. The ``CLAUDE.md`` mutation is the real hazard: it is
    a tracked file, so a later ``git add -A`` could commit install cruft into
    the public repo (which is NOT an installed clone and must carry no install
    artifacts).

    Since v0.2.97 such a write no longer passes silently: W-CHECKOUT-LEDGER
    refuses it in-process at the write and reds the test during which a
    subprocess made it. This session-scoped fixture remains the clean-up
    behind those reds: it snapshots at session start and restores / removes at
    session end, so even a red run never leaves the tracked file dirty. Best
    practice for new tests remains: run install.py with
    ``--skip-materialize-claude-dir`` or target a tmp install root. Soft-fail:
    cleanup errors never fail the session.

    The ledger is removed as a PAIR (``UPDATE_DEFERRED.md`` AND its ``.json``
    source of truth). Removing only the Markdown is how a 2026-09-10 row
    survived for two weeks: the next writer that read the ledger re-rendered
    the ``.md`` — and the CLAUDE.md reminder — from the leftover ``.json``.
    """
    repo_root = Path(__file__).resolve().parent.parent
    claude_md = repo_root / "CLAUDE.md"
    context_dir = repo_root / ".claude" / "context"
    ledger_files = (context_dir / "UPDATE_DEFERRED.md", context_dir / "UPDATE_DEFERRED.json")

    claude_before = claude_md.read_bytes() if claude_md.is_file() else None
    ledger_existed = {path: path.is_file() for path in ledger_files}

    try:
        yield
    finally:
        _checkout_ledger_restoring[0] = True
        try:
            try:
                if claude_before is not None:
                    if not claude_md.is_file() or claude_md.read_bytes() != claude_before:
                        claude_md.write_bytes(claude_before)
                elif claude_md.is_file():
                    claude_md.unlink()  # didn't exist before the session
            except OSError:
                pass
            for path, existed in ledger_existed.items():
                try:
                    if not existed and path.is_file():
                        path.unlink()
                except OSError:
                    pass
        finally:
            _checkout_ledger_restoring[0] = False


@pytest.fixture(scope="session", autouse=True)
def _rootless_embedding_root_never_resolves_the_checkout():
    """PREVENT the pollution the fixture above only repairs.

    ``EmbeddingService.for_project()`` ends by reconciling the deferral ledger
    of the root it resolved — ``_clear_failure_deferral`` on success,
    ``_write_failure_deferral`` on failure — and reconciling a ledger REWRITES
    ``<root>/CLAUDE.md`` (an actionable entry ⇒ the ``vco-deferral-reminder`` block
    is spliced in; none ⇒ it is stripped). ``_detect_project_root`` falls back to
    the nearest MARKED project at or above the cwd (``.claude/settings.json``
    or ``.claude/env``; before v0.2.102 any cwd holding a ``.claude/``), and
    pytest's cwd is a checkout — whose ``CLAUDE.md`` is TRACKED, and which is
    marked as soon as it has been installed (a developer's checkout).

    So every rootless ``for_project()`` anywhere in the suite edited a
    versioned file mid-run. The guard above restores it at session END, which
    is why a completed run looked clean and only an in-flight ``git status``
    (or a killed run) showed ``M CLAUDE.md``. Repairing at the end is not the
    same as not doing it: a suite that is interrupted, or read concurrently by
    another agent's ``git status``, still sees the damage.

    ONE home rather than N call sites, deliberately: the offenders are not a
    fixed list. Because the strip is idempotent, only the FIRST of them is
    observable in any given run — so "fix the file the watcher named" would
    have to be repeated for an unknown number of rounds and could never be
    proven complete. Routing the ROOTLESS answer is complete by construction.

    An EXPLICIT ``project_root=`` is delegated to the real resolver untouched,
    so every test that passes one still exercises real resolution. A test that
    needs the genuine rootless behaviour captures the function at import time
    (see ``tests/test_v0294_no_test_writes_repo_root_claude_md.py``), which
    predates this patch.

    An in-process patch cannot reach a CHILD; children are contained at the
    seams that build their environment, not here. ``tests/common/child_env.py``
    pins ``KG_BASE_DIR`` at a throwaway directory — the key
    ``_detect_project_root`` consults FIRST, ahead of ``$VCT_ORCHESTRATOR_ROOT``,
    so the import pin that helper exists for is untouched. Exporting the same
    key from THIS fixture was tried and reverted: it is read by more than the
    project-root resolver, and ``tests/test_v0289_kg_sync_project_root.py``
    pins its precedence against a subprocess — a session-wide value makes those
    assertions untestable.

    Two cases the ``KG_BASE_DIR`` lever cannot reach, each handled at its call
    site: a child handed an EXPLICIT root (``analyze_code_graph.py`` passes
    ``$VCT_ORCHESTRATOR_ROOT`` straight into ``for_project()``, and an explicit
    argument outranks both env vars), and a child spawned with a hand-built env
    that never went through ``child_env``.
    """
    from unittest.mock import patch

    import vco_lib.embedding_service as _es_mod

    sentinel = Path(tempfile.mkdtemp(prefix="vco-rootless-project-root-"))
    _real_detect = _es_mod._detect_project_root

    def _detect_into_sentinel(explicit=None):
        return _real_detect(explicit) if explicit is not None else sentinel

    with patch.object(_es_mod, "_detect_project_root", _detect_into_sentinel):
        yield


# Test files that explicitly exercise the hub-resolver and MUST run with
# the gate UNSET (so `vco_lib.project_config.resolve` reaches its HTTP
# probe + their mock-patches actually fire). The autouse fixture below
# clears the env var for these files; sets it for everyone else.
_RESOLVER_OPT_OUT_FILES = frozenset({
    # Tests that mock or call resolve() directly and need the production
    # code path to NOT short-circuit:
    "test_caller_migration_step18.py",
    "test_project_resolution.py",
    "test_project_config.py",       # v0.2.46: also exercises resolve() directly
})


@pytest.fixture(autouse=True)
def _disable_hub_resolver_in_tests(request):
    """Force ``_try_resolve_project_config`` to fall through to env-only
    resolution for tests that DON'T explicitly exercise the resolver.

    The KG / access-list / diagrams / shared-KG cluster (~26 tests across
    6+ files) needs env-only resolution to keep their injected env vars
    intact. The resolver-test cluster (`test_caller_migration_step18.py`,
    `test_project_resolution.py`, `test_project_config.py`) needs the
    resolver enabled so their ``mock.patch("vco_lib.project_config.
    resolve", ...)`` calls have an effect. We discriminate by test file
    name; the opt-out list above is the canonical record of "tests that
    test the hub-resolver itself".

    The fixture restores the prior env state in its finally block (so a
    test that sets the var itself isn't broken by this fixture).
    """
    test_file = request.node.fspath.basename
    if test_file in _RESOLVER_OPT_OUT_FILES:
        # Resolver tests: ensure the env var is NOT set so the production
        # code's guard doesn't short-circuit.
        prev = os.environ.pop("VCT_DISABLE_HUB_RESOLVER", None)
        try:
            yield
        finally:
            if prev is not None:
                os.environ["VCT_DISABLE_HUB_RESOLVER"] = prev
    else:
        # Default path: env-only resolution. Set the var if it wasn't
        # already; restore the prior value (which may be None) afterward.
        prev = os.environ.get("VCT_DISABLE_HUB_RESOLVER")
        os.environ["VCT_DISABLE_HUB_RESOLVER"] = "1"
        try:
            yield
        finally:
            if prev is None:
                os.environ.pop("VCT_DISABLE_HUB_RESOLVER", None)
            else:
                os.environ["VCT_DISABLE_HUB_RESOLVER"] = prev


# Test files that EXPLICITLY exercise the real hub poster (``post_rl_event`` /
# ``post_rl_prune``) against a mock HTTP server and assert the POST happens — the
# WP-R hermeticity guard must be OFF for these so their mock-hub round-trip fires.
# This is the sibling of ``_RESOLVER_OPT_OUT_FILES`` for the hub-write axis; keep
# it explicit so an accidentally-broken poster test surfaces loudly.
_RL_HUB_WRITE_OPT_OUT_FILES = frozenset({
    "test_v0247_hub_writer.py",  # directly tests post_rl_event/post_rl_prune HTTP
})


@pytest.fixture(autouse=True)
def _disable_rl_hub_writes_in_tests(request):
    """WP-R (2026-07-22): make RL telemetry hermetic — no test may write into the
    real ``~/.vct/launcher.db`` ``rl_events`` table via vct-hub.

    Root cause this closes: several suites drive a REAL code-search entry point
    (``search_code_graph`` MCP tool, ``CodeGraphQuery.search_by_concept`` CLI)
    with only Weaviate + the embedder stubbed. Those entry points call the
    SHARED retrieval-telemetry emitter, which — when a local launcher hub is
    running and ``RL_LOCAL_LOGGING_DISABLED`` is unset (the default in a bare
    test run) — POSTs the fixture event to the live hub. Result: FIXTURE junk
    (dim 3/4 codesage ``code_hook``/``code_search`` events with titles like
    ``a.f`` / ``b.g`` / ``mod.self_fn``) landed in the live ``rl_events`` table
    on EVERY test run — thousands of accumulated junk rows plus a fresh trickle
    each run on any install where the hub is up during tests.

    The structural fix is hermeticity: this autouse fixture sets
    ``RL_HUB_POST_DISABLED=1`` for the WHOLE suite, which the sole real-hub
    poster (``claude_mcp_servers.rl_client.hub_writer`` — both ``post_rl_event``
    and ``post_rl_prune``) honours by short-circuiting to its "event lost"
    soft-fail return. Tests that WANT to assert the emitted envelope already
    inject a fake ``hub_post_fn`` into ``RLTelemetryWriter`` (e.g. the G3 / R2-11
    / telemetry-triple suites) — those are unaffected because they never reach
    the default poster. This mirrors the sibling
    ``_disable_hub_resolver_in_tests`` convention (an autouse env-hardening
    fixture is how this repo isolates the hub from tests).

    Belt-and-braces: ``hub_writer`` ALSO checks ``PYTEST_CURRENT_TEST`` directly,
    so any test that reaches the poster is covered even if this fixture were
    somehow bypassed. Because that leg is unconditional under pytest, the files
    in ``_RL_HUB_WRITE_OPT_OUT_FILES`` — which DO want to exercise the real
    poster against a mock hub — receive a ``VCT_HUB_ALLOW_TEST_POST=1`` sentinel
    that ``hub_writer._in_test_context`` treats as an explicit override, so those
    (and only those) files bypass BOTH legs. The fixture restores the prior env
    in ``finally`` so a test that sets the vars itself isn't clobbered.
    """
    test_file = request.node.fspath.basename
    if test_file in _RL_HUB_WRITE_OPT_OUT_FILES:
        # Poster-under-test: clear the disable AND set the explicit override so
        # the PYTEST_CURRENT_TEST leg is neutralised for this file's mock-hub
        # round-trip assertions.
        prev_disable = os.environ.pop("RL_HUB_POST_DISABLED", None)
        prev_allow = os.environ.get("VCT_HUB_ALLOW_TEST_POST")
        os.environ["VCT_HUB_ALLOW_TEST_POST"] = "1"
        try:
            yield
        finally:
            if prev_disable is not None:
                os.environ["RL_HUB_POST_DISABLED"] = prev_disable
            if prev_allow is None:
                os.environ.pop("VCT_HUB_ALLOW_TEST_POST", None)
            else:
                os.environ["VCT_HUB_ALLOW_TEST_POST"] = prev_allow
        return
    prev = os.environ.get("RL_HUB_POST_DISABLED")
    os.environ["RL_HUB_POST_DISABLED"] = "1"
    try:
        yield
    finally:
        if prev is None:
            os.environ.pop("RL_HUB_POST_DISABLED", None)
        else:
            os.environ["RL_HUB_POST_DISABLED"] = prev


# Test files that MUST see the AMBIENT `WEAVIATE_URL` — the live-backend tests
# a shipped gate runs on purpose. The W-WEAVIATE pin stands aside for these;
# every other file gets the unroutable sentinel. Sibling of
# `_RESOLVER_OPT_OUT_FILES` for the backend-URL axis, kept explicit so a live
# gate that stops reaching its backend surfaces here rather than silently.
#
# Add a file only when a shipped gate or CI job invokes it AGAINST a real
# backend, and only when it creates and drops its OWN uniquely-named classes.
#
#   * `test_v0246_v46b_live_ci10_diff_gate.py` — `scripts/pre-ship-check.sh`
#     Section 5 runs it with the ambient env ("live diff-gate fetches stored
#     hashes correctly", "live prune deletes stale rows"). Pinned over, it
#     would SKIP, pytest would exit 0, and the gate would print PASS for a run
#     that asserted nothing. Creates `V46BTestDiffGate<hex>` /
#     `V46BTestPrune<hex>` in setUp, drops them in tearDown.
#   * `test_v0246_kg_sync_live.py` — the sibling that file's docstring names:
#     the same round-trip against `vco_lib.kg_sync`, same create/drop
#     discipline.
#   * `test_codegraph_retrieval_quality_smoke.py` — `installer-smoke.yml`'s X-2
#     step runs it with `WEAVIATE_URL=http://localhost:8081` against the job's
#     own Weaviate. Read-only (queries); it creates nothing.
#   * `test_v0294_live_weaviate_optin_canary.py` — NOT a live test. It is the
#     wiring proof that this stand-aside actually fires: a list nobody can
#     observe is a list that can silently stop working. It asserts the process
#     sees the ambient value and touches no backend.
#
# Deliberately NOT here — the live-CAPABLE files no shipped gate invokes:
# `test_weaviate_schema.py::LiveSchemaMigrationTest` (creates + drops
# `VCO218SchemaTest`), `test_weaviate_tombstone_skip_on_unchanged_vector.py`
# (`VcoD2ScratchTombstone`), `test_vco_lib_migrate.py::LiveMigrateIntegration`,
# and the code-graph live-gated set (`test_analyze_code_graph_retry_cap.py`,
# `test_codegraph_hook_gates_v0270.py`, `test_codegraph_cli_readpath_v0270.py`,
# `test_codegraph_single_file_scope.py`, `test_embedding_enrichment.py`'s live
# class). They skip cleanly without a backend — which is what they already do
# on a CI runner — and several of them CREATE classes on whatever instance they
# find. Measured: before this pin, three of them were writing scratch classes
# into the maintainer's live Weaviate on every full-suite run, reaching it
# through the popped-`WEAVIATE_URL` leak described above even when the
# command line named the sentinel. Containing them by default is the point.
# A developer who wants them live runs with `VCO_TEST_ALLOW_REAL_STATE=1`, the
# one hatch for "run against my real install".
#
# v0.2.102 W6-B2 last round — the stand-aside is OPT-IN, never ambient. Before,
# a listed file got the ambient value unconditionally, and a developer shell
# (or a Claude Code session, whose `.claude/settings.json` env exports
# `WEAVIATE_URL=http://localhost:8081`) therefore reached the LIVE Weaviate on
# every plain full-suite run — measured: `test_codegraph_retrieval_quality_smoke`
# queried localhost:8081. A listed file now sees the ambient value ONLY when
# the run sets `VCO_TEST_LIVE_WEAVIATE=1` (the installer-smoke X-2 step and
# `scripts/pre-ship-check.sh` Section 5 do) or `VCO_TEST_ALLOW_REAL_STATE=1`;
# otherwise it is pinned like every other file and its live legs skip.
#
# v0.2.102 W6-K (owner ruling 2026-10-11) — the READ-ONLY smoke files are
# exempt from that opt-in again: read-only access to the live Weaviate is
# SAFE, so `test_codegraph_retrieval_quality_smoke` (queries only, creates
# nothing — asserted by a schema-class snapshot around its live leg) and the
# opt-in canary see the ambient value UNCONDITIONALLY, on a plain full-suite
# run included. The two write-capable files (they create + drop their own
# uniquely-named classes) KEEP the opt-in requirement — the W6-B2 concern
# stands for anything that can CREATE state on a live backend.
_LIVE_WEAVIATE_OPTIN_ENV = "VCO_TEST_LIVE_WEAVIATE"
_LIVE_WEAVIATE_OPTED_IN = os.environ.get(_LIVE_WEAVIATE_OPTIN_ENV, "") not in ("", "0", "false")

_LIVE_WEAVIATE_OPT_OUT_FILES: frozenset = frozenset({
    "test_v0246_v46b_live_ci10_diff_gate.py",
    "test_v0246_kg_sync_live.py",
    "test_codegraph_retrieval_quality_smoke.py",
    "test_v0294_live_weaviate_optin_canary.py",
})

#: The READ-ONLY members of the list above (owner 2026-10-11: read-only live
#: access is safe; the ambient URL reaches them without any opt-in env).
_LIVE_WEAVIATE_READONLY_FILES: frozenset = frozenset({
    "test_codegraph_retrieval_quality_smoke.py",
    "test_v0294_live_weaviate_optin_canary.py",
})


def _weaviate_url_pin_for(test_file: str) -> "str | None":
    """The value `WEAVIATE_URL` must carry for *test_file*; `None` = remove it.

    Pure and importable, so both branches are provable without a backend
    (`tests/test_v0294_fixture_class_guard.py` drives it directly).
    """
    if test_file in _LIVE_WEAVIATE_READONLY_FILES:
        return _AMBIENT_WEAVIATE_URL
    if _ALLOW_REAL_STATE or (_LIVE_WEAVIATE_OPTED_IN and test_file in _LIVE_WEAVIATE_OPT_OUT_FILES):
        return _AMBIENT_WEAVIATE_URL
    return _fixture_guard.UNROUTABLE_SENTINEL_URL


class WeaviateUrlLeak(AssertionError):
    """A test left ``WEAVIATE_URL`` at a value the pin did not give it."""


def _weaviate_url_leak(test_file: str, expected: "str | None") -> "str | None":
    """The loud message when the process env no longer carries *expected* —
    the pin's decision for *test_file* — or None when it does. Pure, so the
    guard is provable without a failing test (``tests/test_v0294_fixture_
    class_guard.py``)."""
    seen = os.environ.get("WEAVIATE_URL")
    if seen == expected:
        return None
    return (
        f"{test_file} left WEAVIATE_URL={seen!r} (the pin is {expected!r}). A test "
        "that changes it must restore it exactly (monkeypatch / mock.patch.dict, or "
        "pop the key it added) — a leaked or REMOVED value lets every later test, "
        "and every child it spawns, resolve a live backend. Live tests opt in with "
        f"{_LIVE_WEAVIATE_OPTIN_ENV}=1."
    )


@contextlib.contextmanager
def _weaviate_url_applied_for(test_file: str):
    """Apply :func:`_weaviate_url_pin_for`'s decision, then restore.

    ONE application point for the two moments that need it — module IMPORT
    (collection) and test EXECUTION — so a file cannot be pinned at one and
    ambient at the other, which is exactly the bug this replaced.
    """
    prev = os.environ.get("WEAVIATE_URL")
    target = _weaviate_url_pin_for(test_file)
    if target is None:
        os.environ.pop("WEAVIATE_URL", None)
    else:
        os.environ["WEAVIATE_URL"] = target
    try:
        yield target
    finally:
        if prev is None:
            os.environ.pop("WEAVIATE_URL", None)
        else:
            os.environ["WEAVIATE_URL"] = prev


class _AmbientWeaviateUrlModule(pytest.Module):
    """A test module imported with the AMBIENT `WEAVIATE_URL` restored.

    The import-time pin at the top of this file governs collection, and the
    stand-aside used to live only in the per-test fixture — so an opt-out file
    that resolves the URL at MODULE scope (both pre-ship live files do: a
    module-level `WEAVIATE_URL = os.environ.get(...)` feeding an
    `@unittest.skipUnless(_weaviate_reachable(), ...)` evaluated at import)
    saw the sentinel, skipped, and `scripts/pre-ship-check.sh` printed PASS for
    a leg that asserted nothing. A green gate measuring nothing is worse than
    a red one.

    `collect()` is where pytest imports the module (`self.obj`), so wrapping it
    puts the env in place for exactly that window and nothing wider.
    """

    def collect(self):
        with _weaviate_url_applied_for(self.path.name):
            return list(super().collect())


def _module_needs_ambient_weaviate_url(module_name: str) -> bool:
    """Does *module_name* have to be IMPORTED with the ambient URL?

    Split out from the hook so both branches are testable without building a
    pytest collector, and so the decision comes from the SAME frozenset the
    per-test fixture uses — one list, two moments.
    """
    return module_name in _LIVE_WEAVIATE_OPT_OUT_FILES


def pytest_pycollect_makemodule(module_path, parent):
    """Route the opt-out files through the ambient-URL module collector.

    Returning `None` for everything else keeps pytest's default collector — the
    blast radius is exactly `_LIVE_WEAVIATE_OPT_OUT_FILES` and no other file.
    """
    if _module_needs_ambient_weaviate_url(module_path.name):
        return _AmbientWeaviateUrlModule.from_parent(parent, path=module_path)
    return None


@pytest.fixture(autouse=True)
def _pin_claude_project_dir(request):
    """W-PROJECT-DIR: re-establish the scratch project for EVERY test (see the
    import-time block). Opt-out files see the key ABSENT — they assert the
    fallback rungs — and get the ambient value restored afterwards."""
    if _ALLOW_REAL_STATE:
        yield
        return
    prev = os.environ.get("CLAUDE_PROJECT_DIR")
    pinned = _claude_project_dir_pin_for(request.node.fspath.basename)
    if pinned is None:
        os.environ.pop("CLAUDE_PROJECT_DIR", None)
    else:
        os.environ["CLAUDE_PROJECT_DIR"] = pinned
    try:
        yield
    finally:
        if prev is None:
            os.environ.pop("CLAUDE_PROJECT_DIR", None)
        else:
            os.environ["CLAUDE_PROJECT_DIR"] = prev


@pytest.fixture(autouse=True)
def _drop_agent_run_env():
    """v0.2.106: `VCT_AGENT_ID` (and `VCT_BRIEF_TOOL_USE_ID`, the same
    per-run discipline) is written straight into `os.environ` by the context
    router on every run (one run per process in production), so a test that
    drives `router.main` in-process leaves it set and every later
    `stage_pending` of the suite tags its pending file with that test's
    agent id — the same leak class as `VCT_TRANSCRIPT_PATH` (the fixture
    below). Cleared before and after every test."""
    os.environ.pop("VCT_AGENT_ID", None)
    os.environ.pop("VCT_BRIEF_TOOL_USE_ID", None)
    try:
        yield
    finally:
        os.environ.pop("VCT_AGENT_ID", None)
        os.environ.pop("VCT_BRIEF_TOOL_USE_ID", None)


@pytest.fixture(autouse=True)
def _drop_staging_transcript_env():
    """v0.2.106: `VCT_TRANSCRIPT_PATH` is the per-run channel through which
    the context router hands `citation_pending.stage_pending` its chat's
    transcript. The router writes it straight into `os.environ` (one run per
    process in production), so a test that drives `router.main` in-process
    would leave it set, and every later `stage_pending` of the suite would
    record that test's (soon deleted) transcript. Cleared before and after
    every test."""
    os.environ.pop("VCT_TRANSCRIPT_PATH", None)
    try:
        yield
    finally:
        os.environ.pop("VCT_TRANSCRIPT_PATH", None)


@pytest.fixture(autouse=True)
def _pin_code_embed_url():
    """W-CODE-EMBED: re-establish the code-embed pin for EVERY test.

    Per-test re-establishment for the same reason the Weaviate pin has it: a
    test that sets `CODE_EMBED_SERVICE_URL` itself and restores by
    `os.environ.update(backup)` cannot REMOVE a key the backup lacked, so one
    such test would un-pin everything after it.
    """
    if _ALLOW_REAL_STATE:
        yield
        return
    prev = {k: os.environ.get(k) for k in _CODE_EMBED_URL_KEYS}
    for key in _CODE_EMBED_URL_KEYS:
        os.environ[key] = _fixture_guard.UNROUTABLE_SENTINEL_URL
    try:
        yield
    finally:
        for key, value in prev.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class LocalhostPinLeak(AssertionError):
    """A test left a pinned localhost-backend key changed."""


def _localhost_pin_leak(where: str) -> "str | None":
    """The loud message when a pinned backend key differs from its pin, or
    None. Pure (reads os.environ only), like the identity and WEAVIATE_URL
    guards."""
    changed = [(key, want, os.environ.get(key))
               for key, want in _PINNED_LOCALHOST_KEYS
               if os.environ.get(key) != want]
    if not changed:
        return None
    detail = ", ".join(f"{key}: {got!r} (pin {want!r})"
                       for key, want, got in changed)
    return (
        f"{where} left a pinned localhost-backend env key changed ({detail}). "
        "These keys route every backend client — a leaked GRPC_PORT / "
        "WEAVIATE_GRPC_PORT pair does not fail here but as an "
        "order-dependent refusal in a LATER test (v0.2.105 R2 item 8c: "
        "\"Weaviate's HTTP and gRPC ports must differ\" in a test that "
        "never touches ports). Restore them exactly (monkeypatch / "
        "mock.patch.dict(os.environ))."
    )


@pytest.fixture(autouse=True)
def _pin_localhost_default_backends(request):
    """W-TRANSPORT / W-OLLAMA / W-HUB-PORT: re-establish the pins for EVERY
    test (see the import-time block). Same reason as the Weaviate pin: a test
    that sets one of these keys itself and restores by
    ``os.environ.update(backup)`` cannot remove a key the backup lacked, so
    one such test would un-pin everything after it.

    v0.2.105 fix round 3 (item 8c): the same fail-the-leaker-by-name
    contract ``_pin_weaviate_url`` and the W-IDENTITY guard use. The pin
    used to be re-established SILENTLY, so a leaked ``GRPC_PORT`` never
    failed the test that leaked it — only a later victim, order-dependent
    (review B-LOW-2). Monkeypatch and the test's own restores have torn
    down by now: anything but the pin is this test's leak."""
    if _ALLOW_REAL_STATE:
        yield
        return
    prev = {k: os.environ.get(k) for k, _ in _PINNED_LOCALHOST_KEYS}
    for key, value in _PINNED_LOCALHOST_KEYS:
        os.environ[key] = value
    leak = None
    try:
        yield
    finally:
        if not _ALLOW_REAL_STATE:
            leak = _localhost_pin_leak(request.node.nodeid)
        for key, value in prev.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    if leak:
        raise LocalhostPinLeak(leak)


# ─── Embed-service cache globals (v0.2.105 fix round 2: test isolation) ────
#
# `_get_embedding_service` (weaviate_mcp/kg_query_core.py, rebound into
# weaviate_mcp/server) keeps its cache and retry-window state as MODULE
# GLOBALS on the server object: `_cached_embed_service`,
# `_embed_service_construction_failed_at`, `_embed_service_construction_error`
# and `_embed_record_checked_at`. A test that drives a REAL construction —
# which under this suite's pins ALWAYS fails, no embedding backend is
# reachable — leaves `_embed_service_construction_failed_at` at
# `time.monotonic()`, and every test that runs inside the 10 s retry window
# then gets `None` from the accessor instead of the rebuild it asserts.
# Demonstrated pairwise (v0.2.105 R2, item 8):
#   test_v0272_pregate_audit_fixes.py::test_b2_excluded_file_candidates_culled_pre_trim
#   (drives the CLI search → a real construction failure) poisons
#   test_v02102_code_embed_preferences_readers.py::TestFinalRoundLows::
#   test_a_long_lived_mcp_rebuilds_its_service_when_the_record_flips
# — order-dependent, timing-bounded, invisible when the two files run apart.
# The item's OTHER order pair (a1) has its polluter in the same
# code_embed_preferences file — its tests monkeypatch these very globals
# (test_v02102_code_embed_preferences_readers.py:890-891) and a later test
# in that file reads them; analyzed, same mechanism, covered by this same
# reset (it was not reproduced as a standalone order, unlike a2).
# Reset after EVERY test, on every loaded module object that really holds
# the name in its OWN __dict__ — vars() only, never getattr/setattr:
# kg_query_core has a module-level __getattr__ delegating to the server,
# and a setattr through it would CREATE a shadowing attribute on the
# delegating module instead of resetting anything.
_EMBED_SERVICE_CACHE_DEFAULTS: tuple = (
    ("_cached_embed_service", None),
    ("_embed_service_construction_failed_at", 0.0),
    ("_embed_service_construction_error", ""),
    ("_embed_record_checked_at", 0.0),
    # Same class, different global: `server` freezes `CLAUDE_PROJECT_DIR` at
    # import into `_MODULE_LOAD_WORKSPACE` (the workspace-drift backstop). A
    # test that imports it first under its own tmp workspace would otherwise
    # make every later store/search call refuse as "workspace drift" (v0.2.105
    # final gate, shard order). "" is the backstop's "spawned without a
    # workspace" no-op; tests of the backstop set it themselves.
    ("_MODULE_LOAD_WORKSPACE", ""),
)
_EMBED_SERVICE_CACHE_MODULES: tuple = (
    "weaviate_mcp.server",
    "claude_mcp_servers.weaviate_mcp.server",
    "weaviate_mcp.kg_query_core",
    "claude_mcp_servers.weaviate_mcp.kg_query_core",
)


@pytest.fixture(autouse=True)
def _reset_embed_service_cache_globals():
    yield
    for _key in _EMBED_SERVICE_CACHE_MODULES:
        _mod = sys.modules.get(_key)
        if _mod is None:
            continue
        _mvars = vars(_mod)
        for _name, _default in _EMBED_SERVICE_CACHE_DEFAULTS:
            if _name in _mvars:
                _mvars[_name] = _default


# ─── W-IDENTITY (v0.2.104): no test leaves the project IDENTITY env behind ───
#
# The v0.2.104 merge-only failure: `test_kg_access_helper_module.py` popped
# `PROJECT_NAME` / `CODE_GRAPH_PROJECT` in `setUp` and never put them back, so a
# test several files later resolved a different project — passing alone,
# failing only in the merged order. The R3 review then found ten more files
# with the same shape (`_fresh_server`-style helpers SETTING `KG_COLLECTION` &
# co. with no restore). These keys decide WHICH project's collections every
# resolver touches, so a leak is never cosmetic.
#
# The guard rides on the per-test `_pin_weaviate_url` (the WEAVIATE_URL guard,
# same moment, same "fail the test that did it, by name" contract), plus a
# MODULE-scope twin (state a `setUpClass` / module fixture set and its teardown
# did not undo) and a COLLECTION-time check (a module that changes them at
# IMPORT, which would poison every file collected after it). Each one restores
# the snapshot after reporting, so one leak fails one test, not the rest of the
# session. Restore exactly with `monkeypatch`, `mock.patch.dict(os.environ)` or
# `tests.common.env` (`IsolatedTestCase`, `isolated_process_state`,
# `process_state_fixture`).
_IDENTITY_ENV_KEYS: tuple = (
    "PROJECT_NAME",
    "CODE_GRAPH_PROJECT",
    "KG_COLLECTION",
    "SHARED_KG_COLLECTION",
    "DEVELOPMENT_COLLECTION",
    "VCT_KG_ACCESS_LIST",
    "VCT_CODE_GRAPH_ACCESS_LIST",
)


class IdentityEnvLeak(AssertionError):
    """A test (or test module) left a project-identity env key changed."""


def _identity_env_snapshot() -> "dict[str, str | None]":
    return {k: os.environ.get(k) for k in _IDENTITY_ENV_KEYS}


def _identity_env_leak(where: str, before: "dict[str, str | None]") -> "str | None":
    """The loud message when any identity key differs from *before*, or None.
    Pure (reads os.environ only), so both branches are provable directly."""
    changed = [(k, v, os.environ.get(k)) for k, v in before.items() if os.environ.get(k) != v]
    if not changed:
        return None
    detail = ", ".join(f"{k}: {old!r} -> {new!r}" for k, old, new in changed)
    return (
        f"{where} left project-identity env changed ({detail}). These keys pick "
        "the project every resolver and child process uses; restore them exactly "
        "(monkeypatch / mock.patch.dict(os.environ) / tests.common.env "
        "IsolatedTestCase or process_state_fixture)."
    )


def _restore_identity_env(before: "dict[str, str | None]") -> None:
    for key, value in before.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


@pytest.fixture(scope="module", autouse=True)
def _identity_env_module_guard(request):
    """W-IDENTITY at MODULE scope: torn down after every class fixture, so a
    ``setUpClass`` (or a module fixture) whose teardown forgot a key is named
    here — the per-test guard cannot see it, the class set it before the
    first test's snapshot.

    Constraint this relies on: every session-scoped fixture lives in this
    conftest and is ``autouse=True``, so all of them are set up before the
    first module guard snapshots. A session- or package-scoped fixture that
    sets an identity key and is first instantiated INSIDE a module would be
    read here as that module's leak and undone for the rest of the session
    — keep such a fixture autouse in this file (none exists elsewhere under
    ``tests/`` today)."""
    before = _identity_env_snapshot()
    yield
    leak = None if _ALLOW_REAL_STATE else _identity_env_leak(request.node.nodeid, before)
    _restore_identity_env(before)
    if leak:
        raise IdentityEnvLeak(leak)


@pytest.hookimpl(hookwrapper=True)
def pytest_make_collect_report(collector):
    """W-IDENTITY at COLLECTION: a test module whose IMPORT changes an
    identity key fails to collect (and the key is restored), instead of
    silently re-pointing every file collected after it. When the import
    ALSO failed, its own error is kept and the leak is appended to it — the
    import error is usually the cause, and hiding it would hide the fix."""
    if not isinstance(collector, pytest.Module) or _ALLOW_REAL_STATE:
        yield
        return
    before = _identity_env_snapshot()
    outcome = yield
    leak = _identity_env_leak(f"importing {collector.nodeid}", before)
    if leak:
        _restore_identity_env(before)
        report = outcome.get_result()
        msg = f"IdentityEnvLeak: {leak}"
        original = report.longrepr
        if report.failed and hasattr(original, "addsection"):
            original.addsection("IdentityEnvLeak", msg)
        elif report.failed and original is not None:
            report.longrepr = f"{original}\n\n{msg}"
        else:
            report.outcome = "failed"
            report.longrepr = msg


@pytest.fixture(autouse=True)
def _pin_weaviate_url(request):
    """W-WEAVIATE: re-establish the backend pin for EVERY test.

    The import-time assignment (plus `pytest_pycollect_makemodule` above for
    the opt-out files) covers collection; this covers the rest of the session,
    because a suite that sets `WEAVIATE_URL` itself and restores with
    `os.environ.update(backup)` cannot remove a key the backup lacked — so
    without this, one such test un-pins every test that follows it. That is
    not hypothetical: it is half of how the incident happened.

    `VCT_ALLOW_FIXTURE_CLASS_WRITES` is re-established unconditionally,
    including for the opt-out files: they are still tests, and they still own
    whatever classes they create.
    """
    prev_allow = os.environ.get(_fixture_guard.ALLOW_FIXTURE_WRITES_ENV)
    test_file = request.node.fspath.basename
    leak = None
    identity_leak = None
    identity_before = _identity_env_snapshot()
    with _weaviate_url_applied_for(test_file) as target:
        os.environ[_fixture_guard.ALLOW_FIXTURE_WRITES_ENV] = "1"
        try:
            yield
        finally:
            # v0.2.102 W6-B2 last round: the GUARD. Every other fixture (and
            # monkeypatch) has torn down by now, so anything but the pin is a
            # leak this test caused — fail it loudly, by name. v0.2.104
            # W-IDENTITY: the project-identity keys get the same check.
            if not _ALLOW_REAL_STATE:
                leak = _weaviate_url_leak(test_file, target)
                identity_leak = _identity_env_leak(request.node.nodeid, identity_before)
            _restore_identity_env(identity_before)
            if prev_allow is None:
                os.environ.pop(_fixture_guard.ALLOW_FIXTURE_WRITES_ENV, None)
            else:
                os.environ[_fixture_guard.ALLOW_FIXTURE_WRITES_ENV] = prev_allow
    if leak:
        raise WeaviateUrlLeak(leak)
    if identity_leak:
        raise IdentityEnvLeak(identity_leak)


# Test files that EXPLICITLY exercise `spawn_background_resync`'s launch path
# and assert `status == "launched"` (with `subprocess.Popen` faked). The P5 gate
# below must be OFF for these, or they would all see the new `skipped` status.
# Sibling of `_RL_HUB_WRITE_OPT_OUT_FILES` for the resync-spawn axis; kept
# explicit so an accidentally-broken spawn test surfaces loudly.
_RESYNC_SPAWN_OPT_OUT_FILES = frozenset({
    "test_codegraph_embed_revision_resync.py",
    "test_codegraph_metadata_producers_v0273.py",
    "test_codegraph_resync_v0273.py",
    "test_codegraph_spawn_identity_v0282.py",
    "test_v0272_pregate_audit_fixes.py",
    "test_v0283_embed_resync_selfclear_pin.py",
    "test_v0284_identity_sweep.py",
    # v0.2.94: the spawn-seam guard. It asserts BOTH halves — that a healthy
    # interpreter still reaches `launched` with a `-m` argv, and that a broken
    # one is refused BEFORE any Popen — so the P5 kill-switch (which
    # short-circuits to `skipped` ahead of both) must be off for it.
    "test_v0294_python_exe_spawn_guard.py",
})


@pytest.fixture(autouse=True)
def _seed_python_exe_preflight():
    """v0.2.94: record, for the preflight memo, what THIS process already proved.

    ``vco_lib.python_exe.preflight`` gates every real spawn on "can this
    interpreter import ``vco_lib`` + ``weaviate``", and answers it by running a
    fresh child. Two reasons that child must not run inside the suite:

    * it is REDUNDANT for ``sys.executable`` — pytest already imported
      ``vco_lib`` with this very interpreter, and ``weaviate-client`` is a
      ``requirements.txt`` dependency of the same environment. The answer is
      known before the probe starts;
    * dozens of spawn tests monkeypatch ``subprocess.Popen`` module-wide, which
      ``subprocess.run`` (and therefore the probe) would then walk into.

    This is NOT a bypass of the guard. It seeds ONE fact about ONE interpreter;
    any other interpreter — notably the deliberately-broken fakes in
    ``tests/test_v0294_python_exe_spawn_guard.py`` — is probed for real, which is
    what keeps the red-proof honest.

    FUNCTION-scoped, not session-scoped: the two ``test_v0294_python_exe_*``
    files clear the memo in their own ``setUp``/cleanup (they must, to measure
    real verdicts), and a session-scoped seed would be wiped by the first of
    them and absent for every later test in the run — green in isolation, red in
    the full suite. Re-seeding per test costs one dict write.
    """
    from vco_lib import python_exe as _px

    _px._PREFLIGHT_CACHE[
        (
            sys.executable,
            _px.DEFAULT_REQUIRED_MODULES,
            _px._preflight_env_fingerprint(),
        )
    ] = (True, "")
    yield


@pytest.fixture(autouse=True)
def _disable_resync_spawn_in_tests(request):
    """P5 (v0.2.91): no test may spawn a background codegraph resync driver, or
    deposit its spawn log in the user's real ``~/.vct/logs/``.

    Root cause this closes: `spawn_background_resync` opens a per-spawn log file
    under `<vct_root_dir>/logs/resync-<project>-<ts>.log` and writes its header
    BEFORE the `subprocess.Popen` call — so even the many tests that correctly
    fake `Popen` still littered the PRODUCTION state dir (the perf audit counted
    17 `resync-TProj-*.log` files in one day). Tests that do NOT fake `Popen`
    additionally spawned real detached venv children.

    The gate (`VCT_RESYNC_SPAWN_DISABLED`) short-circuits the function before the
    log file and before any `Popen`, returning `status="skipped"`. Files in
    `_RESYNC_SPAWN_OPT_OUT_FILES` — which assert the launch path itself — get the
    gate CLEARED plus `VCT_STATE_DIR` pointed at a per-session temp dir, so their
    log headers land in tmp instead of `~/.vct/logs/`. Restores prior env in
    ``finally`` so a test that sets the vars itself isn't clobbered.

    NOTE (v0.2.92 W-STATE): `VCT_STATE_DIR` is now redirected for the WHOLE
    suite by `_redirect_user_state_dir`, so this fixture's own redirect is
    belt-and-braces rather than the only thing keeping these seven files out of
    `~/.vct/logs/`. Kept because it pins the spawn axis explicitly (and because
    a file removed from the list below must not silently lose the redirect).
    """
    key = "VCT_RESYNC_SPAWN_DISABLED"
    test_file = request.node.fspath.basename
    if test_file in _RESYNC_SPAWN_OPT_OUT_FILES:
        prev_gate = os.environ.pop(key, None)
        prev_state = os.environ.get("VCT_STATE_DIR")
        spawn_state = _VCO_TEST_STATE / "resync_state"
        spawn_state.mkdir(parents=True, exist_ok=True)
        os.environ["VCT_STATE_DIR"] = str(spawn_state)
        try:
            yield
        finally:
            if prev_gate is not None:
                os.environ[key] = prev_gate
            if prev_state is None:
                os.environ.pop("VCT_STATE_DIR", None)
            else:
                os.environ["VCT_STATE_DIR"] = prev_state
        return
    prev = os.environ.get(key)
    os.environ[key] = "1"
    try:
        yield
    finally:
        if prev is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = prev


# ── Gateway vendor keys (v0.2.102 per-vendor agent leg) ─────────────────────
# `vco_lib.module_gated_delivery.select_gateway_agents` asks the gateway's own
# key resolver whether each vendor's key resolves before it delivers that
# vendor's agent definitions. Left alone, every bundle-delivery test would
# consult THIS machine's hub / keychain / file store — non-hermetic, and the
# verdict would depend on which keys the developer happens to hold. The
# default here answers "every vendor key resolves", which keeps every
# pre-existing delivery test meaning what it meant before the leg existed;
# the tests that pin the leg itself pass `vendor_probe=` or patch
# `_default_vendor_probe` (monkeypatch/mock run after this fixture, so they win).
@pytest.fixture(autouse=True)
def _gateway_vendor_keys_all_resolve():
    try:
        from vco_lib import module_gated_delivery as _mgd
    except Exception:  # noqa: BLE001 — a suite without vco_lib has no leg to pin
        yield
        return
    saved = _mgd._default_vendor_probe
    _mgd._default_vendor_probe = lambda: (lambda _vendor_id: True)
    try:
        yield
    finally:
        _mgd._default_vendor_probe = saved


# -- Code-graph class listings (v0.2.107, CG-2) -------------------------------
# Production code lists a class only through `vco_lib.codegraph_cursor`
# (`fetch_objects(after=...)` pages + a count cross-check on a 0-row pass).
# The pre-CG-2 fakes model a collection as `iterator(...)`; this adapter serves
# the cursor's pages from that method so those suites keep testing what they
# test (the decision made on the rows). Fakes that speak the cursor protocol
# (`tests/common/cursor_fakes.CursorClass`, `cursor_native = True`) are never
# adapted. Rationale and limits: the docstring of `tests/common/cursor_fakes.py`.
# Saved/restored by hand, NOT through `monkeypatch`: an autouse fixture that
# requests `monkeypatch` would move its teardown after the env-leak guards above.
@pytest.fixture(autouse=True)
def _codegraph_cursor_serves_legacy_fakes():
    try:
        from tests.common import cursor_fakes as _cursor_fakes
    except Exception:  # noqa: BLE001 - a suite without vco_lib lists no class
        yield
        return
    restore = _cursor_fakes.install_legacy_adapter()
    try:
        yield
    finally:
        restore()
