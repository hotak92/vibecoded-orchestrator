# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Functional-health EVIDENCE of the local model server — the one home.

v0.2.111 (P2 of the llama.cpp migration, review finding M2). The health
DECISIONS — one bounded real embed, BUSY while a young container loads, a
STALLED strike chain before WEDGED, unload before any restart, ownership
re-proved, rate limit and attempt budget — stay where they were
(``vco_lib.ollama_pull``: ``ollama_embed_verdict`` / ``heal_owned_ollama``).
What changed is the EVIDENCE they read, and it lives here, next to the wire
helpers it shares with the embedding path (:mod:`.llamacpp`), so the probe
and the embed path cannot speak two protocols again:

* the probe is ONE ``POST /v1/embeddings`` built by
  :func:`.llamacpp.embeddings_request_body` — the same body every embed
  sends — and its answer is classified by :func:`classify_embed_answer`;
* a query-path failure is classified from the structured error the backend
  raised (:func:`classify_exception`), never from wording alone;
* "is the server making progress?" is :func:`activity_snapshot` — each
  model's ``GET /models`` status plus, for a LOADED model only, its slots'
  ``id_task`` / ``is_processing`` (``GET /slots?model=``). Two snapshots
  that differ prove the server finished or started work in between. A model
  that is not loaded is never asked for its slots: that request would load it;
* the unload that clears a hung load without a restart is
  ``POST /models/unload`` for every loaded or loading model
  (:func:`models_to_unload` / :data:`UNLOAD_PATH`).

Evidence measured on build b13119 (the pinned image, 2026-12-10):

========================================  ===================================
answer                                     verdict
========================================  ===================================
200 + finite non-zero vector               READY
200 + all-zero / NaN / inf vector          LOAD_CRASHED (the runner is broken)
200 + not the wire shape                   UNKNOWN
503 (busy / loading)                       BUSY — the caller bounds it by age
500 ``model name=… failed to load``        LOAD_CRASHED (the child exited)
500 with a crash marker                    LOAD_CRASHED
400 ``model '…' not found``                MODEL_MISSING (not in the preset)
400 ``exceed_context_size_error``          MISCONFIGURED — a one-word probe
                                           cannot exceed a correct window
NVML driver/library mismatch text          DRIVER_MISMATCH (reboot)
anything else                              UNKNOWN
========================================  ===================================

The router itself answers ``/health`` 200 while a child loads; a request for
a loading model WAITS for the load (no 503), so a hung load shows up as a
probe timeout with the model ``loading`` in ``/models`` — the caller's
age-bounded strike chain decides it.

Stdlib only.
"""

from __future__ import annotations

import json
from urllib.parse import quote
from typing import Any, Callable, Mapping, Optional

from vco_lib.local_model_server.llamacpp import (
    EMBEDDINGS_PATH,
    MODELS_PATH,
    embeddings_request_body,
    is_context_overflow_refusal,
    parse_embeddings_response,
)
from vco_lib.local_model_server.provider import (
    InvalidEmbeddingError,
    LocalModelHTTPError,
    LocalModelUnreachable,
    MalformedResponseError,
)

__all__ = [
    "BUSY",
    "DRIVER_MISMATCH",
    "LOAD_CRASHED",
    "MISCONFIGURED",
    "MODEL_MISSING",
    "PROBE_INPUT",
    "READY",
    "SLOTS_PATH",
    "STALLED",
    "UNAVAILABLE",
    "UNKNOWN",
    "UNLOAD_PATH",
    "WEDGED",
    "activity_snapshot",
    "classify_embed_answer",
    "classify_exception",
    "models_to_unload",
    "probe_request",
    "readable_models",
]

# Verdicts. The VALUES are the strings the Ollama-era health layer wrote into
# its state file, log and heal marker (``~/.vct/state/ollama-health.json``,
# ``logs/ollama-health.log``); they are unchanged so a user's stored state
# keeps its meaning across the runtime change.
READY = "ready"
UNAVAILABLE = "unavailable"
LOAD_CRASHED = "load_crashed"
MODEL_MISSING = "model_missing"
BUSY = "busy"
STALLED = "stalled"
WEDGED = "wedged"
DRIVER_MISMATCH = "driver_mismatch"
MISCONFIGURED = "misconfigured"
UNKNOWN = "unknown"

#: The probe's one input: one word, so no correct window can refuse it.
PROBE_INPUT = "health"
SLOTS_PATH = "/slots"
UNLOAD_PATH = "/models/unload"

#: Statuses ``GET /models`` reports for a model that holds (or is taking)
#: memory — what an unload releases.
_HOLDING = ("loaded", "loading")

_DRIVER_MARKERS = ("driver/library version mismatch", "failed to initialize nvml")
_LOAD_FAILED_MARKERS = ("failed to load",)
_CRASH_MARKERS = (
    "segmentation fault", "core dumped", "signal:", "process has terminated",
    "exited with status", "terminated unexpectedly",
)


def _error_text(body: Any) -> tuple[str, str]:
    """``(error type, message)`` of an answer body; the raw text otherwise."""
    text = body.decode("utf-8", "replace") if isinstance(body, bytes) else str(body or "")
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):
        return "", text
    error = parsed.get("error") if isinstance(parsed, dict) else None
    if isinstance(error, dict):
        return str(error.get("type") or ""), str(error.get("message") or text)
    if isinstance(error, str):
        return "", error
    return "", text


def probe_request(model: str) -> tuple[str, dict[str, Any]]:
    """``(path, body)`` of the functional probe: the embed path's own body."""
    return EMBEDDINGS_PATH, embeddings_request_body(model, PROBE_INPUT)


def classify_embed_answer(status: int, body: Any, *, model: str = "") -> tuple[str, str]:
    """Pure ``(verdict, why)`` for one ``/v1/embeddings`` answer (table above)."""
    error_type, message = _error_text(body)
    lowered = message.lower()
    if any(mark in lowered for mark in _DRIVER_MARKERS):
        return DRIVER_MISMATCH, (
            "the NVIDIA driver was updated without a reboot: reboot the machine; "
            "a container restart cannot fix the driver/library mismatch"
        )
    if status == 503:
        return BUSY, "the local model server is busy or still loading the model; retry shortly"
    if status == 500 and any(mark in lowered for mark in _LOAD_FAILED_MARKERS + _CRASH_MARKERS):
        return LOAD_CRASHED, f"the local model server could not run the model ({message[:300]})"
    if status in (400, 404) and is_context_overflow_refusal(error_type, message):
        return MISCONFIGURED, (
            "the local model server refused a one-word input as too long for the model's "
            f"window — its preset does not match VCO's model table ({message[:300]})"
        )
    if status in (400, 404) and "not found" in lowered and "model" in lowered:
        return MODEL_MISSING, (
            f"the local model server does not serve the model{' ' + model if model else ''} "
            f"({message[:300]})"
        )
    if status == 200:
        try:
            payload = json.loads(body.decode("utf-8", "replace") if isinstance(body, bytes)
                                 else str(body or ""))
        except (ValueError, TypeError) as exc:
            return UNKNOWN, f"the local model server returned an unreadable embedding ({exc})"
        try:
            parse_embeddings_response(payload, model=model or "?", expected=1)
        except InvalidEmbeddingError as exc:
            return LOAD_CRASHED, f"{exc} (HTTP 200)"
        except MalformedResponseError as exc:
            return UNKNOWN, str(exc)
        return READY, "the local model server returned a finite, non-zero embedding"
    return UNKNOWN, f"the local model server answered {EMBEDDINGS_PATH} with HTTP {status}: {message[:300]}"


def classify_exception(exc: BaseException) -> tuple[str, str]:
    """``(verdict, why)`` for an error the embedding backend RAISED (query path).

    Decided on structure: the error class, its HTTP status and its
    ``context_overflow`` flag; the message is read only to tell a crash from
    another server error, as :func:`classify_embed_answer` does."""
    if isinstance(exc, InvalidEmbeddingError):
        return LOAD_CRASHED, str(exc)
    if isinstance(exc, LocalModelHTTPError):
        if exc.context_overflow:
            return MISCONFIGURED, str(exc)
        return classify_embed_answer(int(exc.status_code or 0), _wire_body(str(exc)))
    if isinstance(exc, MalformedResponseError):
        return UNKNOWN, str(exc)
    if isinstance(exc, LocalModelUnreachable):
        return UNAVAILABLE, str(exc)
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return classify_embed_answer(status, _wire_body(str(exc)))
    return UNAVAILABLE, str(exc)


def _wire_body(message: str) -> str:
    """The body part of a :func:`.llamacpp.http_error` message (it appends the
    server's body after ``": "``); the whole message when there is none."""
    head, sep, tail = message.partition(": ")
    return tail if sep and tail.lstrip().startswith("{") else message


def _models(payload: Any) -> list[Mapping[str, Any]]:
    data = payload.get("data") if isinstance(payload, dict) else None
    return [m for m in data if isinstance(m, dict) and isinstance(m.get("id"), str)] \
        if isinstance(data, list) else []


def _status(entry: Mapping[str, Any]) -> str:
    status = entry.get("status")
    value = status.get("value") if isinstance(status, dict) else status
    return str(value or "")


def activity_snapshot(get_json: Callable[[str], Any]) -> Optional[dict[str, Any]]:
    """``{served name: (status, slots)}`` — ``None`` when ``/models`` is unread.

    ``get_json(path)`` returns the parsed body of ``GET <base><path>`` or
    raises. ``slots`` is ``((id, id_task, is_processing), ...)`` for a LOADED
    model and ``None`` otherwise (asking an unloaded model for its slots
    would load it). Any change between two snapshots — a status, a task id,
    a busy flag — proves the server made progress in between."""
    try:
        entries = _models(get_json(MODELS_PATH))
    except Exception:  # noqa: BLE001 — an unreadable listing is "unknown"
        return None
    if not entries:
        return None
    snapshot: dict[str, Any] = {}
    for entry in entries:
        name, status = entry["id"], _status(entry)
        slots: Optional[tuple[tuple[Any, Any, Any], ...]] = None
        if status == "loaded":
            try:
                raw = get_json(f"{SLOTS_PATH}?model={quote(name, safe='')}")
                slots = tuple(
                    (s.get("id"), s.get("id_task"), bool(s.get("is_processing")))
                    for s in raw if isinstance(s, dict)
                ) if isinstance(raw, list) else None
            except Exception:  # noqa: BLE001 — a missing slot view is no evidence
                slots = None
        snapshot[name] = (status, slots)
    return snapshot


def _readable(entry: Mapping[str, Any]) -> bool:
    """Whether a ``/v1/models`` entry's FILE is there. A llama-server router
    entry (``owned_by: llamacpp``) carries ``context_length`` only when the
    router could read the model's GGUF header at start — a preset model whose
    file is missing is listed without it (verified on build b13119). Any
    other server lists only the models it has."""
    if entry.get("owned_by") != "llamacpp":
        return True
    length = entry.get("context_length")
    return isinstance(length, int) and not isinstance(length, bool)


def readable_models(payload: Any) -> Optional[frozenset[str]]:
    """VCO model ids a ``GET /v1/models`` (or ``/models``) body lists AND
    could read; ``None`` when the body is not a model listing. A served name
    maps back to VCO's id through the registry; any other id (an Ollama tag)
    is kept as it is."""
    from vco_lib.local_model_server.registry import model_id_for_served_name

    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        return None
    return frozenset(model_id_for_served_name(e["id"]) for e in _models(payload) if _readable(e))


def models_to_unload(payload: Any) -> list[str]:
    """Served names ``GET /models`` reports loaded or loading (sorted)."""
    return sorted(e["id"] for e in _models(payload) if _status(e) in _HOLDING)
