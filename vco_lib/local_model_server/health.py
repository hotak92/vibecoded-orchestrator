# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Functional-health EVIDENCE of the local model server — the one home.

v0.2.111 (P2 of the llama.cpp migration, review finding M2). The health
DECISIONS — one bounded real embed, BUSY while a young container loads, a
STALLED strike chain before WEDGED, unload before any restart, ownership
re-proved, rate limit and attempt budget — stay where they were
(``vco_lib.local_models_ops``: ``ollama_embed_verdict`` / ``heal_owned_local_models``).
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

Evidence measured on build b13119 (pinned until 2026-12-15; the current pin
b13043 answers the same shapes, verified 2026-12-15):

========================================  ===================================
answer                                     verdict
========================================  ===================================
200 + finite non-zero vector               READY
200 + all-zero / NaN / inf vector          LOAD_CRASHED (the runner is broken)
200 + not the wire shape                   UNKNOWN
503 (busy / loading)                       BUSY — the caller bounds it by age
500 ``model name=… failed to load``        MODEL_UNLOADABLE — the child could
                                           not start: usually a missing,
                                           unreadable or unsupported file,
                                           sometimes GPU memory briefly
                                           exhausted (never restarted by VCO;
                                           the remedy says when one manual
                                           restart is worth trying)
500 with a crash marker                    LOAD_CRASHED
400 ``model '…' not found``                MODEL_MISSING (not in the preset)
400 ``exceed_context_size_error``          MISCONFIGURED — a one-word probe
                                           cannot exceed a correct window
NVML driver/library mismatch text          DRIVER_MISMATCH (reboot)
anything else                              UNKNOWN
========================================  ===================================

A model the router cannot load is, as a rule, the MODEL's problem, not the
server's: the router keeps serving every other model, and a restart re-reads
the same file. VCO never restarts over it (a GPU that was briefly out of
memory fails the same way; the remedy tells the user when one manual restart
is worth trying). :func:`refine_with_listing` reads ``GET /v1/models`` once to say which
problem it is — no readable file (``context_length`` absent: MODEL_MISSING)
or a file the build refuses (MODEL_UNLOADABLE) — and a row VCO's table marks
``loads_on_pinned_build = false`` is answered without asking the server at
all (:func:`pinned_build_refusal`). A listing that is not llama-server's (an
adopted Ollama: ``owned_by`` is never ``llamacpp``) is FOREIGN_SERVER: that
server does not know the names VCO sends, so nothing VCO restarts can help.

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
    "FOREIGN_SERVER",
    "LLAMACPP_OWNER",
    "LOAD_CRASHED",
    "MISCONFIGURED",
    "MODEL_MISSING",
    "MODEL_UNLOADABLE",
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
    "RUNTIME_FOREIGN",
    "RUNTIME_LLAMACPP",
    "foreign_server_text",
    "holds_models",
    "listed_models",
    "listing_runtime",
    "missing_file_text",
    "models_loading",
    "models_to_unload",
    "pinned_build_refusal",
    "probe_request",
    "readable_models",
    "refine_with_listing",
    "table_marks_unloadable",
    "unloadable_text",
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
MODEL_UNLOADABLE = "model_unloadable"
FOREIGN_SERVER = "foreign_server"
UNKNOWN = "unknown"

#: ``owned_by`` of every entry llama-server's router lists (build b13119;
#: an Ollama lists ``library`` or the model's namespace there).
LLAMACPP_OWNER = "llamacpp"
#: :func:`listing_runtime` answers.
RUNTIME_LLAMACPP = "llama.cpp"
RUNTIME_FOREIGN = "foreign"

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
    if status == 500 and any(mark in lowered for mark in _LOAD_FAILED_MARKERS):
        return MODEL_UNLOADABLE, unloadable_text(model, detail=message[:300])
    if status == 500 and any(mark in lowered for mark in _CRASH_MARKERS):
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


def _has_file(entry: Mapping[str, Any]) -> bool:
    """A llama-server router entry carries ``context_length`` only when the
    router could read the model's GGUF header at start — a preset model whose
    file is missing is listed without it (verified on build b13119)."""
    length = entry.get("context_length")
    return isinstance(length, int) and not isinstance(length, bool)


def _readable(entry: Mapping[str, Any]) -> bool:
    """Whether a ``/v1/models`` entry is a model VCO's embed path can use.

    * llama-server (``owned_by: llamacpp``): its file is there AND VCO's
      table does not mark it as one the pinned build cannot load.
    * any other server (an adopted Ollama): only under the name the embed
      path SENDS — the registry's served name. An Ollama tag such as
      ``qwen3-embedding:0.6b`` is not that name, so it never counts as
      present for a request that asks for ``qwen3-embedding-0.6b``."""
    from vco_lib.local_model_server.registry import (
        model_id_for_served_name,
        unloadable_on_pinned_build,
    )

    name = entry["id"]
    if entry.get("owned_by") == LLAMACPP_OWNER:
        return _has_file(entry) and not unloadable_on_pinned_build(name)
    return model_id_for_served_name(name) != name


def readable_models(payload: Any) -> Optional[frozenset[str]]:
    """VCO model ids a ``GET /v1/models`` (or ``/models``) body lists AND
    VCO can use (:func:`_readable`); ``None`` when the body is not a model
    listing. A served name maps back to VCO's id through the registry."""
    from vco_lib.local_model_server.registry import model_id_for_served_name

    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        return None
    return frozenset(model_id_for_served_name(e["id"]) for e in _models(payload) if _readable(e))


def listed_models(payload: Any) -> Optional[frozenset[str]]:
    """Every model id a listing names, readable or not (an adopted Ollama's
    own tags included) — "does this server hold the user's models?";
    ``None`` when the body is not a model listing."""
    from vco_lib.local_model_server.registry import model_id_for_served_name

    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        return None
    return frozenset(model_id_for_served_name(e["id"]) for e in _models(payload))


def holds_models(payload: Any) -> bool:
    """Whether a listing's server holds model FILES a switch away from it
    would leave behind: a llama-server entry whose file it could read, or
    any entry of a foreign server (an adopted Ollama's models are the
    user's data whatever VCO thinks of their names). Unreadable → False."""
    for entry in _models(payload):
        if entry.get("owned_by") != LLAMACPP_OWNER or _has_file(entry):
            return True
    return False


def listing_runtime(payload: Any) -> Optional[str]:
    """Which server wrote a ``/v1/models`` body: :data:`RUNTIME_LLAMACPP`
    when any entry is llama-server's, :data:`RUNTIME_FOREIGN` when it lists
    models and none is (an adopted Ollama), ``None`` when it lists nothing
    or is not a listing (nothing to tell them apart by)."""
    entries = _models(payload)
    if not entries:
        return None
    if any(e.get("owned_by") == LLAMACPP_OWNER for e in entries):
        return RUNTIME_LLAMACPP
    return RUNTIME_FOREIGN


def foreign_server_text(payload: Any, *, who: str = "") -> str:
    """Why a foreign model server cannot serve VCO (``who`` names it when
    known, e.g. ``"Ollama 0.40.5"``)."""
    ids = sorted(e["id"] for e in _models(payload))
    sample = ", ".join(ids[:4]) + (", ..." if len(ids) > 4 else "")
    name = who or "a model server that is not llama.cpp's llama-server"
    return (
        f"the local model server VCO is pointed at is {name}, not the llama.cpp server VCO "
        f"runs since v0.2.111: it lists its own model names ({sample or 'none'}) and does not "
        "serve the names VCO sends, so every embed through it fails and a restart cannot "
        "change that. VCO v0.2.111 cannot use an adopted Ollama as its local model server"
    )


def _spec_for(model: str) -> Any:
    from vco_lib.local_model_server.registry import lookup, model_id_for_served_name

    return (lookup(model) or lookup(model_id_for_served_name(model))) if model else None


def missing_file_text(model: str) -> str:
    """Why ``model`` is missing, naming where the server reads its file."""
    from vco_lib.local_model_server.preset import container_model_path

    spec = _spec_for(model)
    if spec is None:
        return "not a model VCO's local model server serves (not in its model table)"
    if not spec.loads_on_pinned_build:
        return unloadable_text(spec.id)
    return (f"the local model server has no readable file for it "
            f"(it reads {container_model_path(spec)} inside the container)")


def unloadable_text(model: str, *, detail: str = "") -> str:
    """Why the server cannot LOAD ``model``. Two cases, told apart by the
    evidence VCO has:

    * VCO's model table marks the model as not loading on the pinned build
      (:func:`table_marks_unloadable`): a file problem for certain, which a
      restart cannot fix;
    * any other ``failed to load``: the router's answer does not say why the
      child died. Usually it is the file (unreadable, incomplete, not
      supported), which a restart re-reads unchanged; but a child that ran
      out of GPU memory while another model held it fails the same way, and
      one restart can clear that. VCO itself never restarts over it (no
      restart loop); the text says when a manual restart is worth trying."""
    spec = _spec_for(model)
    where = ""
    if spec is not None:
        from vco_lib.local_model_server.preset import container_model_path

        where = f"; the server reads it at {container_model_path(spec)} inside the container"
    tail = f" ({detail})" if detail else ""
    if table_marks_unloadable(model):
        return (f"the local model server cannot load {model or 'the model'}: the llama.cpp build "
                "VCO runs cannot load this model's file (VCO's model table records it as not "
                f"loading on that build){where}. Other models keep serving and a restart cannot "
                f"fix it{tail}")
    return (f"the local model server cannot load {model or 'the model'}: usually its file is "
            "unreadable, incomplete or not supported by the server's llama.cpp build, which a "
            "restart cannot fix; but a load also fails this way when GPU memory was briefly "
            f"exhausted, so if this model loaded before, one restart of the server can clear "
            f"it{where}. Other models keep serving{tail}")


def table_marks_unloadable(model: str) -> bool:
    """True when VCO's model table records ``model`` as not loading on the
    pinned llama.cpp build — the one case known to be the file's for sure."""
    spec = _spec_for(model)
    return spec is not None and not spec.loads_on_pinned_build


def pinned_build_refusal(model: str) -> Optional[tuple[str, str]]:
    """``(MODEL_UNLOADABLE, why)`` for a model VCO's table marks as not
    loading on the pinned build — decided without asking the server, so the
    probe never starts a child that is known to fail; ``None`` otherwise."""
    if table_marks_unloadable(model):
        return MODEL_UNLOADABLE, unloadable_text(model)
    return None


def _entry_for(payload: Any, model: str) -> Optional[Mapping[str, Any]]:
    from vco_lib.local_model_server.registry import served_name

    names = {served_name(model), model}
    for entry in _models(payload):
        if entry["id"] in names:
            return entry
    return None


def refine_with_listing(state: str, why: str, model: str, payload: Any, *,
                        who: str = "") -> tuple[str, str]:
    """Sharpen a MODEL_MISSING / MODEL_UNLOADABLE verdict with one
    ``GET /v1/models`` body (``payload``; ``None`` when it could not be read
    — the verdict then stands as it is). Pure.

    * a foreign listing (:func:`listing_runtime`) → FOREIGN_SERVER;
    * MODEL_UNLOADABLE for a model listed WITHOUT a readable file →
      MODEL_MISSING, naming where the server reads it;
    * MODEL_UNLOADABLE otherwise keeps its verdict, with the router's own
      record of the failed start (``status.failed`` / ``exit_code``)."""
    if state not in (MODEL_MISSING, MODEL_UNLOADABLE) or payload is None:
        return state, why
    if listing_runtime(payload) == RUNTIME_FOREIGN:
        return FOREIGN_SERVER, foreign_server_text(payload, who=who)
    if state != MODEL_UNLOADABLE:
        return state, why
    entry = _entry_for(payload, model)
    if entry is None:
        return state, why
    if entry.get("owned_by") == LLAMACPP_OWNER and not _has_file(entry):
        return MODEL_MISSING, missing_file_text(model)
    status = entry.get("status")
    if isinstance(status, dict) and status.get("failed"):
        return state, (f"{why}; the router records its last start as failed "
                       f"(exit code {status.get('exit_code')})")
    return state, why


def models_to_unload(payload: Any) -> list[str]:
    """Served names ``GET /models`` reports loaded or loading (sorted)."""
    return sorted(e["id"] for e in _models(payload) if _status(e) in _HOLDING)


def models_loading(payload: Any) -> list[str]:
    """Served names ``GET /models`` reports as still loading (sorted) — a
    server restart now would abort those loads."""
    return sorted(e["id"] for e in _models(payload) if _status(e) == "loading")
