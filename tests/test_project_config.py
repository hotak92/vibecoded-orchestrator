# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Tests for ``vco_lib.project_config`` — Step 16 of v0.2.21.

Covers the resolver-client contract documented in
``.claude/context/plans/v0.2.21-resolver-design.md`` §2:

  * Hub-discovery chain (env > file > default) with 5-second TTL cache.
  * Happy-path ``resolve()`` decodes the full envelope into a frozen
    ProjectConfig dataclass.
  * Error mapping: 401/404/503/500 → the correct exception subclass.
  * ``resolve_field()`` round-trips through the hub's ``?key=`` filter.
  * Singleton-per-process ``requests.Session``.

The tests stub :class:`requests.Session.get` rather than spinning up a
real HTTP server — this keeps them fast (sub-second), deterministic,
and able to run without the launcher installed.
"""

from __future__ import annotations

import json
import os
import unittest
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any
from unittest import mock

from vco_lib import project_config
from vco_lib.project_config import (
    EmbeddingModels,
    ExtraCodegraphPath,
    FieldNotFound,
    Forbidden,
    HubUnreachable,
    ProjectConfig,
    ProjectNotFound,
    RESOLVER_PROTOCOL_VERSION,
    ResolverError,
    ServiceMisconfigured,
    claude_session_dir_for,
    resolve,
    resolve_field,
)


# ─── Helpers ────────────────────────────────────────────────────────────


FULL_BODY: dict[str, Any] = {
    "schema_version": 1,
    "project_id": "550e8400-e29b-41d4-a716-446655440000",
    "project_path": "/home/u/projects/myproject",
    "project_slug": "myproject",
    "project_display_name": "MyProject",
    "code_graph_project": "myproject",
    "code_graph_collection_prefix": "Myproject",
    "kg_collection": "Myproject_KnowledgeGraph",
    "shared_kg_collection": "VibeCodedOrchestrator_KnowledgeGraph",
    "development_collection": "Myproject_Development",
    "active_embedding": "qwen3",
    "embedding_models": {
        "text": "qwen3-embedding:0.6b",
        "code": "CodeSage-Large-v2",
    },
    "kg_access_list": [
        "Myproject_KnowledgeGraph",
        "VibeCodedOrchestrator_KnowledgeGraph",
    ],
    "codegraph_access_list": ["myproject"],
    "weaviate_url": "http://localhost:8081",
    "ollama_url": "http://localhost:11435",
    "grpc_port": 50052,
    "shared_kg_write_disabled": False,
    "retrieval_tuning": {
        "code_graph_score_floor": 0.35,  # deprecated, inert
        "kg_tier_min": 0.42,
        "kg_tier_single_chunk": 0.55,
        "kg_tier_three_chunks": 0.65,
        "kg_tier_full": 0.75,
        "kg_tier_min_arctic": 0.3,
        "kg_tier_single_chunk_arctic": 0.45,
        "kg_tier_three_chunks_arctic": 0.56,
        "kg_tier_full_arctic": 0.68,
    },
    # v0.2.47 additive — present here so the canonical fixture matches
    # what v0.2.47+ hubs ship; tests that exercise the field set it
    # explicitly with **{**FULL_BODY, "code_graph_extra_paths": ...}.
    "code_graph_extra_paths": [],
}


def _make_response(
    status_code: int,
    body: Any = None,
    *,
    text: str | None = None,
) -> mock.Mock:
    """Build a fake ``requests.Response`` mock with the given status/body."""
    resp = mock.Mock()
    resp.status_code = status_code
    if text is not None:
        resp.text = text
        resp.json = mock.Mock(side_effect=ValueError("not json"))
    else:
        as_text = json.dumps(body) if body is not None else ""
        resp.text = as_text
        resp.json = mock.Mock(return_value=body) if body is not None else mock.Mock(
            side_effect=ValueError("empty")
        )
    return resp


class _ResolverTestBase(unittest.TestCase):
    """Shared setup: stub hub discovery, stub the requests session.

    Every test starts with a known port/token (no disk reads), a fresh
    session (so calls don't bleed across tests), and a fresh discovery
    cache (so env overrides are observed immediately).
    """

    def setUp(self) -> None:
        # Wipe any inherited caches so test order doesn't matter.
        project_config._test_clear_cache()
        project_config._test_reset_session()
        # Force env-only discovery so the test never touches the disk.
        # v0.2.46: also opt-OUT of the suite-wide autouse
        # ``VCT_DISABLE_HUB_RESOLVER=1`` from ``tests/conftest.py`` —
        # these tests spawn a mock hub session and DO want
        # ``resolve()`` to make HTTP calls. The mock.patch.dict with
        # clear=False merges into existing env, so we explicitly
        # remove the gate; the tearDown will restore it.
        os.environ.pop("VCT_DISABLE_HUB_RESOLVER", None)
        # v0.2.91 (WP-D item 4) HERMETICITY PIN: this suite pins a
        # synthetic `VCT_HUB_TOKEN` and asserts the refusal paths
        # (401/403) verbatim, including the exact GET count. Since
        # v0.2.91 a PROVABLY-stale env pin triggers ONE retry with the
        # on-disk `hub.token` — which on a developer machine is the REAL
        # `~/.vct/hub.token` (this suite does not isolate
        # `VCT_STATE_DIR`), so the assertions would depend on ambient
        # host state. `VCT_HUB_TOKEN_STRICT=1` is exactly the guard that
        # exists for harnesses like this one: the pin stays
        # authoritative and the refusal is observed unchanged.
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "VCT_HUB_PORT": "9999",
                "VCT_HUB_TOKEN": "test-token-abc",
                "VCT_HUB_TOKEN_STRICT": "1",
            },
        )
        self._env_patch.start()
        # Replace the singleton session with a Mock so we can assert calls.
        self.session = mock.Mock(spec=["get", "close", "mount"])
        self._session_patch = mock.patch.object(
            project_config, "_http_session", return_value=self.session
        )
        self._session_patch.start()

    def tearDown(self) -> None:
        self._session_patch.stop()
        self._env_patch.stop()
        project_config._test_clear_cache()
        project_config._test_reset_session()


# ─── Discovery chain ────────────────────────────────────────────────────


class DiscoverHubTest(unittest.TestCase):
    """The hub-discovery chain: env > file > default."""

    def setUp(self) -> None:
        project_config._test_clear_cache()

    def tearDown(self) -> None:
        project_config._test_clear_cache()

    def test_env_var_overrides_file(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"VCT_HUB_PORT": "8888", "VCT_HUB_TOKEN": "from-env"},
        ):
            port, token = project_config._discover_hub()
        self.assertEqual(port, 8888)
        self.assertEqual(token, "from-env")

    def test_file_fallback_when_env_absent(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "hub.port").write_text("7755\n", encoding="utf-8")
            (Path(td) / "hub.token").write_text("from-file\n", encoding="utf-8")
            env = {k: v for k, v in os.environ.items()
                   if k not in ("VCT_HUB_PORT", "VCT_HUB_TOKEN")}
            env["VCT_STATE_DIR"] = td
            with mock.patch.dict(os.environ, env, clear=True):
                port, token = project_config._discover_hub()
        self.assertEqual(port, 7755)
        self.assertEqual(token, "from-file")

    def test_port_defaults_when_no_port_env_and_no_file(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            # token file present (required) but no port file.
            (Path(td) / "hub.token").write_text("tok", encoding="utf-8")
            env = {k: v for k, v in os.environ.items()
                   if k not in ("VCT_HUB_PORT", "VCT_HUB_TOKEN")}
            env["VCT_STATE_DIR"] = td
            with mock.patch.dict(os.environ, env, clear=True):
                port, token = project_config._discover_hub()
        self.assertEqual(port, project_config.DEFAULT_HUB_PORT)
        self.assertEqual(token, "tok")

    def test_missing_token_raises_hub_unreachable(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            env = {k: v for k, v in os.environ.items()
                   if k not in ("VCT_HUB_PORT", "VCT_HUB_TOKEN")}
            env["VCT_STATE_DIR"] = td
            with mock.patch.dict(os.environ, env, clear=True):
                with self.assertRaises(HubUnreachable):
                    project_config._discover_hub()

    def test_ttl_cache_repeated_calls_hit_disk_once(self) -> None:
        """Second call within TTL returns cached values without re-reading."""
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "hub.port").write_text("7700", encoding="utf-8")
            (Path(td) / "hub.token").write_text("t1", encoding="utf-8")
            env = {k: v for k, v in os.environ.items()
                   if k not in ("VCT_HUB_PORT", "VCT_HUB_TOKEN")}
            env["VCT_STATE_DIR"] = td
            with mock.patch.dict(os.environ, env, clear=True):
                port1, token1 = project_config._discover_hub()
                # Mutate disk; cached call should NOT pick up the new token.
                (Path(td) / "hub.token").write_text("t2", encoding="utf-8")
                port2, token2 = project_config._discover_hub()
        self.assertEqual(token1, "t1")
        self.assertEqual(token2, "t1")  # cache hit; t2 ignored

    def test_clear_cache_invalidates_ttl(self) -> None:
        """Explicit cache clear lets the next call re-read the disk."""
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "hub.port").write_text("7700", encoding="utf-8")
            (Path(td) / "hub.token").write_text("t1", encoding="utf-8")
            env = {k: v for k, v in os.environ.items()
                   if k not in ("VCT_HUB_PORT", "VCT_HUB_TOKEN")}
            env["VCT_STATE_DIR"] = td
            with mock.patch.dict(os.environ, env, clear=True):
                project_config._discover_hub()
                (Path(td) / "hub.token").write_text("t2", encoding="utf-8")
                project_config._test_clear_cache()
                _, token2 = project_config._discover_hub()
        self.assertEqual(token2, "t2")


# ─── v0.2.76 Part 4: per-project token preference ───────────────────────


class ProjectTokenPreferenceTest(unittest.TestCase):
    """`_project_token` prefers hub.token.<id>, falls back to global.

    Parity with the sh/ps1 resolvers' `hub_token`/`Get-HubToken`:
    per-project file wins over the global token when present; a pinned
    VCT_HUB_TOKEN env wins over BOTH; an absent per-project file falls
    back cleanly (act + leave-alone).
    """

    def setUp(self) -> None:
        project_config._test_clear_cache()

    def tearDown(self) -> None:
        project_config._test_clear_cache()

    def test_prefers_per_project_file_when_present(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "hub.token").write_text("global-tok\n", encoding="utf-8")
            (Path(td) / "hub.token.proj-a").write_text(
                "scoped-a\n", encoding="utf-8"
            )
            env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("VCT_HUB_PORT", "VCT_HUB_TOKEN")
            }
            env["VCT_STATE_DIR"] = td
            with mock.patch.dict(os.environ, env, clear=True):
                # ACT: known project with a scoped file → scoped token.
                self.assertEqual(
                    project_config._project_token("proj-a", "global-tok"),
                    "scoped-a",
                )
                # LEAVE-ALONE: a project WITHOUT a scoped file → global.
                self.assertEqual(
                    project_config._project_token("proj-b", "global-tok"),
                    "global-tok",
                )

    def test_falls_back_to_global_when_file_absent(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("VCT_HUB_PORT", "VCT_HUB_TOKEN")
            }
            env["VCT_STATE_DIR"] = td
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(
                    project_config._project_token("proj-x", "the-global"),
                    "the-global",
                )

    def test_env_pin_wins_over_per_project_file(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "hub.token.proj-a").write_text(
                "scoped-a", encoding="utf-8"
            )
            env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("VCT_HUB_PORT",)
            }
            env["VCT_STATE_DIR"] = td
            env["VCT_HUB_TOKEN"] = "env-pinned"
            with mock.patch.dict(os.environ, env, clear=True):
                # _discover_hub already returns the env token as `global`;
                # _project_token must NOT override it with the scoped file.
                self.assertEqual(
                    project_config._project_token("proj-a", "env-pinned"),
                    "env-pinned",
                )

    def test_empty_per_project_file_falls_back_to_global(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "hub.token.proj-a").write_text("   \n", encoding="utf-8")
            env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("VCT_HUB_PORT", "VCT_HUB_TOKEN")
            }
            env["VCT_STATE_DIR"] = td
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(
                    project_config._project_token("proj-a", "global-tok"),
                    "global-tok",
                )


# ─── Singleton session ──────────────────────────────────────────────────


class HttpSessionSingletonTest(unittest.TestCase):
    """`_http_session()` returns the same instance across calls."""

    def setUp(self) -> None:
        project_config._test_reset_session()

    def tearDown(self) -> None:
        project_config._test_reset_session()

    def test_singleton_returns_same_instance(self) -> None:
        s1 = project_config._http_session()
        s2 = project_config._http_session()
        self.assertIs(s1, s2)


# ─── Happy path ─────────────────────────────────────────────────────────


class ResolveHappyPathTest(_ResolverTestBase):
    """Hub returns the full envelope; resolver yields a ProjectConfig."""

    def test_resolve_with_uuid_skips_by_path_lookup(self) -> None:
        self.session.get.return_value = _make_response(200, FULL_BODY)
        cfg = resolve(FULL_BODY["project_id"])
        self.assertIsInstance(cfg, ProjectConfig)
        self.assertEqual(cfg.kg_collection, "Myproject_KnowledgeGraph")
        self.assertEqual(cfg.project_slug, "myproject")
        self.assertEqual(cfg.code_graph_project, "myproject")
        self.assertEqual(cfg.kg_access_list, (
            "Myproject_KnowledgeGraph",
            "VibeCodedOrchestrator_KnowledgeGraph",
        ))
        self.assertEqual(cfg.codegraph_access_list, ("myproject",))
        self.assertIsInstance(cfg.embedding_models, EmbeddingModels)
        self.assertEqual(cfg.embedding_models.text, "qwen3-embedding:0.6b")
        self.assertEqual(cfg.grpc_port, 50052)
        self.assertIs(cfg.shared_kg_write_disabled, False)
        # UUID input means we only made the /config GET, not by-path.
        self.assertEqual(self.session.get.call_count, 1)
        url = self.session.get.call_args.args[0]
        self.assertIn(f"/projects/{FULL_BODY['project_id']}/config", url)

    def test_resolve_with_path_calls_by_path_first(self) -> None:
        # First GET returns {"id": ...}, second GET returns full body.
        self.session.get.side_effect = [
            _make_response(200, {"id": FULL_BODY["project_id"]}),
            _make_response(200, FULL_BODY),
        ]
        cfg = resolve("/some/path/myproject")
        self.assertEqual(cfg.project_id, FULL_BODY["project_id"])
        self.assertEqual(self.session.get.call_count, 2)
        first_url = self.session.get.call_args_list[0].args[0]
        self.assertIn("/projects/by-path", first_url)

    def test_frozen_dataclass_immutable(self) -> None:
        self.session.get.return_value = _make_response(200, FULL_BODY)
        cfg = resolve(FULL_BODY["project_id"])
        with self.assertRaises(Exception):  # FrozenInstanceError
            cfg.kg_collection = "mutated"  # type: ignore[misc]

    def test_shared_kg_collection_empty_string_passthrough(self) -> None:
        body = {**FULL_BODY, "shared_kg_collection": "", "development_collection": ""}
        self.session.get.return_value = _make_response(200, body)
        cfg = resolve(FULL_BODY["project_id"])
        self.assertEqual(cfg.shared_kg_collection, "")
        self.assertEqual(cfg.development_collection, "")

    def test_rl_reranker_enabled_for_project_defaults_false_when_field_absent(
        self,
    ) -> None:
        """v0.2.106 (owner 2026-11-12): RL scoring is OPT-IN per project.
        A hub that omits the field (pre-v0.2.49) must not turn on a feature
        the user never chose: the back-fill is ``False``, the same as the
        hub's own system default for the module.
        """
        # Use the canonical FULL_BODY but explicitly remove the new
        # field to simulate the pre-v0.2.49 hub.
        body = {k: v for k, v in FULL_BODY.items() if k != "rl_reranker_enabled_for_project"}
        self.session.get.return_value = _make_response(200, body)
        cfg = resolve(FULL_BODY["project_id"])
        self.assertFalse(cfg.rl_reranker_enabled_for_project)

    def test_rl_reranker_enabled_for_project_non_bool_is_off(self) -> None:
        """Only an explicit JSON ``true`` turns it on (opt-in)."""
        body = {**FULL_BODY, "rl_reranker_enabled_for_project": "yes"}
        self.session.get.return_value = _make_response(200, body)
        cfg = resolve(FULL_BODY["project_id"])
        self.assertFalse(cfg.rl_reranker_enabled_for_project)

    def test_rl_reranker_enabled_for_project_parses_explicit_false(self) -> None:
        """Explicit ``False`` from a v0.2.49+ hub flows through to the
        ProjectConfig dataclass unchanged. Pins the per-project disable
        contract between the hub and the MCP gate.
        """
        body = {**FULL_BODY, "rl_reranker_enabled_for_project": False}
        self.session.get.return_value = _make_response(200, body)
        cfg = resolve(FULL_BODY["project_id"])
        self.assertFalse(cfg.rl_reranker_enabled_for_project)

    def test_rl_reranker_enabled_for_project_parses_explicit_true(self) -> None:
        """Explicit ``True`` round-trips. Sanity that the back-fill
        default doesn't quietly override an explicit ``True``.
        """
        body = {**FULL_BODY, "rl_reranker_enabled_for_project": True}
        self.session.get.return_value = _make_response(200, body)
        cfg = resolve(FULL_BODY["project_id"])
        self.assertTrue(cfg.rl_reranker_enabled_for_project)


# ─── Error mapping ──────────────────────────────────────────────────────


class ResolveErrorMappingTest(_ResolverTestBase):
    """Each HTTP status maps to the right exception subclass."""

    def test_404_project_not_found(self) -> None:
        self.session.get.return_value = _make_response(
            404,
            {"error": {"code": "project_not_found", "message": "missing"}},
        )
        with self.assertRaises(ProjectNotFound):
            resolve(FULL_BODY["project_id"])

    def test_503_service_misconfigured(self) -> None:
        self.session.get.return_value = _make_response(
            503,
            {"error": {"code": "service_misconfigured", "message": "backfill"}},
        )
        with self.assertRaises(ServiceMisconfigured):
            resolve(FULL_BODY["project_id"])

    def test_403_maps_to_forbidden_not_hub_unreachable(self) -> None:
        # v0.2.77 flip 4c: a 403 on /config is a scoped-credential boundary
        # refusal → typed Forbidden, NOT HubUnreachable. Critical: a caller
        # catching HubUnreachable for env-fallback MUST NOT swallow this, so
        # Forbidden is deliberately not a HubUnreachable subclass.
        self.session.get.return_value = _make_response(
            403,
            {"error": {"code": "forbidden", "message": "wrong project token"}},
        )
        with self.assertRaises(Forbidden):
            resolve(FULL_BODY["project_id"])
        # A UUID arg makes exactly one /config GET (no by-path); the 403 is
        # a hard refusal so there is NO 401-style cache-invalidation retry.
        self.assertEqual(self.session.get.call_count, 1)

    def test_403_forbidden_is_not_hub_unreachable_subclass(self) -> None:
        # Guard the class hierarchy: env-fallback code paths catch
        # HubUnreachable; Forbidden must escape that catch.
        self.assertTrue(issubclass(Forbidden, ResolverError))
        self.assertFalse(issubclass(Forbidden, HubUnreachable))
        self.session.get.return_value = _make_response(
            403,
            {"error": {"code": "forbidden", "message": "compat window closed"}},
        )
        with self.assertRaises(Forbidden):
            resolve(FULL_BODY["project_id"])
        # Confirm it is NOT caught by an `except HubUnreachable`.
        self.session.get.return_value = _make_response(
            403,
            {"error": {"code": "forbidden", "message": "compat window closed"}},
        )
        raised_forbidden = False
        try:
            resolve(FULL_BODY["project_id"])
        except HubUnreachable:
            self.fail("403 must not be caught as HubUnreachable")
        except Forbidden:
            raised_forbidden = True
        self.assertTrue(raised_forbidden)

    def test_401_maps_to_hub_unreachable(self) -> None:
        # Both attempts (initial + retry) 401 → final HubUnreachable.
        self.session.get.return_value = _make_response(
            401,
            {"error": {"code": "unauthorized", "message": "bad token"}},
        )
        with self.assertRaises(HubUnreachable):
            resolve(FULL_BODY["project_id"])
        # The retry path SHOULD have called twice (initial + retry after
        # cache invalidation). Both 401, so the user-visible error is
        # HubUnreachable. Asserts the cache-invalidation+retry path
        # actually fired (regression guard for v0.2.21 mid-session-25
        # Reviewer-A MEDIUM finding).
        self.assertGreaterEqual(self.session.get.call_count, 2)

    def test_401_then_200_recovers_via_retry(self) -> None:
        # v0.2.21 Step 25 Reviewer-A MEDIUM finding fix: when the in-
        # process discovery cache holds a stale token from a hub
        # restart, the first GET 401s. The resolver invalidates the
        # cache, re-reads hub.port + hub.token from disk, and re-issues
        # the request. On the retry it gets 200 → returns a ProjectConfig
        # rather than raising HubUnreachable.
        self.session.get.side_effect = [
            _make_response(
                401,
                {"error": {"code": "unauthorized", "message": "stale token"}},
            ),
            _make_response(200, FULL_BODY),
        ]
        cfg = resolve(FULL_BODY["project_id"])
        self.assertIsInstance(cfg, ProjectConfig)
        self.assertEqual(cfg.project_slug, "myproject")
        # Both calls should have fired (initial 401 + retry 200).
        self.assertEqual(self.session.get.call_count, 2)

    def test_401_retry_invalidates_discovery_cache(self) -> None:
        # The retry path MUST call _invalidate_discovery_cache() between
        # the first 401 and the retry attempt. Spy on the function to
        # confirm — proves the cache-invalidation step actually fires
        # rather than the retry silently re-using the stale cache (which
        # would just 401 again for the same reason).
        with mock.patch.object(
            project_config,
            "_invalidate_discovery_cache",
            wraps=project_config._invalidate_discovery_cache,
        ) as spy:
            self.session.get.return_value = _make_response(
                401,
                {"error": {"code": "unauthorized", "message": "bad"}},
            )
            with self.assertRaises(HubUnreachable):
                resolve(FULL_BODY["project_id"])
            self.assertEqual(
                spy.call_count, 1,
                "expected exactly one cache-invalidation between initial 401 + retry",
            )

    def test_500_maps_to_hub_unreachable(self) -> None:
        self.session.get.return_value = _make_response(
            500,
            {"error": {"code": "internal_error", "message": "db boom"}},
        )
        with self.assertRaises(HubUnreachable):
            resolve(FULL_BODY["project_id"])

    def test_400_maps_to_resolver_error(self) -> None:
        self.session.get.return_value = _make_response(
            400,
            {"error": {"code": "invalid_request", "message": "bad shape"}},
        )
        with self.assertRaises(ResolverError):
            resolve(FULL_BODY["project_id"])

    def test_connection_refused_raises_hub_unreachable(self) -> None:
        import requests as _r

        self.session.get.side_effect = _r.ConnectionError("refused")
        with self.assertRaises(HubUnreachable):
            resolve(FULL_BODY["project_id"])

    def test_timeout_raises_hub_unreachable(self) -> None:
        import requests as _r

        self.session.get.side_effect = _r.Timeout("slow")
        with self.assertRaises(HubUnreachable):
            resolve(FULL_BODY["project_id"])

    def test_malformed_200_body_raises_hub_unreachable(self) -> None:
        # 200 OK but missing a required field — defensive guard.
        broken = {k: v for k, v in FULL_BODY.items() if k != "kg_collection"}
        self.session.get.return_value = _make_response(200, broken)
        with self.assertRaises(HubUnreachable):
            resolve(FULL_BODY["project_id"])


# ─── resolve_field() ────────────────────────────────────────────────────


class ResolveFieldTest(_ResolverTestBase):
    """The single-field fast path uses the hub's ?key= filter."""

    def test_scalar_field_returned_unwrapped(self) -> None:
        self.session.get.return_value = _make_response(
            200, {"kg_collection": "Myproject_KnowledgeGraph"}
        )
        val = resolve_field(FULL_BODY["project_id"], "kg_collection")
        self.assertEqual(val, "Myproject_KnowledgeGraph")
        # Confirm the ?key= filter was actually applied.
        kwargs = self.session.get.call_args.kwargs
        self.assertEqual(kwargs.get("params"), {"key": "kg_collection"})

    def test_nested_object_returned_intact(self) -> None:
        nested = {"text": "qwen3-embedding:0.6b", "code": "CodeSage-Large-v2"}
        self.session.get.return_value = _make_response(
            200, {"embedding_models": nested}
        )
        val = resolve_field(FULL_BODY["project_id"], "embedding_models")
        self.assertEqual(val, nested)

    def test_list_field_returned_as_list(self) -> None:
        items = ["A_KG", "B_KG"]
        self.session.get.return_value = _make_response(
            200, {"kg_access_list": items}
        )
        val = resolve_field(FULL_BODY["project_id"], "kg_access_list")
        self.assertEqual(val, items)

    def test_field_not_found_maps_to_FieldNotFound(self) -> None:
        self.session.get.return_value = _make_response(
            404,
            {"error": {"code": "field_not_found", "message": "no such field"}},
        )
        with self.assertRaises(FieldNotFound):
            resolve_field(FULL_BODY["project_id"], "no_such_field")

    def test_project_not_found_routes_to_ProjectNotFound(self) -> None:
        self.session.get.return_value = _make_response(
            404,
            {"error": {"code": "project_not_found", "message": "missing"}},
        )
        with self.assertRaises(ProjectNotFound):
            resolve_field(FULL_BODY["project_id"], "kg_collection")

    def test_empty_key_raises_resolver_error(self) -> None:
        with self.assertRaises(ResolverError):
            resolve_field(FULL_BODY["project_id"], "")
        # No HTTP call should have been made.
        self.session.get.assert_not_called()

    def test_403_maps_to_forbidden(self) -> None:
        # v0.2.77 flip 4c: the single-field fast path must map a 403 to the
        # typed Forbidden exactly like the full resolve() path.
        self.session.get.return_value = _make_response(
            403,
            {"error": {"code": "forbidden", "message": "wrong project token"}},
        )
        with self.assertRaises(Forbidden):
            resolve_field(FULL_BODY["project_id"], "kg_collection")


# ─── schema_version (v0.2.22 Item #2) ───────────────────────────────────


class SchemaVersionTest(_ResolverTestBase):
    """Hub `schema_version` is parsed; higher-than-known emits one warning.

    Forward-compat hardening (v0.2.22 Item #2). The client pins its
    own knowledge at ``RESOLVER_PROTOCOL_VERSION = 1``; when the hub
    reports a higher value the client emits ONE stderr line per
    distinct hub version per process and still returns the parsed
    body. Pre-v0.2.22 hubs omit the field entirely; the client back-
    fills with its own constant so callers see a stable int.
    """

    def test_matching_version_yields_no_warning(self) -> None:
        # Body says schema_version=1 (== client's constant). No warning.
        captured = []
        self.session.get.return_value = _make_response(200, FULL_BODY)
        with mock.patch.object(
            project_config.sys.stderr, "write",
            side_effect=lambda s: captured.append(s),
        ):
            cfg = resolve(FULL_BODY["project_id"])
        self.assertEqual(cfg.schema_version, 1)
        self.assertEqual(captured, [],
            f"unexpected stderr write for matching version: {captured!r}")

    def test_higher_version_emits_warning_once_per_process(self) -> None:
        # Body says schema_version=2 (> RESOLVER_PROTOCOL_VERSION=1).
        # First resolve() must warn; second resolve() must NOT warn
        # again (dedup is per-process per-version).
        body_v2 = {**FULL_BODY, "schema_version": 2}
        self.session.get.return_value = _make_response(200, body_v2)

        captured = []
        with mock.patch.object(
            project_config.sys.stderr, "write",
            side_effect=lambda s: captured.append(s),
        ):
            cfg1 = resolve(FULL_BODY["project_id"])
            cfg2 = resolve(FULL_BODY["project_id"])

        self.assertEqual(cfg1.schema_version, 2)
        self.assertEqual(cfg2.schema_version, 2)
        # Exactly one stderr line, mentioning both versions.
        self.assertEqual(len(captured), 1,
            f"expected exactly one warning, got {len(captured)}: {captured!r}")
        self.assertIn("schema_version=2", captured[0])
        self.assertIn(f"version {RESOLVER_PROTOCOL_VERSION}", captured[0])

    def test_higher_version_warns_again_for_distinct_value(self) -> None:
        # Two different higher versions = two distinct warnings (per
        # the dedup-on-int contract; a "version 2" warning shouldn't
        # mask a later "version 3" warning).
        body_v2 = {**FULL_BODY, "schema_version": 2}
        body_v3 = {**FULL_BODY, "schema_version": 3}
        self.session.get.side_effect = [
            _make_response(200, body_v2),
            _make_response(200, body_v3),
        ]

        captured = []
        with mock.patch.object(
            project_config.sys.stderr, "write",
            side_effect=lambda s: captured.append(s),
        ):
            resolve(FULL_BODY["project_id"])
            resolve(FULL_BODY["project_id"])
        self.assertEqual(len(captured), 2)
        self.assertIn("schema_version=2", captured[0])
        self.assertIn("schema_version=3", captured[1])

    def test_missing_schema_version_back_fills_with_client_default(self) -> None:
        # Pre-v0.2.22 hub: the field is absent. Client back-fills with
        # RESOLVER_PROTOCOL_VERSION rather than raising.
        body_no_sv = {k: v for k, v in FULL_BODY.items() if k != "schema_version"}
        self.session.get.return_value = _make_response(200, body_no_sv)

        captured = []
        with mock.patch.object(
            project_config.sys.stderr, "write",
            side_effect=lambda s: captured.append(s),
        ):
            cfg = resolve(FULL_BODY["project_id"])
        self.assertEqual(cfg.schema_version, RESOLVER_PROTOCOL_VERSION)
        # Back-fill is silent — only a HIGHER hub version warns.
        self.assertEqual(captured, [])

    def test_lower_version_does_not_warn(self) -> None:
        # A hub reporting an OLDER version than the client knows about
        # is unusual but valid (client upgraded ahead of hub). No
        # warning — the client is the source of truth for "what should
        # we know about", a lower hub version just means a smaller
        # field set which we already handle via .get(...) defaults.
        body_v0 = {**FULL_BODY, "schema_version": 0}
        self.session.get.return_value = _make_response(200, body_v0)

        captured = []
        with mock.patch.object(
            project_config.sys.stderr, "write",
            side_effect=lambda s: captured.append(s),
        ):
            cfg = resolve(FULL_BODY["project_id"])
        self.assertEqual(cfg.schema_version, 0)
        self.assertEqual(captured, [])

    def test_non_integer_schema_version_maps_to_hub_unreachable(self) -> None:
        # Garbled wire body: schema_version is a string that doesn't
        # parse as int → defensive HubUnreachable rather than silent
        # back-fill (a malformed envelope hints the hub is broken).
        body_bad = {**FULL_BODY, "schema_version": "not-a-number"}
        self.session.get.return_value = _make_response(200, body_bad)
        with self.assertRaises(HubUnreachable):
            resolve(FULL_BODY["project_id"])


# ─── Auth header propagation ────────────────────────────────────────────


class AuthHeaderTest(_ResolverTestBase):
    """Every request carries Authorization: Bearer <token>."""

    def test_bearer_token_header_set_on_resolve(self) -> None:
        self.session.get.return_value = _make_response(200, FULL_BODY)
        resolve(FULL_BODY["project_id"])
        headers = self.session.get.call_args.kwargs.get("headers", {})
        self.assertEqual(headers.get("Authorization"), "Bearer test-token-abc")

    def test_per_project_token_used_on_config_route(self) -> None:
        # v0.2.76 Part 4: a /config resolve for a project whose scoped
        # hub.token.<id> file exists must carry the SCOPED token on the
        # wire, not the global one. We drop the env pin (so discovery
        # reads the disk) and point VCT_STATE_DIR at a temp dir holding a
        # global token + a per-project token.
        import tempfile

        pid = FULL_BODY["project_id"]
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "hub.port").write_text("9999", encoding="utf-8")
            (Path(td) / "hub.token").write_text("global-tok", encoding="utf-8")
            (Path(td) / f"hub.token.{pid}").write_text(
                "scoped-tok", encoding="utf-8"
            )
            env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("VCT_HUB_PORT", "VCT_HUB_TOKEN")
            }
            env["VCT_STATE_DIR"] = td
            with mock.patch.dict(os.environ, env, clear=True):
                project_config._test_clear_cache()
                self.session.get.return_value = _make_response(200, FULL_BODY)
                # UUID arg → skips by-path; goes straight to /config with
                # project_id=pid, so _project_token reads the scoped file.
                resolve(pid)
                headers = self.session.get.call_args.kwargs.get("headers", {})
                self.assertEqual(
                    headers.get("Authorization"), "Bearer scoped-tok"
                )
                project_config._test_clear_cache()


# ─── v0.2.31: claude_session_dir_for slug rule + resolver propagation ───


class ClaudeSessionDirSlugTest(unittest.TestCase):
    """Pin Claude Code's session-jsonl directory slug rule.

    The citation-monitor bug at ``claude_mcp_servers/weaviate_mcp/
    server.py`` was an incomplete copy of this rule (only ``/`` → ``-``,
    missing ``_`` → ``-``). The canonical helper now lives in
    ``vco_lib.project_config``; this test pins the rule so a future
    refactor can't silently drop a substitution.
    """

    def test_handles_underscores(self) -> None:
        # Primary bug-fix regression: workspace paths with underscores
        # must produce slugs with `-` not `_`.
        self.assertEqual(
            claude_session_dir_for(PurePosixPath("/home/user/Some_Project")).name,
            "-home-user-Some-Project",
        )
        self.assertEqual(
            claude_session_dir_for(PurePosixPath("/home/user/Some_Workspace")).name,
            "-home-user-Some-Workspace",
        )

    def test_passthrough_without_underscores(self) -> None:
        # Non-regression: workspaces that the pre-fix code handled
        # correctly must still produce identical slugs.
        self.assertEqual(
            claude_session_dir_for(
                PurePosixPath("/home/user/vibecoded-orchestrator")
            ).name,
            "-home-user-vibecoded-orchestrator",
        )

    def test_a_windows_workspace(self) -> None:
        """v0.2.113: a Windows path kept its ``\\`` and ``:``, so the project's
        transcripts were never found. Same table as the Rust test
        ``claude_session_dir_handles_a_windows_workspace``."""
        for path, slug in (
            (r"C:\Users\u", "C--Users-u"),
            (r"C:\VCO\my_proj.x", "C--VCO-my-proj-x"),
            ("\\\\?\\C:\\VCO\\my proj", "C--VCO-my-proj"),
        ):
            result = claude_session_dir_for(PureWindowsPath(path))
            self.assertEqual((result.parent.name, result.name), ("projects", slug))

    def test_claude_codes_own_rule(self) -> None:
        """v0.2.113: names computed with the CLI's own function under node. Same
        table as the Rust ``claude_session_dir_follows_claude_codes_own_rule``."""
        for tail, slug in (
            ("a@b+(c) & d,e", "a-b--c----d-e"),
            ("caff\u00e8\U0001f600", "caff---"),
            ("x" * 192, "x" * 192),
            ("x" * 193, "x" * 192 + "-f3o52b"),
            ("\u00e9_y" * 80, "--y" * 64 + "-f6o9rv"),
        ):
            self.assertEqual(claude_session_dir_for(PurePosixPath("/home/u/" + tail)).name,
                             "-home-u-" + slug)

    def test_handles_dots(self) -> None:
        # Verified empirically against ~/.claude/projects/: paths under
        # `.claude/` are stored with `.` → `-` substitution (worktree
        # paths like /home/u/VCO_dev/.claude/worktrees/foo become
        # -home-u-VCO-dev--claude-worktrees-foo with a double-dash from
        # the consecutive `_` → `-` and `/.` → `--` rules combined).
        self.assertEqual(
            claude_session_dir_for(
                PurePosixPath("/home/u/VCO_dev/.claude/worktrees/foo")
            ).name,
            "-home-u-VCO-dev--claude-worktrees-foo",
        )

    def test_returns_path_under_home_claude_projects(self) -> None:
        # The helper must anchor under ~/.claude/projects/<slug>/ so
        # consumers can do `(home / .claude / projects / slug).exists()`
        # without re-implementing the parent path.
        result = claude_session_dir_for(PurePosixPath("/home/user/VCO_dev"))
        # Path.home() is the user's actual home; the test asserts the
        # structural anchor, not a literal HOME value.
        self.assertEqual(result.parent.name, "projects")
        self.assertEqual(result.parent.parent.name, ".claude")


# Body fixture for the claude_session_dir-aware resolver tests below.
# Mirrors FULL_BODY but adds the v0.2.31 field at a non-defaulting value
# so we can prove the resolver round-trips the hub's authoritative answer.
_HUB_CLAUDE_SESSION_DIR = "/home/user/.claude/projects/-home-user-VCO-dev"


class ResolveClaudeSessionDirTest(_ResolverTestBase):
    """v0.2.31 — verify the resolver propagates claude_session_dir."""

    def test_resolve_returns_claude_session_dir_from_hub(self) -> None:
        # Hub-primary path: the hub computed the slug, the resolver
        # propagates it verbatim. This is the canonical-source-of-truth
        # contract that the MCP citation-monitor relies on.
        body = {**FULL_BODY, "claude_session_dir": _HUB_CLAUDE_SESSION_DIR}
        self.session.get.return_value = _make_response(200, body)
        cfg = resolve(FULL_BODY["project_id"])
        self.assertEqual(cfg.claude_session_dir, _HUB_CLAUDE_SESSION_DIR)

    def test_resolve_back_fills_when_hub_omits_field(self) -> None:
        # Backward-compat: a pre-v0.2.31 hub paired with a v0.2.31+
        # client omits the field. The parser must back-fill with the
        # empty-string sentinel rather than crashing.
        body_old = {k: v for k, v in FULL_BODY.items() if k != "claude_session_dir"}
        self.session.get.return_value = _make_response(200, body_old)
        cfg = resolve(FULL_BODY["project_id"])
        self.assertEqual(cfg.claude_session_dir, "")


# ─── v0.2.97: code_embed_url (service endpoints SSOT) ──────────────────


class ResolveCodeEmbedUrlTest(_ResolverTestBase):
    """The hub's ``/config`` serves the code-embed row's URL (additive)."""

    def test_resolve_surfaces_code_embed_url(self) -> None:
        body = {**FULL_BODY, "code_embed_url": "http://127.0.0.1:21440"}
        self.session.get.return_value = _make_response(200, body)
        cfg = resolve(FULL_BODY["project_id"])
        self.assertEqual(cfg.code_embed_url, "http://127.0.0.1:21440")

    def test_resolve_back_fills_empty_when_hub_omits_it(self) -> None:
        body_old = {k: v for k, v in FULL_BODY.items() if k != "code_embed_url"}
        self.session.get.return_value = _make_response(200, body_old)
        cfg = resolve(FULL_BODY["project_id"])
        self.assertEqual(cfg.code_embed_url, "")


# ─── v0.2.105 fix round: the code-graph BOUND flag ──────────────────────


class ResolveCodeGraphBoundTest(_ResolverTestBase):
    """``code_graph_bound`` — TRUE iff the hub found an ENABLED
    ``project_codegraph_bindings`` row.

    The hub serves a name-derived fallback prefix even for an UNBOUND
    project, so ``code_graph_collection_prefix`` alone cannot tell the
    HEAD-diff catch-up whether it may run; this field is that permission.
    The back-fill for a hub that omits it is deliberately FALSE
    (conservative): the catch-up stays inert rather than creating
    collections for a project whose binding state is unknown.
    """

    def test_resolve_propagates_the_bound_flag(self) -> None:
        body = {**FULL_BODY, "code_graph_bound": True}
        self.session.get.return_value = _make_response(200, body)
        cfg = resolve(FULL_BODY["project_id"])
        self.assertIs(cfg.code_graph_bound, True)

    def test_resolve_back_fills_false_when_hub_omits_it(self) -> None:
        body_old = {k: v for k, v in FULL_BODY.items() if k != "code_graph_bound"}
        self.session.get.return_value = _make_response(200, body_old)
        cfg = resolve(FULL_BODY["project_id"])
        self.assertIs(cfg.code_graph_bound, False)

    def test_a_non_true_value_reads_as_false(self) -> None:
        # Defensive: a malformed value never authorizes a walk.
        for bad in (None, 1, "yes", []):
            body = {**FULL_BODY, "code_graph_bound": bad}
            self.session.get.return_value = _make_response(200, body)
            cfg = resolve(FULL_BODY["project_id"])
            self.assertIs(cfg.code_graph_bound, False)


# ─── v0.2.40 R2: RL Reranker flag exposure ─────────────────────────────


class ResolveRlFlagsTest(_ResolverTestBase):
    """v0.2.40 R2 — RL Reranker per-project flags travel through the
    resolver end-to-end.

    Until v0.2.40 the three GUI checkboxes (``rl_use_global``,
    ``rl_online_training_disabled``, ``rl_global_training_source_flag``)
    wrote to ``module_settings`` but the RL container had no readback
    path — flipping a checkbox had zero runtime effect. v0.2.40+ hubs
    expose the values via ``GET /api/v1/projects/{id}/config`` and the
    Python ``ProjectConfig`` parser surfaces them on the dataclass.
    """

    def test_resolve_propagates_rl_flags_from_hub_body(self) -> None:
        # Canonical happy path: hub emits explicit values; parser
        # surfaces them as the dataclass booleans. Three flags with
        # distinct values (T/F/T) demonstrates each is read
        # independently rather than from a single shared key.
        body = {
            **FULL_BODY,
            "rl_use_global": True,
            "rl_online_training_disabled": False,
            "rl_global_training_source_flag": True,
        }
        self.session.get.return_value = _make_response(200, body)
        cfg = resolve(FULL_BODY["project_id"])
        self.assertIs(cfg.rl_use_global, True)
        self.assertIs(cfg.rl_online_training_disabled, False)
        self.assertIs(cfg.rl_global_training_source_flag, True)

    def test_resolve_back_fills_false_when_hub_omits_rl_flags(self) -> None:
        # Backward-compat guard: a pre-v0.2.40 hub paired with a
        # v0.2.40+ client doesn't emit the RL flag fields. The parser
        # must back-fill ``False`` for all three rather than crashing
        # (matches the Rust handler's ``unwrap_or(false)`` contract on
        # absent ``module_settings`` rows).
        body_old = {
            k: v
            for k, v in FULL_BODY.items()
            if k
            not in {
                "rl_use_global",
                "rl_online_training_disabled",
                "rl_global_training_source_flag",
            }
        }
        # FULL_BODY at the top of this file doesn't ship the RL keys
        # yet; the dict-comp above is a no-op on the missing-keys case
        # but stays defensive in case FULL_BODY grows them later.
        self.session.get.return_value = _make_response(200, body_old)
        cfg = resolve(FULL_BODY["project_id"])
        self.assertIs(cfg.rl_use_global, False)
        self.assertIs(cfg.rl_online_training_disabled, False)
        self.assertIs(cfg.rl_global_training_source_flag, False)

    def test_resolve_handles_non_bool_truthy_values_via_bool_coercion(
        self,
    ) -> None:
        # Defensive: if a non-conforming hub ever emits truthy non-bool
        # values (e.g. ``1`` instead of ``True``), the parser must
        # normalise them via ``bool(...)`` so downstream consumers can
        # rely on the dataclass type annotation. Mirrors the
        # ``bool(body["shared_kg_write_disabled"])`` pattern used for
        # the older flag at line 735 of project_config.py.
        body = {
            **FULL_BODY,
            "rl_use_global": 1,
            "rl_online_training_disabled": 0,
            "rl_global_training_source_flag": "yes",
        }
        self.session.get.return_value = _make_response(200, body)
        cfg = resolve(FULL_BODY["project_id"])
        self.assertIs(cfg.rl_use_global, True)
        self.assertIs(cfg.rl_online_training_disabled, False)
        # Non-empty string is truthy in Python — bool("yes") == True.
        self.assertIs(cfg.rl_global_training_source_flag, True)


# ─── code_graph_extra_paths (v0.2.47) ───────────────────────────────────


class CodeGraphExtraPathsTest(_ResolverTestBase):
    """v0.2.47 (extras): the additive ``code_graph_extra_paths`` field.

    The hub returns a JSON array of ``{path, enabled, last_indexed_commit}``
    objects. Pre-v0.2.47 hubs omit the field entirely; the client back-fills
    with ``()`` so old hubs paired with new clients don't crash — extras
    are simply invisible until the hub binary is updated.
    """

    def test_field_absent_back_fills_with_empty_tuple(self) -> None:
        # Pre-v0.2.47 hub body — the key is missing entirely.
        body_no_extras = {k: v for k, v in FULL_BODY.items()
                          if k != "code_graph_extra_paths"}
        self.session.get.return_value = _make_response(200, body_no_extras)
        cfg = resolve(FULL_BODY["project_id"])
        # Default is empty tuple — same shape as a hub returning [].
        self.assertEqual(cfg.code_graph_extra_paths, ())

    def test_field_empty_list_parses_to_empty_tuple(self) -> None:
        body = {**FULL_BODY, "code_graph_extra_paths": []}
        self.session.get.return_value = _make_response(200, body)
        cfg = resolve(FULL_BODY["project_id"])
        self.assertEqual(cfg.code_graph_extra_paths, ())

    def test_field_with_enabled_rows_round_trips(self) -> None:
        rows = [
            {"path": "/home/u/sibling-a", "enabled": True,
             "last_indexed_commit": "abc1234"},
            {"path": "/home/u/sibling-b", "enabled": False,
             "last_indexed_commit": None},
        ]
        body = {**FULL_BODY, "code_graph_extra_paths": rows}
        self.session.get.return_value = _make_response(200, body)
        cfg = resolve(FULL_BODY["project_id"])
        self.assertEqual(len(cfg.code_graph_extra_paths), 2)
        # Both rows preserved — the client doesn't filter by `enabled`.
        # Consumers (the hook + the resolver bash sibling) filter.
        a, b = cfg.code_graph_extra_paths
        self.assertIsInstance(a, ExtraCodegraphPath)
        self.assertEqual(a.path, "/home/u/sibling-a")
        self.assertTrue(a.enabled)
        self.assertEqual(a.last_indexed_commit, "abc1234")
        self.assertEqual(b.path, "/home/u/sibling-b")
        self.assertFalse(b.enabled)
        self.assertIsNone(b.last_indexed_commit)

    def test_malformed_row_silently_dropped(self) -> None:
        # Defense-in-depth: one bad row shouldn't translate into a
        # wholesale HubUnreachable for the resolve() call.
        rows = [
            {"path": "/home/u/good", "enabled": True,
             "last_indexed_commit": None},
            "garbage-not-a-dict",
            {"enabled": True},  # path missing
            {"path": "", "enabled": True},  # path empty
            {"path": "/home/u/good-2", "enabled": True},
        ]
        body = {**FULL_BODY, "code_graph_extra_paths": rows}
        self.session.get.return_value = _make_response(200, body)
        cfg = resolve(FULL_BODY["project_id"])
        # Only the two well-formed rows survive.
        self.assertEqual(
            [p.path for p in cfg.code_graph_extra_paths],
            ["/home/u/good", "/home/u/good-2"],
        )

    def test_non_list_value_back_fills_with_empty_tuple(self) -> None:
        # If a future hub bug emits a scalar / dict instead of a list,
        # we should NOT crash — defensive parser returns empty tuple.
        body = {**FULL_BODY, "code_graph_extra_paths": "garbage"}
        self.session.get.return_value = _make_response(200, body)
        cfg = resolve(FULL_BODY["project_id"])
        self.assertEqual(cfg.code_graph_extra_paths, ())

    def test_enabled_defaults_to_true_when_absent(self) -> None:
        # Pre-spec hub that ships only ``{path}`` rows is interpreted
        # as "all enabled". Matches the launcher GUI's default-on
        # state for newly-added rows.
        rows = [{"path": "/home/u/x"}]
        body = {**FULL_BODY, "code_graph_extra_paths": rows}
        self.session.get.return_value = _make_response(200, body)
        cfg = resolve(FULL_BODY["project_id"])
        self.assertEqual(len(cfg.code_graph_extra_paths), 1)
        self.assertTrue(cfg.code_graph_extra_paths[0].enabled)

    def test_resolve_field_returns_raw_list(self) -> None:
        # `resolve_field("code_graph_extra_paths")` returns the raw list
        # without re-shaping — the single-field fast path doesn't go
        # through `_from_hub_body`. Callers that want the
        # ``ExtraCodegraphPath`` tuple should use ``resolve()`` instead.
        rows = [
            {"path": "/home/u/x", "enabled": True,
             "last_indexed_commit": None},
        ]
        self.session.get.return_value = _make_response(
            200, {"code_graph_extra_paths": rows}
        )
        val = resolve_field(
            FULL_BODY["project_id"], "code_graph_extra_paths"
        )
        self.assertEqual(val, rows)

    def test_extra_codegraph_path_frozen(self) -> None:
        ep = ExtraCodegraphPath(
            path="/x", enabled=True, last_indexed_commit=None,
        )
        with self.assertRaises(AttributeError):
            ep.path = "/y"  # type: ignore[misc]


if __name__ == "__main__":
    unittest.main()
