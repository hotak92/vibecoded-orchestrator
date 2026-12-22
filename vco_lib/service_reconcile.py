# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Decide the ``service_endpoints`` rows from live evidence, and import what
past VCO versions wrote (v0.2.97, plan §4b / §4e).

``install.py`` step [5b] is a thin call into :func:`reconcile`; the GUI and the
CLI reach the same code through ``python -m vco_lib.service_endpoints
candidates | adopt | use-vco-copy | hand-to-vco | reconcile``. Rows are
written only through :mod:`vco_lib.service_endpoints` (the one writer).

**The ranking** (per service; :func:`decide`, pure and table-tested):

1. A live, compatible candidate that holds VCO data (Weaviate: VCO classes;
   local models: VCO's preset on VCO's own llama.cpp server) and is the
   endpoint the continuity evidence names (what the root project's projected
   env pointed clients at) → take it.
2. A single live candidate holding VCO data → take it.
3. Several → the continuity pick, else the one on VCO's canonical port, else
   the installer-owned one; ``service_endpoint_ambiguous`` lists them all.
3b. (R7a F1) VCO's OWN container exists but is STOPPED — created by VCO's
   compose (installer or legacy home, or VCO's name), or publishing the
   endpoint VCO's clients last used — → kept (started by name, or composed
   when it is the installer's), and it OUTRANKS rank 4: a stopped container
   cannot be probed for "holds VCO data", but it is where that data is.
   Several with nothing to tell them apart → ``service_endpoint_ambiguous``.
4. Live and compatible, no VCO data (a third-party instance) → the §4b offer:
   an interactive Weaviate run asks (default: use it); ``--on-conflict``
   answers for a script; unattended, a **Weaviate** is NOT adopted (owner
   ruling Q1): VCO writes a *disabled* ``vco_managed`` row on a free port —
   nothing starts, nothing is written into the other instance, clients fail
   loudly rather than land somewhere unconfirmed — and records
   ``service_adoption_confirmation_required`` naming both choices. A foreign
   **Ollama** is never adopted: ``local_models`` always chooses VCO's own
   local model server on a free port and leaves that daemon alone.
5. Nothing live → keep the previously effective endpoint (continuity, else the
   highest-precedence legacy statement, else the compiled default). A stopped
   container publishing it is kept by name. ``verified_at`` stays NULL, and an
   endpoint VCO cannot start is reported (``service_endpoint_unreachable``).

What the container is decides the mode: VCO's own container under the
installer's compose project → ``vco_managed``; VCO's own container under the
legacy compose home, or someone else's container → ``adopted_container``
(started/stopped by name, never recreated); a process or remote host →
``adopted_external``. v0.2.107: an ``adopted_container`` row whose container
this install's own compose created, on the installer's data mount, is
recorded as ``vco_managed`` on the next full run (:func:`reclassify_own`), and
VCO's own Weaviate is then moved to the pinned image under
:mod:`vco_lib.container_upgrade` (counts, raft snapshot, volume copy, verify,
rollback) before step 5 composes anything. code-embed is always ``vco_managed``; a code-embed
container another compose project owns is recreated WITH its cache by
``service_lifecycle.migrate_code_embed`` (plan §4c).

**Legacy sources** (read only here; no resolver reads them any more):
``~/.vct/services.toml``, the app_state ``*.port_override`` keys,
``vct-config.toml`` beside a launcher/hub binary (the shipped default URL is
"no statement"), ``VCT_*_URL`` / ``WEAVIATE_URL`` / ``*_PORT`` in the
installer's environment, install.py's old alt-port override file (identified
by its header), and — as continuity — the root project's projected
``.claude/settings.json`` / ``.claude/env``. After a successful import
services.toml and the override file are RENAMED (never deleted), consumed
``port_override`` keys are deleted, and legacy-default
``project_kg_bindings.weaviate_url`` literals become NULL.

Every probe is an injectable seam (``run`` / ``fetch`` / ``tcp_open`` /
``port_free``); tests never touch a runtime, a port or the real launcher.db.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import time
import unicodedata
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from vco_lib import containers as _containers
from vco_lib import kg_binding_heal as _kg_binding_heal
from vco_lib import service_detection as _det
from vco_lib import service_adoption as _service_adoption
from vco_lib import service_endpoints as _se
from vco_lib.console_text import console_print as _console_print
from vco_lib.deferral_report import DeferralEntry
from vco_lib.console_text import subprocess_text_kwargs as _text_kwargs

__all__ = [
    "CID_ADOPTED_WITHOUT_PROMPT",
    "CID_AMBIGUOUS",
    "CID_CONFIG_DRIFT",
    "CID_CONFIRMATION_REQUIRED",
    "CID_LEGACY_UNIMPORTED",
    "CID_MIGRATED",
    "CID_REGISTRY_UNAVAILABLE",
    "CID_UNREACHABLE",
    "Choice",
    "LegacyEvidence",
    "Outcome",
    "ReconcileResult",
    "ServiceInputs",
    "Statement",
    "decide",
    "ensure_registry",
    "gather_legacy",
    "parse_service_flag",
    "reconcile",
    "verify",
]

CID_REGISTRY_UNAVAILABLE = "service_registry_unavailable"
CID_UNREACHABLE = "service_endpoint_unreachable"
CID_AMBIGUOUS = "service_endpoint_ambiguous"
CID_LEGACY_UNIMPORTED = "legacy_service_statement_unimported"
CID_CONFIG_DRIFT = "adopted_service_config_drift"
CID_ADOPTED_WITHOUT_PROMPT = "service_adopted_without_prompt"
CID_MIGRATED = "service_endpoints_migrated"
CID_CONFIRMATION_REQUIRED = "service_adoption_confirmation_required"

SERVICES = _se.SERVICES
MIGRATED_SUFFIX = ".migrated-v0297"
RETIRED_SUFFIX = ".retired-v0297"
#: What the release archive ships UNCOMMENTED in ``vct-config.toml`` (plan §1
#: row 4) — the default, not a statement anybody made.
SHIPPED_VCT_CONFIG_WEAVIATE_URL = "http://localhost:8081"
#: The first line install.py's alt-port override file always carried.
ALT_PORT_OVERRIDE_HEADER = "Auto-generated by install.py — alt-port mappings"
_OVERRIDE_NAMES: tuple[str, ...] = ("docker-compose.override.yml", "compose.override.yaml")
#: Container-side data mount per service, and the behaviour-critical env an
#: ADOPTED container is compared against — one home: vco_lib.service_adoption.
DATA_MOUNT_TARGETS: Mapping[str, str] = _service_adoption.CONTAINER_MOUNT_TARGETS
_OLLAMA_CANONICAL_ENV: Mapping[str, str] = _service_adoption.CANONICAL_ENV_TARGETS["local_models"]
_WEAVIATE_DRIFT_KEYS: tuple[str, ...] = _service_adoption.WEAVIATE_RECLAIM_ENV_KEYS


def _current_service_name(service: str) -> str:
    """Map an Ollama-era persisted service key to its current identity (the
    one alias table: :data:`vco_lib.service_endpoints.SERVICE_INPUT_ALIASES`)."""
    return _se.current_service_name(service)

RunFn = Callable[..., "subprocess.CompletedProcess[str]"]
PortFreeFn = Callable[[int], bool]
PromptFn = Callable[[str, _det.Candidate], str]
LogFn = Callable[[str], None]


def default_port_free(port: int) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", port))
            return True
    except OSError:
        return False


def _now_ms() -> int:
    return int(time.time() * 1000)


def _norm_host(host: str) -> str:
    return "localhost" if host in ("127.0.0.1", "localhost") else host


def parse_url(value: str) -> Optional[tuple[str, str, int]]:
    """``scheme://host[:port]`` → ``(scheme, host, port)``; ``None`` if unusable.

    A URL carrying userinfo (``user:password@host``) is unusable: an endpoint
    row holds no credentials (VCO needs anonymous access), and refusing it
    HERE keeps the secret out of every candidate list, printed line and
    probe that would otherwise echo it before the row writer refused it."""
    s = (value or "").strip()
    if "://" not in s:
        return None
    scheme, rest = s.split("://", 1)
    scheme = scheme.lower()
    if scheme not in ("http", "https"):
        return None
    authority = rest.split("/", 1)[0]
    if "@" in authority:
        return None
    if authority.startswith("["):
        host = authority[: authority.find("]") + 1] if "]" in authority else ""
    else:
        host = authority.rsplit(":", 1)[0] if ":" in authority else authority
    port = _se.port_of_url(s)
    if not host or port is None:
        return None
    return scheme, host, port


# ─── legacy evidence ────────────────────────────────────────────────────


@dataclass(frozen=True)
class Statement:
    """One endpoint a past VCO version (or the user) stated."""

    service: str
    source: str               # e.g. "services.toml", "app_state:weaviate.port_override"
    value: str                # what was stated, verbatim
    host: str
    port: int
    scheme: str = "http"
    grpc_port: Optional[int] = None
    legacy_mode: Optional[str] = None   # services.toml: parallel | adopt | refuse
    container_name: Optional[str] = None

    @property
    def endpoint(self) -> tuple[str, int]:
        return (_norm_host(self.host), self.port)

    @property
    def kind(self) -> str:
        return self.source.split(":", 1)[0]


@dataclass
class LegacyEvidence:
    #: Legacy statements, highest precedence first.
    statements: list[Statement] = field(default_factory=list)
    #: What the root project's projected env pointed clients at.
    continuity: dict[str, Statement] = field(default_factory=dict)
    services_toml: Optional[Path] = None
    override_files: list[Path] = field(default_factory=list)
    port_override_keys: dict[str, str] = field(default_factory=dict)

    def for_service(self, service: str) -> list[Statement]:
        return [s for s in self.statements if s.service == service]


def _stmt_from_url(service: str, source: str, value: str, **kw: Any) -> Optional[Statement]:
    parsed = parse_url(value)
    if parsed is None:
        return None
    scheme, host, port = parsed
    return Statement(service, source, value, host, port, scheme=scheme, **kw)


def _stmt_from_port(service: str, source: str, value: str, **kw: Any) -> Optional[Statement]:
    v = (value or "").strip()
    if not v.isdigit() or not 1 <= int(v) <= 65535:
        return None
    return Statement(service, source, v, "localhost", int(v), **kw)


def _services_toml_statements(path: Path) -> list[Statement]:
    from vco_lib.service_adoption import read_services_toml  # noqa: PLC0415

    out: list[Statement] = []
    for entry in read_services_toml(path).get("services", []) or []:
        service = _current_service_name(str(entry.get("name", "")))
        mode = str(entry.get("mode", ""))
        if service not in SERVICES or mode not in ("parallel", "adopt", "refuse"):
            continue
        container = str(entry.get("container_name") or "") or None
        stmt: Optional[Statement] = None
        if mode == "parallel" and entry.get("parallel_port") is not None:
            stmt = _stmt_from_port(service, "services.toml", str(entry["parallel_port"]),
                                   legacy_mode=mode, container_name=container)
        elif entry.get("external_url"):
            stmt = _stmt_from_url(service, "services.toml", str(entry["external_url"]),
                                  legacy_mode=mode, container_name=container)
        if stmt is not None:
            out.append(stmt)
    return out


def _port_override_statements(db_path: Optional[Path]) -> tuple[list[Statement], dict[str, str]]:
    from vco_lib.launcher_db_reader import _open_db_readonly  # noqa: PLC0415

    conn = _open_db_readonly(_se._resolve_db_path(db_path))
    if conn is None:
        return [], {}
    out: list[Statement] = []
    keys: dict[str, str] = {}
    try:
        for service, key in _se.RETIRED_APP_STATE_KEYS.items():
            try:
                row = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
            except sqlite3.Error:
                return [], {}
            if row is None:
                continue
            keys[service] = key
            raw = str(row[0])
            try:  # the launcher stores app_state values JSON-encoded
                raw = str(json.loads(raw))
            except ValueError:
                pass
            stmt = _stmt_from_port(service, f"app_state:{key}", raw)
            if stmt is not None:
                out.append(stmt)
    finally:
        conn.close()
    return out, keys


def default_vct_config_dirs(orchestrator_root: Path, env: Mapping[str, str]) -> list[Path]:
    """Every place a launcher/hub binary (and so a ``vct-config.toml``) lives."""
    root = Path(orchestrator_root)
    dirs = [root, root / "launcher" / "dist"]
    dist = root / "launcher" / "dist"
    if dist.is_dir():
        dirs.extend(sorted(p for p in dist.iterdir() if p.is_dir()))
    home = env.get("USERPROFILE") if os.name == "nt" else None
    home = home or env.get("HOME") or ""
    if home:
        dirs.append(Path(home) / ".vct" / "bin")
    hub_bin = (env.get("VCT_HUB_BIN") or "").strip()
    if hub_bin:
        dirs.append(Path(hub_bin).parent)
    return list(dict.fromkeys(dirs))


def _vct_config_statements(dirs: Iterable[Path]) -> list[Statement]:
    import tomllib  # noqa: PLC0415

    out: list[Statement] = []
    for d in dirs:
        path = Path(d) / "vct-config.toml"
        if not path.is_file():
            continue
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for service, key in (("weaviate", "weaviate_url"), ("local_models", "ollama_url")):
            value = data.get(key)
            if not isinstance(value, str) or not value.strip():
                continue
            if service == "weaviate" and value.strip().rstrip("/") == SHIPPED_VCT_CONFIG_WEAVIATE_URL:
                continue  # the shipped default is not a statement
            stmt = _stmt_from_url(service, f"vct-config.toml:{path}", value)
            if stmt is not None:
                out.append(stmt)
    return out


def _env_statements(env: Mapping[str, str]) -> list[Statement]:
    out: list[Statement] = []
    grpc = (env.get("WEAVIATE_GRPC_PORT") or "").strip()
    grpc_port = int(grpc) if grpc.isdigit() else None
    for name, service, is_url in (
        ("VCT_WEAVIATE_URL", "weaviate", True),
        ("VCT_OLLAMA_URL", "local_models", True),
        ("WEAVIATE_URL", "weaviate", True),
        ("WEAVIATE_PORT", "weaviate", False),
        ("LOCAL_MODELS_URL", "local_models", True),
        ("LOCAL_MODELS_PORT", "local_models", False),
        # The pre-v0.2.111 names, read for one release (v0.2.112 deletes them).
        ("OLLAMA_URL", "local_models", True),
        ("OLLAMA_PORT", "local_models", False),
        ("CODE_EMBED_PORT", "code_embed", False),
    ):
        value = (env.get(name) or "").strip()
        if not value:
            continue
        kw: dict[str, Any] = {"grpc_port": grpc_port} if service == "weaviate" else {}
        maker = _stmt_from_url if is_url else _stmt_from_port
        stmt = maker(service, f"env:{name}", value, **kw)
        if stmt is not None:
            out.append(stmt)
    return out


def _read_env_file(path: Path) -> dict[str, str]:
    """Every assignment in the sourced ``path`` (``.claude/env``), LAST one
    per key winning — what a shell holds after ``source``. The parse is the
    ONE line grammar (:func:`vco_lib.envfile.parse_env_lines`); this was a
    private copy of it until v0.2.102."""
    from vco_lib.envfile import parse_env_lines

    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, ValueError):  # ValueError: a non-UTF-8 file
        return {}
    return dict(parse_env_lines(text))


#: The endpoint keys :func:`_continuity` reads (the settings layer when it
#: carries any of them, else ``.claude/env``).
_CONTINUITY_URL_KEYS: tuple[str, ...] = (
    "WEAVIATE_URL", "LOCAL_MODELS_URL", "OLLAMA_URL", "CODE_EMBED_SERVICE_URL", "CODE_EMBED_URL",
)


def _continuity(orchestrator_root: Path) -> dict[str, Statement]:
    """The endpoints the root project's projected env pointed clients at."""
    from vco_lib.claude_settings_env import read_settings_env, settings_env_sources

    root = Path(orchestrator_root)
    # v0.2.104 L5: the endpoint keys live in `.claude/settings.local.json`
    # (machine-local); the merged reader sees them wherever they are, and each
    # statement names the file its value actually came from.
    env: dict[str, str] = {
        str(k): str(v) for k, v in read_settings_env(root).items()
    }
    origins = settings_env_sources(root)
    fallback: Optional[str] = None
    if not any(env.get(k) for k in _CONTINUITY_URL_KEYS):
        env = _read_env_file(root / ".claude" / "env")
        fallback = f"continuity:{root / '.claude' / 'env'}"

    def source_of(key: str) -> str:
        if fallback is not None:
            return fallback
        return f"continuity:{root / origins.get(key, '.claude/settings.json')}"
    grpc = (env.get("WEAVIATE_GRPC_PORT") or env.get("GRPC_PORT") or "").strip()
    out: dict[str, Statement] = {}
    for service, keys in (
        ("weaviate", ("WEAVIATE_URL",)),
        # LOCAL_MODELS_URL, else the pre-v0.2.111 OLLAMA_URL (one release) —
        # the order of vco_lib.local_model_server.endpoint.base_url.
        ("local_models", ("LOCAL_MODELS_URL", "OLLAMA_URL")),
        ("code_embed", ("CODE_EMBED_SERVICE_URL", "CODE_EMBED_URL")),
    ):
        for key in keys:
            value = env.get(key, "")
            kw: dict[str, Any] = {}
            if service == "weaviate" and grpc.isdigit():
                kw["grpc_port"] = int(grpc)
            stmt = _stmt_from_url(service, source_of(key), value, **kw) if value else None
            if stmt is not None:
                out[service] = stmt
                break
    return out


_OVERRIDE_PORT_RE = re.compile(r"""^\s*-\s*["']?(?:[\d.]+:)?(\d+):(\d+)["']?\s*$""")
_OVERRIDE_SERVICE_RE = re.compile(r"^  ([a-z_]+):\s*$")


def _override_statements(infra_dir: Path) -> tuple[list[Statement], list[Path]]:
    """install.py's alt-port override (header-identified; a file without the
    header is user-authored and never read or touched)."""
    out: list[Statement] = []
    files: list[Path] = []
    for name in _OVERRIDE_NAMES:
        path = Path(infra_dir) / name
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if ALT_PORT_OVERRIDE_HEADER not in text.split("\n", 1)[0]:
            continue
        files.append(path)
        current = ""
        http: dict[str, int] = {}
        grpc: Optional[int] = None
        for line in text.splitlines():
            m = _OVERRIDE_SERVICE_RE.match(line)
            if m:
                current = _current_service_name(m.group(1))
                continue
            m = _OVERRIDE_PORT_RE.match(line)
            if not m or current not in SERVICES:
                continue
            host_port, cont_port = int(m.group(1)), int(m.group(2))
            if current == "weaviate" and cont_port == _det.WEAVIATE_CONTAINER_GRPC_PORT:
                grpc = host_port
            elif cont_port == _det.CONTAINER_PORTS[current]:
                http[current] = host_port
        for service, port in http.items():
            out.append(Statement(service, f"compose-override:{path}", str(port), "localhost", port,
                                 grpc_port=grpc if service == "weaviate" else None,
                                 legacy_mode="parallel"))
    return out, files


def gather_legacy(
    *,
    orchestrator_root: Path,
    db_path: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    services_toml_path: Optional[Path] = None,
    vct_config_dirs: Optional[Sequence[Path]] = None,
) -> LegacyEvidence:
    """Read every legacy source (no network, no writes). Precedence (first
    wins when nothing is live): services.toml > port_override > the alt-port
    override file > vct-config.toml > VCT_*_URL > WEAVIATE_URL / *_PORT."""
    env = os.environ if env is None else env
    root = Path(orchestrator_root)
    if services_toml_path is None:
        from vco_lib.service_adoption import services_toml_path as _stp  # noqa: PLC0415

        services_toml_path = _stp()
    ev = LegacyEvidence()
    if Path(services_toml_path).is_file():
        ev.services_toml = Path(services_toml_path)
        ev.statements.extend(_services_toml_statements(ev.services_toml))
    overrides, ev.port_override_keys = _port_override_statements(db_path)
    ev.statements.extend(overrides)
    override_stmts, ev.override_files = _override_statements(root / "infrastructure")
    ev.statements.extend(override_stmts)
    dirs = default_vct_config_dirs(root, env) if vct_config_dirs is None else vct_config_dirs
    ev.statements.extend(_vct_config_statements(dirs))
    ev.statements.extend(_env_statements(env))
    ev.continuity = _continuity(root)
    return ev


# ─── the decision (pure) ────────────────────────────────────────────────


@dataclass(frozen=True)
class Choice:
    """An explicit per-service answer: ``--service <svc>=adopt:container:<name>``,
    ``=adopt:url:<url>`` or ``=vco[:<port>]``."""

    service: str
    kind: str                  # adopt_container | adopt_url | vco
    value: Optional[str] = None


#: Grammar DATA of the ``--service`` flag, locked by the ONE committed table
#: ``tests/fixtures/service_flag_grammar_cases.json`` (A>B>C tier C: the
#: onboarding wizard runs before the orchestrator clone exists, so the
#: launcher cannot call Python and mirrors this parser — the table, a parity
#: test on both sides and the MUST MATCH comments are the lock).
#: MUST MATCH launcher/src-tauri/src/commands/installer.rs::parse_service_choice.
SERVICE_FLAG_URL_MAX = 512
SERVICE_FLAG_PORT_MIN = 1
SERVICE_FLAG_PORT_MAX = 65535


def _port_text_ok(text: str) -> bool:
    """``vco:<port>`` port text: ASCII digits in 1..=65535 (``str.isdigit``
    alone would take Unicode digits and any length)."""
    return (text.isascii() and text.isdigit()
            and SERVICE_FLAG_PORT_MIN <= int(text) <= SERVICE_FLAG_PORT_MAX)


def parse_service_flag(flag: str) -> Choice:
    """Parse one ``<svc>=<choice>``; raise ``ValueError`` with a usable message.

    MUST MATCH launcher/src-tauri/src/commands/installer.rs::parse_service_choice
    (the wizard's mirror). Every case in
    ``tests/fixtures/service_flag_grammar_cases.json`` runs through BOTH.
    """
    service, sep, rest = (flag or "").partition("=")
    service = _current_service_name(service.strip())  # `ollama=` is an input alias
    if not sep or service not in SERVICES:
        raise ValueError(f"--service {flag!r}: expected <weaviate|local_models|code_embed>=<choice>")
    choice: Optional[Choice] = None
    if rest.startswith("adopt:container:") and rest[len("adopt:container:"):]:
        choice = Choice(service, "adopt_container", rest[len("adopt:container:"):])
    elif rest.startswith("adopt:url:"):
        url = rest[len("adopt:url:"):]
        if (len(url) > SERVICE_FLAG_URL_MAX
                or any(c.isspace() or unicodedata.category(c) == "Cc" for c in url)
                or parse_url(url) is None):
            raise ValueError(
                f"--service {flag!r}: adopt:url: needs an http(s)://host[:port] URL of at most "
                f"{SERVICE_FLAG_URL_MAX} characters, with no whitespace")
        choice = Choice(service, "adopt_url", url)
    elif rest == "vco" or (rest.startswith("vco:") and _port_text_ok(rest[4:])):
        choice = Choice(service, "vco", rest[4:] or None)
    else:
        raise ValueError(
            f"--service {flag!r}: choice must be adopt:container:<name>, adopt:url:<url> "
            "or vco[:<port>]")
    if service == "code_embed" and choice.kind != "vco":
        raise ValueError("--service code_embed: code-embed is always VCO's own (use vco[:<port>])")
    if service == "local_models" and choice.kind != "vco":
        raise ValueError("--service local_models: a foreign Ollama is never adopted (use vco[:<port>])")
    return choice


@dataclass
class ServiceInputs:
    service: str
    candidates: list[_det.Candidate] = field(default_factory=list)
    existing: Optional[_se.EndpointRow] = None
    statements: list[Statement] = field(default_factory=list)
    continuity: Optional[Statement] = None
    choice: Optional[Choice] = None
    interactive: bool = False
    on_conflict: Optional[str] = None
    has_gpu: Optional[bool] = None
    #: Host ports already spoken for (every candidate's, the other rows').
    taken_ports: frozenset[int] = frozenset()
    port_free: PortFreeFn = default_port_free
    prompt: Optional[PromptFn] = None
    containers: Sequence[_det.ContainerInfo] = ()
    now_ms: int = 0
    #: The session drift check (plan §4a.3): detection covered only the
    #: rows' own endpoints and containers, so nothing here may conclude
    #: anything about instances it did not look at (e.g. that the Weaviate a
    #: parked row waits on is gone).
    session: bool = False
    #: Full phase name. Only ``update`` converts an Ollama-era adopted
    #: local_models row; a session check leaves that legacy row untouched.
    phase: str = "install"
    #: The runtime answered the container listing (``containers`` is then
    #: complete for what was asked about, so a name absent from it is gone).
    containers_listed: bool = False
    #: v0.2.107 — what "VCO's own container" is compared against
    #: (:func:`reclassify_own`): the installer's compose project, this
    #: install's ``infrastructure/`` directory, and the data mount the
    #: installer's compose gives the service (``None`` = not readable: nothing
    #: is then reclassified).
    installer_project: str = ""
    infra_dir: Optional[Path] = None
    installer_mount: Optional[Mapping[str, str]] = None
    #: Step [2c] placed a native llama-server on this Windows/macOS host.
    #: Applied once to the final managed local_models row, after every fresh /
    #: existing / converted decision, so later updates keep native serving.
    native_runtime: bool = False


@dataclass
class Outcome:
    service: str
    row: Optional[_se.EndpointRow] = None
    how: str = ""
    lines: list[str] = field(default_factory=list)
    abort: Optional[str] = None
    chosen: Optional[_det.Candidate] = None
    migrate_code_embed: bool = False
    pending: Optional[_det.Candidate] = None
    ambiguous: list[_det.Candidate] = field(default_factory=list)
    unreachable: Optional[str] = None
    adopted_without_prompt: Optional[_det.Candidate] = None
    consumed: list[Statement] = field(default_factory=list)
    unimported: list[Statement] = field(default_factory=list)
    #: the row's NULL ``data_mount`` must REPLACE the recorded one (the
    #: recorded mount is another container's data — never VCO's copy's);
    #: otherwise ``write_rows`` keeps a recorded mount (v0.2.100 AD-4).
    clear_mount: bool = False
    #: Installer-owned container that must be stopped/removed BEFORE the
    #: native row is committed. An identity or runtime failure keeps the old
    #: container row and produces local_models_migration_incomplete.
    retire_container: Optional[str] = None
    retire_container_error: Optional[str] = None


def _free_port(start: int, inp: ServiceInputs, *, avoid: Iterable[int] = ()) -> Optional[int]:
    skip = set(inp.taken_ports) | set(avoid)
    for port in range(start, 65001):
        if port not in skip and inp.port_free(port):
            return port
    return None


def _mount_of(service: str, container: Optional[_det.ContainerInfo]) -> Optional[dict[str, str]]:
    if container is None:
        return None
    m = container.mount_at(DATA_MOUNT_TARGETS[service])
    return m.to_row() if m else None


def _enabled(inp: ServiceInputs) -> bool:
    if inp.service != "code_embed":
        return True
    if inp.has_gpu is None:
        return inp.existing.enabled if inp.existing is not None else True
    return bool(inp.has_gpu)


def _row_for(inp: ServiceInputs, c: _det.Candidate, *, source: str, confirmed: bool) -> _se.EndpointRow:
    service = inp.service
    grpc = c.grpc_port if service == "weaviate" else None
    if service == "weaviate" and grpc is None:
        grpc = _se.DEFAULT_WEAVIATE_GRPC_PORT
    verified = inp.now_ms if c.live else None
    container = c.container
    common: dict[str, Any] = dict(
        port=c.port, source=source, grpc_port=grpc, confirmed_by_user=confirmed,
        verified_at=verified, data_mount=_mount_of(service, container),
        compose_project=(container.compose_project or None) if container else None,
    )
    if service in ("code_embed", "local_models") or (container is not None and c.ownership == "installer"):
        return _se.EndpointRow(
            service=service, mode="vco_managed", host="localhost",
            container_name=_containers.canonical_name(service), enabled=_enabled(inp), **common)
    if container is not None:
        return _se.EndpointRow(service=service, mode="adopted_container", host="localhost",
                               container_name=container.name, **common)
    return _se.EndpointRow(service=service, mode="adopted_external", scheme=c.scheme,
                           host=c.host, **common)


def _managed_row(inp: ServiceInputs, port: int, *, source: str, grpc: Optional[int] = None,
                 enabled: Optional[bool] = None, confirmed: bool = False,
                 mount: Optional[Mapping[str, str]] = None) -> _se.EndpointRow:
    if inp.service == "weaviate" and grpc is None:
        grpc = _se.DEFAULT_WEAVIATE_GRPC_PORT
    return _se.EndpointRow(
        service=inp.service, mode="vco_managed", host="localhost", port=port, source=source,
        grpc_port=grpc if inp.service == "weaviate" else None,
        container_name=_containers.canonical_name(inp.service),
        enabled=_enabled(inp) if enabled is None else enabled,
        confirmed_by_user=confirmed, data_mount=dict(mount) if mount else None,
    )


def _free_managed_row(inp: ServiceInputs, *, source: str, enabled: Optional[bool] = None,
                      confirmed: bool = False, avoid: Iterable[int] = (),
                      mount: Optional[Mapping[str, str]] = None) -> Optional[_se.EndpointRow]:
    """VCO's own copy on the canonical port if free, else the next free one
    (Weaviate's gRPC port moves with it)."""
    default = _se.DEFAULT_PORTS[inp.service]
    port = _free_port(default, inp, avoid=avoid)
    if port is None:
        return None
    grpc = None
    if inp.service == "weaviate":
        grpc = _free_port(_se.DEFAULT_WEAVIATE_GRPC_PORT + (port - default), inp, avoid=[port])
        if grpc is None:
            return None
    return _managed_row(inp, port, source=source, grpc=grpc, enabled=enabled, confirmed=confirmed,
                        mount=mount)


def _source_for(inp: ServiceInputs, c: _det.Candidate, fallback: str = "install_probe") -> str:
    if c.ownership == "legacy_vco" and c.container is not None:
        return "migrated:legacy_compose"
    ep = (_norm_host(c.host), c.port)
    for stmt in inp.statements:
        if stmt.endpoint == ep:
            return f"migrated:{stmt.kind}"
    return fallback


def _account_statements(inp: ServiceInputs, out: Outcome) -> None:
    """Which statements this decision consumed (live, or became the row) and
    which lost without being verifiable."""
    live = {(_norm_host(c.host), c.port) for c in inp.candidates if c.live}
    chosen = (_norm_host(out.row.host), out.row.port) if out.row is not None else None
    for stmt in inp.statements:
        if stmt.endpoint in live or stmt.endpoint == chosen:
            out.consumed.append(stmt)
        else:
            out.unimported.append(stmt)


def _pick(cands: Sequence[_det.Candidate], inp: ServiceInputs) -> _det.Candidate:
    if inp.continuity is not None:
        for c in cands:
            if (_norm_host(c.host), c.port) == inp.continuity.endpoint:
                return c
    for c in cands:
        if _norm_host(c.host) == "localhost" and c.port == _se.DEFAULT_PORTS[inp.service]:
            return c
    for c in cands:
        if c.ownership == "installer":
            return c
    return cands[0]


def _pick_third_party(cands: Sequence[_det.Candidate], inp: ServiceInputs) -> _det.Candidate:
    order = [_se.DEFAULT_PORTS[inp.service], *_det.PROBE_PORTS[inp.service]]
    for port in order:
        for c in cands:
            if c.port == port and _norm_host(c.host) == "localhost":
                return c
    return cands[0]


def decide(inp: ServiceInputs) -> Outcome:
    """The row for one service. Pure (every probe already happened; the
    prompt and ``port_free`` are injected)."""
    if inp.choice is not None:
        out = _decide_choice(inp)
    elif inp.existing is not None:
        out = _decide_existing(inp)
    elif inp.service == "code_embed":
        out = _decide_code_embed(inp)
    else:
        out = _decide_fresh(inp)
    if (inp.service == "local_models" and inp.native_runtime and out.row is not None
            and out.row.mode == "vco_managed" and out.row.backend != "native"):
        previous = inp.existing
        retire_name = (
            out.row.container_name if out.how == "reclassified_own"
            else previous.container_name
            if previous is not None and previous.mode == "vco_managed" else None
        )
        if retire_name:
            live = next((c for c in inp.containers if c.name == retire_name), None)
            if live is not None and live.compose_project != inp.installer_project:
                out.retire_container_error = (
                    f"container '{live.name}' belongs to compose project "
                    f"'{live.compose_project or 'unknown'}', not this install's '{inp.installer_project}'"
                )
            elif live is not None and not _det._same_dir(
                    live.compose_working_dir, str(inp.infra_dir or "")):
                out.retire_container_error = (
                    f"container '{live.name}' does not belong to this install's infrastructure/ "
                    "compose working directory"
                )
            elif live is None and not inp.containers_listed:
                out.retire_container_error = (
                    f"the runtime could not confirm whether container '{retire_name}' is gone"
                )
            else:
                out.retire_container = retire_name
        if out.retire_container_error is None:
            out.row = replace(out.row, backend="native", container_name=None, compose_project=None)
    if inp.existing is None and out.row is not None:
        _account_statements(inp, out)
    return out


def _decide_fresh_local_models(inp: ServiceInputs) -> Outcome:
    """Choose VCO's local model server, never a foreign Ollama endpoint.

    A llama.cpp server positively identified as VCO's own keeps its observed
    port and store. Every other live endpoint is evidence only. An Ollama-era
    VCO container still contributes its recorded store, but not its runtime or
    container name; the update's switch-over owns that container's lifecycle.
    """
    out = Outcome(inp.service)
    own_live = [c for c in inp.candidates
                if c.live and c.compatible and c.ownership in ("installer", "legacy_vco")]
    if own_live:
        pick = _pick(own_live, inp)
        out.row = _row_for(inp, pick, source=_source_for(inp, pick),
                           confirmed=pick.ownership == "legacy_vco")
        out.chosen, out.how = pick, "vco_data" if pick.has_vco_data else "vco_container"
        if len(own_live) > 1:
            out.ambiguous = list(own_live)
        out.lines.append(f"  [local_models] {_se.describe(inp.service, out.row)} — VCO's own local model server")
        return out

    mount = next((_mount_of(inp.service, c.container) for c in inp.candidates
                  if c.ownership in ("installer", "legacy_vco")
                  and _mount_of(inp.service, c.container) is not None), None)
    row = _free_managed_row(inp, source="install_probe", mount=mount)
    if row is None:
        out.abort = "local_models: no free port for VCO's own local model server"
        return out
    out.row, out.how = row, "fresh"
    from vco_lib.local_model_server.health import RUNTIME_FOREIGN  # noqa: PLC0415

    foreign = next((c for c in inp.candidates
                    if c.live and c.probe is not None and c.probe.runtime == RUNTIME_FOREIGN), None)
    if foreign is not None:
        out.lines.append(
            f"  [local_models] foreign Ollama at {foreign.url} left alone; "
            f"VCO's own local model server will use port {row.port}")
    else:
        note = "" if row.port == _se.DEFAULT_PORTS[inp.service] else " (the canonical port is taken)"
        out.lines.append(f"  [local_models] VCO's own on port {row.port}{note}")
    return out


def _decide_fresh(inp: ServiceInputs) -> Outcome:
    if inp.service == "local_models":
        return _decide_fresh_local_models(inp)
    out = Outcome(inp.service)
    live = [c for c in inp.candidates if c.live]
    data = [c for c in live if c.compatible and c.has_vco_data]
    if data:
        pick = _pick(data, inp)
        out.row = _row_for(inp, pick, source=_source_for(inp, pick),
                           confirmed=pick.ownership == "legacy_vco")
        out.chosen, out.how = pick, "vco_data"
        if len(data) > 1:
            out.ambiguous = list(data)
        out.lines.append(f"  [{inp.service}] {_se.describe(inp.service, out.row)} — holds VCO data")
        return out
    third = [c for c in live if c.compatible]
    if third:
        # A STOPPED container that is VCO's own (or that VCO's clients last
        # used) outranks a live instance holding no VCO data: it is where the
        # user's KG / pulled models live, one `start` away. Re-routing to the
        # live one would orphan that data (and pull every model a second time).
        ours = _stopped_vco_candidates(inp)
        if ours:
            return _decide_stopped_ours(inp, out, ours, third)
        return _decide_third_party(inp, out, _pick_third_party(third, inp))
    return _decide_nothing_live(inp, out)


def _stopped_vco_candidates(inp: ServiceInputs) -> list[_det.Candidate]:
    """Stopped containers with positive evidence that they hold VCO's data:
    created by VCO (the installer's compose project, VCO's canonical name, or
    VCO's legacy compose home), or publishing the endpoint VCO's clients were
    last pointed at (continuity) or a legacy statement names. A stopped
    container is never probed, so "holds VCO data" cannot be READ from it —
    this is the evidence that stands in for it."""
    named = {st.endpoint for st in inp.statements}
    named |= {inp.continuity.endpoint} if inp.continuity is not None else set()
    pinned = {st.container_name for st in inp.statements if st.container_name}
    out: list[_det.Candidate] = []
    for c in inp.candidates:
        if c.container is None or c.container.running or not c.port:
            continue
        if (c.ownership in ("installer", "legacy_vco")
                or ("localhost", c.port) in named or c.container.name in pinned):
            out.append(c)
    return out


def _decide_stopped_ours(inp: ServiceInputs, out: Outcome, ours: Sequence[_det.Candidate],
                         live_third: Sequence[_det.Candidate]) -> Outcome:
    """VCO's own stopped container is kept (and started by name, or composed
    when it is the installer's) — never the live third-party instance. More
    than one stopped candidate with no continuity to tell them apart →
    ``service_endpoint_ambiguous``."""
    svc = inp.service
    pick = _pick(list(ours), inp)
    out.row = _row_for(inp, pick, source=_source_for(inp, pick),
                       confirmed=pick.ownership == "legacy_vco")
    out.chosen, out.how = pick, "kept_stopped_container"
    decided_by_continuity = (inp.continuity is not None
                             and (_norm_host(pick.host), pick.port) == inp.continuity.endpoint)
    if len(ours) > 1 and not decided_by_continuity:
        out.ambiguous = list(ours)
    others = ", ".join(c.url for c in live_third)
    name = pick.container.name if pick.container else "?"
    out.lines.append(
        f"  [{svc}] keeping VCO's own {name} (stopped; it holds VCO's data) — the {svc} "
        f"running at {others} holds no VCO data and is left alone")
    blocker = next((c for c in live_third
                    if c.port == pick.port and _norm_host(c.host) == "localhost"), None)
    if blocker is not None:
        out.unreachable = (f"{name} holds VCO's data but cannot start: another {svc} "
                           f"answers on its port {pick.port}")
    return out


def _decide_third_party(inp: ServiceInputs, out: Outcome, tp: _det.Candidate) -> Outcome:
    svc = inp.service
    if svc == "local_models":
        row = _free_managed_row(inp, source="install_probe", avoid=[tp.port])
        if row is None:
            out.abort = "local_models: no free port for VCO's own local model server"
            return out
        out.row, out.how = row, "vco_copy"
        out.lines.append(f"  [local_models] {tp.url} left alone; VCO's own local model server "
                         f"will use port {row.port}")
        return out
    answer = inp.on_conflict
    via_flag = answer is not None
    if answer is None and inp.interactive and inp.prompt is not None:
        answer = inp.prompt(svc, tp)
    if answer == "abort":
        out.abort = f"{svc}: stopped at the adoption choice for {tp.url}"
        return out
    if answer == "adopt":
        out.row = _row_for(inp, tp, source="user_cli", confirmed=True)
        out.chosen, out.how = tp, "third_party_adopted"
        out.lines.append(f"  [{svc}] using your {svc} at {tp.url} (confirmed"
                         f"{' by --on-conflict adopt' if via_flag else ''})")
        return out
    if answer == "alt-port":
        row = _free_managed_row(inp, source="user_cli", confirmed=True, avoid=[tp.port])
        if row is None:
            out.abort = f"{svc}: no free port for VCO's own copy"
            return out
        out.row, out.how = row, "vco_copy"
        out.lines.append(f"  [{svc}] your {svc} at {tp.url} left alone; VCO runs its own on port {row.port}")
        return out
    # Plan §4b decision policy, rule 3, as amended by owner ruling Q1: a
    # third-party Weaviate with no VCO data is NOT adopted unattended. With no
    # answer VCO starts nothing that would duplicate it and records an
    # action_required deferral naming both
    # choices — never a silent duplicate, never a silent adoption.
    # THE WAITING STATE (accepted by the orchestrator, 2026-09-24): the row is
    # `vco_managed` with `enabled=0`, parked on a FREE port (never the other
    # instance's). `enabled=0` keeps it out of every compose service list and
    # the watchdog; clients resolve to a port nothing answers on, so they fail
    # loudly instead of writing into an unconfirmed instance; and
    # `service_adoption_confirmation_required` names `adopt` / `use-vco-copy`.
    # A later run that can answer (a TTY, --on-conflict) settles it
    # (_decide_existing).
    row = _free_managed_row(inp, source="install_probe", enabled=False, avoid=[tp.port])
    if row is None:
        out.abort = f"{svc}: no free port to park VCO's own copy while it waits for your choice"
        return out
    out.row, out.how, out.pending = row, "awaiting_confirmation", tp
    out.lines.append(
        f"  [weaviate] found a Weaviate at {tp.url} without VCO data — waiting for your "
        "choice (see UPDATE_DEFERRED.md); nothing started, nothing written into it")
    return out


def _stopped_container_at(inp: ServiceInputs, port: int) -> Optional[_det.Candidate]:
    for c in inp.candidates:
        if c.container is not None and not c.container.running and c.port == port:
            return c
    return None


def _port_blocked(inp: ServiceInputs, port: int) -> bool:
    """Something answers on localhost:*port* that VCO cannot use as this service."""
    return any(
        c.port == port and _norm_host(c.host) == "localhost" and c.probe is not None
        and c.probe.answered and not (c.live and c.compatible)
        for c in inp.candidates
    )


def _decide_nothing_live(inp: ServiceInputs, out: Outcome) -> Outcome:
    """Rank 5: nothing usable answers. Keep the previously effective endpoint
    (continuity, else the highest-precedence statement); a stopped container
    publishing it is kept by name. With no evidence at all: VCO's own copy on
    the canonical port (a stopped VCO container there is reused), else the
    next free port."""
    svc = inp.service
    eff = inp.continuity or (inp.statements[0] if inp.statements else None)
    if eff is not None and _port_blocked(inp, eff.port):
        eff = None  # something unusable answers there — do not keep pointing at it
    local = eff is None or _norm_host(eff.host) == "localhost"
    target = eff.port if eff is not None else _se.DEFAULT_PORTS[svc]
    stopped = _stopped_container_at(inp, target) if local and svc != "code_embed" else None
    if stopped is not None and eff is None and stopped.ownership == "third_party":
        stopped = None  # someone else's stopped container is not ours to pick
    if stopped is None and eff is None and svc != "code_embed":
        # No statement, nothing on the canonical port: VCO's own stopped
        # container ELSEWHERE (e.g. moved) is still where its data lives —
        # never replaced by a fresh, empty copy on the canonical port.
        ours = _stopped_vco_candidates(inp)
        if ours:
            stopped = _pick(ours, inp)
            if len(ours) > 1:
                out.ambiguous, out.chosen = list(ours), stopped
    if stopped is not None:
        out.row = _row_for(inp, stopped, source=_source_for(
            inp, stopped, f"migrated:{eff.kind}" if eff else "install_probe"),
            confirmed=stopped.ownership == "legacy_vco")
        out.how = "kept_stopped_container"
    elif eff is not None and (svc == "code_embed" or (local and (
            eff.legacy_mode == "parallel" or eff.port == _se.DEFAULT_PORTS[svc]))):
        port = eff.port if local else _se.DEFAULT_PORTS[svc]
        out.row = _managed_row(inp, port, source=f"migrated:{eff.kind}", grpc=eff.grpc_port)
        out.how = "kept_previous_managed"
    elif eff is not None:
        out.row = _se.EndpointRow(
            service=svc, mode="adopted_external", scheme=eff.scheme, host=eff.host,
            port=eff.port, source=f"migrated:{eff.kind}",
            grpc_port=(eff.grpc_port or _se.DEFAULT_WEAVIATE_GRPC_PORT) if svc == "weaviate" else None,
            autostart=eff.legacy_mode != "refuse")
        out.how = "kept_previous_external"
        out.unreachable = f"{eff.value} ({eff.source}) does not answer"
    else:
        row = _free_managed_row(inp, source="install_probe")
        if row is None:
            out.abort = f"{svc}: no free port for VCO's own copy"
            return out
        out.row, out.how = row, "fresh"
        note = "" if row.port == _se.DEFAULT_PORTS[svc] else " (the canonical port is taken)"
        out.lines.append(f"  [{svc}] VCO's own on port {row.port}{note}")
        return out
    out.lines.append(f"  [{svc}] nothing answers yet; keeping {_se.describe(svc, out.row)}")
    return out


def _decide_code_embed(inp: ServiceInputs) -> Outcome:
    out = Outcome("code_embed")
    with_container = [c for c in inp.candidates if c.container is not None and c.port]
    pick = (next((c for c in with_container if c.live), None)
            or next((c for c in with_container if c.container and c.container.running), None)
            or next(iter(with_container), None))
    if pick is not None:
        out.row = _row_for(inp, pick, source=_source_for(inp, pick), confirmed=False)
        out.chosen, out.how = pick, "vco_container"
        out.migrate_code_embed = bool(out.row.enabled and pick.ownership != "installer")
        out.lines.append(f"  [code_embed] {_se.describe('code_embed', out.row)}"
                         + (" — recreated under the installer with its cache" if out.migrate_code_embed else ""))
        return out
    return _decide_nothing_live(inp, out)


#: What :func:`_container_drift` refreshes: everything for an ADOPTED row
#: (VCO follows somebody else's container), only the data identity and the
#: owning project for a ``vco_managed`` row (its ports are VCO's decision —
#: a container publishing another port is recreated onto the row's).
_DRIFT_ALL = ("port", "grpc_port", "data_mount", "compose_project")
_DRIFT_MANAGED = ("data_mount", "compose_project")


def _container_drift(inp: ServiceInputs, row: _se.EndpointRow,
                     fields: Sequence[str] = _DRIFT_ALL) -> Optional[_se.EndpointRow]:
    """The same pinned container now publishing a different port, mounting
    different data, or labelled with another compose project. v0.2.100
    (U12/U19, L1-F08): also run for ``vco_managed`` rows (with
    :data:`_DRIFT_MANAGED`), in every phase — the recorded mount is what
    ``infrastructure/.env`` projects, and a stale or missing one is how a
    recreate lands on an empty default volume."""
    c = next((x for x in inp.containers if x.name == row.container_name), None)
    if c is None:
        return None
    port = c.host_ports.get(_det.CONTAINER_PORTS[inp.service])
    grpc = c.host_ports.get(_det.WEAVIATE_CONTAINER_GRPC_PORT) if inp.service == "weaviate" else None
    changes: dict[str, Any] = {}
    if "port" in fields and port and port != row.port:
        changes["port"] = port
    if "grpc_port" in fields and grpc and grpc != row.grpc_port:
        changes["grpc_port"] = grpc
    mount = _mount_of(inp.service, c)
    if mount and mount != (dict(row.data_mount) if row.data_mount else None):
        changes["data_mount"] = mount
    if (c.compose_project or None) != row.compose_project and c.compose_project:
        changes["compose_project"] = c.compose_project
    if not changes:
        return None
    return replace(row, source="live_reconcile", **changes)


def reclassify_own(inp: ServiceInputs, row: _se.EndpointRow) -> Optional[_se.EndpointRow]:
    """The ``vco_managed`` row for an ``adopted_container`` row whose
    container is in fact VCO's OWN (v0.2.107, audit A-004), else ``None``.

    VCO's own = created by THIS install's compose (project and working
    directory, under VCO's container name —
    :func:`vco_lib.service_detection.is_own_compose_container`) AND mounting
    the data the installer's compose mounts. A container recorded as adopted
    before VCO compared ownership (every install older than v0.2.105 whose
    Weaviate VCO itself created) stayed "adopted" for ever and never received
    the pinned image or the memory limit. Everything else — another compose
    project, another clone's ``infrastructure/``, a data mount the installer's
    compose would not give it (a recreate would land on an EMPTY default
    volume), or a mount that cannot be compared — stays foreign: never
    recreated."""
    if row.mode != "adopted_container" or inp.service == "code_embed":
        return None
    c = next((x for x in inp.containers if x.name == row.container_name), None)
    if c is None or inp.installer_mount is None or inp.infra_dir is None:
        return None
    if not _det.is_own_compose_container(c, inp.service, inp.installer_project, inp.infra_dir):
        return None
    from vco_lib import data_identity as _di  # noqa: PLC0415

    live = _mount_of(inp.service, c)
    key = _di.mount_key(live) if live else None
    if key is None or key != _di.mount_key(dict(inp.installer_mount)):
        return None
    port = c.host_ports.get(_det.CONTAINER_PORTS[inp.service]) or row.port
    grpc = row.grpc_port
    if inp.service == "weaviate":
        grpc = c.host_ports.get(_det.WEAVIATE_CONTAINER_GRPC_PORT) or row.grpc_port
    return replace(row, mode="vco_managed", host="localhost", port=port, grpc_port=grpc,
                   container_name=_containers.canonical_name(inp.service), enabled=True,
                   data_mount=live, compose_project=c.compose_project or None,
                   source="live_reconcile")


def _convert_adopted_local_models(inp: ServiceInputs, out: Outcome) -> Outcome:
    """Convert an Ollama-era adopted row during update, never its daemon.

    The store is the one continuity fact carried forward. A native endpoint
    has no recorded mount, so it receives the same default store bind the
    provisioner reads; no path is created or written here.
    """
    row = inp.existing
    assert row is not None and inp.service == "local_models"
    mount = dict(row.data_mount) if row.data_mount is not None else None
    if mount is None:
        from vco_lib.local_model_server.provision import default_ollama_store  # noqa: PLC0415

        mount = {"kind": "bind", "source": str(default_ollama_store()),
                 "destination": DATA_MOUNT_TARGETS["local_models"]}
    converted = _free_managed_row(inp, source="live_reconcile", enabled=row.enabled, mount=mount)
    if converted is None:
        out.abort = "local_models: no free port for VCO's own local model server"
        return out
    old = row.container_name or _se.render_url("local_models", row)
    out.row, out.how = converted, "converted_adopted_ollama"
    out.lines.append(
        f"  [local_models] Ollama-era endpoint {old} left alone; VCO's own local model server "
        f"will use port {converted.port}; its model store is preserved")
    return out


def _decide_existing(inp: ServiceInputs) -> Outcome:
    svc = inp.service
    row = inp.existing
    assert row is not None
    out = Outcome(svc, row=row, how="existing")
    if svc == "local_models" and inp.phase == "update" and row.mode != "vco_managed":
        return _convert_adopted_local_models(inp, out)
    live_at_row = next((c for c in inp.candidates if c.live and c.port == row.port
                        and _norm_host(c.host) == _norm_host(row.host)), None)
    if row.backend == "native":
        # A native managed endpoint is not container evidence: preserve it
        # verbatim and never reclassify, migrate or start a stale container.
        if live_at_row is None:
            out.unreachable = f"{_se.render_url(svc, row)} does not answer"
        return out
    # A full run only: the session check never changes what VCO may do to a
    # container (a managed one is composed and re-created by the hooks).
    own = reclassify_own(inp, row) if not inp.session else None
    if own is not None:
        out.row, out.how = own, "reclassified_own"
        out.lines.append(
            f"  [{svc}] {row.container_name} is VCO's own container (this install's compose "
            "created it, on the installer's data mount) — recorded as VCO-managed")
    elif row.mode == "adopted_container":
        present = any(x.name == row.container_name for x in inp.containers)
        if not present and (inp.containers_listed or inp.containers):
            out.unreachable = f"your container {row.container_name} no longer exists"
        drifted = _container_drift(inp, row) if present else None
        if drifted is not None:
            out.row, out.how = drifted, "live_reconcile"
            out.lines.append(f"  [{svc}] {row.container_name} moved → {_se.describe(svc, drifted)}")
    elif row.mode == "adopted_external":
        if live_at_row is None:
            out.unreachable = f"{_se.render_url(svc, row)} does not answer"
    elif svc == "weaviate" and not row.enabled and inp.session:
        pass  # the waiting state is settled by a full run (install/update), never here
    elif svc == "weaviate" and not row.enabled:
        third = [c for c in inp.candidates if c.live and c.compatible and not c.has_vco_data]
        if third and (inp.on_conflict is not None or (inp.interactive and inp.prompt is not None)):
            # A later run that CAN answer (a TTY, or --on-conflict) settles it.
            return _decide_third_party(inp, Outcome(svc), _pick_third_party(third, inp))
        if third:
            out.pending, out.how = _pick_third_party(third, inp), "awaiting_confirmation"
        else:
            out.row, out.how = replace(row, enabled=True, source="live_reconcile"), "pending_cleared"
            out.lines.append("  [weaviate] the other Weaviate is gone — VCO runs its own")
    else:
        c = next((x for x in inp.candidates if x.container is not None and x.port == row.port
                  and x.container.running), None)
        foreign = _foreign_at_managed_port(inp, row) if svc != "code_embed" else None
        if svc != "code_embed" and c is not None and c.ownership == "legacy_vco":
            out.row = _row_for(inp, c, source="migrated:legacy_compose", confirmed=True)
            out.how = "legacy_container_adopted"
        elif foreign is not None:
            return _decide_foreign_at_managed_port(inp, row, foreign)
        else:
            # VCO's own container: its data mount and owning project are
            # refreshed from what the runtime shows (every phase, every
            # service). The row KEEPS the data identity after the container
            # is gone (plan §4c.1): nothing observed is never "no data".
            drifted = _container_drift(inp, row, _DRIFT_MANAGED)
            if drifted is not None:
                out.row, out.how = drifted, "live_reconcile"
        if svc == "code_embed":
            cur = out.row if out.row is not None else row
            if inp.has_gpu is not None and cur.enabled != bool(inp.has_gpu):
                cur = replace(cur, enabled=bool(inp.has_gpu))
            # Eligibility does not depend on the container RUNNING: a stopped
            # code-embed container another compose project owns still holds
            # the name VCO's compose would create — `compose up` would fail on
            # the name conflict. It is migrated exactly like on the import run
            # (_decide_code_embed; migrate_managed_service handles a stopped one).
            owner = c or next((x for x in inp.candidates if x.container is not None
                               and x.container.name == row.container_name), None)
            if owner is not None:
                out.migrate_code_embed = bool(cur.enabled and owner.ownership != "installer")
            out.row = cur
    final = out.row if out.row is not None else row
    if final.verified_at is None and live_at_row is not None and final.port == row.port:
        final = replace(final, verified_at=inp.now_ms)
    out.row = final
    return out


def _foreign_at_managed_port(inp: ServiceInputs, row: _se.EndpointRow) -> Optional[_det.Candidate]:
    """The instance answering on a ``vco_managed`` row's port when it is
    POSITIVELY not VCO's container: a running container of another compose
    project, or an answer with no container while the row's own container is
    known to be stopped. An instance holding VCO data is not "foreign" (it is
    where the data is). With no runtime, nothing is known — ``None``."""
    mine = next((x for x in inp.containers if x.name == row.container_name), None)
    for c in inp.candidates:
        if not (c.live and c.port == row.port and _norm_host(c.host) == _norm_host(row.host)):
            continue
        if c.has_vco_data and inp.service != "local_models":
            return None
        if c.container is not None:
            if (c.container.running and c.container.name != row.container_name
                    and c.ownership == "third_party"):
                return c
        elif (mine is not None and not mine.running) or (
                inp.service == "local_models" and mine is None and inp.containers_listed):
            return c
    return None


def _decide_foreign_at_managed_port(inp: ServiceInputs, row: _se.EndpointRow,
                                    tp: _det.Candidate) -> Outcome:
    """Another instance (holding no VCO data) answers where VCO's own
    ``vco_managed`` service should: VCO's clients would write into it without
    the owner-ruling-Q1 consent. Never stamped verified.

    * Weaviate: the Q1 waiting state — the row is PARKED (``enabled=0``, on a
      free port, keeping its container name and data mount, so VCO's own
      copy resumes on its data) and ``service_adoption_confirmation_required``
      names both choices; ``service_endpoint_unreachable`` says VCO's own is
      not what answers.
    * local models: VCO's own server moves to a free port with its recorded
      store; the foreign Ollama keeps its port and is never adopted, stopped
      or written to."""
    svc = inp.service
    out = Outcome(svc, row=row, how="existing")
    what = (f"{tp.url} is answered by another {svc}"
            + (f" (container {tp.container.name})" if tp.container else "")
            + f", not by VCO's own {row.container_name or svc}")
    if svc == "weaviate":
        port = _free_port(_se.DEFAULT_PORTS[svc], inp, avoid=[tp.port, row.port])
        grpc = (_free_port(_se.DEFAULT_WEAVIATE_GRPC_PORT + (port - _se.DEFAULT_PORTS[svc]), inp,
                           avoid=[port, tp.port, row.port]) if port is not None else None)
        if port is None or grpc is None:
            out.abort = f"{svc}: no free port to park VCO's own copy while it waits for your choice"
            return out
        out.row = replace(row, port=port, grpc_port=grpc, enabled=False, source="live_reconcile",
                          verified_at=None)
        out.how, out.pending, out.unreachable = "awaiting_confirmation", tp, what
        out.lines.append(f"  [weaviate] {what} — VCO's own is parked on :{port} (disabled) until "
                         "you choose; nothing is written into the other one")
        return out
    moved = _free_managed_row(inp, source="live_reconcile", enabled=row.enabled,
                              avoid=[tp.port, row.port], mount=row.data_mount)
    if moved is None:
        out.abort = "local_models: no free port for VCO's own local model server"
        return out
    out.row, out.how = moved, "foreign_ollama_left_alone"
    out.lines.append(f"  [local_models] {what}; the foreign Ollama is left alone and VCO's own "
                     f"local model server will use port {moved.port}")
    return out


def _find_choice_candidate(inp: ServiceInputs) -> Optional[_det.Candidate]:
    ch = inp.choice
    assert ch is not None
    if ch.kind == "adopt_container":
        return next((c for c in inp.candidates
                     if c.container is not None and c.container.name == ch.value), None)
    parsed = parse_url(ch.value or "")
    if parsed is None:
        return None
    _scheme, host, port = parsed
    return next((c for c in inp.candidates
                 if c.port == port and _norm_host(c.host) == _norm_host(host)), None)


def _recorded_mount_is_the_containers(inp: ServiceInputs,
                                      row: _se.EndpointRow) -> Optional[bool]:
    """Was ``row.data_mount`` OBSERVED on the adopted container? ``True`` its
    live mount is exactly the recorded one; ``False`` the container is there
    and mounts something else or nothing (the recorded mount is VCO's, kept by
    :func:`vco_lib.service_endpoints.keep_recorded_mount`); ``None`` the
    container is not in the listing (gone, or not looked at) — nothing proves
    whose data the mount is, so the caller keeps the conservative clear."""
    live = next((c for c in inp.containers if c.name == row.container_name), None)
    if live is None:
        return None
    return _mount_of(inp.service, live) == dict(row.data_mount or {})


def _decide_choice(inp: ServiceInputs) -> Outcome:
    svc = inp.service
    ch = inp.choice
    assert ch is not None
    out = Outcome(svc, how="explicit")
    if ch.kind == "vco":
        # VCO's copy keeps VCO's recorded data mount (v0.2.100 AD-4): a
        # vco_managed row's own, or the one an adopted row still carries from
        # when VCO ran it. An adopted CONTAINER's OWN mount is that container's
        # data — never given to VCO's copy (two services on one data
        # directory), so only THAT is cleared (W2R-11: adopting a container
        # with no data mount kept VCO's old bind on the row; clearing every
        # adopted row's mount threw VCO's bind away on the way back).
        existing = inp.existing
        theirs = (existing is not None and existing.mode == "adopted_container"
                  and existing.data_mount is not None
                  and _recorded_mount_is_the_containers(inp, existing) is not False)
        mount = existing.data_mount if existing is not None and not theirs else None
        out.clear_mount = theirs
        if ch.value:
            port = int(ch.value)
            if port in inp.taken_ports or not inp.port_free(port):
                if not (inp.existing and inp.existing.mode == "vco_managed" and inp.existing.port == port):
                    out.abort = f"{svc}: port {port} is taken"
                    return out
            grpc = None
            if svc == "weaviate":
                grpc = _free_port(_se.DEFAULT_WEAVIATE_GRPC_PORT + (port - _se.DEFAULT_PORTS[svc]),
                                  inp, avoid=[port])
            out.row = _managed_row(inp, port, source="user_cli", grpc=grpc, confirmed=True,
                                   mount=mount)
        else:
            row = _free_managed_row(inp, source="user_cli", confirmed=True, mount=mount)
            if row is None:
                out.abort = f"{svc}: no free port for VCO's own copy"
                return out
            out.row = row
        out.lines.append(f"  [{svc}] {_se.describe(svc, out.row)} (your choice)")
        return out
    if svc == "local_models":
        out.abort = "local_models cannot be adopted; VCO runs its own local model server (use vco[:<port>])"
        return out
    cand = _find_choice_candidate(inp)
    if cand is None or not cand.live:
        out.abort = f"{svc}: {ch.value} is not running / not answering as {svc}"
        return out
    if not cand.compatible:
        out.abort = f"{svc}: {ch.value} cannot be used — {cand.reason}"
        return out
    out.row = _row_for(inp, cand, source="user_cli", confirmed=True)
    out.chosen = cand
    out.lines.append(f"  [{svc}] {_se.describe(svc, out.row)} (your choice)")
    return out


# ─── drift (adopted containers lacking VCO's behaviour-critical env) ────


def compose_reclaim_env(compose_text: str) -> dict[str, str]:
    """The Weaviate reclaim env values a compose file sets (a flat regex scan
    — the keys are unique across services; no YAML dependency on the install
    path). The ONE home: install.py's reclaim-drift gate calls this too."""
    found: dict[str, str] = {}
    for key in _WEAVIATE_DRIFT_KEYS:
        m = re.search(rf'^\s*{re.escape(key)}\s*:\s*["\']?([^"\'\n#]+?)["\']?\s*(?:#.*)?$',
                      compose_text, re.MULTILINE)
        if m:
            found[key] = m.group(1).strip()
    return found


def _compose_env_values(orchestrator_root: Path) -> dict[str, str]:
    try:
        text = (Path(orchestrator_root) / "infrastructure" / "docker-compose.yml").read_text(encoding="utf-8")
    except OSError:
        return {}
    return compose_reclaim_env(text)


#: The pseudo-key :func:`config_drift` reports an older image under (beside the
#: env keys, so it also enters the entry's ``drift_keys`` dismissal identity).
IMAGE_DRIFT_KEY = "image"
#: Why an older image matters, per service (rendered after the drift line).
_IMAGE_DRIFT_WHY: Mapping[str, str] = {
    "local_models": "the newer summary models need it",
}
#: Registry prefixes that name Docker Hub (a ref without one means the same).
_DOCKER_HUB_PREFIXES: tuple[str, ...] = ("docker.io/", "index.docker.io/", "registry-1.docker.io/")


def _image_repo_and_tag(ref: str) -> tuple[str, Optional[str]]:
    """``(normalized repository, tag or None)`` of an image reference: the
    digest dropped, Docker Hub's registry prefix and ``library/`` namespace
    removed, lower-cased — so ``docker.io/ollama/ollama:0.40.5`` and
    ``ollama/ollama:0.40.5`` are the same reference."""
    ref = ref.strip().split("@", 1)[0]
    slash = ref.rfind("/")
    colon = ref.rfind(":")
    tag: Optional[str] = None
    if colon > slash:
        ref, tag = ref[:colon], ref[colon + 1:] or None
    repo = ref.lower()
    for prefix in _DOCKER_HUB_PREFIXES:
        if repo.startswith(prefix):
            repo = repo[len(prefix):]
            break
    if repo.startswith("library/"):
        repo = repo[len("library/"):]
    return repo, tag


def _tag_version(tag: Optional[str]) -> Optional[tuple[int, ...]]:
    """The dotted numeric version a tag starts with (``0.40.5-rocm`` →
    ``(0, 40, 5)``; a leading ``v`` is allowed), or ``None`` for a tag that
    carries none (``latest``, ``rocm``, no tag at all)."""
    if not tag:
        return None
    m = re.match(r"v?(\d+(?:\.\d+)*)(?:[-+].*)?$", tag)
    return tuple(int(p) for p in m.group(1).split(".")) if m else None


def image_drift(live: str, pinned: Optional[str]) -> Optional[tuple[str, str]]:
    """``(live ref, pinned version)`` when *live* is provably OLDER than the
    image VCO's compose pins, else ``None``.

    Positive evidence only: a different repository (the user's own build or
    mirror), a tag with no version (``latest``, a digest-only reference) or a
    NEWER live version is never reported — a hand-over would then downgrade or
    replace something VCO cannot judge. Only the version is compared, so the
    hardware variant (``-rocm``) and a ``docker.io/`` prefix never read as
    drift."""
    if not live or not pinned:
        return None
    live_repo, live_tag = _image_repo_and_tag(live)
    pin_repo, pin_tag = _image_repo_and_tag(pinned)
    if live_repo != pin_repo:
        return None
    live_v, pin_v = _tag_version(live_tag), _tag_version(pin_tag)
    if live_v is None or pin_v is None or live_v >= pin_v:
        return None
    return live, ".".join(str(p) for p in pin_v)


def config_drift(service: str, container: _det.ContainerInfo,
                 orchestrator_root: Path) -> dict[str, tuple[Optional[str], str]]:
    """``key → (live, wanted)`` for every behaviour-critical key *container*
    (an adopted one) does not carry at VCO's value — and, under
    :data:`IMAGE_DRIFT_KEY`, ``(live image, pinned version)`` when it runs an
    image older than the one VCO's compose pins (:func:`image_drift`)."""
    wanted = _compose_env_values(orchestrator_root) if service == "weaviate" else (
        dict(_OLLAMA_CANONICAL_ENV) if service == "local_models" else {})
    drift: dict[str, tuple[Optional[str], str]] = {}
    image = image_drift(container.image,
                        _service_adoption.pinned_image(service, orchestrator_root))
    if image is not None:
        drift[IMAGE_DRIFT_KEY] = image
    drift.update((k, (container.env.get(k), v)) for k, v in sorted(wanted.items())
                 if container.env.get(k) != v)
    return drift


def describe_drift(service: str, drift: Mapping[str, tuple[Optional[str], str]]) -> str:
    """One human line's worth of *drift* (the entry's ``Detected`` detail)."""
    parts = []
    for key, (live, want) in drift.items():
        if key == IMAGE_DRIFT_KEY:
            why = _IMAGE_DRIFT_WHY.get(service)
            parts.append(f"image {live}, VCO pins {want}" + (f" — {why}" if why else ""))
        else:
            parts.append(f"{key}={live!r} (VCO sets {want!r})")
    return ", ".join(parts)


# ─── registry bootstrap ─────────────────────────────────────────────────


def registry_available(db_path: Optional[Path] = None) -> bool:
    try:
        conn = _se._open_rw(_se._resolve_db_path(db_path))
    except _se.ServiceRegistryUnavailable:
        return False
    try:
        # A pre-055 table exists but cannot serve the current reader/writer.
        conn.execute("SELECT backend FROM service_endpoints LIMIT 0")
    except sqlite3.Error:
        conn.close()
        return False
    conn.close()
    return True


def _bridge_stale_dist_hub_migrations(db_path: Optional[Path]) -> None:
    """Apply shipped migrations after a v0.2.110 dist hub stopped at 053.

    Step 5b runs before the new hub binary exists. Accept only the previous
    tag's 053 state and the 054 crash-resume state; older schemas defer rather
    than taking an unreviewed multi-release migration path. SQL comes only
    from the shipped migration files, never a Python DDL mirror.
    """
    conn = sqlite3.connect(str(_se._resolve_db_path(db_path)), isolation_level=None)
    try:
        versions = {
            int(row[0]) for row in conn.execute("SELECT version FROM _schema_migrations")
        }
        current = max(versions, default=0)
        if current >= 55:
            return
        if current not in (53, 54):
            raise sqlite3.OperationalError(
                f"launcher.db schema {current} is outside the stale-hub bridge; "
                "supported inputs are 053 and 054"
            )
        migrations_dir = (
            Path(__file__).resolve().parent.parent
            / "launcher/src-tauri/vct-launcher-core/src/db/migrations"
        )
        for migration in sorted(migrations_dir.glob("[0-9][0-9][0-9]_*.sql")):
            version = int(migration.name.split("_", 1)[0])
            if version <= current:
                continue
            sql = migration.read_text(encoding="utf-8")
            self_transactional = (
                re.search(r"(?m)^BEGIN;$", sql) is not None
                and re.search(r"(?m)^COMMIT;$", sql) is not None
            )
            if not self_transactional:
                # Match migrations.rs::apply_one: SQL + version row commit or
                # roll back together. executescript starts this transaction;
                # the shipped plain SQL leaves it open for the record below.
                conn.executescript("BEGIN IMMEDIATE;\n" + sql)
            else:
                # The SQL owns BEGIN/COMMIT and its foreign-key pragmas. Its
                # version row is separately convergent, as in the Rust runner.
                conn.executescript(sql)
            conn.execute(
                "INSERT INTO _schema_migrations (version, description, applied_at) "
                "VALUES (?, ?, ?)",
                (version, migration.stem, _now_ms()),
            )
            if not self_transactional:
                conn.execute("COMMIT")
    finally:
        conn.close()


def ensure_registry(orchestrator_root: Path, *, run: Optional[RunFn] = None,
                    db_path: Optional[Path] = None) -> tuple[bool, str]:
    """``vct-hub --ensure-db`` (the one schema owner creates + migrates
    launcher.db), then confirm the table is there. ``(ok, why-not)``."""
    from vco_lib.hub_ensure import find_hub_binary  # noqa: PLC0415

    binary = find_hub_binary(repo_root=Path(orchestrator_root))
    if binary is None:
        return False, "no vct-hub binary found (launcher/dist/<arch>/, $VCT_HUB_BIN, ~/.vct/bin)"
    try:
        proc = (run or subprocess.run)([str(binary), "--ensure-db"], capture_output=True,
                                       **_text_kwargs(), timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"`{binary} --ensure-db` could not run: {exc}"
    if proc.returncode != 0:
        tail = ((proc.stderr or "") + (proc.stdout or "")).strip()[-300:]
        return False, f"`{binary} --ensure-db` exited {proc.returncode} (a hub binary older than v0.2.97?): {tail}"
    try:
        _bridge_stale_dist_hub_migrations(db_path)
    except (OSError, sqlite3.Error) as exc:
        return False, f"launcher.db stale-hub migration bridge failed: {exc}"
    if not registry_available(db_path):
        return False, (f"`{binary} --ensure-db` succeeded but {_se._resolve_db_path(db_path)} has no "
                       "current service_endpoints schema (migration 055 is required)")
    return True, ""


# ─── the reconcile ──────────────────────────────────────────────────────


@dataclass
class ReconcileResult:
    rows: dict[str, _se.EndpointRow] = field(default_factory=dict)
    outcomes: dict[str, Outcome] = field(default_factory=dict)
    entries: list[DeferralEntry] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)
    registry_ok: bool = True
    #: rows could not be written: they are this run's in-memory pins.
    pinned: bool = False
    abort: Optional[str] = None
    imported: bool = False
    written: list[str] = field(default_factory=list)
    apply_report: Optional[_se.ApplyChangeReport] = None
    detection: Optional[_det.Detection] = None
    #: v0.2.107: what the protected move did per service
    #: (:class:`vco_lib.container_upgrade.MoveOutcome`), and the in-place
    #: limit on a foreign Weaviate (:class:`vco_lib.weaviate_memory.ForeignLimit`).
    moves: dict[str, Any] = field(default_factory=dict)
    foreign_limit: Any = None

    @property
    def weaviate_pending(self) -> bool:
        o = self.outcomes.get("weaviate")
        return bool(o is not None and o.pending is not None)

    @property
    def migrate_code_embed(self) -> bool:
        o = self.outcomes.get("code_embed")
        return bool(o is not None and o.migrate_code_embed)

    def disposition(self, service: str) -> str:
        """What step 5's compose run does with *service*: ``recreate`` (VCO's
        own container, running under the installer's project — re-applied
        from the current compose config, the v0.2.61 behaviour), ``start``
        (VCO's own, nothing answering), or ``skip`` (adopted, disabled,
        awaiting a choice, being migrated, answered by something VCO
        cannot see as its own container, or a Weaviate whose protected move
        to the pinned image was not made — ``container_upgrade``)."""
        row = self.rows.get(service)
        o = self.outcomes.get(service)
        if (row is None or row.mode != "vco_managed" or row.backend == "native"
                or not row.enabled or o is None):
            return "skip"
        if o.migrate_code_embed:
            return "skip"
        move = self.moves.get(service)
        if move is not None and move.blocks_recreate:
            # v0.2.107: the protected move was held back, refused or rolled
            # back — a plain recreate would make that very move, unprotected.
            return "skip"
        cands = self.detection.for_service(service) if self.detection is not None else []
        at_port = [c for c in cands if c.port == row.port and _norm_host(c.host) == "localhost"]
        if any(c.live and c.container is not None and c.ownership == "installer" for c in at_port):
            return "recreate"
        if any(c.probe is not None and c.probe.answered for c in at_port):
            return "skip"
        return "start"


def _settle_native_retirement(result: ReconcileResult, existing: Mapping[str, _se.EndpointRow],
                              runtime: Optional[str], installer_project: str,
                              infra_dir: Path, run: Optional[RunFn]) -> None:
    """Retire the old installer container before native commit, or keep its row."""
    out = result.outcomes.get("local_models")
    if out is None or (out.retire_container is None and out.retire_container_error is None):
        return
    old = existing.get("local_models")

    def fail(why: str) -> None:
        if old is not None:
            out.row = old
            result.rows["local_models"] = old
        out.how = "native_retirement_refused"
        out.retire_container = None
        out.retire_container_error = None
        result.entries.append(_native_retirement_entry(why))
        result.lines.append(f"  [local_models] native activation refused: {why}; the container row is kept")

    if out.retire_container_error is not None:
        fail(out.retire_container_error)
        return
    name = out.retire_container
    assert name is not None
    container = result.detection.container_named(name) if result.detection is not None else None
    if container is None and result.detection is not None and result.detection.listed:
        result.lines.append(f"  [local_models] installer-owned container {name} is already retired")
        out.retire_container = None
        return
    if runtime is None:
        fail(f"no container runtime is available to retire '{name}'")
        return
    if (container is None or container.compose_project != installer_project
            or not _det._same_dir(container.compose_working_dir, str(infra_dir))):
        fail(f"container '{name}' could not be identity-checked under this install's compose project "
             "and infrastructure/ working directory")
        return
    for verb, timeout in (("stop", 120), ("rm", 60)):
        try:
            proc = (run or subprocess.run)([runtime, verb, name], capture_output=True,
                                           **_text_kwargs(), timeout=timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            fail(f"`{runtime} {verb} {name}` failed: {exc}")
            return
        if proc.returncode != 0:
            detail = ((proc.stderr or "") + (proc.stdout or "")).strip()[-300:]
            fail(f"`{runtime} {verb} {name}` exited {proc.returncode}: {detail}")
            return
    result.lines.append(f"  [local_models] retired installer-owned container {name} before native activation")
    out.retire_container = None


#: The prompt's "no answer" — Ctrl-C, or stdin closed mid-question. It is NOT
#: consent: :func:`_decide_third_party` treats it as the unattended case
#: (owner ruling Q1 — a Weaviate is parked, nothing started or written,
#: ``service_adoption_confirmation_required``; local models never reach an
#: adoption prompt).
UNDECIDED = ""


def _interactive_prompt(service: str, cand: _det.Candidate) -> str:
    """The §4b offer, on a TTY. Default (an explicit Enter): use it. An
    interrupted question (Ctrl-C / EOF) is :data:`UNDECIDED`, never "adopt"."""
    print()
    print(f"  Found a {service} at {cand.url} that VCO did not start"
          + (f" (container {cand.container.name})" if cand.container else "") + ".")
    if service == "weaviate":
        print("  Using it means VCO adds its own (project-prefixed) collections to it.")
    print(f"    [1] Use it (recommended)\n    [2] Run VCO's own {service} on a free port\n    [3] Abort")
    try:
        ans = input(f"  Choice for {service} [1/2/3, default 1]: ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        print(f"  (no answer for {service} — handled as an unattended run; "
              "see UPDATE_DEFERRED.md)")
        return UNDECIDED
    return {"2": "alt-port", "3": "abort"}.get(ans, "adopt")


def reconcile(
    *,
    phase: str,
    orchestrator_root: Path,
    runtime: Optional[str],
    db_path: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    has_gpu: Optional[bool] = None,
    interactive: bool = False,
    on_conflict: Optional[str] = None,
    choices: Sequence[Choice] = (),
    ensure_db: Optional[Callable[[], tuple[bool, str]]] = None,
    run: Optional[RunFn] = None,
    fetch: Optional[_det.FetchFn] = None,
    tcp_open: Optional[_det.TcpFn] = None,
    port_free: Optional[PortFreeFn] = None,
    prompt: Optional[PromptFn] = None,
    now_ms: Optional[int] = None,
    services_toml_path: Optional[Path] = None,
    vct_config_dirs: Optional[Sequence[Path]] = None,
    installer_project: Optional[str] = None,
    apply_kwargs: Optional[Mapping[str, Any]] = None,
    protect_moves: Optional[bool] = None,
    mover: Optional[Callable[..., Any]] = None,
    limiter: Optional[Callable[..., Any]] = None,
    installer_mounts: Optional[Mapping[str, Optional[Mapping[str, str]]]] = None,
    retire_for_native: bool = False,
) -> ReconcileResult:
    """Decide, write and follow up the three rows. ``phase``: ``install`` /
    ``update`` (legacy import when rows are missing; prompts allowed when
    ``interactive``) or ``session`` (existing rows only: live drift, no
    import, no prompt).

    v0.2.107: a full run also (a) records a container that is VCO's own as
    ``vco_managed`` (:func:`reclassify_own`), (b) moves VCO's own Weaviate
    onto the pinned image under :mod:`vco_lib.container_upgrade`'s protection
    BEFORE step 5 composes anything (*protect_moves*; default: every phase
    but ``session``), and (c) applies the memory limit in place to a Weaviate
    container VCO did not create. *mover* / *limiter* / *installer_mounts*
    are the test seams for those three."""
    root = Path(orchestrator_root)
    env = os.environ if env is None else env
    now = _now_ms() if now_ms is None else now_ms
    result = ReconcileResult()
    by_service = {c.service: c for c in choices}

    if ensure_db is not None:
        ok, why = ensure_db()
        if not ok:
            result.entries.append(_registry_unavailable_entry(why))
            result.lines.append(f"  ! service registry: {why}")
            # A table an earlier (current) hub created is still writable.
            result.registry_ok = registry_available(db_path)
    existing = _se.load_rows(db_path) if result.registry_ok else {}
    importing = phase != "session" and any(s not in existing for s in SERVICES)
    legacy = LegacyEvidence()
    if phase != "session":
        legacy = gather_legacy(orchestrator_root=root, db_path=db_path, env=env,
                               services_toml_path=services_toml_path,
                               vct_config_dirs=vct_config_dirs)
    if phase == "session" and not existing:
        result.lines.append("  no service_endpoints rows yet — `python install.py --update` writes them")
        return result

    if installer_project is None:
        installer_project = _containers.own_compose_project(root)
    extra: list[_det.Endpoint] = []
    for stmt in [*legacy.statements, *legacy.continuity.values()]:
        extra.append(_det.Endpoint(stmt.service, stmt.host, stmt.port, stmt.scheme,
                                   stmt.grpc_port, origin=stmt.source))
    for row in existing.values():
        extra.append(_det.Endpoint(row.service, row.host, row.port, row.scheme, row.grpc_port,
                                   origin="row"))
    if phase == "session":
        detection = _session_detection(existing, runtime=runtime,
                                       installer_project=installer_project, extra=extra,
                                       run=run, fetch=fetch, tcp_open=tcp_open)
    else:
        detection = _det.detect(runtime=runtime, installer_project=installer_project,
                                extra_endpoints=extra, run=run, fetch=fetch, tcp_open=tcp_open)
    result.detection = detection
    if getattr(detection, "refused", None):
        # Review A1: no candidate is offered while the declarations are
        # unreadable — say so in the run's output, never silently.
        result.lines.append(f"  ! service detection offered nothing: {detection.refused}")

    infra_dir = root / "infrastructure"
    if installer_mounts is None:
        installer_mounts = installer_data_mounts(root) if phase != "session" else {}
    taken = {c.port for s in SERVICES for c in detection.for_service(s) if c.port}
    taken |= {port for c in detection.containers for port in c.host_ports.values()}
    # v0.2.102 W5-A (M3): a declared project's ports are never VCO's to take.
    taken |= set(getattr(detection, "reserved_ports", ()) or ())
    from vco_lib.local_model_server.native import placed_native_exe  # noqa: PLC0415

    # Only install.py may perform the destructive container-to-native switch.
    # The reconcile CLI keeps its read/reconcile-only container contract.
    native_runtime = retire_for_native and phase != "session" and placed_native_exe(root) is not None
    for service in SERVICES:
        others = {r.port for s, r in result.rows.items() if s != service}
        others |= {r.grpc_port for r in result.rows.values() if r.grpc_port}
        inp = ServiceInputs(
            service=service, candidates=detection.for_service(service),
            existing=existing.get(service),
            statements=legacy.for_service(service) if service not in existing else [],
            continuity=legacy.continuity.get(service) if service not in existing else None,
            choice=by_service.get(service), interactive=interactive and phase != "session",
            on_conflict=on_conflict if phase != "session" else None, has_gpu=has_gpu,
            taken_ports=frozenset((taken | others) - (
                {existing[service].port}
                if service in existing
                and not (service == "local_models" and existing[service].mode != "vco_managed")
                else set()
            )),
            port_free=port_free or default_port_free,
            prompt=prompt or (_interactive_prompt if interactive else None),
            containers=detection.containers, now_ms=now, session=phase == "session",
            containers_listed=detection.listed,
            phase=phase,
            installer_project=installer_project, infra_dir=infra_dir,
            installer_mount=installer_mounts.get(service), native_runtime=native_runtime,
        )
        out = decide(inp)
        result.outcomes[service] = out
        result.lines.extend(out.lines)
        if out.abort:
            result.abort = out.abort
            return result
        if out.row is not None:
            result.rows[service] = out.row

    result.imported = importing and (legacy_has_anything(legacy) or bool(legacy.continuity))
    _settle_native_retirement(result, existing, runtime, installer_project, infra_dir, run)
    if result.registry_ok:
        try:
            # Session phase: rows only — the hook that runs it is killed after
            # 8 s and the chain (reprojection + MCP registration) can take a
            # minute. The propagated digest stays behind, and the next update
            # or launcher-start reconcile runs the chain (commit_rows' heal).
            wr, report = _se.commit_rows(
                [result.rows[s] for s in SERVICES if s in result.rows],
                orchestrator_root=root, db_path=db_path, now_ms=now,
                clear_mount=[s for s, o in result.outcomes.items() if o.clear_mount],
                out=lambda line: result.lines.append(f"  {line}"),
                propagate=phase != "session",
                **dict(apply_kwargs or {}),
            )
            result.written, result.apply_report = wr.written, report
            result.entries.extend(report.deferrals)
        except (_se.ServiceRegistryUnavailable, _se.InvalidEndpointRow) as exc:
            result.registry_ok = False
            if not any(e.condition_id == CID_REGISTRY_UNAVAILABLE for e in result.entries):
                result.entries.append(_registry_unavailable_entry(str(exc)))
            result.lines.append(f"  ! could not record the endpoints: {exc}")
    result.pinned = not result.registry_ok

    if phase != "session":
        if result.registry_ok and importing and (legacy_has_anything(legacy) or legacy.continuity):
            _retire_imported_sources(legacy, result, db_path=db_path)
        unimported = _still_unimported(legacy, result.rows, result.outcomes, existing,
                                        result.detection)
        if unimported:
            result.entries.append(_legacy_unimported_entry(unimported, result.rows))
    _autostart_adopted(result, runtime, run)
    if phase != "session" and runtime and result.registry_ok:
        if protect_moves is None or protect_moves:
            _protect_weaviate_move(result, root, runtime, installer_project, infra_dir,
                                   installer_mounts.get("weaviate"), db_path, run, env, mover)
            _report_kept_backups(result, root, runtime, run)
        _limit_foreign_weaviate(result, root, runtime, run, env, limiter)
    result.entries.extend(_outcome_entries(result, root))
    return result


def installer_data_mounts(orchestrator_root: Path) -> dict[str, Optional[dict[str, str]]]:
    """Per service, the data mount the installer's compose (base + managed
    overrides + ``infrastructure/.env``, merged in Python) gives it, as a
    row-shaped mount; ``None`` where it cannot be read. What
    :func:`reclassify_own` compares a container's live mount against."""
    out: dict[str, Optional[dict[str, str]]] = {s: None for s in SERVICES}
    infra = Path(orchestrator_root) / "infrastructure"
    try:
        _files, cfg = _service_adoption._compose_entrypoints(
            False, None, infra, _service_adoption.infrastructure_env_for_substitution(infra))
        services = cfg.get("services") if isinstance(cfg, dict) else None
        if not isinstance(services, dict):
            return out
        for service in SERVICES:
            spec = _service_adoption.config_mounts(
                services.get(service) or {}, cfg.get("volumes") or {}
            ).get(DATA_MOUNT_TARGETS[service])
            if spec is not None:
                out[service] = {"kind": spec.kind, "source": spec.source,
                                "destination": spec.destination}
    except Exception:  # noqa: BLE001 — an unreadable compose names no mount: nothing is reclassified
        return {s: None for s in SERVICES}
    return out


def _protect_weaviate_move(result: ReconcileResult, root: Path, runtime: str,
                           installer_project: str, infra_dir: Path,
                           installer_mount: Optional[Mapping[str, str]],
                           db_path: Optional[Path], run: Optional[RunFn],
                           env: Mapping[str, str], mover: Optional[Callable[..., Any]]) -> None:
    """Step [5b]'s half of the owner ruling "recreate it to get latest": VCO's
    OWN Weaviate container on an image other than the pinned one is moved
    under :func:`vco_lib.container_upgrade.protect_weaviate_move` (counts,
    raft snapshot, volume copy, verify, rollback). A container that is not
    provably VCO's own is not touched here at all."""
    row = result.rows.get("weaviate")
    det = result.detection
    if row is None or det is None or row.mode != "vco_managed" or not row.enabled:
        return
    c = det.container_named(_containers.canonical_name("weaviate"))
    if c is None or not _det.is_own_compose_container(c, "weaviate", installer_project, infra_dir):
        return
    from vco_lib import container_upgrade as _cu  # noqa: PLC0415
    from vco_lib import data_identity as _di  # noqa: PLC0415

    live_mount = _mount_of("weaviate", c)
    if installer_mount is None or live_mount is None \
            or _di.mount_key(live_mount) != _di.mount_key(dict(installer_mount)):
        return  # not on the installer's mount: step 5's data-identity guard decides
    if mover is None:
        # Printed as it happens (a multi-gigabyte copy must not look like a
        # hang), so its lines are not repeated in ``result.lines``.
        def live(line: str) -> None:
            _console_print(line)

        engine = _cu.ContainerEngine(runtime, root, run=run, db_path=db_path, log=live)
        outcome = _cu.protect_weaviate_move(root=root, runtime=runtime, row=row, container=c,
                                            engine=engine, environ=env, log=live)
    else:
        outcome = mover(root=root, runtime=runtime, row=row, container=c, environ=env)
        result.lines.extend(outcome.lines)
    result.moves["weaviate"] = outcome
    result.entries.extend(outcome.entries)


def _report_kept_backups(result: ReconcileResult, root: Path, runtime: str,
                         run: Optional[RunFn]) -> None:
    """Every update re-emits ``container_upgrade_backup_kept`` while a
    pre-move copy of Weaviate's data still exists (audit C-2): the entry is
    the user's one record of that volume, and VCO never deletes it."""
    from vco_lib import container_upgrade as _cu  # noqa: PLC0415

    moved = result.moves.get("weaviate")
    skip = [moved.backup] if moved is not None and getattr(moved, "backup", "") else []
    result.entries.extend(_cu.kept_backup_entries(_cu.ContainerEngine(runtime, root, run=run),
                                                  skip=skip))


def _limit_foreign_weaviate(result: ReconcileResult, root: Path, runtime: str,
                            run: Optional[RunFn], env: Mapping[str, str],
                            limiter: Optional[Callable[..., Any]]) -> None:
    """A Weaviate container VCO did not create gets the memory limit in
    place (never a recreate); ``ensure-containers`` re-applies it after each
    restart (:func:`vco_lib.weaviate_memory.ensure_foreign_limit`)."""
    row = result.rows.get("weaviate")
    if row is None or row.mode != "adopted_container":
        return
    from vco_lib import weaviate_memory as _wm  # noqa: PLC0415

    outcome = (limiter or _wm.ensure_foreign_limit)(
        root=root, runtime=runtime, row=row, run=run, environ=env)
    result.foreign_limit = outcome
    if outcome.line:
        result.lines.append(outcome.line)


def _session_detection(existing: Mapping[str, _se.EndpointRow], *, runtime: Optional[str],
                       installer_project: str, extra: Sequence[_det.Endpoint],
                       run: Optional[RunFn], fetch: Optional[_det.FetchFn],
                       tcp_open: Optional[_det.TcpFn]) -> _det.Detection:
    """The session drift check's detection (plan §4a.3), scoped to the
    RECORDED rows: only the rows' containers are inspected (one ``ps``, then
    an ``inspect`` of those names — not of every container on the machine),
    only the rows' endpoints (and the ports those containers publish) are
    probed — no sweep of VCO's or upstream's default ports — and a
    Weaviate's ``/v1/schema`` is read only where the recorded endpoint
    changed: something answers there while the row's own container is
    stopped (whether it holds VCO data decides what VCO does,
    ``_foreign_at_managed_port``)."""
    wanted = {
        r.container_name for r in existing.values()
        if r.container_name and r.backend != "native"
    }
    listed = _det.list_containers_or_none(runtime, run=run, names=wanted)
    containers = listed or []
    by_name = {c.name: c for c in containers}
    changed = {(_norm_host(r.host), r.port) for r in existing.values()
               if r.container_name in by_name and not by_name[r.container_name].running}
    return _det.detect(runtime=runtime, installer_project=installer_project,
                       extra_endpoints=extra, run=run, fetch=fetch, tcp_open=tcp_open,
                       containers=containers, containers_listed=listed is not None,
                       probe_defaults=False,
                       read_schema=lambda host, port: (_norm_host(host), port) in changed)


def legacy_has_anything(ev: LegacyEvidence) -> bool:
    return bool(ev.statements or ev.services_toml or ev.override_files or ev.port_override_keys)


#: Sources that stay in place after the import and are the USER's own
#: statements — re-checked on every later run (the projected transport in the
#: installer's env is not one: it is merely stale output).
_PERSISTENT_KINDS: frozenset[str] = frozenset({"app_state", "vct-config.toml"})
_PERSISTENT_ENV: frozenset[str] = frozenset({"env:VCT_WEAVIATE_URL", "env:VCT_OLLAMA_URL"})


def _still_unimported(legacy: LegacyEvidence, rows: Mapping[str, _se.EndpointRow],
                      outcomes: Mapping[str, Outcome],
                      existing: Mapping[str, _se.EndpointRow],
                      detection: Optional[_det.Detection]) -> list[Statement]:
    """Statements that lost and could not be verified. On the import run this
    is the decision's own accounting; on every later run the PERSISTENT user
    statements (a kept port_override key, a vct-config.toml, an exported
    VCT_*_URL) are re-checked against the row, so the entry clears once the
    user settles it."""
    out: list[Statement] = []
    for service in SERVICES:
        o = outcomes.get(service)
        if service not in existing and o is not None:
            out.extend(o.unimported)
            continue
        row = rows.get(service)
        if row is None:
            continue
        live = {(_norm_host(c.host), c.port)
                for c in (detection.for_service(service) if detection else []) if c.live}
        for stmt in legacy.for_service(service):
            if stmt.kind not in _PERSISTENT_KINDS and stmt.source not in _PERSISTENT_ENV:
                continue
            if stmt.endpoint != (_norm_host(row.host), row.port) and stmt.endpoint not in live:
                out.append(stmt)
    return out


def _retire_imported_sources(legacy: LegacyEvidence, result: ReconcileResult, *,
                             db_path: Optional[Path]) -> None:
    """After a successful import: rename (never delete) services.toml and the
    alt-port override; delete the port_override keys that were consumed;
    NULL the legacy-default binding URLs. Each step soft-fails into a line."""
    if not all(s in result.rows for s in SERVICES):
        return
    consumed_sources = {st.source for o in result.outcomes.values() for st in o.consumed}
    retired: list[str] = []
    for path in [p for p in [legacy.services_toml] if p] + list(legacy.override_files):
        suffix = MIGRATED_SUFFIX if path == legacy.services_toml else RETIRED_SUFFIX
        target = path.with_name(path.name + suffix)
        try:
            path.rename(target)  # a rename, never a rewrite: the bytes stay as the user left them
            retired.append(f"{path} → {target.name}")
        except OSError as exc:
            result.lines.append(f"  ! could not rename {path}: {exc}")
    keys = [k for k in legacy.port_override_keys.values() if f"app_state:{k}" in consumed_sources]
    nulled = 0
    try:
        conn = _se._open_rw(_se._resolve_db_path(db_path))
    except _se.ServiceRegistryUnavailable:
        conn = None
    if conn is not None:
        try:
            with conn:
                for key in keys:
                    conn.execute("DELETE FROM app_state WHERE key = ?", (key,))
                # Binding-table heal has ONE Python writer (kg_binding_heal).
                nulled = _kg_binding_heal.null_legacy_default_binding_urls(conn)
        except sqlite3.Error as exc:
            result.lines.append(f"  ! could not clean legacy launcher.db values: {exc}")
        finally:
            conn.close()
    sources = sorted({st.source for o in result.outcomes.values() for st in o.consumed})
    result.entries.append(_migrated_entry(result.rows, sources, retired, keys, nulled))


def _autostart_adopted(result: ReconcileResult, runtime: Optional[str], run: Optional[RunFn]) -> None:
    """Start (by NAME — never recreate) an adopted container that is stopped."""
    if not runtime or result.detection is None:
        return
    for service, row in result.rows.items():
        if service == "local_models" or row.mode != "adopted_container" or not row.autostart:
            # A legacy adopted local_models row names a foreign Ollama. The
            # update converts the row; no session path starts that container.
            continue
        c = result.detection.container_named(row.container_name or "")
        if c is None or c.running:
            continue
        try:
            proc = (run or subprocess.run)([runtime, "start", c.name], capture_output=True,
                                           **_text_kwargs(), timeout=60)
            ok = proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            ok = False
        result.lines.append(f"  [{service}] {'started' if ok else 'could not start'} your container {c.name}")


# ─── verification (after VCO's lifecycle ran) ───────────────────────────


def verify(
    rows: Optional[Mapping[str, _se.EndpointRow]],
    *,
    db_path: Optional[Path] = None,
    write: bool = True,
    fetch: Optional[_det.FetchFn] = None,
    wait_s: float = 30.0,
    sleep: Callable[[float], None] = time.sleep,
    now_ms: Optional[int] = None,
) -> list[DeferralEntry]:
    """Probe every enabled row once VCO has started what it starts. Stamp
    ``verified_at`` on a row that answers for the first time; report the
    rest (``service_endpoint_unreachable``). Bounded wait per service."""
    if rows is None:  # re-read: step 5 (e.g. the code-embed move) may have changed a row
        rows = _se.load_rows(db_path)
    fetch = fetch or _det.default_fetch
    now = _now_ms() if now_ms is None else now_ms
    dead: list[tuple[str, str, str]] = []
    stamp: list[_se.EndpointRow] = []
    for service in SERVICES:
        row = rows.get(service)
        if row is None or not row.enabled:
            continue
        url = _se.render_url(service, row)
        deadline = time.monotonic() + max(0.0, wait_s)
        while True:
            probe = _det.probe_endpoint(service, url, fetch=fetch)
            usable = probe.answered and probe.is_service
            if service == "local_models":
                # An Ollama answers /v1/models too, but is not VCO's server.
                usable = usable and _det.compatibility(service, probe, None)[0]
            if usable:
                break
            if time.monotonic() >= deadline:
                break
            sleep(2.0)
        if probe.answered and probe.is_service and (
                service != "local_models" or _det.compatibility(service, probe, None)[0]):
            if row.verified_at is None:
                stamp.append(replace(row, verified_at=now))
        else:
            dead.append((service, url, probe.detail or "does not answer"))
    if stamp and write:
        try:
            _se.write_rows(stamp, db_path=db_path, now_ms=now)
        except (_se.ServiceRegistryUnavailable, _se.InvalidEndpointRow):
            pass
    return [_unreachable_entry(dead, rows)] if dead else []


# ─── ledger entries ─────────────────────────────────────────────────────

_CLI = "python -m vco_lib.service_endpoints"


def _native_retirement_entry(why: str) -> DeferralEntry:
    return DeferralEntry(
        condition_id="local_models_migration_incomplete",
        title="Native local model server activation is incomplete",
        detected=(f"{why}. VCO kept the previous container-backed local_models row; it did not "
                  "commit a native row over a container that still owns the port."),
        why_deferred=("The old container must be provably this install's and successfully stopped "
                      "and removed before the hub can start the native server on that port."),
        command_to_apply="python install.py --update",
        severity="warning",
    )


def _registry_unavailable_entry(why: str) -> DeferralEntry:
    return DeferralEntry(
        condition_id=CID_REGISTRY_UNAVAILABLE,
        title="Service endpoints could not be recorded in launcher.db",
        detected=(
            f"{why}. This run configured compose, `.claude/settings.json` and the MCP "
            "registration from the endpoints it detected, but no later process can read "
            "them from launcher.db."
        ),
        why_deferred=(
            "The `service_endpoints` table is created only by the hub's migration runner "
            "(`vct-hub --ensure-db`); install.py never creates schema itself."
        ),
        command_to_apply=(
            "# Make the launcher/hub binaries current (the launcher's update does this), then:\n"
            "python install.py --update\n"
            "# The next run re-derives every row from what is running; nothing is lost."
        ),
        severity="warning",
    )


def _unreachable_entry(dead: Sequence[tuple[str, str, str]],
                       rows: Mapping[str, _se.EndpointRow]) -> DeferralEntry:
    lines = "\n".join(f"  - {s}: {url} — {why} ({_se.describe(s, rows.get(s))})"
                      for s, url, why in dead)
    first = dead[0][0]
    remedy = f"{_CLI} candidates            # what is running, and which holds VCO data\n"
    if first == "weaviate":
        remedy += f"{_CLI} adopt --service weaviate --url <url>     # use a running instance\n"
    remedy += (
        f"{_CLI} use-vco-copy --service {first}          # run VCO's own copy\n"
        f"{_CLI} reconcile             # re-check after starting it yourself"
    )
    return DeferralEntry(
        condition_id=CID_UNREACHABLE,
        title=f"{len(dead)} service endpoint(s) do not answer",
        detected=f"VCO recorded these endpoints, and nothing answers there:\n{lines}",
        why_deferred=(
            "VCO does not switch its clients to a different instance on its own — the "
            "one it recorded may hold your data. It keeps pointing where it pointed."
        ),
        command_to_apply=remedy,
        severity="warning",
        dismiss_fields={"service": ",".join(s for s, _u, _w in dead),
                        "endpoint": ",".join(u for _s, u, _w in dead)},
    )


def _ambiguous_entry(service: str, chosen: _det.Candidate,
                     cands: Sequence[_det.Candidate]) -> DeferralEntry:
    def evidence(c: _det.Candidate) -> str:
        if c.probe is not None:
            return ", ".join(c.probe.vco_markers[:4])
        return f"stopped, {c.ownership.replace('_', ' ')} container"

    lines = "\n".join(
        f"  - {c.url}" + (f" (container {c.container.name})" if c.container else "")
        + f": {evidence(c)}"
        + ("   ← chosen" if c is chosen else "")
        for c in cands)
    if chosen.live and service == "local_models":
        title = f"More than one {service} holds VCO data — VCO picked one"
        detected = f"{len(cands)} running {service} instances hold VCO data:\n{lines}"
        remedy = f"# Keep VCO's own chosen server:\n{_CLI} use-vco-copy --service local_models"
    elif chosen.live:
        title = f"More than one {service} holds VCO data — VCO picked one"
        detected = f"{len(cands)} running {service} instances hold VCO data:\n{lines}"
        remedy = (f"# Keep the chosen one (silences this entry):\n"
                  f"{_CLI} adopt --service {service} --url {chosen.url}\n"
                  f"# Or pick another:\n{_CLI} adopt --service {service} --url <url>")
    else:
        title = f"More than one stopped VCO {service} container — VCO picked one"
        detected = (f"{len(cands)} stopped {service} containers were created by VCO; any of them "
                    f"may hold your data:\n{lines}")
        remedy = ((f"# Keep VCO's own chosen server:\n{_CLI} use-vco-copy --service local_models")
                  if service == "local_models" else
                  (f"# Keep the chosen one: nothing to do (dismiss this entry).\n"
                   f"# Or start another and pick it:\n"
                   f"{_CLI} adopt --service {service} --container <name>"))
    return DeferralEntry(
        condition_id=CID_AMBIGUOUS,
        title=title,
        detected=detected,
        why_deferred="Only you know which one is current; VCO will not merge them.",
        command_to_apply=remedy,
        severity="warning",
        dismiss_fields={"service": service,
                        "candidates": ",".join(sorted(c.url for c in cands))},
    )


def _legacy_unimported_entry(stmts: Sequence[Statement],
                             rows: Mapping[str, _se.EndpointRow]) -> DeferralEntry:
    lines = "\n".join(
        f"  - {s.source}: {s.value} (not answering) — using {_se.describe(s.service, rows.get(s.service))}"
        for s in stmts)
    service = stmts[0].service
    action = (f"{_CLI} adopt --service weaviate --url <url>" if service == "weaviate"
              else f"{_CLI} use-vco-copy --service {service}")
    return DeferralEntry(
        condition_id=CID_LEGACY_UNIMPORTED,
        title=f"{len(stmts)} older endpoint setting(s) were not applied",
        detected=f"These settings name endpoints that do not answer, so VCO kept other evidence:\n{lines}",
        why_deferred=(
            "Nothing reads these settings any more; the launcher DB is the one record. "
            "They are kept in place so you can see them."
        ),
        command_to_apply=(
            f"# If one of them is right, start that service and point VCO at it:\n"
            f"{action}\n"
            f"{_CLI} show                  # what VCO uses now"
        ),
        severity="warning",
        dismiss_fields={"source": ",".join(sorted({s.source for s in stmts})),
                        "value": ",".join(sorted({s.value for s in stmts}))},
    )


def _outcome_entries(result: ReconcileResult, root: Path) -> list[DeferralEntry]:
    entries: list[DeferralEntry] = []
    dead = [(s, _se.render_url(s, result.rows.get(s)), o.unreachable)
            for s, o in result.outcomes.items() if o.unreachable]
    if dead:
        entries.append(_unreachable_entry([(s, u, w or "") for s, u, w in dead], result.rows))
    for s, o in result.outcomes.items():
        if o.ambiguous and o.chosen is not None:
            entries.append(_ambiguous_entry(s, o.chosen, o.ambiguous))
    tp = next((o for o in result.outcomes.values() if o.adopted_without_prompt), None)
    if tp is not None and tp.adopted_without_prompt is not None:
        c = tp.adopted_without_prompt
        entries.append(DeferralEntry(
            condition_id=CID_ADOPTED_WITHOUT_PROMPT,
            title=f"VCO is using the {tp.service} that was already running",
            detected=(f"An unattended install found {tp.service} at {c.url}"
                      + (f" (container {c.container.name})" if c.container else "")
                      + " and uses it instead of starting a second copy."),
            why_deferred="Recorded for your information; nothing is pending.",
            command_to_apply=f"# To run VCO's own copy instead:\n{_CLI} use-vco-copy --service {tp.service}",
            severity="info",
        ))
    pend = result.outcomes.get("weaviate")
    if pend is not None and pend.pending is not None:
        c = pend.pending
        adopt = (f"{_CLI} adopt --service weaviate --container {c.container.name}"
                 if c.container else f"{_CLI} adopt --service weaviate --url {c.url}")
        entries.append(DeferralEntry(
            condition_id=CID_CONFIRMATION_REQUIRED,
            title="A Weaviate is already running — choose whether VCO should use it",
            detected=(f"Weaviate {c.probe.version if c.probe else ''} at {c.url}"
                      + (f" (container {c.container.name})" if c.container else "")
                      + " holds no VCO data. VCO started nothing and wrote nothing into it; "
                      "its clients point at a parked, disabled endpoint until you choose."),
            why_deferred=("Using it means VCO adds its own collections to an instance you run; "
                          "running a second one duplicates it. Either is your call."),
            command_to_apply=(
                f"# Use this Weaviate (VCO adds its project-prefixed collections):\n{adopt}\n"
                f"# Or let VCO run its own Weaviate on another port:\n"
                f"{_CLI} use-vco-copy --service weaviate\n"
                "# Then: python install.py --update"
            ),
            severity="warning",
            dismiss_fields={"service": "weaviate", "candidate": c.url},
        ))
    drift_items: list[tuple[str, str, dict]] = []
    det = result.detection
    for s, row in result.rows.items():
        if row.mode != "adopted_container" or det is None:
            continue
        c = det.container_named(row.container_name or "")
        if c is None:
            continue
        drift = config_drift(s, c, root)
        if drift:
            drift_items.append((s, c.name, drift))
    if drift_items:
        detail = "\n".join(f"  - {s} ({name}): {describe_drift(s, d)}"
                           for s, name, d in drift_items)
        handable = [(s, n) for s, n, _d in drift_items if can_hand_to_vco(s, n)]
        foreign = [(s, n) for s, n, _d in drift_items if not can_hand_to_vco(s, n)]
        remedy = ""
        if handable:
            remedy += ("# Let VCO manage the container (recreated under VCO's compose with the SAME\n"
                       "# data mount, verified, rolled back on failure):\n"
                       + "\n".join(f"{_CLI} hand-to-vco --service {s}" for s, _n in handable) + "\n")
        if foreign:
            remedy += "".join(
                # v0.2.111: a foreign Ollama is never adopted or handed over
                # (hand_to_vco_refusal); the update runs VCO's own server instead.
                (f"# {n} (local_models) is a foreign Ollama: VCO never adopts it or takes it over, so keep\n"
                 f"# it as it is and dismiss this entry. VCO runs its own local model server instead:\n"
                 f"# `python install.py --update` starts it on a free port and points VCO at it; {n} is\n"
                 f"# never stopped or written to.\n")
                if s == "local_models" else
                f"# {n} ({s}) is yours: apply the image and settings above in its own compose, if you want them.\n"
                # v0.2.106: a newer Weaviate image on old data needs a raft
                # snapshot taken by the old one first (vco_lib.weaviate_raft_guard).
                + (f"#   before a newer Weaviate image starts on its data: "
                   f"python -m vco_lib.weaviate_raft_guard snapshot --container {n}\n"
                   if s == "weaviate" else "")
                for s, n in foreign)
        entries.append(DeferralEntry(
            condition_id=CID_CONFIG_DRIFT,
            title="A container VCO uses lacks some of VCO's tuning",
            detected=("These containers run an older image than VCO pins, or without VCO's "
                      f"behaviour-critical settings:\n{detail}"),
            why_deferred=("These containers are not VCO's own (another compose project "
                          "created them, or their data is not on the mount VCO's compose "
                          "uses), so VCO never recreates them. The service works; it just "
                          "does not carry these fixes. Weaviate's memory limit is the one "
                          "setting VCO applies to such a container in place, at every "
                          "session start."),
            command_to_apply=(remedy.rstrip("\n") if all(s == "local_models" for s, _n, _d in drift_items)
                              else remedy + "# Or keep it as it is and dismiss this entry."),
            severity="info",
            dismiss_fields={"service": ",".join(s for s, _n, _d in drift_items),
                            "drift_keys": ",".join(sorted({k for _s, _n, d in drift_items for k in d}))},
        ))
    return entries


def _migrated_entry(rows: Mapping[str, _se.EndpointRow], sources: Sequence[str],
                    retired: Sequence[str], keys: Sequence[str], nulled: int) -> DeferralEntry:
    lines = [f"  - {_se.describe(s, rows.get(s))}" for s in SERVICES]
    extra = [f"  - read: {s}" for s in sources]
    extra += [f"  - renamed: {r}" for r in retired]
    extra += [f"  - removed launcher.db key: {k}" for k in keys]
    if nulled:
        extra.append(f"  - cleared {nulled} stale per-project Weaviate URL(s)")
    return DeferralEntry(
        condition_id=CID_MIGRATED,
        title="Service endpoints moved into launcher.db",
        detected="The endpoints are now recorded once, in launcher.db:\n" + "\n".join(lines + extra),
        why_deferred="Recorded for your information; nothing is pending.",
        command_to_apply=f"{_CLI} show",
        severity="info",
    )


# ─── clear probes (read-only; wrapped by vco_lib.deferral_probes) ───────


def _entry_services(entry: Any) -> list[str]:
    fields = getattr(entry, "dismiss_fields", None) or {}
    raw = str(fields.get("service", "") or "")
    return [s for s in raw.split(",") if s in SERVICES]


def probe_unreachable(entry: Any, *, fetch: Optional[_det.FetchFn] = None,
                      db_path: Optional[Path] = None) -> Optional[bool]:
    services = _entry_services(entry)
    rows = _se.load_rows(db_path)
    if not services or not rows:
        return None
    fetch = fetch or _det.default_fetch
    for s in services:
        row = rows.get(s)
        if row is None:
            return None
        probe = _det.probe_endpoint(s, _se.render_url(s, row), fetch=fetch)
        if not (probe.answered and probe.is_service):
            return True
    return False


def probe_ambiguous(entry: Any, *, runtime: Optional[str] = None, run: Optional[RunFn] = None,
                    fetch: Optional[_det.FetchFn] = None, tcp_open: Optional[_det.TcpFn] = None,
                    db_path: Optional[Path] = None) -> Optional[bool]:
    services = _entry_services(entry)
    rows = _se.load_rows(db_path)
    if not services or not rows:
        return None
    for s in services:
        row = rows.get(s)
        if row is None:
            return None
        if row.confirmed_by_user:
            continue
        det = _det.detect(runtime=runtime if runtime is not None else _runtime(),
                          run=run, fetch=fetch, tcp_open=tcp_open, services=(s,))
        holders = [c for c in det.for_service(s) if c.has_vco_data]
        stopped_ours = [c for c in det.for_service(s)
                        if c.container is not None and not c.container.running and c.port
                        and c.ownership in ("installer", "legacy_vco")]
        if len(holders) > 1 or (not holders and len(stopped_ours) > 1):
            return True
    return False


def probe_config_drift(entry: Any, *, orchestrator_root: Path, runtime: Optional[str] = None,
                       run: Optional[RunFn] = None, db_path: Optional[Path] = None) -> Optional[bool]:
    """``adopted_service_config_drift`` — does an adopted container the entry
    names still differ from what VCO ships (:func:`config_drift`, the SAME
    rule the emitter uses)?

    Only the adopted rows' OWN containers are listed and inspected (one
    ``ps``, one ``inspect`` of those names). Inspecting every container on
    the machine made the verdict hostage to unrelated ones: a single
    container removed between the ``ps`` and the ``inspect`` (another
    project's test run, a compose recreate) failed the whole ``inspect`` and
    the probe answered "undetermined" — the entry was kept with no verdict.
    An adopted container that no longer exists carries no drift (the
    unreachable condition reports it). ``None`` only when the rows or the
    runtime cannot be read."""
    rows = _se.load_rows(db_path)
    if not rows:
        return None
    named = set(_entry_services(entry))
    adopted = {s: row for s, row in rows.items()
               if row.mode == "adopted_container" and row.container_name
               and (not named or s in named)}
    if not adopted:
        return False
    containers = _det.list_containers_or_none(
        runtime if runtime is not None else _runtime(), run=run,
        names={row.container_name or "" for row in adopted.values()})
    if containers is None:
        return None
    by_name = {c.name: c for c in containers}
    return any(config_drift(s, by_name[row.container_name], orchestrator_root)
               for s, row in adopted.items() if row.container_name in by_name)


def probe_confirmation_pending(entry: Any, *, db_path: Optional[Path] = None) -> Optional[bool]:
    row = _se.load_rows(db_path).get("weaviate")
    if row is None:
        return None  # no row is "could not look" for a clear probe, not a verdict
    return _se.awaits_choice("weaviate", row)


def _runtime() -> Optional[str]:
    try:
        res = _containers.resolve(probe_compose=False)
    except Exception:  # noqa: BLE001 - no runtime is a detection with no containers
        return None
    return res.runtime


# ─── user verbs (the CLI in vco_lib.service_endpoints delegates here) ───


def _holds_data(service: str, url: str, fetch: Optional[_det.FetchFn]) -> bool:
    """Does the instance at *url* hold data a switch away from it would
    leave behind? Weaviate: VCO's classes (``/v1/schema``). The local model
    server (v0.2.100, L1-F20; v0.2.111 review round 2, L1-M1): ANY model file
    it holds, read from the one listing both runtimes answer (``/v1/models``,
    :func:`vco_lib.local_model_server.health.holds_models`) — the user's
    models are data too, whether VCO placed them or not. Unreadable →
    ``False`` (the Weaviate rule; nothing is claimed that was not seen)."""
    fetch = fetch or _det.default_fetch
    if service == "weaviate":
        return bool(_det.probe_endpoint(service, url, fetch=fetch).vco_markers)
    if service == "local_models":
        from vco_lib.local_model_server.health import holds_models  # noqa: PLC0415
        from vco_lib.local_model_server.llamacpp import MODELS_LIST_PATH  # noqa: PLC0415

        return holds_models(_det._json(fetch(f"{url.rstrip('/')}{MODELS_LIST_PATH}", 3.0)))
    return False


def _current_holds_data(service: str, rows: Mapping[str, _se.EndpointRow],
                        fetch: Optional[_det.FetchFn]) -> bool:
    row = rows.get(service)
    if row is None:
        return False
    return _holds_data(service, _se.render_url(service, row), fetch)


#: The switch-away refusal, per service (the flag is the same for both).
_EMPTY_SWITCH_HINT = {
    "weaviate": ("The Weaviate VCO uses now holds VCO data", "--accept-empty-kg",
                 "the KG re-seeds from knowledge/, the code graph re-analyses"),
    "local_models": ("The local model server VCO uses now holds model files", "--accept-empty",
               "the new server needs every model VCO uses; the models already there stay where they are"),
}


def _candidate_holds_data(service: str, cand: _det.Candidate,
                          fetch: Optional[_det.FetchFn]) -> bool:
    """:func:`_holds_data` for a detected candidate — Weaviate's answer is
    already in its probe; an Ollama's model list is read (any model counts)."""
    if service == "weaviate":
        return cand.has_vco_data
    return _holds_data(service, cand.url, fetch)


def _empty_switch_refusal(service: str, target: str) -> str:
    what, flag, then = _EMPTY_SWITCH_HINT[service]
    return f"{what} and {target} holds none. Re-run with {flag} to switch ({then})."


def adopt_endpoint(service: str, *, container: Optional[str] = None, url: Optional[str] = None,
                   orchestrator_root: Path, accept_empty_kg: bool = False,
                   db_path: Optional[Path] = None, runtime: Optional[str] = None,
                   run: Optional[RunFn] = None, fetch: Optional[_det.FetchFn] = None,
                   tcp_open: Optional[_det.TcpFn] = None, out: LogFn = print,
                   apply_kwargs: Optional[Mapping[str, Any]] = None) -> int:
    """``adopt --service S (--container NAME | --url URL)`` — point VCO at a
    running instance after the compatibility gate."""
    if service == "code_embed":
        out("code-embed is always VCO's own; nothing to adopt")
        return 2
    if service == "local_models":
        out("local_models cannot be adopted: a foreign Ollama is left alone; use `use-vco-copy`")
        return 2
    choice = Choice(service, "adopt_container" if container else "adopt_url", container or url)
    rows = _se.load_rows(db_path)
    extra = []
    if url and parse_url(url):
        scheme, host, port = parse_url(url)  # type: ignore[misc]
        extra.append(_det.Endpoint(service, host, port, scheme, origin="user"))
    det = _det.detect(runtime=runtime if runtime is not None else _runtime(), run=run, fetch=fetch,
                      tcp_open=tcp_open, extra_endpoints=extra, services=(service,))
    inp = ServiceInputs(service=service, candidates=det.for_service(service),
                        existing=rows.get(service), choice=choice, containers=det.containers,
                        now_ms=_now_ms())
    decision = decide(inp)
    if decision.abort or decision.row is None:
        out(decision.abort or "nothing to adopt")
        return 1
    chosen = decision.chosen
    if (not accept_empty_kg and chosen is not None
            and not _candidate_holds_data(service, chosen, fetch)
            and _current_holds_data(service, rows, fetch)):
        out(_empty_switch_refusal(service, "this one"))
        return 1
    return _commit(decision.row, orchestrator_root, db_path, out, apply_kwargs,
                   clear_mount=decision.clear_mount)


def use_vco_copy(service: str, *, port: Optional[int] = None, orchestrator_root: Path,
                 accept_empty_kg: bool = False, db_path: Optional[Path] = None,
                 fetch: Optional[_det.FetchFn] = None, port_free: Optional[PortFreeFn] = None,
                 out: LogFn = print, apply_kwargs: Optional[Mapping[str, Any]] = None) -> int:
    """``use-vco-copy --service S [--port N]`` — VCO runs its own copy.
    When VCO already runs it (``vco_managed``) the copy keeps its recorded
    data mount, so nothing is switched away from; otherwise a current
    instance holding data (Weaviate: VCO's classes; Ollama: any model)
    refuses without ``--accept-empty-kg`` / ``--accept-empty``."""
    rows = _se.load_rows(db_path)
    current = rows.get(service)
    switching = current is not None and current.mode != "vco_managed"
    if switching and not accept_empty_kg and _current_holds_data(service, rows, fetch):
        out(_empty_switch_refusal(service, "a new VCO copy"))
        return 1
    taken = {r.port for s, r in rows.items() if s != service} | {
        r.grpc_port for r in rows.values() if r.grpc_port}
    inp = ServiceInputs(service=service, existing=rows.get(service),
                        choice=Choice(service, "vco", str(port) if port else None),
                        taken_ports=frozenset(taken), port_free=port_free or default_port_free,
                        now_ms=_now_ms())
    decision = decide(inp)
    if decision.abort or decision.row is None:
        out(decision.abort or "no row decided")
        return 1
    rc = _commit(decision.row, orchestrator_root, db_path, out, apply_kwargs,
                 clear_mount=decision.clear_mount)
    if rc == 0:
        out(f"VCO's own {service} starts at the next session start (or `python install.py --update`).")
    return rc


def _commit(row: _se.EndpointRow, root: Path, db_path: Optional[Path], out: LogFn,
            apply_kwargs: Optional[Mapping[str, Any]], *, clear_mount: bool = False) -> int:
    try:
        _se.commit_rows([row], orchestrator_root=root, db_path=db_path, out=out,
                        clear_mount=clear_mount, **dict(apply_kwargs or {}))
    except (_se.ServiceRegistryUnavailable, _se.InvalidEndpointRow) as exc:
        out(f"could not record the endpoint: {exc}")
        return 1
    return 0


MigrateFn = Callable[..., Any]


def move_endpoint(
    service: str, *, orchestrator_root: Path, port: Optional[int] = None,
    url: Optional[str] = None, grpc_port: Optional[int] = None,
    accept_empty_kg: bool = False, db_path: Optional[Path] = None,
    runtime: Optional[str] = None, run: Optional[RunFn] = None,
    fetch: Optional[_det.FetchFn] = None, tcp_open: Optional[_det.TcpFn] = None,
    port_free: Optional[PortFreeFn] = None, migrate: Optional[MigrateFn] = None,
    out: LogFn = print, apply_kwargs: Optional[Mapping[str, Any]] = None,
) -> int:
    """``move --service S …`` (plan §4g). Every change goes through
    :func:`vco_lib.service_endpoints.commit_rows`, so the infra ``.env``, the
    re-projection and the MCP registration follow.

    * **An ADOPTED Weaviate is never moved by VCO** (it is somebody else's
      container). ``move`` follows the owner's new endpoint: the pinned
      container's newly published port (``adopted_container``), or a
      ``--url`` (``adopted_external``) — re-pointed only after that endpoint
      answers as the service, passes the compatibility gate, and does not
      trade VCO data for an empty instance without ``--accept-empty-kg``
      (I6). A legacy adopted local_models row is left alone until update
      converts it.
    * **VCO's own (``vco_managed``) Weaviate / Ollama / code_embed** moves by
      being RE-CREATED on ``--port`` (Weaviate: and its gRPC port —
      ``--grpc-port``, else it keeps its offset from the HTTP port) with the
      SAME data mount (``service_lifecycle.migrate_managed_service``: the
      mount checked before anything stops and again after, the service
      answering on the new port — Weaviate with the same class list — and a
      rollback on failure). The row ends where the service answers.
    """
    root = Path(orchestrator_root)
    fetch = fetch or _det.default_fetch
    rows = _se.load_rows(db_path)
    row = rows.get(service)
    if row is None:
        out(f"no {service} row yet — `python install.py --update` records it first")
        return 1
    if row.mode == "vco_managed":
        return _move_managed(row, rows, port=port, url=url, grpc_port=grpc_port, root=root,
                             db_path=db_path, runtime=runtime, fetch=fetch, port_free=port_free,
                             migrate=migrate, out=out, apply_kwargs=apply_kwargs)
    if service == "local_models":
        out("local_models is never an adopted Ollama endpoint: nothing was moved; "
            "`python install.py --update` records VCO's own server")
        return 1
    rt = runtime if runtime is not None else _runtime()
    if row.mode == "adopted_container":
        det = _det.detect(runtime=rt, run=run, fetch=fetch, tcp_open=tcp_open, services=(service,))
        c = det.container_named(row.container_name or "")
        if c is None:
            out(f"your container {row.container_name} is not there — nothing to follow")
            return 1
        published = c.host_ports.get(_det.CONTAINER_PORTS[service])
        parsed_url = parse_url(url or "")
        wanted = port or (parsed_url[2] if parsed_url else None)
        if published is None or (wanted is not None and wanted != published):
            out(f"{c.name} publishes :{published}, not :{wanted} — VCO follows the container, "
                "it does not move it")
            return 1
        cand = next((x for x in det.for_service(service)
                     if x.port == published and x.container is not None
                     and x.container.name == c.name), None)
        if cand is None or not cand.live or not cand.compatible:
            out(f"{c.name} on :{published} does not answer as a usable {service}"
                + (f" ({cand.reason})" if cand is not None and cand.reason else ""))
            return 1
        new = replace(row, port=published, grpc_port=cand.grpc_port if service == "weaviate" else None,
                      compose_project=c.compose_project or row.compose_project,
                      data_mount=_mount_of(service, c) or row.data_mount,
                      source="user_cli", verified_at=_now_ms())
    else:  # adopted_external
        target = url or (f"{row.scheme}://{row.host}:{port}" if port else None)
        parsed = parse_url(target or "")
        if parsed is None:
            out("`move` on an external endpoint needs --url (or --port on the same host)")
            return 2
        scheme, host, new_port = parsed
        det = _det.detect(runtime=rt, run=run, fetch=fetch, tcp_open=tcp_open, services=(service,),
                          extra_endpoints=[_det.Endpoint(service, host, new_port, scheme, grpc_port,
                                                         origin="user")])
        cand = next((x for x in det.for_service(service) if x.port == new_port
                     and _norm_host(x.host) == _norm_host(host)), None)
        if cand is None or not cand.live or not cand.compatible:
            out(f"{target} does not answer as a usable {service}"
                + (f" ({cand.reason})" if cand is not None and cand.reason else ""))
            return 1
        if (not accept_empty_kg and not _candidate_holds_data(service, cand, fetch)
                and _current_holds_data(service, rows, fetch)):
            flag = _EMPTY_SWITCH_HINT[service][1]
            out(f"{_se.render_url(service, row)} holds {'VCO data' if service == 'weaviate' else 'models'} "
                f"and {target} holds none. Re-run with {flag} if that is really where your "
                f"{service.capitalize()} is now.")
            return 1
        new = replace(row, scheme=scheme, host=host, port=new_port,
                      grpc_port=(grpc_port or cand.grpc_port or row.grpc_port) if service == "weaviate" else None,
                      source="user_cli", verified_at=_now_ms())
    if (new.scheme, new.host, new.port, new.grpc_port) == (row.scheme, row.host, row.port, row.grpc_port):
        out(f"{service} already at {_se.render_url(service, row)}")
        return 0
    return _commit(new, root, db_path, out, apply_kwargs)


def _derive_grpc_port(row: _se.EndpointRow, new_port: int, taken: set[int],
                      free: PortFreeFn) -> Optional[int]:
    """Weaviate's gRPC port for a move to *new_port* when ``--grpc-port`` was
    not given: it keeps its offset from the HTTP port (8081/50052 →
    18081/60052, the rule a fresh VCO copy uses), else the next free one."""
    start = _se.render_grpc_port(row) + (new_port - row.port)
    for candidate in range(max(start, 1), 65536):
        if candidate != new_port and candidate not in taken and free(candidate):
            return candidate
    return None


def _move_managed(row: _se.EndpointRow, rows: Mapping[str, _se.EndpointRow], *,
                  port: Optional[int], url: Optional[str], grpc_port: Optional[int],
                  root: Path, db_path: Optional[Path], runtime: Optional[str],
                  fetch: _det.FetchFn, port_free: Optional[PortFreeFn],
                  migrate: Optional[MigrateFn], out: LogFn,
                  apply_kwargs: Optional[Mapping[str, Any]]) -> int:
    """``move`` on a ``vco_managed`` row: a native local_models row is
    committed with its descriptor and restarted through the hub; a container
    is re-created on the new port(s) with the SAME data mount
    (``service_lifecycle.migrate_managed_service``)."""
    service = row.service
    weaviate = service == "weaviate"
    usage = f"`move --service {service} --port <N>`" + (" [--grpc-port <N>]" if weaviate else "")
    if url or (port is None and not (weaviate and grpc_port is not None)):
        out(f"VCO's own {service} moves by port only: {usage}")
        return 2
    if grpc_port is not None and not weaviate:
        out(f"--grpc-port is Weaviate's; VCO's own {service} moves with {usage}")
        return 2
    free = port_free or default_port_free
    taken = {r.port for s, r in rows.items() if s != service} | {
        r.grpc_port for s, r in rows.items() if s != service and r.grpc_port}
    new_port = port if port is not None else row.port
    current_grpc = _se.render_grpc_port(row) if weaviate else None
    new_grpc = current_grpc
    if weaviate and grpc_port is not None:
        new_grpc = grpc_port
    elif weaviate and new_port != row.port:
        new_grpc = _derive_grpc_port(row, new_port, taken, free)
        if new_grpc is None:
            out(f"no free gRPC port for Weaviate on :{new_port} — pass --grpc-port <N>")
            return 1
    if (new_port, new_grpc) == (row.port, current_grpc):
        out(f"{service} already at {_se.render_url(service, row)}"
            + (f" (gRPC {current_grpc})" if weaviate else ""))
        return 0
    wanted = [p for p, before in ((new_port, row.port), (new_grpc, current_grpc))
              if p is not None and p != before]
    if weaviate and new_port == new_grpc:
        out(f"Weaviate's HTTP and gRPC ports must differ (both :{new_port})")
        return 1
    for p in wanted:
        if p in taken or not free(p):
            out(f"port {p} is taken")
            return 1
    new = replace(row, port=new_port, grpc_port=new_grpc if weaviate else row.grpc_port,
                  source="user_cli", verified_at=None)
    where = f":{new_port}" + (f" (gRPC :{new_grpc})" if weaviate else "")

    def commit(batch: Sequence[_se.EndpointRow]) -> Any:
        return _se.commit_rows(batch, orchestrator_root=root, db_path=db_path, out=out,
                               **dict(apply_kwargs or {}))

    if row.backend == "native":
        # commit_rows refreshes launch.json from the FINAL row before this
        # route is called, so the hub's restart cannot read a mixed port pair.
        rc = _commit(new, root, db_path, out, apply_kwargs)
        if rc != 0:
            return rc
        from vco_lib import project_config  # noqa: PLC0415

        try:
            response = project_config.hub_post_json(
                "services/local_models/restart", {},
                read_timeout=project_config.NATIVE_ACTION_CLIENT_TIMEOUT_S,
            )
            restarted = 200 <= response.status_code < 300
            detail = "" if restarted else f"hub returned HTTP {response.status_code}: {response.text[:300]}"
        except project_config.HubUnreachable as exc:
            restarted, detail = False, str(exc)
        if not restarted:
            out(f"local_models row and launch.json moved to :{new_port}, but the hub could not "
                f"restart its native child ({detail}). Stop the old child, then use Services → "
                "Local models → Restart; the recorded endpoint remains on the new port.")
            return 1
        out(f"local_models native server moved to :{new_port}; the hub restarted its child there.")
        return 0

    if migrate is None:
        from vco_lib.service_lifecycle import migrate_managed_service as migrate  # noqa: PLC0415
    result = migrate(root, new, runtime=runtime or _runtime() or "podman", log=out,
                     db_path=db_path, commit=commit)
    entries = getattr(result, "entries", None)
    entries = list(entries) if isinstance(entries, list) else []
    if entries:  # a refused compose heal is ledgered (v0.2.100 F-W1-13)
        from vco_lib.deferral_emit import emit_entries  # noqa: PLC0415

        emit_entries(root, entries)
    status = getattr(result, "status", "failed")
    if status == "not_needed":  # no container yet: the next compose up creates it on the new port
        rc = _commit(new, root, db_path, out, apply_kwargs)
        if rc == 0:
            out(f"{service} recorded on {where}; it starts there at the next session start "
                "(or `python install.py --update`).")
        return rc
    if status == "migrated":
        out(f"{service} re-created on {where} with its data.")
        return 0
    # refused (nothing stopped) or failed (rolled back): the row must say where
    # the service ACTUALLY answers — never a port nothing listens on.
    reason = getattr(result, "reason", "")
    at_new = _det.probe_endpoint(service, _se.render_url(service, new), fetch=fetch)
    # A Weaviate is followed only when it visibly holds VCO data (I6): one
    # whose recreate failed its class-list check must not become the endpoint.
    follows = (status == "failed" and at_new.answered and at_new.is_service
               and (service != "weaviate" or bool(at_new.vco_markers)))
    keep = new if follows else row
    _commit(keep, root, db_path, out, apply_kwargs)
    out(f"{service} NOT moved ({status}): {reason}. It stays on :{keep.port}.")
    return 1


def can_hand_to_vco(service: str, container_name: Optional[str]) -> bool:
    """Can VCO's compose take *container_name* over for *service*? Only a
    container under the name VCO's compose creates (its ``container_name:``,
    :func:`vco_lib.containers.canonical_name`): the takeover re-creates the
    container under the installer's project, and compose re-creates it under
    THAT name. Any other container would come back as a second, differently
    named container on the same data — never done."""
    return (service != "local_models" and bool(container_name)
            and container_name == _containers.canonical_name(service))


def hand_to_vco_refusal(service: str, row: Optional[_se.EndpointRow]) -> Optional[str]:
    """Why ``hand-to-vco`` refuses *row* before asking the runtime anything,
    or ``None`` when the row allows it: the row must exist, must not be an
    adopted URL, must name a container, and that container must be under the
    name VCO's compose creates (:func:`can_hand_to_vco`). The one remaining
    check — the container still exists — needs the runtime and is made by
    :func:`hand_to_vco` itself.

    MUST MATCH ``vct_launcher_core::services::service_endpoints::
    hand_to_vco_allowed`` (the Services page shows "Let VCO manage it" only
    where this returns ``None``); both run the ``hand_to_vco_cases`` of
    ``tests/fixtures/service_endpoint_parity.json``."""
    if service == "local_models":
        return "local_models cannot be handed to VCO: a foreign Ollama is left alone; update starts VCO's own"
    if row is None:
        return "no row yet"
    if row.mode == "adopted_external":
        return "VCO uses it by URL, not as a container"
    if not row.container_name:
        return "its row names no container"
    if not can_hand_to_vco(service, row.container_name):
        return "not_canonical"
    return None


def _container_exists(runtime: str, name: str, run: Optional[RunFn]) -> bool:
    # v0.2.105: the ONE shared lookup (vco_lib.containers.container_id) —
    # the old `{{.Id}}` probe worked on podman too; the move is for the
    # one home, not a bug fix.
    return _containers.container_id(name, runtime, run=run) is not None


AdoptFn = Callable[..., Any]


def hand_to_vco(service: str, *, orchestrator_root: Path, runtime: Optional[str] = None,
                db_path: Optional[Path] = None, run: Optional[RunFn] = None,
                adopt: Optional[AdoptFn] = None,
                mover: Optional[Callable[..., Any]] = None,
                environ: Optional[Mapping[str, str]] = None,
                out: LogFn = _console_print) -> int:  # type: ignore[assignment]
    """``hand-to-vco --service S`` — the opt-in ownership transfer (owner
    ruling Q2): VCO's compose takes over THE container the row names (an
    ``adopted_container``, or a ``vco_managed`` row whose container another
    compose project created), never another one found by name (a stale
    ``vco_weaviate`` from an earlier install is not the container holding the
    data VCO uses), with the SAME data mount, verified, rolled back on failure
    (:func:`vco_lib.service_adoption.adopt_services`). Refused, with nothing
    touched, when there is no such row, the row names no container, the
    container is gone, or it is not under the name VCO's compose creates
    (:func:`can_hand_to_vco`).

    v0.2.107: a Weaviate on another version than the one VCO's compose pins
    is handed over in TWO steps and never by a plain recreate across
    versions: the take-over keeps the image it runs
    (``adopt_services(hold_weaviate_image=…)``), then the version is changed
    by THE protected move (:func:`vco_lib.container_upgrade.protect_weaviate_move`
    — counts, copy, verify, rollback). The hand-over is the user's consent to
    the move; a move that would be held back (a downgrade,
    ``VCO_CONTAINER_UPGRADE=off|dry-run``, an earlier failed attempt) holds
    the hand-over back too, before anything is touched. *mover* / *environ*
    are test seams."""
    row = _se.load_rows(db_path).get(service)
    refusal = hand_to_vco_refusal(service, row)
    if refusal is not None and refusal != "not_canonical":
        out(f"{service}: nothing to hand over — {refusal}. `hand-to-vco` takes over a container "
            f"VCO uses by name (`{_CLI} show`).")
        return 1
    assert row is not None and row.container_name  # hand_to_vco_refusal checked both
    name = row.container_name
    rt = runtime or _runtime() or "podman"
    if not _container_exists(rt, name, run):
        out(f"{service}: the container VCO uses, {name}, does not exist — nothing to hand over "
            f"(`{_CLI} reconcile` re-checks what is running).")
        return 1
    if refusal == "not_canonical":
        out(f"{service}: {name} is not under the name VCO's compose creates "
            f"({_containers.canonical_name(service)}); taking it over would re-create it as a "
            "second, differently named container on the same data, so VCO leaves it as it is. "
            "It stays yours: VCO starts and stops it by name.")
        return 1
    move = None
    if service == "weaviate":
        move, held = _weaviate_hand_over_move(Path(orchestrator_root), rt, name, run, environ, out)
        if held is not None:
            return held
    kwargs: dict[str, Any] = {"hold_weaviate_image": move.live} if move is not None else {}
    result = (adopt or _service_adoption.adopt_services)(
        Path(orchestrator_root), services=(service,), runtime=rt, db_path=db_path,
        container_refs={service: name}, **kwargs)
    for line in result.lines:
        out(line)
    entries = getattr(result, "entries", None)
    entries = list(entries) if isinstance(entries, list) else []
    if entries:
        # A refused compose heal (e.g. a network another tool labelled, with
        # containers attached) is ledgered, never swallowed (v0.2.100 F-W1-13).
        from vco_lib.deferral_emit import emit_entries  # noqa: PLC0415

        emit_entries(Path(orchestrator_root), entries)
    if service not in result.adopted:
        return 1
    if move is None:
        return 0
    return _move_after_hand_over(Path(orchestrator_root), rt, name, db_path=db_path, run=run,
                                 environ=environ, mover=mover, out=out)


def _weaviate_hand_over_move(root: Path, runtime: str, name: str, run: Optional[RunFn],
                             environ: Optional[Mapping[str, str]], out: LogFn
                             ) -> tuple[Any, Optional[int]]:
    """``(the version move a take-over of *name* entails or None, an exit
    code when the hand-over is held back before anything is touched)``."""
    from vco_lib import container_upgrade as _cu  # noqa: PLC0415

    listed = _det.list_containers_or_none(runtime, run=run, names={name})
    c = next((x for x in listed or [] if x.name == name), None)
    if c is None:
        out(f"weaviate: {name} could not be inspected — nothing handed over.")
        return None, 1
    move = _cu.image_move(c.image, _service_adoption.pinned_image("weaviate", root))
    if move is None:
        return None, None
    mount = c.mount_at(DATA_MOUNT_TARGETS["weaviate"])
    probe = _cu.MoveOutcome("weaviate", log=out)
    if _cu.held_back(probe, name, move, mount.to_row() if mount is not None else None,
                     environ=environ):
        out(f"weaviate: {name} is not handed over — taking it over moves it from {move.live} "
            f"to {move.pinned}, and that move is held back ({probe.reason}).")
        return move, 0 if probe.status == _cu.DRY_RUN else 1
    out(f"weaviate: {name} runs {move.live}; it is taken over on that version, then moved to "
        f"{move.pinned} by the protected move (counts, a copy of the data, verify, rollback).")
    return move, None


def _move_after_hand_over(root: Path, runtime: str, name: str, *, db_path: Optional[Path],
                          run: Optional[RunFn], environ: Optional[Mapping[str, str]],
                          mover: Optional[Callable[..., Any]], out: LogFn) -> int:
    """Step two of a Weaviate hand-over: THE protected move of the container
    VCO now owns. The outcome's ledger rows are written; ``0`` only when it
    now runs the pinned image."""
    from vco_lib import container_upgrade as _cu  # noqa: PLC0415

    row = _se.load_rows(db_path).get("weaviate")
    engine = _cu.ContainerEngine(runtime, root, run=run, db_path=db_path, log=out)
    container = engine.inspect(name)
    if row is None or container is None:
        out(f"weaviate: {name} is VCO's now, but it could not be read back, so it was not moved "
            "— `python install.py --update` makes the move.")
        return 1
    if mover is not None:
        outcome = mover(root=root, runtime=runtime, row=row, container=container,
                        environ=environ)
        for line in outcome.lines:
            out(line)
    else:
        outcome = _cu.protect_weaviate_move(root=root, runtime=runtime, row=row,
                                            container=container, engine=engine,
                                            environ=environ, log=out)
    if outcome.entries:
        from vco_lib.deferral_emit import emit_entries  # noqa: PLC0415

        emit_entries(root, list(outcome.entries))
    if outcome.status in (_cu.MOVED, _cu.NOT_NEEDED):
        return 0
    out(f"weaviate: {name} is VCO's now and stays on its version ({outcome.reason}); "
        "UPDATE_DEFERRED.md says what to do.")
    return 1


def cli(verb: str, args: argparse.Namespace) -> int:
    """Handlers for the row-changing / detecting verbs of
    ``python -m vco_lib.service_endpoints``."""
    root = Path(getattr(args, "root", None) or Path(__file__).resolve().parent.parent)
    db = getattr(args, "db_path", None)
    if verb == "candidates":
        det = _det.detect(runtime=_runtime(), services=(args.service,) if args.service else SERVICES)
        if det.refused:
            print(f"service detection offered nothing: {det.refused}", file=sys.stderr)
        if args.json:
            print(json.dumps({"schema": 1, "candidates": det.to_json()}, indent=2, sort_keys=True))
            return 0
        for s in SERVICES:
            for c in det.for_service(s):
                where = f" container {c.container.name} ({c.container.state})" if c.container else ""
                data = f" VCO data: {', '.join(c.probe.vco_markers[:3])}" if c.has_vco_data and c.probe else ""
                verdict = "usable" if c.compatible else f"not usable: {c.reason}"
                print(f"{s}: {c.url}{where} — {verdict}{data}")
        return 0
    if verb == "adopt":
        return adopt_endpoint(args.service, container=args.container, url=args.url,
                              orchestrator_root=root, accept_empty_kg=args.accept_empty_kg, db_path=db)
    if verb == "use-vco-copy":
        return use_vco_copy(args.service, port=args.port, orchestrator_root=root,
                            accept_empty_kg=args.accept_empty_kg, db_path=db)
    if verb == "hand-to-vco":
        return hand_to_vco(args.service, orchestrator_root=root, db_path=db)
    if verb == "move":
        return move_endpoint(args.service, orchestrator_root=root, port=args.port, url=args.url,
                             grpc_port=args.grpc_port, accept_empty_kg=args.accept_empty_kg,
                             db_path=db)
    if verb == "reconcile":
        # The CLI / launcher reconcile records rows; it never moves a
        # container (that is install.py --update's step [5b]).
        result = reconcile(phase=args.phase, orchestrator_root=root, runtime=_runtime(), db_path=db,
                           protect_moves=False)
        # With --json, stdout is a machine contract (the launcher parses it):
        # the human lines go to stderr.
        human = sys.stderr if args.json else sys.stdout
        for line in result.lines:
            print(line, file=human)
        if result.entries:
            from vco_lib.deferral_emit import emit_entries  # noqa: PLC0415

            emit_entries(root, result.entries)
        if args.json:
            print(json.dumps({
                "schema": 1,
                "rows": {s: r.to_json() for s, r in result.rows.items()},
                "abort": result.abort,
                "weaviate_awaiting_confirmation": result.weaviate_pending,
                "entries": [e.condition_id for e in result.entries],
            }, indent=2, sort_keys=True))
        return 1 if result.abort else 0
    print(f"unknown verb {verb}", file=sys.stderr)
    return 2
