# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""HTTP client for posting RL events to vct-hub (v0.2.47 RL-5).

Replaces the JSONL append path. Free-tier and Pro use the SAME client;
the hub binary is part of the orchestrator install and runs alongside
the launcher GUI (and survives the GUI being closed).

Soft-fail discipline (locked decision 2026-06-04):
    - Connect-refused, timeout, missing token, non-2xx all return False.
    - Caller does NOT raise; treats False as "event lost" and continues.
    - No retry queue. No JSONL fallback (the JSONL path is dead going
      forward; historical events come over via the one-shot migration
      script in claude_mcp_servers/scripts/migrate_rl_jsonl_to_db.py).
    - v0.2.100 (F4): a lost event is VISIBLE. Every failure branch records
      one line in the RL telemetry loss ledger
      (``vco_lib.rl_telemetry_loss``, read by ``vco doctor``) and logs one
      WARNING per failure reason per process. Repeated ``hub_not_running``
      lines are coalesced to one per hub-down episode (NB-06, v0.2.101): a
      CLI-only user's per-search rows would otherwise be identical noise, so
      repeats only bump a counter that the next recorded line carries as
      ``suppressed=<n>``. A REFUSED connection (the hub
      restarting; the request never reached it) gets ONE bounded retry. A
      reset does not (W5R-06: the hub may already have inserted the event,
      and a retry would store it twice); nor does a timeout (retrying it
      would double the caller's worst-case latency).

Discovery:
    - Hub port: ``$VCT_HUB_PORT`` -> ``<vct_root>/hub.port`` -> 7700.
    - Hub token: ``<vct_root>/hub.token`` (regenerated at every hub startup,
      mode 0o600). Read at every call — no in-process cache (the token
      rotates and we don't want stale-token surprises in a long-lived
      MCP subprocess that survives a launcher restart).
    - vct_root: ``$VCT_STATE_DIR`` -> ``~/.vct``.

Endpoint:
    POST http://127.0.0.1:<port>/api/v1/rl/events
        Authorization: Bearer <token>
        Content-Type: application/json
        Body: see ``RlEventBody`` (matches the hub-side handler).
"""

from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

_DEFAULT_TIMEOUT_S = 2.0

# WP-R (2026-07-22): belt-and-braces hermeticity chokepoint. This module is the
# SOLE place any RL event/prune reaches the REAL launcher.db (via vct-hub). Any
# unit test that exercises a live code-search / KG-search entry point
# (``search_code_graph``, ``CodeGraphQuery.search_by_concept``, the MCP tools)
# flows through the shared telemetry emitter and, if nothing gates it, ends up
# here — writing FIXTURE junk (dim 3/4 codesage ``code_hook``/``code_search``
# events with titles like ``a.f``/``mod.self_fn``) into the live ``rl_events``
# table. On a real install this accumulated thousands of junk rows plus a fresh
# trickle every test run. The structural fix makes the tests hermetic (see
# ``tests/conftest.py::_disable_rl_hub_writes_in_tests``, which sets
# ``RL_HUB_POST_DISABLED=1`` suite-wide); THIS guard is the second line of
# defence so ANY future test that reaches the poster — before it's added to the
# suite, or via a path the conftest env doesn't cover — still cannot pollute the
# real DB. Two independent sentinels:
#   * ``PYTEST_CURRENT_TEST`` — pytest sets this automatically for the duration
#     of every test; requires NO test-side cooperation, so it catches tests the
#     author never thought about the hub in.
#   * ``RL_HUB_POST_DISABLED`` — explicit opt-out the conftest sets (and any
#     harness/red-proof can set) to assert "nothing must reach the real hub".
# A truthy value at EITHER sentinel makes both posters a soft no-op (return the
# same "event lost" contract the network-failure path returns), so the caller's
# soft-fail flow is unchanged. Never raises.
#
# The ONE escape hatch is ``VCT_HUB_ALLOW_TEST_POST=1``: the file that DIRECTLY
# tests the poster against a mock HTTP hub (tests/test_v0247_hub_writer.py) sets
# it (via the conftest opt-out) so its round-trip assertions actually fire. It
# overrides BOTH suppression legs. Nothing in production ever sets it.
_HUB_POST_DISABLED_ENV = "RL_HUB_POST_DISABLED"
_HUB_ALLOW_TEST_POST_ENV = "VCT_HUB_ALLOW_TEST_POST"


def _in_test_context() -> bool:
    """True iff RL hub writes must be suppressed for hermeticity (WP-R).

    Suppressed when EITHER ``PYTEST_CURRENT_TEST`` (pytest-managed, present for
    the whole test) OR the explicit ``RL_HUB_POST_DISABLED`` opt-out is truthy —
    UNLESS the explicit ``VCT_HUB_ALLOW_TEST_POST`` escape hatch is set (the
    poster's own direct-test file). Reads plain env vars, so it behaves
    identically on every OS. A read that raises (never expected for os.environ,
    but defensive) falls open to "not a test" = writes allowed — the guard must
    never itself break a real production write.
    """
    try:
        if os.environ.get(_HUB_ALLOW_TEST_POST_ENV, "").strip().lower() in (
            "true", "1", "yes", "on",
        ):
            return False
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return True
        return os.environ.get(_HUB_POST_DISABLED_ENV, "").strip().lower() in (
            "true", "1", "yes", "on",
        )
    except Exception:  # noqa: BLE001 — env read must never break a write path
        return False


def _vct_root_dir() -> Path:
    """Resolve <vct_root>: delegates to ``vco_lib.paths.vct_root_dir``.

    v0.2.47 RL-5 follow-up: the original inline reconstruction was
    flagged by ``tests/test_vct_root_dir_consolidation.py`` — only
    ``vco_lib.paths`` is allowed to construct the root path. Delegation
    here preserves the private-callsite shape (callers still go through
    this thin wrapper for unit-test patching convenience) while keeping
    the construction in exactly one place.
    """
    from vco_lib.paths import vct_root_dir as _canonical

    return _canonical()


def _read_hub_port() -> int:
    """Resolve hub port: $VCT_HUB_PORT -> <vct_root>/hub.port -> default 7700.

    The ONE Python reader, ``vco_lib.hub_ensure.resolve_hub_port`` (v0.2.97;
    this was a private copy). Silent, as this caller always was.
    """
    from vco_lib.hub_ensure import resolve_hub_port

    return resolve_hub_port(_vct_root_dir())


def _read_hub_token() -> str | None:
    """Read the hub bearer token from <vct_root>/hub.token.

    Returns None when the file is missing or unreadable. Caller treats
    None as "hub not running" and skips the POST entirely (soft-fail).

    The token rotates on every hub startup, so callers MUST NOT cache
    the result across requests — a single MCP subprocess can outlive
    multiple hub restarts.
    """
    p = _vct_root_dir() / "hub.token"
    try:
        return p.read_text().strip()
    except OSError:
        return None


# ---------------------------------------------------------------------------
# NB-06 (v0.2.101) + W3R-2 (v0.2.102): coalesce repeated hub-unreachable
# loss-ledger lines — one per EPISODE, across PROCESSES.
#
# A CLI-only user (no hub ever running) emits one RL event per search, so the
# old code appended one ``hub_not_running`` line PER SEARCH — a growing wall
# of identical rows in ``vco doctor`` that carry no new information. NB-06
# coalesced them per PROCESS, but hook/CLI producers are one process per
# search, so the wall grew anyway (W3R-2: reproduced — 3 processes, 3 lines;
# and the dominant live failure, ``timeout``, was never coalesced at all).
# The episode state now lives in a tiny JSON file beside the ledger so the
# Nth process in the same outage bumps a SHARED counter instead of appending
# the Nth line:
#   * the FIRST hub-unreachable failure of an episode appends one line,
#     tagged with the episode id;
#   * repeats while the hub stays unreachable bump ``suppressed`` — in the
#     state file AND in-place on the episode's own ledger line (under the
#     ledger's sidecar lock, so the count is visible immediately, not only
#     after the episode ends);
#   * a hub ANSWER (2xx or a structured HTTP error) ends the episode.
# Reasons classed as hub-unreachable: ``hub_not_running`` (no token),
# ``connection_refused``, ``connection_reset``, ``timeout``, ``os_error``,
# ``url_error``. ``http_*`` answers prove the hub is UP (they end the episode
# and are recorded per event — each is a distinct writer/hub rejection worth
# seeing), and ``not_serializable`` never contacted the hub at all.
_EPISODE_FILE_NAME = "hub_down_episode.json"

#: Bound on waiting for the episode-file lock; mirrors the ledger's own
#: ``_LOCK_TIMEOUT_S``. Past this the caller writes the line UNCOALESCED —
#: an extra line beats a lost one.
_EPISODE_LOCK_TIMEOUT_S = 1.0


def _episode_state_path() -> Path:
    """``<vct_root>/metrics/hub_down_episode.json`` — beside the loss ledger."""
    from vco_lib.paths import vct_metrics_dir

    return vct_metrics_dir() / _EPISODE_FILE_NAME


def _episode_update(mutate):
    """Read-modify-write the episode file under the repo's one file lock.

    Returns ``(True, mutate(state))`` on success, ``(False, None)`` when the
    state file could not be locked/read/written — callers then fall back to
    writing the ledger line directly. Never raises (bookkeeping must not
    break a write path that is already failing).
    """
    try:
        from vco_lib.atomic import atomic_write_json, exclusive_file_lock

        path = _episode_state_path()
        with exclusive_file_lock(
            path.with_name(path.name + ".lock"), timeout_s=_EPISODE_LOCK_TIMEOUT_S
        ):
            state: dict = {}
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    state = raw
            except (OSError, ValueError):
                state = {}
            result = mutate(state)
            path.parent.mkdir(parents=True, exist_ok=True)
            # One-home rule: no hand-rolled tmp+os.replace outside vco_lib.atomic.
            atomic_write_json(path, state, indent=None, fsync=False)
            return True, result
    except Exception:  # noqa: BLE001
        return False, None


def _bump_episode_ledger_line(episode_id: str, suppressed: int) -> None:
    """Rewrite the episode's ledger line with the new ``suppressed`` count.

    The ledger stays append-only for everything else; this is the ONE
    in-place update, taken under the same sidecar lock
    ``rl_telemetry_loss._rotate_and_append`` uses so a concurrent append or
    rotation cannot interleave. Best-effort: if the line has rotated out of
    the tail the count survives in the episode file and is simply not
    visible in the ledger. Never raises.
    """
    try:
        from vco_lib.atomic import atomic_write_text, exclusive_file_lock
        from vco_lib.rl_telemetry_loss import (
            drain_pending_locked, lock_path, loss_log_path, pending_dir,
        )

        path = loss_log_path()
        if not path.exists() and not pending_dir(path).exists():
            return
        marker = f'"episode":"{episode_id}"'
        with exclusive_file_lock(lock_path(path), timeout_s=_EPISODE_LOCK_TIMEOUT_S):
            # Fold in lines a writer spilled while the lock was busy (v0.2.104)
            # — the episode's own first line may be one of them.
            drain_pending_locked(path)
            if not path.exists():
                return
            lines = path.read_text(encoding="utf-8").splitlines()
            for i in range(len(lines) - 1, -1, -1):
                if marker not in lines[i]:
                    continue
                try:
                    rec = json.loads(lines[i])
                except ValueError:
                    return
                rec["suppressed"] = suppressed
                lines[i] = json.dumps(rec, separators=(",", ":"), default=str)
                # One-home rule: no hand-rolled tmp+os.replace outside
                # vco_lib.atomic. fsync stays on here — this rewrite is the
                # ONLY place the ledger is edited in place.
                atomic_write_text(path, "\n".join(lines) + "\n")
                return
    except Exception:  # noqa: BLE001
        return


def _reset_hub_down_bookkeeping_for_test() -> None:
    """Reset the hub-down episode state (tests share one state dir)."""
    try:
        path = _episode_state_path()
        path.unlink(missing_ok=True)
        path.with_name(path.name + ".lock").unlink(missing_ok=True)
    except OSError:
        pass


def _note_hub_contact() -> None:
    """The hub ANSWERED (a 2xx, or even a structured HTTP error) — the
    hub-down episode is over (NB-06), cross-process (W3R-2): a short-lived
    hook process ends the episode a long-lived MCP started, and vice versa.
    The suppressed count was already reflected on the episode's own ledger
    line by each in-place bump, so there is nothing to carry forward; the
    count left in the state file is a tombstone the next episode overwrites."""
    try:
        if not _episode_state_path().exists():
            return
    except OSError:
        return

    def _clear(state: dict) -> None:
        state["active"] = False

    _episode_update(_clear)


def _record_hub_unreachable(event: Any, reason: str) -> None:
    """Record one hub-unreachable loss, coalesced per episode ACROSS processes.

    First failure of an episode → one ledger line tagged ``episode=<id>``;
    a repeat while the episode is active → no new line, the episode's own
    line gets its ``suppressed`` count bumped in place instead. On any
    bookkeeping failure the line is written uncoalesced — an extra line
    beats a lost one.
    """

    def _mutate(state: dict):
        if state.get("active"):
            state["suppressed"] = int(state.get("suppressed") or 0) + 1
            return ("suppress", str(state.get("episode_id") or ""), state["suppressed"])
        state["active"] = True
        state["episode_id"] = f"{int(time.time() * 1000):x}-{os.getpid()}"
        state["suppressed"] = 0
        return ("record", state["episode_id"], 0)

    ok, outcome = _episode_update(_mutate)
    if not ok or outcome is None:
        _record_post_loss(event, reason)
        return
    action, episode_id, suppressed = outcome
    if action == "suppress":
        if episode_id:
            _bump_episode_ledger_line(episode_id, suppressed)
        return
    _record_post_loss(event, reason, episode=episode_id)


# ---------------------------------------------------------------------------
# Project-identity invalidation (v0.2.102, batch-8 review follow-up to W3R-9).
# The RL identity cache lives in ``weaviate_mcp.rl_enrichment`` (which imports
# this module, never the reverse), so the invalidation is a LAZY import at the
# moment it is needed — the same pattern ``telemetry_emit._default_writer_
# factory`` uses for its server import. (An import-time callback registration
# was tried first; a test-suite ``importlib.reload`` of either module silently
# dropped it.) When the hub rejects an event with 422 ``unknown_project_id``
# (the rl_events FK fired — the project row backing a cached identity is
# gone), the cached identity is dropped and the event is retried ONCE with
# ``project_id=None`` so it lands (tagged with its project_name) instead of
# being lost; the NEXT writer resolution re-resolves the config from the hub
# and stamps the fresh identity.
def _invalidate_cached_project_identity(project_id: str) -> None:
    """Drop the cached RL writer identity carrying ``project_id`` (422
    ``unknown_project_id``). Never raises."""
    try:
        from claude_mcp_servers.weaviate_mcp import rl_enrichment

        rl_enrichment.invalidate_project_identity(project_id)
    except Exception as exc:  # noqa: BLE001 — invalidation must never break a write path
        logger.debug("project-id invalidation unavailable (%s)", exc)


def _http_error_code(e: "urllib.error.HTTPError") -> str:
    """The hub's structured ``error.code`` from an HTTPError body, or ""."""
    try:
        body = json.loads(e.read().decode("utf-8", "replace"))
        return str(body.get("error", {}).get("code") or "")
    except Exception:  # noqa: BLE001 — a non-JSON error body is just "no code"
        return ""


def _open_url(request: Any, timeout: float) -> Any:
    from vco_lib.service_probe_http import open_url  # noqa: PLC0415 - as elsewhere here

    return open_url(request, timeout)


def _retry_without_project_id(
    event: dict[str, Any], url: str, token: str, timeout: float
) -> bool:
    """ONE retry of a 422 ``unknown_project_id`` rejection with
    ``project_id=None`` — the row lands (FK-safe) tagged by ``project_name``.
    Returns True on 2xx, False otherwise (the caller records the loss)."""
    retry_event = dict(event)
    retry_event["project_id"] = None
    try:
        body = json.dumps(retry_event).encode("utf-8")
    except (TypeError, ValueError):
        return False
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with _open_url(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except Exception:  # noqa: BLE001 — the caller records the loss
        return False


def post_rl_event(event: dict[str, Any], timeout: float = _DEFAULT_TIMEOUT_S) -> bool:
    """POST one v3 RL event to the hub's ``/api/v1/rl/events`` route.

    Returns True on HTTP 2xx, False on any error (missing token, connect
    refused, timeout, non-2xx response). Never raises.

    Body schema (matches the hub's ``rl_events_api::PostEventBody``):

        {
            "event_type":       "retrieval" | "citation" | outcome type,
            "schema_version":   int,
            "ts_ms":            int (unix epoch ms; writer-side time),
            "project_id":       str | null,
            "project_name":     str | null,
            "task_id":          str (required),
            "task_type":        str | null,
            "embedding_source": str | null,
            "embedding_dim":    int | null,
            "embedding_model":  str | null,
            "payload_json":     str (the full v3 event JSON, verbatim)
        }

    The hub validates ``event_type`` is one of the types its handler allows
    (``retrieval``, ``citation`` and the V52-M outcome types ``bash_outcome``,
    ``edit_outcome``, ``pre_bash`` — ``rl_events_api.rs``) and requires
    non-empty ``task_id`` + ``payload_json``. Caller is responsible
    for providing those — a 400 from the hub is a writer bug, not a
    soft-fail-recoverable condition.

    Args:
        event: A dict matching the body schema above.
        timeout: Per-request timeout in seconds. Default 2.0. The hub
            INSERT is microsecond-fast; long timeouts here would only
            mask a wedged hub.

    Returns:
        True if the hub returned 2xx; False otherwise (including the
        "hub not running" case where no token file exists).
    """
    # WP-R: hermeticity chokepoint. Under a test context (PYTEST_CURRENT_TEST or
    # the explicit RL_HUB_POST_DISABLED opt-out) suppress the write entirely so a
    # test can never pollute the production rl_events table. Same "event lost"
    # return (False) as the hub-not-running path, so the caller's soft-fail flow
    # is unchanged.
    if _in_test_context():
        logger.debug("rl_events POST suppressed (test context)")
        return False

    token = _read_hub_token()
    if token is None:
        _record_hub_unreachable(event, "hub_not_running")
        return False

    port = _read_hub_port()
    url = f"http://127.0.0.1:{port}/api/v1/rl/events"

    try:
        body = json.dumps(event).encode("utf-8")
    except (TypeError, ValueError) as exc:
        # Caller bug: event isn't JSON-serializable. Recorded as a loss (the
        # label is gone either way) but DON'T raise — we still return False
        # so the caller's flow is uniform with the network-failure case.
        logger.debug("rl_events POST skipped: not JSON-serializable (%s)", exc)
        _record_post_loss(event, "not_serializable")
        return False

    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    for attempt in (1, 2):
        try:
            with _open_url(req, timeout=timeout) as resp:
                if 200 <= resp.status < 300:
                    _note_hub_contact()
                    return True
                # The hub ANSWERED (with a rejection) — it is up, so any
                # hub-down episode is over. http_* lines are NOT coalesced:
                # each is a distinct writer/hub rejection worth seeing.
                _note_hub_contact()
                _record_post_loss(event, f"http_{resp.status}")
                return False
        except urllib.error.HTTPError as e:
            # The hub returned a structured 4xx/5xx — the hub IS reachable but
            # REJECTED this event, so the label is genuinely LOST. A 413 means
            # the payload exceeded the 16 MiB axum body limit (raised from 2 MB
            # by WP-Q; the explicit const lives in rl_events_api.rs). The
            # client-side size guard in
            # telemetry_writer._trim_event_to_payload_cap should keep events
            # under it, so a 413 here signals a pathological event worth
            # investigating; a 4xx/5xx otherwise signals a writer bug (e.g.
            # unknown event_type). Not retried: the same body gets the same
            # answer.
            _note_hub_contact()
            # W3R-9 follow-up (v0.2.102): 422 ``unknown_project_id`` means the
            # rl_events FK fired — the project row behind a CACHED identity is
            # gone. Drop the cached identity (the next emit re-resolves from
            # the hub, which is up) and retry THIS event once with
            # project_id=None so it lands instead of being lost.
            if (
                e.code == 422
                and _http_error_code(e) == "unknown_project_id"
                and isinstance(event, dict)
                and event.get("project_id")
            ):
                _invalidate_cached_project_identity(str(event["project_id"]))
                if _retry_without_project_id(event, url, token, timeout):
                    _note_hub_contact()
                    # Landed with degraded attribution (project_name kept,
                    # project_id dropped): say so once per event so the
                    # window is visible, never silent.
                    logger.info(
                        "rl-hub: cached project_id rejected (422 unknown_project_id); "
                        "event %s re-posted without project_id",
                        str(event.get("task_id", "?"))[:64],
                    )
                    return True
            _record_post_loss(event, f"http_{e.code}")
            return False
        except urllib.error.URLError as e:
            # Connect-REFUSED is the hub restarting (token on disk, listener
            # not up yet, or a respawn in flight): ONE bounded retry after a
            # short pause. Refused is the only case where the request provably
            # never reached the hub. A RESET may arrive after the hub already
            # committed the INSERT (rl_events dedupes only EXACT re-POSTs of
            # the same (task_id, event_type, ts_ms) — W3R-7), so retrying it
            # could store the event twice and bias training (v0.2.100 W5R-06):
            # it is recorded as lost instead. Anything else (DNS, TLS, a timeout
            # wrapped in URLError) is not retried either.
            if attempt == 1 and isinstance(e.reason, ConnectionRefusedError):
                time.sleep(_RETRY_PAUSE_S)
                continue
            _record_hub_unreachable(event, _url_error_reason(e))
            return False
        except (OSError, TimeoutError) as exc:
            _record_hub_unreachable(
                event, "timeout" if isinstance(exc, TimeoutError) else "os_error"
            )
            return False
    return False  # pragma: no cover — the loop always returns


#: Pause before the single retry of a refused connection. Small: the
#: retry exists for a hub mid-restart, and the caller may be a latency-bounded
#: hook.
_RETRY_PAUSE_S = 0.2


def _url_error_reason(e: "urllib.error.URLError") -> str:
    """Short, stable reason tag for a URLError (no free text in the ledger)."""
    r = getattr(e, "reason", None)
    if isinstance(r, ConnectionRefusedError):
        return "connection_refused"
    if isinstance(r, ConnectionResetError):
        return "connection_reset"
    if isinstance(r, TimeoutError):
        return "timeout"
    return "url_error"


def _record_post_loss(event: Any, reason: str, **detail: Any) -> None:
    """Record one lost RL event in the shared loss ledger. Never raises.

    ``detail`` adds small, non-sensitive fields to the ledger line (e.g. the
    NB-06 ``suppressed`` count).
    """
    try:
        from vco_lib.rl_telemetry_loss import KIND_HUB_POST_FAILED, record_loss

        ev = event if isinstance(event, dict) else {}
        record_loss(
            KIND_HUB_POST_FAILED,
            reason,
            event_type=ev.get("event_type"),
            task_type=ev.get("task_type"),
            embedding_source=ev.get("embedding_source"),
            task_id=ev.get("task_id"),
            **detail,
        )
    except Exception as exc:  # noqa: BLE001 — the loss record must not raise
        logger.debug("rl_events POST loss could not be recorded (%s)", exc)


def post_rl_prune(
    *,
    cutoff_ms: Optional[int] = None,
    max_rows: Optional[int] = None,
    project_id: Optional[str] = None,
    scope: Optional[str] = None,
    timeout: float = _DEFAULT_TIMEOUT_S,
) -> Optional[dict[str, Any]]:
    """RL-5 (v0.2.73): drive the hub-side ``rl_events`` prune route.

    POSTs a prune request to ``/api/v1/rl/events/prune`` (added hub-side by the
    W2-B track — see the RL-5 patch spec). The hub deletes events older than
    ``cutoff_ms`` and/or keeps only the newest ``max_rows`` rows, then returns
    ``{"ok": true, "deleted": <n>}``.

    Return contract (deliberately three-valued so the retention driver can tell
    "route missing" apart from "route ran, deleted 0"):

      * ``dict``  — the hub's 2xx JSON body (``{"deleted": N, ...}``).
      * ``None``  — the route does not exist on this hub binary (404) OR the
        hub is unreachable / token missing / any transport error. The driver
        treats None as "prune not available; corpus untouched" and moves on.

    Never raises. Retention is best-effort — a wedged hub must never break the
    RL write path or the user-facing search.

    Args:
        cutoff_ms: Delete events with ``ts_ms < cutoff_ms``. None → no age bound.
        max_rows: Keep at most this many most-recent rows. None → no row bound.
        project_id: The project whose rows are pruned, with ``scope="project"``.
        scope: Whose rows: ``"project"`` (with ``project_id``), ``"unowned"``
            (rows with no project or an unregistered one) or ``"all"`` (a
            person's explicit request). None: ``"project"`` when ``project_id``
            is given, else ``"unowned"`` — a caller that cannot name its
            project never prunes the rows of a registered one.
        timeout: Per-request timeout (s).
    """
    # WP-R: hermeticity chokepoint (same as post_rl_event). The retention driver
    # calls this inside ``log_retrieval`` on the write cadence, so a test that
    # triggers a retrieval emit would otherwise reach the real hub's prune route.
    # Under a test context, no-op with the "route unavailable" sentinel (None) so
    # the driver treats it as "corpus untouched" and moves on.
    if _in_test_context():
        logger.debug("rl_events prune suppressed (test context)")
        return None

    token = _read_hub_token()
    if token is None:
        logger.debug("rl_events prune skipped: no hub.token (hub not running?)")
        return None

    port = _read_hub_port()
    url = f"http://127.0.0.1:{port}/api/v1/rl/events/prune"

    body_obj: dict[str, Any] = {}
    if cutoff_ms is not None:
        body_obj["cutoff_ms"] = int(cutoff_ms)
    if max_rows is not None:
        body_obj["max_rows"] = int(max_rows)
    body_obj["scope"] = scope or ("project" if project_id else "unowned")
    if project_id:
        body_obj["project_id"] = str(project_id)
    elif body_obj["scope"] == "unowned":
        # A hub from before `scope` ignores that key and reads "no project_id"
        # as every project. An empty one selects nothing there, and this hub
        # reads it as none.
        body_obj["project_id"] = ""

    try:
        body = json.dumps(body_obj).encode("utf-8")
    except (TypeError, ValueError) as exc:
        logger.debug("rl_events prune skipped: not JSON-serializable (%s)", exc)
        return None

    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with _open_url(req, timeout=timeout) as resp:
            if 200 <= resp.status < 300:
                try:
                    return json.loads(resp.read().decode("utf-8"))
                except Exception:  # noqa: BLE001 — 2xx with unparseable body
                    return {"ok": True}
            return None
    except urllib.error.HTTPError as e:
        # 404 == route absent on an older hub binary → treat as "unsupported"
        # (None) so the driver degrades gracefully rather than logging noise.
        if e.code == 404:
            logger.debug("rl_events prune route absent (404); older hub binary")
        else:
            logger.debug("rl_events prune returned HTTP %s", e.code)
        return None
    except urllib.error.URLError as e:
        logger.debug("rl_events prune URL error: %s", e.reason)
        return None
    except (OSError, TimeoutError) as exc:
        logger.debug("rl_events prune failed: %s", exc)
        return None


__all__ = ["post_rl_event", "post_rl_prune"]
