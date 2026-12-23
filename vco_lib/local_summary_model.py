# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The "local summary model" switch (v0.2.106, owner ruling 2026-11-12).

VCO downloads exactly ONE local text-generation model for the local model server
(:mod:`vco_lib.embedding_pull_plan` — ``qwen3.5:0.8b`` on a small host, up
to ``qwen3.5:9b`` ≈ 6 GB) as the fallback tier of the KG-summary ladder
(``templates/scripts/summary_backends.py``: claude CLI → z.ai → QwenCloud →
**the local model server** → OpenAI → Anthropic API). A machine with little free disk
may not want it. This module is the ONE home of that choice:

* **the setting** — :func:`resolve`: ``VCT_LOCAL_SUMMARY_MODEL`` (``on`` /
  ``off``; headless installs, first-install.* pass the environment through
  unchanged), else the launcher's Preferences → KG Summaries toggle
  (``app_state[kg_summary_local_model_enabled]``, ``"true"``/``"false"`` as
  the Rust ``app_state_set_bool`` writes them — MUST MATCH
  ``launcher/src/lib/preferences/loaders.ts``
  ``APP_STATE_KEY_LOCAL_SUMMARY_MODEL``), else ON — the behaviour before
  the switch existed.
* **its consumers** — the pull plan (:func:`embedding_pull_plan.plan_from_machine`:
  OFF → no text-generation model in the plan, so install, update, the
  launcher's "ensure" and the deferral retry all skip it) and the summary
  ladder (``summary_backends.ollama_available``: OFF → the local tier is
  skipped without asking the server for a model that was deliberately not
  pulled), plus ``process_documents``' direct local summary.
* **status** — :func:`status` (the launcher's Preferences row and
  ``vco doctor``'s ``local_summary_model`` probe): the setting, where it came
  from, the model and whether the server holds it (with its size).
* **remove** — :func:`remove`: turning the switch OFF never deletes a model
  already on disk (it is the user's data). The Preferences page offers an
  explicit, confirmed removal, which this function performs only when the
  switch is OFF (else the next update would download it again), the model is
  not one the plan still needs, the local model server is VCO's own
  container (:func:`vco_lib.local_models_ops.service_container`, the predicate
  ``restart_owned_local_models`` uses), no model on it is loading or busy, and the
  model is an unloaded file in VCO's provisioned ``/models`` directory. The
  removal then restarts that server so it re-reads its folder. Old Ollama
  stores and servers VCO does not run are refused with their own management
  guidance.

CLI::

    python -m vco_lib.local_summary_model status [--json]
    python -m vco_lib.local_summary_model remove --yes [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence, cast

__all__ = [
    "APP_STATE_KEY",
    "ENV_SWITCH",
    "Setting",
    "enabled",
    "parse_switch",
    "remove",
    "resolve",
    "status",
]

#: Env override (headless installs). Values: on/off (also true/false, 1/0, yes/no).
ENV_SWITCH = "VCT_LOCAL_SUMMARY_MODEL"
#: launcher.db ``app_state`` key the Preferences toggle writes.
APP_STATE_KEY = "kg_summary_local_model_enabled"
#: MUST MATCH launcher/src-tauri/vct-launcher-core/src/services/
#: local_models_keep_loaded.rs APP_STATE_KEY (a JSON list of registry ids).
KEEP_LOADED_APP_STATE_KEY = "local_models.keep_loaded"

#: The bound on every step of :func:`remove` other than the restart and the
#: wait for the server: the model-list reads (5 s each), one slot read per
#: loaded model (5 s each), and the container inspects behind the ownership
#: check and the reload's own check (10 s each) — with generous headroom, as
#: shipped timeouts are (a slow machine must not see a finished removal
#: reported as a timeout).
REMOVE_STEPS_BOUND_S = 180.0

SOURCE_ENV = "env"
SOURCE_PREFERENCES = "preferences"
SOURCE_DEFAULT = "default"

_ON = frozenset({"on", "true", "1", "yes"})
_OFF = frozenset({"off", "false", "0", "no"})

#: The exact text a user (or a printed remediation) needs to turn it off.
HOW_TO_TURN_OFF = (
    "launcher Preferences → KG Summaries → \"Local summary model\" off, or "
    f"{ENV_SWITCH}=off in the environment of a headless install"
)


def disk_hint() -> str:
    """The low-disk remediation line(s) (``vco doctor``'s ``disk_space_low``):
    VCO's one optional download and the exact switch that skips it. A
    suggestion only — the owner chose a setting, not an automatic skip."""
    from vco_lib.embedding_selection import SUMMARY_MODEL_SIZE_MB

    biggest = max(SUMMARY_MODEL_SIZE_MB.values()) / 1024
    return (
        f"# To skip VCO's local KG-summary model (up to ~{biggest:.0f} GB; summaries then\n"
        f"#   use Claude/cloud only), turn it off: {HOW_TO_TURN_OFF}.\n"
        "#   A model already downloaded stays until you remove it there.\n"
    )


def parse_switch(raw: Any) -> Optional[bool]:
    """``True``/``False`` for a recognised value, ``None`` otherwise."""
    if not isinstance(raw, str):
        return None
    value = raw.strip().lower()
    if value in _ON:
        return True
    if value in _OFF:
        return False
    return None


@dataclass(frozen=True)
class Setting:
    enabled: bool
    source: str
    #: The unrecognised ``VCT_LOCAL_SUMMARY_MODEL`` value that was ignored.
    invalid_env: Optional[str] = None


def _preferences_value(db_path: Optional[Path]) -> Optional[str]:
    from vco_lib.launcher_db_reader import read_app_state_value

    return read_app_state_value(APP_STATE_KEY, db_path)


def resolve(
    env: Optional[Mapping[str, str]] = None,
    *,
    db_path: Optional[Path] = None,
    preferences: Optional[Callable[[], Optional[str]]] = None,
) -> Setting:
    """The setting and where it came from: env → Preferences → ON.

    An unrecognised env value is IGNORED (said once on stderr, reported in
    ``invalid_env``) rather than read as either answer — a typo must not
    silently delete-or-download gigabytes."""
    env = os.environ if env is None else env
    raw_env = str(env.get(ENV_SWITCH, "") or "").strip()
    invalid: Optional[str] = None
    if raw_env:
        parsed = parse_switch(raw_env)
        if parsed is not None:
            return Setting(parsed, SOURCE_ENV)
        invalid = raw_env
        sys.stderr.write(
            f"[local_summary_model] {ENV_SWITCH}={raw_env!r} is not on/off — ignored\n")
    pref = parse_switch((preferences or (lambda: _preferences_value(db_path)))())
    if pref is not None:
        return Setting(pref, SOURCE_PREFERENCES, invalid)
    return Setting(True, SOURCE_DEFAULT, invalid)


def enabled(env: Optional[Mapping[str, str]] = None, *, db_path: Optional[Path] = None) -> bool:
    """Whether the local summary model is wanted on this machine."""
    return resolve(env, db_path=db_path).enabled


# ── the model and its presence ──────────────────────────────────────────────


def _install_root() -> Path:
    return Path(__file__).resolve().parent.parent


def target_model(root: Optional[Path] = None) -> tuple[str, str]:
    """``(model, source)``: the model the plan pulls when the switch is ON.

    That is the text-generation model install RECORDED (the first entry of
    the recorded profile — exactly what :func:`embedding_pull_plan.plan`
    takes), else the hardware tier from the same table (an install older
    than the record)."""
    from vco_lib.summary_model import (
        SOURCE_HARDWARE, SOURCE_INSTALL_RECORD, _hardware_model, recorded_generation_model)

    rec = recorded_generation_model([Path(root)] if root is not None else None)
    if rec:
        return rec, SOURCE_INSTALL_RECORD
    return _hardware_model(), SOURCE_HARDWARE


def approx_size_bytes(model: str) -> Optional[int]:
    """Nominal on-disk size from the tier table (``SUMMARY_MODEL_SIZE_MB``)."""
    from vco_lib.embedding_selection import SUMMARY_MODEL_SIZE_MB

    mb = SUMMARY_MODEL_SIZE_MB.get(model)
    return int(mb) * 1024 * 1024 if mb else None


def _norm(model: str) -> str:
    return model if ":" in model.rsplit("/", 1)[-1] else f"{model}:latest"


def _listing(base_url: str, get_json: Optional[Callable[[str, float], Any]],
             path: Optional[str] = None) -> Any:
    """A model-listing body, a structured local-models-key refusal, or ``None``."""
    from vco_lib.local_model_server.api_key import LocalModelsKeyError  # noqa: PLC0415
    from vco_lib.local_model_server.llamacpp import MODELS_LIST_PATH

    if get_json is None:
        from vco_lib.local_models_ops import UrllibHttp

        get_json = UrllibHttp().get_json
    try:
        return get_json(f"{base_url.rstrip('/')}{path or MODELS_LIST_PATH}", 5.0)
    except LocalModelsKeyError as exc:
        return {"ok": False, "code": "local_models_key_unavailable",
                "reason": "local_models_key_unavailable", "error": str(exc)}
    except (OSError, ValueError, urllib.error.URLError):
        return None


def _is_key_refusal(body: Any) -> bool:
    return isinstance(body, dict) and body.get("code") == "local_models_key_unavailable" and body.get("ok") is False


def _foreign_reason(base_url: str, body: Any,
                    get_json: Optional[Callable[[str, float], Any]]) -> Optional[str]:
    """Why the server is not VCO's own when its listing is a foreign one (an
    adopted Ollama, named when it says so); ``None`` otherwise."""
    from types import SimpleNamespace

    from vco_lib.local_model_server import health
    from vco_lib.local_models_ops import foreign_server_name

    if health.listing_runtime(body) != health.RUNTIME_FOREIGN:
        return None
    http = SimpleNamespace(get_json=get_json) if get_json is not None else None
    return health.foreign_server_text(body, who=foreign_server_name(base_url, http=http))


def _presence(body: Any, model: str) -> tuple[Optional[bool], Optional[int]]:
    from vco_lib.local_model_server.health import readable_models
    from vco_lib.local_model_server.registry import lookup

    names = readable_models(body)
    if names is None:
        return None, None
    if _norm(model) not in {_norm(n) for n in names}:
        return False, None
    spec = lookup(model)
    return True, (spec.size_bytes if spec is not None else None)


def _ollama_url(launcher_db: Optional[Path]) -> str:
    from vco_lib import service_endpoints

    return str(service_endpoints.machine_service_urls(launcher_db)["ollama_url"]).rstrip("/")


def _owner_check(root: Path, launcher_db: Optional[Path]) -> tuple[bool, str]:
    """``(VCO owns this model server, why)`` — the ONE ownership predicate
    (:func:`vco_lib.local_models_ops.service_container`, as ``restart_owned_local_models``)."""
    from vco_lib import containers, local_models_ops, service_endpoints

    try:
        row = service_endpoints.load_rows(launcher_db).get("local_models")
    except Exception as exc:  # noqa: BLE001 — unreadable registry: cannot confirm
        return False, f"the service registry could not be read ({exc})"
    resolution = containers.resolve(install_root=root, probe_compose=False)
    runtime = resolution.runtime or ""
    outcome, _name, detail = local_models_ops.service_container(root, runtime, "local_models", row)
    return outcome == local_models_ops.OWNED, detail


def _models_dir(root: Path, dest: Optional[Path]) -> Path:
    """The host directory VCO's container mounts at ``/models``. Raises
    :class:`~vco_lib.local_model_server.provision.ProvisionError` when it is
    not a host directory (a named volume the host cannot read)."""
    from vco_lib.local_model_server import provision_wire

    return Path(dest) if dest is not None else provision_wire.local_models_dir(root / "infrastructure")


def _models_dir_or_reason(root: Path, dest: Optional[Path]) -> tuple[Optional[Path], Optional[str]]:
    """``(the host /models directory, None)``, or ``(None, why it is not a
    host directory)`` — a named volume the host cannot read."""
    from vco_lib.local_model_server import provision

    try:
        return _models_dir(root, dest), None
    except provision.ProvisionError as exc:
        return None, str(exc)


def _file_on_disk(models_dir: Optional[Path], model: str) -> Optional[tuple[bool, Optional[int]]]:
    """``(the registry file is a regular file in /models, its size)`` read
    from the disk; ``None`` when the disk cannot tell (an unregistered model,
    or ``/models`` is not a host directory: ``models_dir`` is ``None``)."""
    import stat as _stat

    from vco_lib.local_model_server import registry

    spec = registry.lookup(model)
    if spec is None or models_dir is None:
        return None
    try:
        info = (models_dir / spec.file).lstat()
    except FileNotFoundError:
        return False, None
    except OSError:
        return None
    if not _stat.S_ISREG(info.st_mode):
        return False, None
    return True, info.st_size


def _in_server_store(body: Any, model: str) -> Optional[bool]:
    """Whether a server's listing names ``model`` under any tag form (an old
    Ollama store's own tag included); ``None`` when it is not a listing."""
    from vco_lib.local_model_server.health import listed_models

    names = listed_models(body)
    if names is None:
        return None
    return _norm(model) in {_norm(n) for n in names}


def status(
    root: Optional[Path] = None,
    *,
    launcher_db: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    base_url: Optional[str] = None,
    get_json: Optional[Callable[[str, float], Any]] = None,
    owner: Optional[Callable[[], tuple[Optional[bool], str]]] = None,
    dest: Optional[Path] = None,
) -> dict[str, Any]:
    """Everything the Preferences row and ``vco doctor`` show.

    ``owner`` defaults to the real ownership check (a container inspect);
    the doctor passes one answering ``(None, ...)`` so it never inspects
    containers.

    ``present`` is "VCO can use it": on VCO's llama.cpp server it is read
    from the model FILE in ``/models`` (``dest``, default the compose
    file's host directory) — the server's list can be stale after a refused
    restart — and from the server's list only when ``/models`` is not a host
    directory. ``in_store`` is "the store named by ``store`` holds it": the
    same as ``present`` for ``file``; for an old (``ollama``) or foreign
    store, whether that server lists the model's tag, which VCO cannot use
    but the user may want to delete with that server's own tools.

    ``store_unreachable`` is why VCO cannot remove a ``file``-store model from
    this host (``/models`` is a container volume, not a host directory), else
    ``None``: removal is not offered then, and :func:`remove` refuses it too."""
    root = Path(root) if root is not None else _install_root()
    setting = resolve(env, db_path=launcher_db)
    model, model_source = target_model(root)
    url = base_url if base_url is not None else _ollama_url(launcher_db)
    listing = _listing(url, get_json)
    if _is_key_refusal(listing):
        return {**listing, "model": model, "ollama_url": url}
    present, size = _presence(listing, model)
    owns, owner_detail = (owner or (lambda: _owner_check(root, launcher_db)))()
    from vco_lib.local_model_server import health

    runtime = health.listing_runtime(listing)
    store = "file" if runtime == health.RUNTIME_LLAMACPP else "ollama" if owns else "foreign"
    store_unreachable: Optional[str] = None
    if store == "file":
        models_dir, store_unreachable = _models_dir_or_reason(root, dest)
        on_disk = _file_on_disk(models_dir, model)
        if on_disk is not None:
            present, size = on_disk
        in_store = present
    else:
        in_store = _in_server_store(listing, model)
    return {
        "foreign_server": _foreign_reason(url, listing, get_json),
        "ok": True,
        "enabled": setting.enabled,
        "source": setting.source,
        "invalid_env": setting.invalid_env,
        "env_var": ENV_SWITCH,
        "app_state_key": APP_STATE_KEY,
        "model": model,
        "model_source": model_source,
        "store": store,
        "present": present,
        "in_store": in_store,
        "store_unreachable": store_unreachable,
        "size_bytes": size,
        "approx_size_bytes": approx_size_bytes(model),
        "ollama_url": url,
        "vco_owns_ollama": owns,
        "owner_detail": owner_detail,
    }


# ── remove ──────────────────────────────────────────────────────────────────


def _plan_models(root: Path, launcher_db: Optional[Path]) -> tuple[str, ...]:
    from vco_lib.embedding_pull_plan import PlanUnavailable, plan_from_machine

    try:
        return plan_from_machine(root, launcher_db).models
    except PlanUnavailable:
        return ()


def parse_keep_loaded(stored: Optional[str]) -> tuple[tuple[str, ...], bool]:
    """``(ids, stored_invalid)`` for a stored Keep-loaded value: the ids
    sorted and without repeats; an absent/blank value is an empty list, and
    a value that is not a JSON array of non-blank strings is invalid (empty).

    MUST MATCH ``parse`` + ``resolve`` in
    ``launcher/src-tauri/vct-launcher-core/src/services/local_models_keep_loaded.rs``
    (tier C of A>B>C: the hub's poll loop cannot spawn Python per tick, and
    this read must not need the launcher). Both sides are locked by the
    shared fixture ``tests/fixtures/keep_loaded_parity.json``."""
    raw = (stored or "").strip()
    if not raw:
        return (), False
    try:
        value = json.loads(raw)
    except ValueError:
        return (), True
    if not isinstance(value, list):
        return (), True
    ids: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            return (), True
        ids.append(item.strip())
    return tuple(sorted(set(ids))), False


def _keep_loaded(launcher_db: Optional[Path]) -> tuple[str, ...]:
    """The ids on Preferences' Keep-loaded list (:func:`parse_keep_loaded`)."""
    from vco_lib.launcher_db_reader import read_app_state_value

    return parse_keep_loaded(read_app_state_value(KEEP_LOADED_APP_STATE_KEY, launcher_db))[0]


def remove_worst_case_s() -> float:
    """The longest one :func:`remove` run can take: its bounded steps, the
    restart of the server and the wait for it (one final 3 s probe plus one
    2 s poll beyond the wait). The launcher's ``REMOVE_TIMEOUT_SECS``
    (``launcher/src-tauri/src/commands/local_summary_model.rs``) must exceed
    it — a parity test pins that."""
    from vco_lib import local_models_ops

    return REMOVE_STEPS_BOUND_S + local_models_ops.RESTART_TIMEOUT_S + local_models_ops.RELOAD_WAIT_S + 5.0


def _reload_file_server(root: Path, launcher_db: Optional[Path], url: str,
                        get_json: Optional[Callable[[str, float], Any]]) -> None:
    """Reload through the one owned-server helper; a refused restart is a
    failure too (that helper otherwise reports it only on its output stream)."""
    from types import SimpleNamespace

    from vco_lib import local_models_ops

    outcomes: list[tuple[str, str]] = []

    def restart(*args: Any) -> tuple[str, str]:
        result = local_models_ops.restart_owned_local_models(*args)
        outcomes.append(result)
        return result

    def post_json(_url: str, _payload: Mapping[str, Any], _timeout: float) -> Any:
        raise AssertionError("the owned-server reload only reads the model listing")

    http = cast(local_models_ops.OllamaHttp, SimpleNamespace(get_json=get_json, post_json=post_json)) \
        if get_json is not None else None
    local_models_ops.reload_owned_server(
        root, local_models_ops._machine_runtime(root), local_models_ops._machine_ollama_row(launcher_db),
        url, http=http, out=lambda _line: None, restart=restart)
    if not outcomes or outcomes[0][0] != local_models_ops.RESTARTED:
        raise RuntimeError(outcomes[0][1] if outcomes else "the owned-server reload did not run")


def remove(
    root: Optional[Path] = None,
    *,
    confirmed: bool,
    launcher_db: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    base_url: Optional[str] = None,
    get_json: Optional[Callable[[str, float], Any]] = None,
    owner: Optional[Callable[[], tuple[Optional[bool], str]]] = None,
    plan_models: Optional[Callable[[], Sequence[str]]] = None,
    dest: Optional[Path] = None,
    remove_file: Optional[Callable[..., Optional[int]]] = None,
    keep_loaded: Optional[Callable[[], Sequence[str]]] = None,
    reload_server: Optional[Callable[[], None]] = None,
) -> dict[str, Any]:
    """Remove the local summary model's provisioned ``/models`` file, guarded.

    Refused (``ok: False`` + ``reason``) unless ALL hold: the caller
    confirmed; the switch is OFF; the model is not in the machine's effective
    plan; the server is a llama.cpp router AND VCO's own container (the
    ownership predicate, whatever the server software); no model on it is
    loading or busy and this one is neither loaded nor Keep-loaded (the
    reload restarts the whole server); and the registry file is safe to
    unlink. Old Ollama stores and servers VCO does not run stay the user's
    to manage. Whether the file is there is decided by the disk, never by
    the server's list: ``ok: True, removed: False`` only when the file is
    really absent. A successful unlink followed by a failed reload remains
    ``ok: True`` and carries a truthful ``warning`` — the file is never
    restored by touching an Ollama store. :func:`remove_worst_case_s`
    bounds the whole run."""
    root = Path(root) if root is not None else _install_root()
    model, _src = target_model(root)
    out: dict[str, Any] = {"ok": False, "model": model, "removed": False, "store": None,
                           "freed_bytes": None, "reason": None, "error": None, "warning": None}

    def refuse(reason: str, error: str) -> dict[str, Any]:
        # `code` is the field the launcher's vco_lib JSON seam reports.
        out.update(reason=reason, code=reason, error=error)
        return out

    if not confirmed:
        return refuse("not_confirmed", "removal needs an explicit confirmation (--yes)")
    setting = resolve(env, db_path=launcher_db)
    if setting.enabled:
        return refuse("still_enabled", (
            "the local summary model is still turned ON, so the next install/update would "
            f"download it again — turn it off first ({HOW_TO_TURN_OFF})"))
    planned = tuple((plan_models or (lambda: _plan_models(root, launcher_db)))())
    if _norm(model) in {_norm(m) for m in planned}:
        return refuse("in_plan",
                      f"{model} is one of the models this machine's plan still uses — not removed")

    from vco_lib.local_model_server import health, provision, registry

    spec = registry.lookup(model)
    if spec is None:
        return refuse("unregistered", f"{model} is not in VCO's model registry; no filename is guessed")
    url = base_url if base_url is not None else _ollama_url(launcher_db)
    listing = _listing(url, get_json)
    if _is_key_refusal(listing):
        return refuse(str(listing["code"]), str(listing["error"]))
    if health.listed_models(listing) is None:
        return refuse("ollama_unreachable", f"the local model server at {url} did not answer")
    runtime = health.listing_runtime(listing)
    owns, detail = (owner or (lambda: _owner_check(root, launcher_db)))()
    if runtime == health.RUNTIME_FOREIGN:
        if owns is not True:
            out["store"] = "foreign"
            return refuse("not_owned", (
                f"VCO does not own this Ollama ({detail}) — remove {model} with that Ollama's "
                f"own tools (`ollama rm {model}`)"))
        out["store"] = "ollama"
        return refuse("not_supported", (
            f"{model} is in VCO's old Ollama store, not its /models model folder; this build "
            f"removes only provisioned /models files — use `ollama rm {model}` for the old store"))
    if runtime != health.RUNTIME_LLAMACPP:
        return refuse("not_supported", (
            f"the local model server at {url} lists no models, so VCO cannot tell whether it is "
            "VCO's llama.cpp server; nothing was removed"))
    out["store"] = "file"
    if owns is not True:
        return refuse("not_owned", (
            f"VCO does not run this local model server ({detail}), so it does not delete the "
            f"model files that server reads — remove {spec.file} with the tools of whoever runs it"))

    model_dir, unreachable = _models_dir_or_reason(root, dest)
    if model_dir is None:
        return refuse("store_unreachable", unreachable or "/models is not a host directory")

    management = _listing(url, get_json, path=health.MODELS_PATH)
    if health.listed_models(management) is None:
        return refuse("models_unreachable", (
            f"the local model server's {health.MODELS_PATH} management view at {url} did not answer; "
            "VCO cannot confirm the model is unloaded, so the file stays where it is"))
    if spec.served_as in health.models_to_unload(management):
        return refuse("in_use", (
            f"{model} is loaded or loading — use Services → Local models → Unload now first; "
            "the file stays where it is"))
    busy, unknown = _busy_models(url, get_json, management)
    if unknown:
        return refuse("server_busy_unknown", (
            f"VCO could not confirm the local model server is idle ({', '.join(unknown)}); "
            f"removing {model} restarts that server, which would abort any request in flight — "
            "try again in a moment; the file stays where it is"))
    if busy:
        return refuse("server_busy", (
            f"the local model server is busy ({', '.join(busy)}); removing {model} restarts that "
            "server, which would abort it — try again when it is idle; the file stays where it is"))
    kept = tuple((keep_loaded or (lambda: _keep_loaded(launcher_db)))())
    if spec.id in kept:
        return refuse("keep_loaded", (
            f"{model} is on Preferences → Keep loaded — remove it from that list first; "
            "the file stays where it is"))

    try:
        freed = (remove_file or provision.remove)(spec, dest=model_dir)
    except provision.RemovalError as exc:
        return refuse(exc.reason, str(exc))
    except RuntimeError as exc:
        return refuse("remove_failed", f"{model} could not be removed safely: {exc}")
    if freed is None:
        out.update(ok=True, reason="absent")
        return out

    out.update(ok=True, removed=True, freed_bytes=freed, reason="removed")
    try:
        (reload_server or (lambda: _reload_file_server(root, launcher_db, url, get_json)))()
    except (OSError, RuntimeError) as exc:
        out["warning"] = (
            f"{model} was removed from {model_dir}, but the local model server reload failed ({exc}); "
            "restart the local model server to refresh its list")
    return out


def _is_slot_row(row: Any) -> bool:
    """A ``/slots`` row the router really sends: integer ``id`` and
    ``id_task`` (not bools, which are ints in Python) and a boolean
    ``is_processing``. Anything less is not evidence of an idle slot."""
    if not isinstance(row, dict):
        return False
    ints = all(isinstance(row.get(k), int) and not isinstance(row.get(k), bool)
               for k in ("id", "id_task"))
    return ints and isinstance(row.get("is_processing"), bool)


#: The statuses llama-server's router reports in ``GET /models`` (verified on
#: builds b13119 and b13043). Any other value is not evidence of idleness.
_ROUTER_STATES = frozenset({"loaded", "loading", "unloaded"})


def _busy_models(url: str, get_json: Optional[Callable[[str, float], Any]],
                 management: Any) -> tuple[list[str], list[str]]:
    """``(busy, unknown)`` — what a restart of the server would abort, from
    the health data the server gives: every model still loading (``GET
    /models``), and every loaded model with a slot processing a request
    (``GET /slots``). ``unknown`` names what could not be confirmed idle — an
    unreadable activity view, or a loaded model whose slot view failed, was
    not a list, or listed no slot. Removal fails closed on it: no evidence of
    idleness is not idleness (the hub's ``unseen`` reading, same rule)."""
    from urllib.parse import quote

    from vco_lib.local_model_server import health

    busy = [f"{name} is loading" for name in health.models_loading(management)]
    base = url.rstrip("/")

    def fetch(path: str) -> Any:
        body = _listing(base, get_json, path=path)
        if body is None:
            raise OSError(f"{path} did not answer")
        return body

    # A STRICT read, not health.activity_snapshot: that shared reader is
    # lenient on purpose (pull progress only needs "did anything change") and
    # drops malformed rows or defaults a missing flag to idle. In front of a
    # delete + restart, anything not provably idle is unknown (Kimi R2).
    try:
        listing = fetch(health.MODELS_PATH)
    except OSError:
        listing = None
    data = listing.get("data") if isinstance(listing, dict) else None
    if not isinstance(data, list):
        return busy, [f"its {health.MODELS_PATH} activity view could not be read"]
    unknown: list[str] = []
    for entry in data:
        name = entry.get("id") if isinstance(entry, dict) else None
        if not isinstance(name, str) or not name.strip():
            unknown.append(f"an entry of its {health.MODELS_PATH} view is malformed")
            continue
        raw_status = entry.get("status")
        state = raw_status.get("value") if isinstance(raw_status, dict) else raw_status
        if state not in _ROUTER_STATES:
            unknown.append(f"{name}'s status could not be read")
            continue
        if state == "loading":
            # This read decides, not only the earlier models_loading one: a
            # load that started in between is still a load (Kimi R3).
            if f"{name} is loading" not in busy:
                busy.append(f"{name} is loading")
            continue
        if state != "loaded":
            continue
        try:
            slots = fetch(f"{health.SLOTS_PATH}?model={quote(name, safe='')}")
        except OSError:
            slots = None
        if not (isinstance(slots, list) and slots and all(map(_is_slot_row, slots))):
            unknown.append(f"{name}'s request slots could not be read")
        elif any(s["is_processing"] for s in slots):
            busy.append(f"{name} is answering a request")
    return busy, unknown


# ── vco doctor ──────────────────────────────────────────────────────────────


def doctor_status() -> dict[str, Any]:
    """The doctor's reading: :func:`status` without the container inspect."""
    return status(owner=lambda: (None, "not checked by vco doctor"))


def doctor_probe(st: Optional[Mapping[str, Any]]) -> list:
    """``vco doctor``'s ``local_summary_model`` finding — informational.

    Never a problem: both answers of the switch are legitimate, a missing
    model while ON is the pull step's own deferral
    (``ollama_model_pull_failed``), and a model left on disk while OFF is
    the user's data. ``st=None`` (the status could not be read) is UNKNOWN."""
    from vco_lib.doctor import STATUS_OK, STATUS_PROBLEM, STATUS_UNKNOWN, Finding

    if st is None:
        return [Finding(probe="local_summary_model", status=STATUS_UNKNOWN,
                        summary="local summary model setting could not be read")]
    # v0.2.111 review round 2 (L1-M2): a foreign server (an adopted Ollama)
    # serves none of the names VCO sends — that is a problem, never "OK".
    status = STATUS_PROBLEM if st.get("foreign_server") else STATUS_OK
    return [Finding(probe="local_summary_model", status=status, summary=describe(st),
                    detail=dict(st))]


# ── CLI ─────────────────────────────────────────────────────────────────────


def _gb(n: Optional[int]) -> str:
    return f"{n / 1024 ** 3:.1f} GB" if n else "size unknown"


def describe(st: Mapping[str, Any]) -> str:
    """One line — the CLI's text form and ``vco doctor``'s summary."""
    state = "ON" if st["enabled"] else "OFF"
    src = {SOURCE_ENV: f"{ENV_SWITCH}", SOURCE_PREFERENCES: "Preferences",
           SOURCE_DEFAULT: "default"}.get(st["source"], st["source"])
    size = st.get("size_bytes") or st.get("approx_size_bytes")
    if st["present"] is None:
        held = f"{st['model']}: the local model server is not reachable, presence unknown"
    elif st["present"]:
        held = f"{st['model']} downloaded ({_gb(size)})"
    else:
        held = f"{st['model']} not downloaded"
    line = f"local summary model {state} ({src}) — {held}"
    if st.get("foreign_server"):
        line += f"; {st['foreign_server']}"
    store = st.get("store", "file")
    if not st["enabled"] and st["present"] and store == "file":
        if st.get("vco_owns_ollama") is False:
            line += ("; still on disk, read by a local model server VCO does not run — VCO does "
                     "not delete its files")
        elif st.get("store_unreachable"):
            line += (f"; VCO cannot remove it from here — {st['store_unreachable']}")
        else:
            line += ("; still on disk — remove it from launcher Preferences → KG Summaries "
                     "(VCO never deletes it on its own)")
    elif not st["enabled"] and store != "file" and st.get("in_store"):
        line += (f"; that server still holds it — `ollama rm {st['model']}` there frees the space "
                 "(VCO removes only files from its own /models folder)")
    elif st["enabled"] and st["present"] is False:
        line += "; the next install/update downloads it"
    return line


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m vco_lib.local_summary_model",
        description="Show, or remove, the local KG-summary fallback model.")
    ap.add_argument("verb", choices=("status", "remove"))
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--yes", action="store_true", help="remove: confirm the deletion")
    ap.add_argument("--root", type=Path, default=None, help="install root")
    ap.add_argument("--launcher-db", type=Path, default=None)
    args = ap.parse_args(list(sys.argv[1:] if argv is None else argv))
    if args.verb == "status":
        st = status(args.root, launcher_db=args.launcher_db)
        sys.stdout.write((json.dumps(st) if args.json else describe(st)) + "\n")
        return 0
    res = remove(args.root, confirmed=args.yes, launcher_db=args.launcher_db)
    if args.json:
        sys.stdout.write(json.dumps(res) + "\n")
    elif res["ok"]:
        sys.stdout.write(f"removed {res['model']}\n" if res["removed"]
                         else f"{res['model']} is not downloaded — nothing to remove\n")
        if res.get("warning"):
            sys.stderr.write(str(res["warning"]) + "\n")
    else:
        sys.stderr.write(f"{res['error']}\n")
    return 0 if res["ok"] else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
