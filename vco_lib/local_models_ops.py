# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Local model server readiness + verified model presence (v0.2.100 AD-6, L1-F14;
v0.2.111 llama.cpp runtime).

Moved out of ``install.py`` (``_wait_for_ollama`` / ``_pull_ollama_models``,
which keeps thin shims) and made honest. v0.2.111: VCO's local model container
(the ``local_models`` service row, container ``vco_local_models``, host port 11435 — names
kept so stored rows, ledgers and user settings keep their keys) runs upstream
llama.cpp ``llama-server`` in router mode instead of Ollama:

* :func:`wait_ready` either sees the server answer ``GET /v1/models`` or
  raises :class:`OllamaNotReadyError` — it never prints ``TIMEOUT`` and lets
  the run carry on as if the models were there;
* :func:`list_present` reads ``GET /v1/models``: a model is PRESENT when the
  server lists it and could read its file — the router reads every preset
  model's GGUF header at start and reports its ``context_length``; a model
  whose file it could not open is listed without one (verified on build
  b13119). A served name maps back to VCO's id through the model registry;
* :func:`ensure` checks BEFORE (a present model is skipped with a ``present``
  line) and AFTER (a model made present but not listed is a failure). A
  missing model is handed to the ``provision`` step; the server itself cannot
  download anything, and with no provisioning step a missing model is a
  FAILURE naming where the server looks for its file;
* a missing EMBEDDING model of the knowledge graph raises
  :class:`OllamaPullError`; the caller turns it into the
  ``ollama_model_pull_failed`` deferral and a clean non-zero exit — no
  traceback.

The server not answering at step 6 (owner answers, 2026-09-29 — :func:`install_step`):

1. restart its container ONLY when VCO owns it — the service row is
   ``vco_managed`` AND the container's real compose labels name VCO's own
   project (:func:`restart_owned_local_models`: ``restart`` by name, never a
   recreate); an adopted or foreign server is reported, never touched;
2. a bounded re-wait;
3. still down → the update CONTINUES: model checks and the KG seed are
   skipped and recorded as the ``auto_retryable`` ``ollama_not_ready_at_update``
   row, whose retry (:func:`retry_owed_model_work`, the ``ollama_models``
   handler of :mod:`vco_lib.deferral_retry`) completes both once the server
   answers. The run exits 0 unless something else failed.

The base URL is always the caller's — the ``service_endpoints`` row (an
adopted server on another port included), never an environment default.
HTTP goes through a tiny injectable layer so tests never reach a real server.
"""

from __future__ import annotations

import http.client
import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Protocol, Sequence

from vco_lib.embedding_pull_plan import PullPlan, code_embed_unavailable_entry
from vco_lib.containers import runtime_command_hint
from vco_lib.local_model_server import health as _health
from vco_lib.local_model_server import llamacpp as _llamacpp
from vco_lib.watchdog_pause import PAUSE_DIR_REL
from vco_lib.console_text import subprocess_text_kwargs as _text_kwargs

NOT_READY_CID = "ollama_not_ready_at_update"
PULL_FAILED_CID = "ollama_model_pull_failed"

_PROBE_ERRORS = (urllib.error.URLError, OSError, http.client.HTTPException, ValueError)

LogEvent = Callable[..., Any]


class OllamaStepError(RuntimeError):
    """Base of the two typed step-6/7 failures."""

    def deferral_entry(self) -> Any:  # pragma: no cover — overridden
        raise NotImplementedError


class OllamaNotReadyError(OllamaStepError):
    def __init__(self, url: str, timeout_s: float) -> None:
        super().__init__(f"The local model server did not answer at {url} within {timeout_s:.0f}s")
        self.url = url
        self.timeout_s = timeout_s

    def deferral_entry(self) -> Any:
        from vco_lib.deferral_report import DeferralEntry

        return DeferralEntry(
            condition_id=NOT_READY_CID,
            title="The local model server did not answer; model setup not done",
            detected=str(self),
            why_deferred=(
                "The models VCO uses could not be checked, and the knowledge-graph seed was "
                "not run, because the local model server was not answering. Nothing was "
                "assumed present. The rest of the update completed; VCO retries the model "
                "check and the seed by itself once the server answers."
            ),
            command_to_apply=(
                f"Nothing to do if the server comes back. Otherwise check VCO's local model "
                f"container (`{runtime_command_hint('logs vco_local_models')}`) and that {self.url} "
                "answers; to run the owed retry now (from the install root):\n"
                "python -m vco_lib.deferral_retry --folder ."
            ),
            severity="warning",
        )


#: The role of a model whose pull failed, named in the error and the row
#: (W3R-09: a CODE-model failure is not a Knowledge Graph failure).
ROLE_KG = "the knowledge graph's embedder"
ROLE_CODE = "the code graph's embedder"
ROLE_TEXT = "text generation"


def model_roles(plan: PullPlan) -> dict[str, str]:
    """``model → role`` for every model of ``plan``."""
    roles = {m: ROLE_TEXT for m in plan.inference}
    roles.update({m: ROLE_CODE for m in plan.code_embedding})
    roles.update({m: ROLE_KG for m in plan.kg_embedding})
    return roles


class OllamaPullError(OllamaStepError):
    """One or more KNOWLEDGE-GRAPH embedding models are not present on the
    local model server (the only load-bearing models — W3R-09)."""

    def __init__(self, failed: Mapping[str, str], base_url: str,
                 roles: Optional[Mapping[str, str]] = None) -> None:
        self.failed = dict(failed)
        self.base_url = base_url
        self.roles = dict(roles or {})
        super().__init__(
            "Load-bearing embedding model(s) missing: "
            + "; ".join(f"{m} ({self.roles.get(m, ROLE_KG)}: {why})" for m, why in self.failed.items())
            + ". The Knowledge Graph cannot work without them."
        )

    def deferral_entry(self) -> Any:
        return pull_failed_entry(self.failed, self.base_url, self.roles)


#: The retry command a missing-model row prints: cross-shell (no quoting —
#: bash, PowerShell and cmd.exe run it as written), against the row's own
#: server, checking exactly the models this machine uses (W3R-10) and naming
#: each one still missing with where the server looks for its file.
PULL_RETRY_COMMAND = "python -m vco_lib.embedding_pull_plan ensure"


def pull_failed_entry(failed: Mapping[str, str], base_url: str,
                      roles: Optional[Mapping[str, str]] = None) -> Any:
    from vco_lib.deferral_report import DeferralEntry

    roles = roles or {}
    return DeferralEntry(
        condition_id=PULL_FAILED_CID,
        title="A local model is missing",
        detected="; ".join(
            f"{m}{' (' + roles[m] + ')' if m in roles else ''}: {why}" for m, why in failed.items()
        ) + f" — local model server at {base_url}",
        why_deferred=("A model the configuration uses is not present on the local model "
                      "server, so the feature that uses it cannot run."),
        command_to_apply=(
            "From the install root (any shell), check exactly the models this machine uses "
            f"against its local model server ({base_url}); it names every model still "
            f"missing and where the server looks for its file:\n{PULL_RETRY_COMMAND}\n"
            "or re-run `python install.py --update`."
        ),
        severity="warning",
    )


# ── HTTP layer (injectable) ─────────────────────────────────────────────────


class OllamaEmbedHttp(Protocol):
    def post_json(self, url: str, payload: Mapping[str, Any], timeout: float) -> Any: ...


class OllamaHttp(OllamaEmbedHttp, Protocol):
    def get_json(self, url: str, timeout: float) -> Any: ...


@dataclass(frozen=True)
class EmbedHttpResponse:
    status_code: int
    text: str


#: Bound on an ERROR body kept for classification / messages (never on a success body).
_ERROR_BODY_MAX = 4000


def _urllib_get_json(url: str, timeout: float, headers: Mapping[str, str]) -> Any:
    from vco_lib.service_probe_http import open_no_redirect

    resp = open_no_redirect(urllib.request.Request(url, headers=dict(headers)), timeout=timeout)
    try:
        status = getattr(resp, "status", 200)
        if status != 200:
            raise OSError(f"HTTP {status} from {url}")
        return json.loads(resp.read() or b"null")
    finally:
        close = getattr(resp, "close", None)
        if close:
            close()


class UnauthenticatedUrllibHttp:
    """Generic JSON health transport: NEVER reads the local-models key."""

    def get_json(self, url: str, timeout: float) -> Any:
        return _urllib_get_json(url, timeout, {})


class UrllibHttp:
    """The LOCAL-MODELS production layer. Only this authenticated transport
    reads the key; requests use the one no-redirect urllib opener. Install may
    inject its in-memory endpoint row when launcher.db is unavailable."""

    def __init__(self, *, row: Optional[Any] = None) -> None:
        self.row = row

    def get_json(self, url: str, timeout: float) -> Any:
        from vco_lib.local_model_server.api_key import auth_headers_for

        return _urllib_get_json(url, timeout, auth_headers_for(url, row=self.row))

    def post_json(self, url: str, payload: Mapping[str, Any], timeout: float) -> EmbedHttpResponse:
        """One bounded POST, returning an error status + body for classification."""
        from vco_lib.local_model_server.api_key import auth_headers_for
        from vco_lib.service_probe_http import open_no_redirect

        req = urllib.request.Request(
            url, data=json.dumps(dict(payload)).encode(),
            headers={"Content-Type": "application/json", **auth_headers_for(url, row=self.row)}, method="POST",
        )
        try:
            resp = open_no_redirect(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read()
            finally:
                exc.close()
            return EmbedHttpResponse(exc.code, raw.decode("utf-8", "replace")[:_ERROR_BODY_MAX])
        try:
            raw = resp.read()
            status = int(getattr(resp, "status", 200))
        finally:
            resp.close()
        # A SUCCESS body is returned whole: it carries the embedding the
        # classifier must parse (a 1024-dim vector is ~20 KB of JSON). Only an
        # error body is bounded — it is read for its message, never parsed.
        text = raw.decode("utf-8", "replace")
        return EmbedHttpResponse(status, text if 200 <= status < 300 else text[:_ERROR_BODY_MAX])


def _http(http: Optional[OllamaHttp]) -> OllamaHttp:
    return http if http is not None else UrllibHttp()


def _norm(model: str) -> str:
    """An untagged model id is ``<name>:latest`` (the Ollama-era tag form
    VCO's model ids keep)."""
    return model if ":" in model.rsplit("/", 1)[-1] else f"{model}:latest"


# ── readiness ───────────────────────────────────────────────────────────────

#: The model listing both runtimes answer (llama-server router and Ollama):
#: readiness and presence read it, so an adopted server is judged the same way.
MODELS_LIST_PATH = _llamacpp.MODELS_LIST_PATH


def wait_ready(
    base_url: str,
    *,
    timeout_s: float = 120.0,
    poll_s: float = 2.0,
    http: Optional[OllamaHttp] = None,
) -> None:
    """Return once ``GET /v1/models`` answers; raise :class:`OllamaNotReadyError`
    after ``timeout_s`` (bounded — a dead WSL2 port-forward cannot hang it)."""
    h = _http(http)
    url = f"{base_url.rstrip('/')}{MODELS_LIST_PATH}"
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            h.get_json(url, 3.0)
            return
        except _PROBE_ERRORS:
            pass
        if time.monotonic() >= deadline:
            raise OllamaNotReadyError(url, timeout_s)
        time.sleep(poll_s)


# ── presence ────────────────────────────────────────────────────────────────


def _listing(base_url: str, http: Optional[OllamaHttp]) -> Any:
    body = _http(http).get_json(f"{base_url.rstrip('/')}{MODELS_LIST_PATH}", 10.0)
    if _health.readable_models(body) is None:
        raise ValueError(f"unexpected {MODELS_LIST_PATH} body from {base_url}")
    return body


def list_present(base_url: str, *, http: Optional[OllamaHttp] = None) -> set[str]:
    """VCO model ids the server at ``base_url`` lists AND VCO can use
    (:func:`vco_lib.local_model_server.health.readable_models`)."""
    return {_norm(name) for name in _health.readable_models(_listing(base_url, http)) or ()}


def verify_present(
    base_url: str, models: Sequence[str], *, http: Optional[OllamaHttp] = None
) -> tuple[list[str], list[str]]:
    """``(present, missing)`` for ``models`` against ``/v1/models``."""
    have = list_present(base_url, http=http)
    present = [m for m in models if _norm(m) in have]
    return present, [m for m in models if _norm(m) not in have]


#: Ollama's version route — read ONLY to name a foreign server that is an
#: Ollama (VCO's own server answers it 404); never to decide anything.
FOREIGN_OLLAMA_VERSION_PATH = "/api/version"


def foreign_server_name(base_url: str, *, http: Optional[Any] = None) -> str:
    """``"Ollama <version>"`` when the server at ``base_url`` answers Ollama's
    version route, else ``""`` (unknown — the caller words it generically)."""
    try:
        body = _http(http).get_json(f"{base_url.rstrip('/')}{FOREIGN_OLLAMA_VERSION_PATH}", 3.0)
    except _PROBE_ERRORS + (TimeoutError,):
        return ""
    version = body.get("version") if isinstance(body, dict) else None
    return f"Ollama {version}" if isinstance(version, str) and version else ""


class PullFailed(RuntimeError):
    """A missing model could not be made present (its reason is the message)."""


#: Makes one missing model present (raises :class:`PullFailed`). The local
#: model server cannot download anything itself; placing model files by
#: sha256 is the provisioning step's
#: (:class:`vco_lib.local_model_server.provision_wire.ModelProvisioner`).
Provision = Callable[[str], None]
#: Run once after at least one model was provisioned, before the check that
#: the server now lists it: the router reads every preset model's GGUF header
#: at start, so a file placed while it runs is listed only after a restart
#: (:func:`reload_owned_server`).
AfterProvision = Callable[[], None]


def missing_reason(model: str) -> str:
    """Why ``model`` is missing, naming where the server looks for its file
    (:func:`vco_lib.local_model_server.health.missing_file_text`)."""
    return _health.missing_file_text(model)


@dataclass
class EnsureResult:
    present: list[str] = field(default_factory=list)
    pulled: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)


def ensure(
    base_url: str,
    models: Sequence[str],
    *,
    load_bearing: Iterable[str] = (),
    http: Optional[OllamaHttp] = None,
    out: Callable[[str], None] = print,
    skip_present: bool = True,
    roles: Optional[Mapping[str, str]] = None,
    provision: Optional[Provision] = None,
    after_provision: Optional[AfterProvision] = None,
) -> EnsureResult:
    """Make ``models`` present: skip what the server lists as readable, hand
    the rest to ``provision``, verify afterwards. With no ``provision`` a
    missing model fails with :func:`missing_reason`. ``after_provision`` runs
    once when anything was provisioned, before that verification (the server
    re-reads its model files). Raises
    :class:`OllamaPullError` (after trying every model) when a
    ``load_bearing`` one failed; other failures are returned.
    ``skip_present=False`` (``install.py --no-resume``) provisions every model."""
    base = base_url.rstrip("/")
    res = EnsureResult()
    foreign: Optional[str] = None
    try:
        listing = _listing(base, http)
        have = {_norm(n) for n in _health.readable_models(listing) or ()}
        present = [m for m in models if _norm(m) in have]
        missing = [m for m in models if _norm(m) not in have]
        # A foreign server (an adopted Ollama) lists its own names, not the
        # ones VCO sends: say so for every model it lacks — never "provision"
        # into a server VCO does not own, never report its tags as present.
        if missing and _health.listing_runtime(listing) == _health.RUNTIME_FOREIGN:
            foreign = _health.foreign_server_text(listing, who=foreign_server_name(base, http=http))
    except _PROBE_ERRORS as exc:
        present, missing = [], list(models)
        out(f"  (could not list present models: {exc})")
    if not skip_present and provision is not None and foreign is None:
        present, missing = [], list(models)
    for m in present:
        out(f"  {m} ... present")
    res.present = present
    for m in missing:
        if foreign is not None:
            res.failed[m] = foreign
            out(f"  {m} ... NOT SERVED ({foreign})")
            continue
        if provision is None:
            res.failed[m] = missing_reason(m)
            out(f"  {m} ... MISSING ({res.failed[m]})")
            continue
        out(f"  Provisioning {m} ... ")
        try:
            provision(m)
            res.pulled.append(m)
            out(f"  {m} ... OK")
        except PullFailed as exc:
            res.failed[m] = str(exc)
            out(f"  {m} ... FAILED ({exc})")
    if res.pulled:
        if after_provision is not None:
            try:
                after_provision()
            except (OllamaStepError,) + _PROBE_ERRORS as exc:
                # Not fatal here: the check below reports every model the
                # server still does not list.
                out(f"  (reloading the local model server after provisioning failed: {exc})")
        try:
            _p, unlisted = verify_present(base, res.pulled, http=http)
        except _PROBE_ERRORS as exc:
            unlisted = []
            out(f"  (post-provisioning {MODELS_LIST_PATH} check failed: {exc})")
        for m in unlisted:
            res.pulled.remove(m)
            res.failed[m] = ("provisioning reported success but the server does not list it as readable "
                             f"({missing_reason(m)}; a container created before that file's mount "
                             "existed is recreated by `python install.py --update`)")
    lb = {_norm(m) for m in load_bearing}
    bad = {m: why for m, why in res.failed.items() if _norm(m) in lb}
    if bad:
        raise OllamaPullError(bad, base, roles)
    return res


# ── install.py steps 6 / 7 ──────────────────────────────────────────────────


def wait_ready_step(base_url: str, *, timeout_s: float, log_event: LogEvent,
                    recover: Optional[Callable[[], "tuple[str, str]"]] = None,
                    rewait_s: float = 60.0,
                    http: Optional[OllamaHttp] = None) -> Optional[OllamaNotReadyError]:
    """install.py step 6: ``None`` once the local model server answers, else the typed error.

    Never raises for "not ready": the caller decides (install.py continues).
    ``recover`` is tried once on the first timeout — it returns
    ``(outcome, detail)`` from :func:`restart_owned_local_models`; only a
    ``restarted`` outcome earns the bounded re-wait."""
    print("[6/10] Waiting for the local model server ... ", end="", flush=True)
    log_event("6/10", "start", "waiting for the local model server")
    try:
        wait_ready(base_url, timeout_s=timeout_s, http=http)
    except OllamaNotReadyError as exc:
        err: Optional[OllamaNotReadyError] = exc
        print("NOT READY")
        outcome, detail = recover() if recover is not None else ("none", "no recovery available")
        print(f"  Local model server recovery: {detail}")
        log_event("6/10", "recover", detail, data={"outcome": outcome})
        if outcome == RESTARTED:
            print("  Waiting for the local model server again ... ", end="", flush=True)
            try:
                wait_ready(base_url, timeout_s=rewait_s, http=http)
                err = None
            except OllamaNotReadyError as again:
                err = again
                print("NOT READY")
        if err is not None:
            log_event("6/10", "error", str(err), data={"url": err.url, "timeout_s": timeout_s,
                                                        "recovery": outcome})
            return err
    print("OK")
    log_event("6/10", "ok", "the local model server is ready", data={"url": base_url})
    return None


def ensure_plan_step(plan: PullPlan, urls: Mapping[str, Any], report: Any,
                     *, log_event: LogEvent, resume: bool = True,
                     http: Optional[OllamaHttp] = None,
                     provision: Optional[Provision] = None,
                     after_provision: Optional[AfterProvision] = None) -> EnsureResult:
    """install.py step 7: ensure the plan's models (``provision`` places a
    missing one's file by sha256 — :func:`machine_provision` — and
    ``after_provision`` makes the server re-read its files), report non-fatal
    failures + a down code backend into the run's deferral report; raise
    :class:`OllamaPullError` for embeddings. With ``resume`` (the default) a
    plan whose every model the server lists as present prints "verified, skipped"."""
    print("[7/10] Local models (exactly the ones in use) ... ", flush=True)
    for why in plan.rationale:
        print(f"    - {why}")
    log_event("7/10", "start", f"ensuring {len(plan.models)} local model(s)",
              data={"models": list(plan.models)})
    base = str(urls["ollama_url"]).rstrip("/")
    roles = model_roles(plan)
    try:
        # Only the KNOWLEDGE GRAPH's embedders are load-bearing (W3R-09): a
        # code-graph embedder that is missing is recorded and the run goes
        # on — the KG seed and the steps after this one do not depend on it.
        res = ensure(base, plan.models, load_bearing=plan.kg_embedding, skip_present=resume,
                     http=http, roles=roles, provision=provision, after_provision=after_provision)
    except OllamaPullError as exc:
        log_event("7/10", "error", str(exc), data={"failed": exc.failed})
        raise
    if res.failed and report is not None:
        report.add_entry(pull_failed_entry(res.failed, base, roles))
    if plan.code_backend_unavailable and report is not None:
        report.add_entry(code_embed_unavailable_entry(
            plan.code_backend_detail
            or f"code_embed at {urls.get('code_embed_url')} did not answer /health",
            vco_managed=plan.code_backend_vco_managed))
    if resume and plan.models and len(res.present) == len(plan.models):
        print(f"[7/10] Local models: verified, skipped ({len(res.present)} models present)")
    log_event("7/10", "warn" if res.failed else "ok",
              f"present={len(res.present)} pulled={len(res.pulled)} failed={len(res.failed)}",
              data={"failed": res.failed})
    return res


@dataclass
class StepOutcome:
    """install.py steps 6+7: ``rc`` non-None = exit with it; ``owed`` = the server
    was down, the model check + the KG seed are owed to the retry driver."""

    rc: Optional[int] = None
    owed: bool = False


def install_step(urls: Mapping[str, Any], report: Any, *, plan: Callable[[], PullPlan],
                 log_event: LogEvent, timeout_s: float, resume: bool = True,
                 recover: Optional[Callable[[], "tuple[str, str]"]] = None,
                 http: Optional[OllamaHttp] = None,
                 provision: Optional[Provision] = None,
                 after_provision: Optional[AfterProvision] = None) -> StepOutcome:
    """install.py steps 6+7 (see the module docstring for the server-down flow).

    Every failure lands in the run ``report`` — the run's exit-path flush
    (``install_deferral_flow.flush_on_exit``) writes it, whatever the exit."""
    down = wait_ready_step(str(urls["ollama_url"]).rstrip("/"), timeout_s=timeout_s,
                           log_event=log_event, recover=recover, http=http)
    if down is not None:
        if report is not None:
            report.add_entry(down.deferral_entry())
        print(f"  Continuing the update WITHOUT the model check and the knowledge-graph seed; "
              f"recorded as {NOT_READY_CID} — VCO retries both once the local model server answers.")
        return StepOutcome(owed=True)
    try:
        ensure_plan_step(plan(), urls, report, log_event=log_event, resume=resume, http=http,
                         provision=provision, after_provision=after_provision)
    except OllamaPullError as exc:
        if report is not None:
            report.add_entry(exc.deferral_entry())
        import sys

        print(f"\n  ERROR: {exc}\n  Recorded in UPDATE_DEFERRED.md ({PULL_FAILED_CID}).",
              file=sys.stderr)
        return StepOutcome(rc=1)
    return StepOutcome()


# ── which container a service row names, and whether VCO owns it ─────────

OWNED = "owned"
RESTARTED = "restarted"
NOT_OWNED = "not_owned"
NO_CONTAINER = "no_container"
RESTART_FAILED = "restart_failed"
#: v0.2.111 P7: VCO's own container still runs the Ollama image — an Ollama-era
#: install whose switch to the local model server did not complete (the
#: switch-over rolled back and started it again). Never restarted or healed.
OLLAMA_ERA = "ollama_era"
#: The repository of that image (normalised: no registry, tag or digest).
OLLAMA_ERA_IMAGE_REPO = "ollama/ollama"


@dataclass(frozen=True)
class ContainerRun:
    """What ``inspect`` says about one container (read-only)."""

    exists: bool
    running: bool = False
    #: ``State.StartedAt`` as epoch seconds (``None``: not reported / unparseable).
    started_at: Optional[float] = None


_STARTED_AT_RE = None


def parse_started_at(value: str) -> Optional[float]:
    """``State.StartedAt`` → epoch seconds. Docker prints RFC 3339
    (``2026-09-30T10:00:00.123456789Z``), podman a Go time
    (``2026-09-30 10:00:00.123456789 +0200 CEST``); both carry an offset.
    ``None`` for anything else (no offset → no guess)."""
    import datetime as _dt
    import re as _re

    global _STARTED_AT_RE
    if _STARTED_AT_RE is None:
        _STARTED_AT_RE = _re.compile(
            r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.\d+)?\s*(Z|[+-]\d{2}:?\d{2})")
    m = _STARTED_AT_RE.match((value or "").strip())
    if not m:
        return None
    off = m.group(3)
    if off == "Z":
        tz = _dt.timezone.utc
    else:
        sign = -1 if off[0] == "-" else 1
        hh, mm = int(off[1:3]), int(off[-2:])
        tz = _dt.timezone(sign * _dt.timedelta(hours=hh, minutes=mm))
    try:
        stamp = _dt.datetime.fromisoformat(f"{m.group(1)}T{m.group(2)}").replace(tzinfo=tz)
    except ValueError:
        return None
    if stamp.year < 1971:  # docker's zero time for a never-started container
        return None
    return stamp.timestamp()


def inspect_container_run(runtime: str, name: str, *,
                          run: Optional[Callable[..., Any]] = None) -> Optional[ContainerRun]:
    """``ContainerRun`` for ``name``; ``None`` when it could not be read (no
    runtime, daemon down) — never folded into "absent"."""
    import subprocess

    from vco_lib import containers as _c

    if not runtime or not name:
        return None
    try:
        res = (run or subprocess.run)(
            [runtime, "inspect", "--type", "container", "--format",
             "{{.State.Running}}\t{{.State.StartedAt}}", name],
            capture_output=True, **_text_kwargs(), timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    verdict = _c.classify_container_probe(res)
    if verdict == "not_found":
        return ContainerRun(exists=False)
    if verdict != "exists":
        return None
    running, _, started = (res.stdout or "").strip().partition("\t")
    return ContainerRun(exists=True, running=running.strip().lower() == "true",
                        started_at=parse_started_at(started))


def _is_native(row: Any) -> bool:
    """True for a native service row (no ``backend`` reads as container)."""
    return row is not None and getattr(row, "backend", "container") == "native"


def _row_container(service: str, runtime: str, row: Any,
                   find: Optional[Callable[..., Optional[str]]]) -> str:
    """The container a service row names: the ROW's ``container_name`` when it
    has one (W4R-11 — a canonical-named leftover beside it is not the
    service), else the first known name that exists."""
    from vco_lib import containers as _c

    named = str(getattr(row, "container_name", "") or "").strip() if row is not None else ""
    if named:
        return named
    return (find or _c.find_existing_container)(service, runtime=runtime) or ""


def service_container(install_root: Path, runtime: str, service: str, row: Any, *,
                      run: Optional[Callable[..., Any]] = None,
                      find: Optional[Callable[..., Optional[str]]] = None,
                      identity: Optional[Callable[..., Any]] = None) -> "tuple[str, str, str]":
    """``(OWNED | NOT_OWNED | NO_CONTAINER, container name, detail)`` — the ONE
    "does VCO own this service's container" reading for the step-6/7 code: the
    ``service_endpoints`` row is ``vco_managed`` (no row reads as VCO's
    default) AND the container's compose project label is VCO's own project
    (the recreate guard's predicate, :func:`vco_lib.containers.foreign_compose_identity`).
    A native row (``backend='native'``: a process the hub supervises) is
    ``NO_CONTAINER`` with no name, before any lookup or ``inspect`` — a stale
    historical ``container_name`` it still carries is never read. Read-only."""
    from vco_lib import containers as _c

    if _is_native(row):
        return NO_CONTAINER, "", (f"{service} is a native process the hub supervises — no "
                                  "container to start or restart")
    mode = getattr(row, "mode", None) if row is not None else "vco_managed"
    if mode != "vco_managed":
        who = getattr(row, "container_name", "") or getattr(row, "url", "") or "it"
        return NOT_OWNED, "", (f"{service} is {mode} ({who}) — not VCO's container, so VCO "
                               "does not start or restart it")
    if not runtime:
        return NO_CONTAINER, "", "no container runtime detected"
    name = _row_container(service, runtime, row, find)
    if not name:
        return NO_CONTAINER, "", f"no {service} container exists"
    state = inspect_container_run(runtime, name, run=run)
    if state is not None and not state.exists:
        return NO_CONTAINER, name, f"the row's {service} container {name} does not exist"
    why = _c.foreign_compose_identity(
        (identity or _c.compose_identity_of)(name, runtime),
        _c.own_compose_project(Path(install_root)))
    if why:
        return NOT_OWNED, name, f"container {name} {why} — not VCO's"
    return OWNED, name, f"VCO's own container {name}"


def service_container_run(install_root: Path, runtime: str, service: str, row: Any, *,
                          run: Optional[Callable[..., Any]] = None,
                          find: Optional[Callable[..., Optional[str]]] = None) -> Optional[ContainerRun]:
    """``inspect`` facts of the container the service row names (``None``:
    could not tell; ``exists=False``: there is none — always for a native
    row, which is never looked up or inspected)."""
    if _is_native(row):
        return ContainerRun(exists=False)
    if not runtime:
        return None
    name = _row_container(service, runtime, row, find)
    if not name:
        return ContainerRun(exists=False)
    return inspect_container_run(runtime, name, run=run)


# ── recovery: restart VCO's OWN model container (never adopted / foreign) ──


def ollama_era_refusal(runtime: str, name: str, *,
                       run: Optional[Callable[..., Any]] = None) -> Optional[str]:
    """Why VCO must not restart or heal container ``name``, or ``None``: it
    runs the Ollama image (:data:`OLLAMA_ERA_IMAGE_REPO`). Decided on positive
    evidence only — an image that cannot be read leaves the caller's verdict
    as it was. Read-only."""
    import subprocess

    from vco_lib.compose_image_prepull import _repo_key

    try:
        res = (run or subprocess.run)(
            [runtime, "inspect", "--type", "container", "--format", "{{.Config.Image}}", name],
            capture_output=True, **_text_kwargs(), timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    image = (getattr(res, "stdout", "") or "").strip()
    if getattr(res, "returncode", 1) != 0 or _repo_key(image) != OLLAMA_ERA_IMAGE_REPO:
        return None
    return (f"container {name} runs the Ollama-era image {image}: the switch to the local model "
            "server did not complete, so VCO does not restart or heal it — "
            "`python install.py --update` completes the switch")


#: The bound on one ``<runtime> restart`` of VCO's own local model container
#: (:func:`restart_owned_local_models`). Callers that budget a whole operation
#: around a restart (``vco_lib.local_summary_model.REMOVE_WORST_CASE_S``)
#: read it from here.
RESTART_TIMEOUT_S = 120


def restart_owned_local_models(install_root: Path, runtime: str, row: Any, *,
                         run: Optional[Callable[..., Any]] = None,
                         find: Optional[Callable[..., Optional[str]]] = None,
                         identity: Optional[Callable[..., Any]] = None) -> "tuple[str, str]":
    """``(outcome, detail)``. Restarts ONLY a container VCO owns
    (:func:`service_container`: the row is ``vco_managed`` AND the container's
    compose project label is VCO's own project), and only the container the
    ROW names when it names one (W4R-11), and never one running the Ollama
    image (:func:`ollama_era_refusal`). ``restart`` by name — never ``rm``,
    never a compose recreate. Anything else is reported."""
    import subprocess

    outcome, name, detail = service_container(install_root, runtime, "local_models", row,
                                              run=run, find=find, identity=identity)
    if outcome == NOT_OWNED:
        if not name:
            return NOT_OWNED, f"{detail}; start it yourself"
        return NOT_OWNED, f"{detail}, left alone"
    if outcome == NO_CONTAINER:
        return NO_CONTAINER, f"{detail} — nothing VCO could restart"
    era = ollama_era_refusal(runtime, name, run=run)
    if era is not None:
        return OLLAMA_ERA, era
    try:
        res = (run or subprocess.run)([runtime, "restart", name], capture_output=True,
                                      **_text_kwargs(), timeout=RESTART_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return RESTART_FAILED, f"`{runtime} restart {name}` could not run ({exc})"
    if getattr(res, "returncode", 1) != 0:
        tail = (getattr(res, "stderr", "") or "").strip().splitlines()[-1:]
        return RESTART_FAILED, (f"`{runtime} restart {name}` failed"
                                f"{': ' + tail[0] if tail else ''}")
    return RESTARTED, f"restarted VCO's own container {name}"


# ── provisioning on this machine (v0.2.111, P3 of the llama.cpp migration) ──


#: The bounded wait for the server after the restart that makes it read a
#: newly placed model file.
RELOAD_WAIT_S = 120.0


def reload_owned_server(install_root: Path, runtime: str, row: Any, base_url: str, *,
                        timeout_s: float = RELOAD_WAIT_S, http: Optional[OllamaHttp] = None,
                        out: Callable[[str], None] = print,
                        restart: Optional[Callable[..., "tuple[str, str]"]] = None) -> None:
    """After a model file was placed: the router reads every preset model's
    GGUF header at start, so VCO's OWN container is restarted
    (:func:`restart_owned_local_models` — never an adopted or foreign server) and
    waited for. Any other outcome is printed and nothing more is done; the
    check after this reports every model the server still does not list.
    Raises :class:`OllamaNotReadyError` when the restarted server does not
    answer within ``timeout_s``."""
    outcome, detail = (restart or restart_owned_local_models)(Path(install_root), runtime, row)
    out(f"  Local model server reload (to read the new model files): {detail}")
    if outcome == RESTARTED:
        wait_ready(base_url, timeout_s=timeout_s, http=http)


def reload_hint(install_root: Optional[Path] = None, row: Any = None) -> str:
    """How to make VCO's local model server read a newly placed model file —
    by the endpoint row's RECORDED ``backend`` (``service_endpoints.backend``;
    no row reads as container, VCO's default). The router reads every preset
    model's GGUF header at start, so both backends need a restart. A
    ``container`` row: restart VCO's own container. A ``native`` row
    (Windows/macOS): the launcher's Services → Local models → Restart action
    asks the hub to restart only its native server child; the hub keeps
    running. One home for every caller that tells a user how to reload the
    server."""
    if _is_native(row):
        return ("make it read the file with the launcher's `Services → Local models → Restart` "
                "action (only the native server child is restarted; the hub keeps running)")
    return (f"`{runtime_command_hint('restart vco_local_models', install_root=install_root)}` "
            "(the server reads the folder at start)")


def machine_provision(install_root: Path, base_url: str, *,
                      runtime: Optional[Callable[[], str]] = None,
                      row: Optional[Callable[[], Any]] = None,
                      http: Optional[OllamaHttp] = None,
                      out: Callable[[str], None] = print) -> "tuple[Any, AfterProvision]":
    """``(provision, after_provision)`` for :func:`ensure` on this install:
    the :class:`~vco_lib.local_model_server.provision_wire.ModelProvisioner`
    placing files where ``<install_root>/infrastructure``'s compose mounts
    ``/models`` (its ``results`` say what each row did), and the reload of
    VCO's own container. ``runtime`` / ``row`` are read only when a reload is
    needed (default: the machine's container runtime and ``ollama``
    ``service_endpoints`` row)."""
    from vco_lib.local_model_server import provision_wire

    root = Path(install_root)
    provisioner = provision_wire.machine_provisioner(root)

    def after() -> None:
        reload_owned_server(root, runtime() if runtime is not None else _machine_runtime(root),
                            row() if row is not None else _machine_ollama_row(None),
                            base_url, http=http, out=out)

    return provisioner, after


def _machine_runtime(root: Path) -> str:
    from vco_lib import containers

    try:
        return containers.resolve(install_root=root, probe_compose=False).runtime or ""
    except Exception:  # noqa: BLE001 — no runtime: nothing is restarted, the check reports it
        return ""


def _machine_ollama_row(launcher_db: Optional[Path]) -> Any:
    from vco_lib import service_endpoints
    from vco_lib.paths import launcher_db_path

    try:
        return service_endpoints.load_rows(Path(launcher_db) if launcher_db else launcher_db_path()).get("local_models")
    except Exception:  # noqa: BLE001 — an unreadable registry is "no row" (VCO's default)
        return None


def provisioned_summary(provision: Any) -> dict[str, str]:
    """``{model: "<status>: <detail>"}`` for every row a
    :class:`~vco_lib.local_model_server.provision_wire.ModelProvisioner`
    obtained (``{}`` for any other callable) — what the launcher shows."""
    results = getattr(provision, "results", None)
    if not isinstance(results, dict):
        return {}
    return {m: f"{r.status}: {r.detail}" if r.detail else r.status
            for m, r in results.items() if getattr(r, "ok", False)}


CODE_EMBED_READY = "ready"
CODE_EMBED_WARMING = "warming"
CODE_EMBED_DOWN = "down"


def _timed_out(exc: BaseException) -> bool:
    """A read that timed out: the port ACCEPTED the connection (the service is
    up and busy — CodeSage's first ``/health`` loads, or downloads, the model)."""
    seen: object = exc
    for _ in range(8):  # URLError.reason / __cause__ chain, bounded
        if isinstance(seen, TimeoutError):
            return True
        if not isinstance(seen, BaseException):
            return False  # e.g. a URLError whose reason is a plain string
        seen = getattr(seen, "reason", None) or seen.__cause__
    return False


#: The longest a code_embed container may be "loading its model" (W4R-06).
#: A first start downloads CodeSage (~2.6 GB) and loads it: minutes, not an
#: hour. A container older than this whose ``/health`` never answers is
#: wedged, and reported as DOWN with that reason.
CODE_EMBED_WARMING_MAX_S = 30 * 60


def code_embed_verdict(url: Optional[str], *, timeout_s: float = 60.0,
                       http: Optional[OllamaHttp] = None,
                       container: Optional[Callable[[], Optional[ContainerRun]]] = None,
                       warming_max_s: float = CODE_EMBED_WARMING_MAX_S,
                       now: Optional[Callable[[], float]] = None,
                       ) -> "tuple[Optional[str], str]":
    """``(READY | WARMING | DOWN, why)`` for the code_embed service (``(None,
    "")``: no URL). v0.2.100 W3R-04: a service that accepts connections but has
    not answered ``/health`` within the bound is loading its model — a fresh GPU
    install downloads ~2.6 GB on the first request — and so is a container the
    runtime reports RUNNING; neither is an outage. W4R-06: either reading is
    WARMING only while the container started less than ``warming_max_s`` ago
    (when its start time is known); past that it is DOWN, with the reason."""
    if not url:
        return None, ""
    h = http if http is not None else UnauthenticatedUrllibHttp()
    deadline = time.monotonic() + timeout_s
    accepted = False
    while True:
        try:
            h.get_json(f"{url.rstrip('/')}/health", 3.0)
            return CODE_EMBED_READY, f"{url} answered /health"
        except _PROBE_ERRORS + (TimeoutError,) as exc:
            accepted = accepted or _timed_out(exc)
        if time.monotonic() >= deadline:
            break
        time.sleep(2.0)
    run = container() if container is not None else None
    age = None
    if run is not None and run.running and run.started_at is not None:
        age = max(0.0, (now or time.time)() - run.started_at)
    if age is not None and age > warming_max_s:
        return CODE_EMBED_DOWN, (
            f"the code_embed container has been running for {age / 60:.0f} min but {url} "
            f"never answered /health — longer than a model load takes "
            f"({warming_max_s / 60:.0f} min); it is wedged, not loading")
    if accepted:
        return CODE_EMBED_WARMING, f"{url} accepted the connection but is still loading"
    if run is not None and run.running:
        started = f", started {age / 60:.0f} min ago" if age is not None else ""
        return CODE_EMBED_WARMING, f"the code_embed container is running{started}"
    if run is not None and run.exists:
        return CODE_EMBED_DOWN, f"the code_embed container is stopped and {url} did not answer"
    return CODE_EMBED_DOWN, f"code_embed at {url} did not answer /health and no running container"


def code_embed_state(url: Optional[str], **kwargs: Any) -> Optional[str]:
    """The state half of :func:`code_embed_verdict`."""
    return code_embed_verdict(url, **kwargs)[0]


# ── functional health of the local model server + conservative healing ────
#
# v0.2.111: VCO's local model container (``vco_local_models``, the
# ``local_models`` service row) runs upstream llama.cpp ``llama-server`` in
# router mode. The DECISIONS below are the Ollama-era ones, unchanged — one bounded real embed,
# BUSY while a young container loads, a STALLED strike chain before WEDGED,
# unload before any restart, ownership re-proved, a file lock, a 10-minute
# rate limit and a 3-attempt budget. The EVIDENCE they read (the probe body,
# the answer classification, the progress snapshot, the unload request) is
# the local model server's, from its one home
# :mod:`vco_lib.local_model_server.health`. The hub's spawn verb keeps its
# name (``python -m vco_lib.local_models_ops ollama-health``; a hub binary
# older than this checkout still calls it through the permanent
# ``vco_lib.ollama_pull`` shim). The PAUSE MARKER file keeps
# its ``ollama`` name (the shared mapping, pinned by
# ``tests/fixtures/pause_marker_names.json``); the heal marker and the state
# files carry runtime-neutral names since v0.2.111 (P7).

OLLAMA_READY = _health.READY
OLLAMA_UNAVAILABLE = _health.UNAVAILABLE
OLLAMA_LOAD_CRASHED = _health.LOAD_CRASHED
OLLAMA_MODEL_MISSING = _health.MODEL_MISSING
OLLAMA_BUSY = _health.BUSY
OLLAMA_STALLED = _health.STALLED
OLLAMA_WEDGED = _health.WEDGED
OLLAMA_DRIVER_MISMATCH = _health.DRIVER_MISMATCH
OLLAMA_MISCONFIGURED = _health.MISCONFIGURED
OLLAMA_UNKNOWN = _health.UNKNOWN
OLLAMA_RESTART_GAVE_UP_CID = "ollama_restart_gave_up"
OLLAMA_HEAL_MARKER_REL = Path("state") / "local-models-heal.request"
#: The health/heal state, its lock and its log (v0.2.111 P7: runtime-neutral
#: names). Transient — the rate limit and the attempt budget restart from zero
#: once under the new name; nothing is migrated from the ``ollama-health.*``
#: files an older install left behind.
LOCAL_MODELS_HEALTH_STATE_REL = Path("state") / "local-models-health.json"
LOCAL_MODELS_HEALTH_LOCK_REL = Path("state") / "local-models-health.lock"
LOCAL_MODELS_HEALTH_LOG_REL = Path("logs") / "local-models-health.log"
OLLAMA_WARMING_MAX_S = 30 * 60
OLLAMA_RESTART_MIN_INTERVAL_S = 10 * 60
OLLAMA_RESTART_MAX_ATTEMPTS = 3
# M1 (v0.2.111 review): one timeout never earns a restart. A timeout (or a
# 503) on an old container is STALLED; only this many STALLED probes in a row,
# each at least OLLAMA_RESTART_MIN_INTERVAL_S after the last counted one and
# with no sign of other work, confirm WEDGED. Any answer breaks the chain.
OLLAMA_WEDGED_MIN_STRIKES = 3
OLLAMA_PS_TIMEOUT_S = 10.0
OLLAMA_UNLOAD_TIMEOUT_S = 30.0
# The ONE Python home of the pause-marker path is vco_lib.watchdog_pause (the
# mirror of watchdog_pause.rs). Locked by
# tests/test_v02111_ollama_embed_health.py::test_pause_dir_matches_the_rust_home.
WATCHDOG_PAUSE_DIR_REL = PAUSE_DIR_REL
#: The marker file that pauses the local model server keeps its ``ollama`` name
#: (a stored-state name; the shared mapping is pinned by
#: ``tests/fixtures/pause_marker_names.json``).
APP_STATE_WATCHER_ENABLED = "launcher.services_watcher_enabled"


def classify_ollama_exception(exc: BaseException) -> tuple[str, str]:
    """Classify the embedding backend's structured error (the query path)."""
    return _health.classify_exception(exc)


def nvidia_driver_mismatch(*, run: Optional[Callable[..., Any]] = None) -> bool:
    """Detect NVML's reboot-pending mismatch; every other result is negative."""
    import subprocess

    try:
        result = (run or subprocess.run)(
            ["nvidia-smi"], capture_output=True, **_text_kwargs(), timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    text = f"{getattr(result, 'stdout', '') or ''}\n{getattr(result, 'stderr', '') or ''}".lower()
    return "driver/library version mismatch" in text or "failed to initialize nvml" in text


def server_activity(
    base_url: str, *, http: Optional[Any] = None, timeout_s: float = OLLAMA_PS_TIMEOUT_S,
) -> Optional[dict[str, Any]]:
    """The progress snapshot of the server at ``base_url`` (loads nothing);
    ``None`` when unread. See :func:`vco_lib.local_model_server.health.activity_snapshot`."""
    layer = http if http is not None else UrllibHttp()
    get_json = getattr(layer, "get_json", None)
    if get_json is None:
        return None
    base = base_url.rstrip("/")
    return _health.activity_snapshot(lambda path: get_json(f"{base}{path}", timeout_s))


def _listing_or_none(base_url: str, layer: Any) -> Any:
    """The ``/v1/models`` body, or ``None`` when it cannot be read."""
    get_json = getattr(layer, "get_json", None)
    if get_json is None:
        return None
    try:
        return get_json(f"{base_url.rstrip('/')}{MODELS_LIST_PATH}", OLLAMA_PS_TIMEOUT_S)
    except _PROBE_ERRORS + (TimeoutError,):
        return None


def _age_s(container: Optional[Callable[[], Optional[ContainerRun]]],
           now: Optional[Callable[[], float]]) -> Optional[float]:
    run = container() if container is not None else None
    if run is not None and run.running and run.started_at is not None:
        return max(0.0, (now or time.time)() - run.started_at)
    return None


def ollama_embed_verdict(
    base_url: str,
    model: str,
    *,
    timeout_s: float = 180.0,
    http: Optional[OllamaEmbedHttp] = None,
    container: Optional[Callable[[], Optional[ContainerRun]]] = None,
    warming_max_s: float = OLLAMA_WARMING_MAX_S,
    now: Optional[Callable[[], float]] = None,
    driver_probe: Optional[Callable[[], bool]] = None,
    activity: Optional[Callable[[], Optional[dict[str, Any]]]] = None,
) -> tuple[str, str]:
    """ONE tiny real ``POST /v1/embeddings`` and its functional verdict.

    The timeout is deliberately generous enough for a cold model load. There
    is no retry loop. A timeout, or a 503, is BUSY while a young container is
    loading, BUSY when the server's activity snapshot changed while the probe
    waited (it finished or started other work, so it is serving a queue, not
    wedged), and otherwise STALLED. STALLED is never restartable by itself:
    ``heal_owned_local_models`` confirms WEDGED only after
    ``OLLAMA_WEDGED_MIN_STRIKES`` spaced STALLED probes in a row.
    """
    refused = _health.pinned_build_refusal(model)
    if refused is not None:
        # A model the pinned build cannot load: answered from VCO's table,
        # without starting a child that is known to fail.
        return refused
    mismatch = driver_probe or nvidia_driver_mismatch
    layer = http if http is not None else UrllibHttp()
    read_activity = activity or (lambda: server_activity(base_url, http=layer))
    before = read_activity()

    def waiting(cause: str) -> tuple[str, str]:
        age = _age_s(container, now)
        if age is None or age <= warming_max_s:
            return OLLAMA_BUSY, f"the local model server {cause} while it is still loading the model"
        after = read_activity()
        if before is not None and after is not None and after != before:
            return OLLAMA_BUSY, (
                f"the local model server {cause}, but it finished or started other "
                "requests meanwhile; it is serving a queue, not wedged"
            )
        return OLLAMA_STALLED, (
            f"the local model container has been running for {age / 60:.0f} min and "
            f"{cause}, with no other progress seen"
        )

    path, body = _health.probe_request(model)
    try:
        response = layer.post_json(f"{base_url.rstrip('/')}{path}", body, timeout_s)
    except _PROBE_ERRORS + (TimeoutError,) as exc:
        if _timed_out(exc):
            return waiting(f"did not answer one embed within {timeout_s:.0f}s")
        if mismatch():
            return OLLAMA_DRIVER_MISMATCH, (
                "nvidia-smi reports a driver/library mismatch: reboot the machine"
            )
        return OLLAMA_UNAVAILABLE, f"the local model server at {base_url} did not answer ({exc})"
    state, why = _health.classify_embed_answer(
        int(getattr(response, "status_code", 0)), getattr(response, "text", ""), model=model,
    )
    if state == OLLAMA_BUSY:
        return waiting("answered 503 (busy or loading)")
    if state in (OLLAMA_MODEL_MISSING, _health.MODEL_UNLOADABLE):
        # Which model problem, or a foreign server: one listing read.
        listing = _listing_or_none(base_url, layer)
        who = (foreign_server_name(base_url, http=layer)
               if _health.listing_runtime(listing) == _health.RUNTIME_FOREIGN else "")
        state, why = _health.refine_with_listing(state, why, model, listing, who=who)
    if state not in (OLLAMA_READY, OLLAMA_MODEL_MISSING, OLLAMA_MISCONFIGURED,
                     _health.FOREIGN_SERVER) and mismatch():
        return OLLAMA_DRIVER_MISMATCH, (
            "nvidia-smi reports a driver/library mismatch: reboot the machine"
        )
    return state, why


def unload_server_models(
    base_url: str, *, http: Optional[Any] = None,
    timeout_s: float = OLLAMA_UNLOAD_TIMEOUT_S,
) -> list[str]:
    """``POST /models/unload`` every model the server reports loaded or
    loading; the served names it accepted.

    The router's own unload: the child exits and its memory is released, no
    container restart. It is what clears a load that hung while another model
    was resident (the field case the Ollama-era ``keep_alive: 0`` unload
    answered). Soft-fail: an unreadable ``/models`` or a refused unload yields
    fewer names, never an exception.
    """
    layer = http if http is not None else UrllibHttp()
    base = base_url.rstrip("/")
    try:
        names = _health.models_to_unload(layer.get_json(f"{base}/models", OLLAMA_PS_TIMEOUT_S))
    except _PROBE_ERRORS + (TimeoutError,):
        return []
    done: list[str] = []
    for name in names:
        try:
            response = layer.post_json(f"{base}{_health.UNLOAD_PATH}", {"model": name}, timeout_s)
        except _PROBE_ERRORS + (TimeoutError,):
            continue
        if 200 <= int(getattr(response, "status_code", 0)) < 300:
            done.append(name)
    return done


def _vct_root(vct_root: Optional[Path] = None) -> Path:
    if vct_root is not None:
        return Path(vct_root)
    from vco_lib.paths import vct_root_dir

    return vct_root_dir()


def ollama_heal_marker_path(vct_root: Optional[Path] = None) -> Path:
    return _vct_root(vct_root) / OLLAMA_HEAL_MARKER_REL


def request_ollama_heal(exc: BaseException, *, vct_root: Optional[Path] = None,
                        model: str = "") -> bool:
    """Write the query-path heal request marker; never spawn or restart here."""
    state, why = classify_ollama_exception(exc)
    if getattr(exc, "status_code", None) != 500 and state != OLLAMA_LOAD_CRASHED:
        return False
    if state == _health.MODEL_UNLOADABLE:
        # A model the server cannot load: no heal can help, so no probe is
        # requested (the embed path already names the model's remedy).
        return False
    path = ollama_heal_marker_path(vct_root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(path.name + f".tmp.{os.getpid()}")
        temp.write_text(json.dumps({"verdict": state, "why": why[:1000], "model": model}) + "\n")
        temp.replace(path)
        return True
    except OSError:
        return False


def auto_restart_enabled(launcher_db: Optional[Path] = None) -> bool:
    """The hub's existing Preferences toggle; absent/unreadable means enabled."""
    from vco_lib.launcher_db_writer import read_app_state_key
    from vco_lib.paths import launcher_db_path

    raw = read_app_state_key(Path(launcher_db) if launcher_db else launcher_db_path(),
                             APP_STATE_WATCHER_ENABLED)
    return str(raw or "").strip().lower() not in {"0", "false", "no", "off"}


def ollama_paused(vct_root: Optional[Path] = None) -> bool:
    """The SAME pause marker the hub and launcher watchdogs consume. Its file
    name stays ``ollama`` (``CoreService::pause_marker_name``; the names are
    pinned by ``tests/fixtures/pause_marker_names.json``)."""
    return (_vct_root(vct_root) / WATCHDOG_PAUSE_DIR_REL / "ollama").exists()


def _heal_state_path(vct_root: Optional[Path]) -> Path:
    return _vct_root(vct_root) / LOCAL_MODELS_HEALTH_STATE_REL


def _read_heal_state(vct_root: Optional[Path]) -> dict[str, Any]:
    try:
        value = json.loads(_heal_state_path(vct_root).read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_heal_state(vct_root: Optional[Path], state: Mapping[str, Any]) -> None:
    path = _heal_state_path(vct_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + f".tmp.{os.getpid()}")
    temp.write_text(json.dumps(dict(state), sort_keys=True) + "\n")
    temp.replace(path)


def _log_ollama_health(vct_root: Optional[Path], verdict: str, why: str,
                       action: str, detail: str) -> None:
    from datetime import datetime, timezone

    path = _vct_root(vct_root) / LOCAL_MODELS_HEALTH_LOG_REL
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "verdict": verdict,
                "why": why[:1000],
                "action": action,
                "detail": detail[:1000],
            }) + "\n")
    except OSError:
        pass


def ollama_restart_gave_up_entry(attempts: int, why: str) -> Any:
    from vco_lib.deferral_report import DeferralEntry

    return DeferralEntry(
        condition_id=OLLAMA_RESTART_GAVE_UP_CID,
        title="The local model server still cannot embed after automatic restarts",
        detected=(f"VCO made {attempts} bounded restart attempts for its own local model "
                  f"container (vco_local_models), but the functional embed probe still fails: "
                  f"{why[:500]}"),
        why_deferred=(
            "The container answers liveness probes but does not produce a usable "
            "embedding. VCO stopped automatic attempts rather than restart-looping."
        ),
        command_to_apply=(
            f"Inspect `{runtime_command_hint('logs --tail 50 vco_local_models')}`. If the model "
            f"runner crashed or wedged, run `{runtime_command_hint('restart vco_local_models')}` "
            "once and check the next embedding request (a model the server cannot load "
            "never leads here: `python -m vco_lib.embedding_pull_plan ensure` names a "
            "missing or unloadable model file). For an NVIDIA driver/library "
            "version mismatch, reboot the machine instead. A healthy embed probe clears "
            "this row."
        ),
        severity="warning",
    )


_STALL_KEYS = ("stall_strikes", "last_stall_at")


def _clear_stall_strikes(vct_root: Optional[Path]) -> None:
    """Any answer from the server breaks a STALLED chain. Best effort, never raises."""
    from vco_lib.atomic import LockTimeout, exclusive_file_lock

    lock = _vct_root(vct_root) / LOCAL_MODELS_HEALTH_LOCK_REL
    try:
        with exclusive_file_lock(lock, timeout_s=1.0):
            state = _read_heal_state(vct_root)
            if not any(key in state for key in _STALL_KEYS):
                return
            for key in _STALL_KEYS:
                state.pop(key, None)
            _write_heal_state(vct_root, state)
    except (LockTimeout, OSError):
        pass


def heal_owned_local_models(
    verdict: str,
    why: str,
    install_root: Path,
    runtime: str,
    row: Any,
    *,
    vct_root: Optional[Path] = None,
    auto_restart: Optional[bool] = None,
    paused: Optional[bool] = None,
    now: Optional[Callable[[], float]] = None,
    min_interval_s: float = OLLAMA_RESTART_MIN_INTERVAL_S,
    max_attempts: int = OLLAMA_RESTART_MAX_ATTEMPTS,
    min_strikes: int = OLLAMA_WEDGED_MIN_STRIKES,
    run: Optional[Callable[..., Any]] = None,
    find: Optional[Callable[..., Optional[str]]] = None,
    identity: Optional[Callable[..., Any]] = None,
    unload: Optional[Callable[[], list[str]]] = None,
    reprobe: Optional[Callable[[], tuple[str, str]]] = None,
) -> tuple[str, str]:
    """Apply the functional-health decision, with every destructive gate explicit.

    Only LOAD_CRASHED (including zero/non-finite vectors) and a CONFIRMED
    WEDGED can earn a restart. A model the server cannot load
    (MODEL_UNLOADABLE), a missing model file and a foreign server
    (FOREIGN_SERVER) never do: the server keeps serving every other model and
    a restart re-reads the same file. A STALLED probe (one timeout on an old
    container, no other progress seen) is a strike, never a restart: WEDGED is
    confirmed only at ``min_strikes`` STALLED probes in a row, each at least
    ``min_interval_s`` after the last counted one, and any other answer clears
    the strikes. Before a restart the resident models are unloaded
    (``unload``, the router's ``POST /models/unload``) and the model probed again
    (``reprobe``); a READY answer then ends it with no restart. Ownership is
    proved again by ``restart_owned_local_models`` immediately before the verb. A
    state file that cannot be persisted blocks the attempt, so an I/O failure
    cannot turn into an unbounded restart loop. The machine wrapper
    ``ollama_health_for_machine`` always passes ``unload`` and ``reprobe``.
    """
    install_root = Path(install_root)
    enabled = auto_restart_enabled() if auto_restart is None else auto_restart
    is_paused = ollama_paused(vct_root) if paused is None else paused
    clock = (now or time.time)()
    logged_verdict = verdict

    def done(action: str, detail: str) -> tuple[str, str]:
        _log_ollama_health(vct_root, logged_verdict, why, action, detail)
        return action, detail

    if verdict == OLLAMA_READY:
        try:
            _heal_state_path(vct_root).unlink(missing_ok=True)
            from vco_lib.deferral_emit import resolve_conditions

            resolve_conditions(install_root, (OLLAMA_RESTART_GAVE_UP_CID,))
        except OSError:
            pass
        return done(OLLAMA_READY, why)
    if verdict != OLLAMA_STALLED:
        _clear_stall_strikes(vct_root)
    if not enabled:
        return done("auto_restart_disabled", "the user disabled automatic service restarts")
    if is_paused:
        return done("paused", "the local model service has the shared watchdog pause marker; left alone")
    if verdict not in (OLLAMA_LOAD_CRASHED, OLLAMA_WEDGED, OLLAMA_STALLED):
        action = "reboot_required" if verdict == OLLAMA_DRIVER_MISMATCH else "not_restartable"
        return done(action, why)

    from vco_lib.atomic import LockTimeout, exclusive_file_lock

    lock = _vct_root(vct_root) / LOCAL_MODELS_HEALTH_LOCK_REL
    try:
        # The hub and the session-start probe are separate processes. Serialize
        # the strike count + rate read + ownership check + state write +
        # restart so they cannot both pass the same ten-minute window check.
        with exclusive_file_lock(lock, timeout_s=1.0):
            state = _read_heal_state(vct_root)
            if verdict == OLLAMA_STALLED:
                strikes = int(state.get("stall_strikes", 0) or 0)
                last_stall = state.get("last_stall_at")
                if last_stall is not None and clock - float(last_stall) < min_interval_s:
                    return done("stall_suspected", (
                        f"The local model server stalled again within {int(min_interval_s)}s of the last "
                        f"counted stall; still {strikes}/{min_strikes}, left alone"
                    ))
                strikes += 1
                state.update({"stall_strikes": strikes, "last_stall_at": clock})
                try:
                    _write_heal_state(vct_root, state)
                except OSError as exc:
                    return done("state_error", f"could not record the stall: {exc}")
                if strikes < min_strikes:
                    return done("stall_suspected", (
                        f"stall {strikes}/{min_strikes}: one timeout is not proof of a "
                        "wedge (a long embed queue looks the same); left alone"
                    ))
                logged_verdict = OLLAMA_WEDGED
            attempts = int(state.get("attempts", 0) or 0)
            if attempts >= max_attempts:
                detail = f"automatic local-model healing gave up after {attempts} restart attempts"
                try:
                    from vco_lib.deferral_emit import emit

                    emit(install_root, ollama_restart_gave_up_entry(attempts, why),
                         keep_first_detected=True)
                except OSError:
                    pass
                return done("gave_up", detail)
            last = float(state.get("last_restart_at", 0.0) or 0.0)
            if clock - last < min_interval_s:
                remaining = max(0, int(min_interval_s - (clock - last)))
                return done("rate_limited", f"another restart is allowed in about {remaining}s")

            ownership, name, ownership_detail = service_container(
                install_root, runtime, "local_models", row, run=run, find=find, identity=identity,
            )
            if ownership != OWNED:
                return done(ownership, ownership_detail)
            era = ollama_era_refusal(runtime, name, run=run)
            if era is not None:
                return done(OLLAMA_ERA, era)
            if unload is not None:
                unloaded = unload()
                if reprobe is not None:
                    again, again_why = reprobe()
                    if again == OLLAMA_READY:
                        try:
                            _heal_state_path(vct_root).unlink(missing_ok=True)
                        except OSError:
                            pass
                        return done("unloaded", (
                            "unloading the resident model(s) "
                            f"{', '.join(unloaded) or '(none listed)'} cleared it; no restart"
                        ))
                    why = f"{why}; after unloading {', '.join(unloaded) or 'nothing'}: {again_why}"
            new_state = {"last_restart_at": clock, "attempts": attempts + 1}
            try:
                _write_heal_state(vct_root, new_state)
            except OSError as exc:
                return done("state_error", f"refused an unrecorded restart: {exc}")
            outcome, detail = restart_owned_local_models(
                install_root, runtime, row, run=run, find=find, identity=identity,
            )
            return done(outcome, detail)
    except LockTimeout:
        return done("busy", "another local-model health worker holds the heal lock; left alone")


def ollama_health_for_machine(
    *,
    install_root: Optional[Path] = None,
    launcher_db: Optional[Path] = None,
    vct_root: Optional[Path] = None,
    timeout_s: float = 180.0,
    consume_marker: bool = False,
    http: Optional[OllamaEmbedHttp] = None,
) -> dict[str, Any]:
    """The CLI's machine probe + heal; all policy remains in this Python home."""
    from vco_lib import containers, service_endpoints
    from vco_lib.embedding_service import resolve_active_text_model_id
    from vco_lib.paths import launcher_db_path

    marker = ollama_heal_marker_path(vct_root)
    marker_model = ""
    if consume_marker and not marker.exists():
        return {"skipped": "no_marker"}
    if consume_marker:
        try:
            request = json.loads(marker.read_text())
            marker_model = str(request.get("model") or "") if isinstance(request, dict) else ""
        except (OSError, ValueError):
            marker_model = ""
    root = Path(install_root or os.environ.get("VCT_ORCHESTRATOR_ROOT")
                or Path(__file__).resolve().parents[1])
    db = Path(launcher_db) if launcher_db else launcher_db_path()
    rows = service_endpoints.load_rows(db)
    row = rows.get("local_models")
    base = service_endpoints.render_url("local_models", row)
    model = marker_model or resolve_active_text_model_id()
    resolution = containers.resolve(install_root=root, probe_compose=False)
    runtime = resolution.runtime or ""
    run = lambda: service_container_run(root, runtime, "local_models", row)  # noqa: E731
    def probe() -> tuple[str, str]:
        return ollama_embed_verdict(
            base, model, timeout_s=timeout_s, http=http, container=run,
        )

    verdict, why = probe()
    action, detail = heal_owned_local_models(
        verdict, why, root, runtime, row,
        vct_root=vct_root,
        auto_restart=auto_restart_enabled(db),
        paused=ollama_paused(vct_root),
        unload=lambda: unload_server_models(base, http=http),
        reprobe=probe,
    )
    if consume_marker:
        try:
            marker.unlink(missing_ok=True)
        except OSError:
            pass
    return {
        "verdict": verdict, "why": why, "action": action, "detail": detail,
        "model": model, "ollama_url": base,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    health = sub.add_parser("ollama-health", help="one functional embed probe and guarded heal")
    health.add_argument("--json", action="store_true")
    health.add_argument("--consume-marker", action="store_true")
    health.add_argument("--timeout", type=float, default=180.0)
    health.add_argument("--folder", type=Path)
    args = parser.parse_args(argv)
    if args.command == "ollama-health":
        result = ollama_health_for_machine(
            install_root=args.folder, timeout_s=args.timeout,
            consume_marker=args.consume_marker,
        )
        print(json.dumps(result, sort_keys=True) if args.json else
              f"{result.get('verdict', 'skipped')}: {result.get('why', result.get('skipped', ''))}; "
              f"{result.get('action', '')}: {result.get('detail', '')}")
        return 0
    return 2


# ── launcher dual-flag toggle (python -m vco_lib.embedding_pull_plan ensure) ─


def ensure_for_machine(plan: PullPlan, root: Path, *, launcher_db: Optional[Path] = None,
                       wait_s: float = 30.0, quiet: bool = False,
                       http: Optional[OllamaHttp] = None,
                       provision: Optional[Provision] = None,
                       after_provision: Optional[AfterProvision] = None) -> dict[str, Any]:
    """Ensure ``plan`` on this machine's local model server (the service_endpoints row).

    A missing model is provisioned (default: :func:`machine_provision` —
    its file placed by sha256 where the container reads it, then VCO's own
    container reloaded); ``provisioned`` in the result names how each placed
    model was obtained."""
    from vco_lib import service_endpoints
    from vco_lib.deferral_emit import emit, resolve_conditions

    base = str(service_endpoints.machine_service_urls(launcher_db)["ollama_url"]).rstrip("/")
    say: Callable[[str], None] = (lambda _s: None) if quiet else print
    if provision is None:
        provision, machine_after = machine_provision(
            Path(root), base, row=lambda: _machine_ollama_row(launcher_db), http=http, out=say)
        after_provision = after_provision or machine_after
    out: dict[str, Any] = {"ok": False, "ollama_url": base, "present": [], "pulled": [],
                           "failed": {}, "provisioned": {}, "deferral": None, "error": None}
    try:
        wait_ready(base, timeout_s=wait_s, http=http)
        res = ensure(base, plan.models, load_bearing=plan.kg_embedding, http=http, out=say,
                     roles=model_roles(plan), provision=provision, after_provision=after_provision)
    except OllamaStepError as exc:
        entry = exc.deferral_entry()
        emit(Path(root), entry)
        out.update(error=str(exc), deferral=entry.condition_id,
                   failed=getattr(exc, "failed", {}), provisioned=provisioned_summary(provision))
        return out
    out.update(present=res.present, pulled=res.pulled, failed=res.failed,
               provisioned={m: why for m, why in provisioned_summary(provision).items()
                            if m in res.pulled})
    if res.failed:
        emit(Path(root), pull_failed_entry(res.failed, base, model_roles(plan)))
        out.update(deferral=PULL_FAILED_CID, error="some models could not be pulled")
        return out
    resolve_conditions(Path(root), (PULL_FAILED_CID, NOT_READY_CID))
    out["ok"] = True
    return out


# ── the retry of the owed work (deferral_retry handler ``ollama_models``) ────

DONE = "done"
BLOCKED = "blocked"
RETRY_FAILED = "failed"

def retry_owed_model_work(folder: Path, *, seed: Callable[[], bool],
                          launcher_db: Optional[Path] = None, wait_s: float = 15.0,
                          http: Optional[OllamaHttp] = None,
                          out: Callable[[str], None] = print) -> "tuple[str, str]":
    """Complete what a run that found the local model server down skipped: the machine's model
    check, then the KG seed. ``(DONE | BLOCKED | RETRY_FAILED, detail)``.

    Clears ``ollama_not_ready_at_update`` / ``ollama_model_pull_failed`` ONLY on
    proven success — every planned model listed as present (``/v1/models``) AND ``seed()``
    True, which the caller answers with PROOF, not an exit code (the retry
    handler: the KG sync ran AND left no ``kg_sync_no_embedding_backend`` row).
    The server still down → ``BLOCKED``, rows untouched for the next retry."""
    from vco_lib import service_endpoints
    from vco_lib.deferral_emit import emit, resolve_conditions
    from vco_lib.embedding_pull_plan import PlanUnavailable, plan_from_machine

    folder = Path(folder)
    base = str(service_endpoints.machine_service_urls(launcher_db)["ollama_url"]).rstrip("/")
    try:
        wait_ready(base, timeout_s=wait_s, http=http)
    except OllamaNotReadyError as exc:
        return BLOCKED, f"{exc} — the entry stays for the next retry"
    provision, after_provision = machine_provision(
        folder, base, row=lambda: _machine_ollama_row(launcher_db), http=http, out=out)
    try:
        pp = plan_from_machine(folder, launcher_db)
        res = ensure(base, pp.models, load_bearing=pp.kg_embedding, http=http, out=out,
                     roles=model_roles(pp), provision=provision, after_provision=after_provision)
        missing = [] if res.failed else verify_present(base, pp.models, http=http)[1]
    except PlanUnavailable as exc:
        return RETRY_FAILED, str(exc)
    except OllamaPullError as exc:
        resolve_conditions(folder, (NOT_READY_CID,))
        emit(folder, exc.deferral_entry())
        return RETRY_FAILED, str(exc)
    except _PROBE_ERRORS as exc:
        return RETRY_FAILED, f"{MODELS_LIST_PATH} could not be read after the model check ({exc})"
    if res.failed or missing:
        failed = dict(res.failed) or {m: missing_reason(m) for m in missing}
        resolve_conditions(folder, (NOT_READY_CID,))
        emit(folder, pull_failed_entry(failed, base, model_roles(pp)))
        return RETRY_FAILED, "model(s) still missing: " + ", ".join(failed)
    if not seed():
        return RETRY_FAILED, "the knowledge-graph seed did not complete (not proven)"
    resolve_conditions(folder, (NOT_READY_CID, PULL_FAILED_CID))
    return DONE, f"{len(pp.models)} model(s) present, knowledge-graph seed completed"


def clear_code_embed_outage(folder: Path, *, launcher_db: Optional[Path] = None,
                            timeout_s: float = 15.0,
                            http: Optional[OllamaHttp] = None) -> "tuple[str, str]":
    """The ``code_embed_backend`` retry (W4R-06): ``(DONE, why)`` after
    clearing ``code_embed_backend_unavailable`` — ONLY when the machine's
    code_embed (its ``service_endpoints`` row URL) answers ``/health`` —
    else ``(BLOCKED, why)`` with the row untouched. Read-only otherwise."""
    from vco_lib import service_endpoints
    from vco_lib.deferral_emit import resolve_conditions
    from vco_lib.embedding_pull_plan import CODE_EMBED_UNAVAILABLE_CID

    url = str(service_endpoints.machine_service_urls(launcher_db).get("code_embed_url") or "")
    state, why = code_embed_verdict(url or None, timeout_s=timeout_s, http=http)
    if state != CODE_EMBED_READY:
        return BLOCKED, why or "no code_embed URL is configured"
    resolve_conditions(Path(folder), (CODE_EMBED_UNAVAILABLE_CID,))
    return DONE, why


if __name__ == "__main__":
    from vco_lib.console_text import harden_stdio

    harden_stdio()
    raise SystemExit(main())
