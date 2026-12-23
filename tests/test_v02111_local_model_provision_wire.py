# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 P3 — model provisioning wired into the install and the container.

Pins: the ``local_models`` compose service mounts ``/models`` (read-only,
source ``${VCT_LOCAL_MODELS_SOURCE:-local_models}``) beside the read-only
Ollama store, and every registry row's container path is ``/models/<file>``
whatever its sources; install states ``/models`` as a host directory in
``infrastructure/.env`` and creates it; the host-side resolution of that
directory and of the mounted Ollama store; the ``provision`` callable
:func:`vco_lib.local_models_ops.ensure` takes (ProvisionError → PullFailed, a blob
hardlinked — or copied — from the mounted store into ``/models``, a store the
host cannot read falling through to the download, an ``hf`` row placed by
sha256 and skipped on a re-run, one log line per placed row saying how and at
what cost); ``ensure`` reloads the server once after placing files; step 7,
the launcher's ensure and the retry hand missing models to it.

No test reaches huggingface.co, a container runtime or a real server: ``hf``
files are served from loopback, the server is an in-process fake.
"""
from __future__ import annotations

import dataclasses
import hashlib
import http.server
import json
import os
import sys
import threading
from pathlib import Path
from typing import Any, Iterator

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from vco_lib import compose_env  # noqa: E402
from vco_lib import local_models_ops as op  # noqa: E402
from vco_lib.embedding_pull_plan import PullPlan  # noqa: E402
from vco_lib.local_model_server import preset as ps  # noqa: E402
from vco_lib.local_model_server import provision as pv  # noqa: E402
from vco_lib.local_model_server import provision_plan as pp  # noqa: E402
from vco_lib.local_model_server import provision_wire as pw  # noqa: E402
from vco_lib.local_model_server import registry  # noqa: E402
from vco_lib.service_adoption import config_mounts, load_compose_doc  # noqa: E402

COMPOSE = REPO_ROOT / "infrastructure" / "docker-compose.yml"
BASE = "http://127.0.0.1:19998"
QWEN = "qwen3-embedding:0.6b"
GEMMA = "gemma4:e4b"
KEY = pw.LOCAL_MODELS_SOURCE_KEY


# ── fakes ───────────────────────────────────────────────────────────────────


def _payload(seed: str, size: int = 5000) -> bytes:
    out = bytearray()
    n = 0
    while len(out) < size:
        out += hashlib.sha256(f"{seed}:{n}".encode()).digest()
        n += 1
    return bytes(out[:size])


def _sha(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


TINY = _payload("tiny-chat")
TINY_SPEC = registry.ModelSpec(
    id="tiny-chat:1b", role="chat", served_as="tiny-chat-1b", file="Tiny-1B.gguf",
    sources=(registry.Candidate("hf:vendor/Tiny-GGUF/Tiny-1B.gguf", _sha(TINY), len(TINY)),),
    context=4096, tier="test")
TINY_PATH = "/vendor/Tiny-GGUF/resolve/main/Tiny-1B.gguf"
#: An embedder shaped like the shipped qwen row: its Ollama blob first, then
#: a download of the SAME bytes.
EMBED = _payload("tiny-embed")
EMBED_SPEC = registry.ModelSpec(
    id="tiny-embed:1b", role="embed", served_as="tiny-embed-1b", file="tiny-embed.gguf",
    sources=(registry.Candidate("ollama-blob:tiny-embed:1b", _sha(EMBED), len(EMBED)),
             registry.Candidate("hf:vendor/Tiny-GGUF/Tiny-Embed.gguf", _sha(EMBED), len(EMBED))),
    context=16, tier="test")
EMBED_PATH = "/vendor/Tiny-GGUF/resolve/main/Tiny-Embed.gguf"


@pytest.fixture
def hub() -> Iterator[dict[str, Any]]:
    """A loopback stand-in for huggingface.co serving TINY and EMBED at their
    resolve paths (a path in ``state["missing"]`` answers 404)."""
    state: dict[str, Any] = {"requests": [], "missing": set()}
    files = {TINY_PATH: TINY, EMBED_PATH: EMBED}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 — the stdlib's name
            state["requests"].append(self.path)
            body = files.get(self.path)
            if body is None or self.path in state["missing"]:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_a: Any) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state["url"] = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()


class FakeServer:
    """The router's ``/v1/models``: ``readable`` served names carry a
    ``context_length`` (their file could be read at start); after
    ``reload()`` the names in ``placed`` become readable — a file placed
    while the router runs is listed only after a restart."""

    def __init__(self, readable: set[str]) -> None:
        self.readable = set(readable)
        self.placed: set[str] = set()
        self.reloads = 0

    def get_json(self, url: str, timeout: float) -> Any:
        assert url == f"{BASE}/v1/models", url
        data = []
        for spec in registry.load_registry():
            entry: dict[str, Any] = {"id": spec.served_as, "owned_by": "llamacpp"}
            if spec.served_as in self.readable:
                entry["context_length"] = spec.context
            data.append(entry)
        return {"object": "list", "data": data}

    def reload(self) -> None:
        self.reloads += 1
        self.readable |= self.placed


def _store_with_blob(store: Path, spec: registry.ModelSpec, payload: bytes) -> Path:
    """An Ollama store whose manifest pins ``spec``'s blob source, holding
    ``payload`` as that blob."""
    candidate = spec.sources[0]
    manifest = pp.manifest_path(store, pp.parse_source(candidate.location, spec))
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"layers": [{
        "mediaType": pp.MODEL_LAYER_TYPE, "digest": f"sha256:{candidate.sha256}", "size": candidate.size_bytes}]}))
    blob = pp.blob_path(store, candidate.sha256)
    blob.parent.mkdir(parents=True, exist_ok=True)
    blob.write_bytes(payload)
    return blob


def _qwen() -> registry.ModelSpec:
    spec = registry.lookup(QWEN)
    assert spec is not None and spec.sources[0].location.startswith("ollama-blob:")
    return spec


def _snapshot(store: Path) -> list[tuple[str, int, int]]:
    """The store's names, sizes and inodes (what a read-only use must not change)."""
    return sorted((str(p.relative_to(store)), p.stat().st_size, p.stat().st_ino)
                  for p in store.rglob("*") if p.is_file())


# ── the compose mounts ──────────────────────────────────────────────────────


def test_the_service_mounts_models_read_only_beside_the_read_only_store():
    svc = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]["local_models"]
    assert f"${{{KEY}:-local_models}}:{ps.MODELS_MOUNT}:ro" in svc["volumes"]
    assert f"${{{pw.OLLAMA_DATA_SOURCE_KEY}:-ollama_data}}:{ps.OLLAMA_STORE_MOUNT}:ro" in svc["volumes"]
    top = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["volumes"]
    assert top["local_models"] == {"name": pw.LOCAL_MODELS_VOLUME}


def test_every_rows_container_path_is_under_models_whatever_its_sources():
    """One path per row: the router reads ``/models/<file>`` whether the file
    came from an Ollama blob or a download (the store mount holds no model
    the router reads).

    RED-PROOF: the pre-change ``container_model_path`` gave the blob rows
    ``/root/.ollama/models/blobs/sha256-<digest>``."""
    for spec in registry.load_registry():
        assert ps.container_model_path(spec) == f"{ps.MODELS_MOUNT}/{spec.file}", spec.id
    blob_only = dataclasses.replace(EMBED_SPEC, sources=EMBED_SPEC.sources[:1])
    assert ps.container_model_path(blob_only) == ps.container_model_path(EMBED_SPEC) == "/models/tiny-embed.gguf"


def test_the_models_mount_renders_a_named_volume_by_default_and_a_bind_from_install():
    doc = load_compose_doc(COMPOSE, {})
    assert doc is not None
    mounts = config_mounts(doc["services"]["local_models"], doc.get("volumes") or {})
    assert (mounts[ps.MODELS_MOUNT].kind, mounts[ps.MODELS_MOUNT].source) == ("volume", pw.LOCAL_MODELS_VOLUME)
    doc = load_compose_doc(COMPOSE, {KEY: "/srv/vco/local-models"})
    assert doc is not None
    m = config_mounts(doc["services"]["local_models"], doc.get("volumes") or {})[ps.MODELS_MOUNT]
    assert (m.kind, m.source) == ("bind", "/srv/vco/local-models")


# ── install states /models as a host directory and creates it ──────────────


def test_install_states_the_default_directory_and_creates_it(tmp_path, monkeypatch):
    monkeypatch.delenv(KEY, raising=False)
    infra = tmp_path / "infrastructure"
    env = compose_env.compose_substitution_env({}, infra_dir=infra)
    assert env[KEY] == str(pw.default_local_models_dir())
    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path / "state"))
    ok, msg = compose_env.write_infrastructure_env(infra, {})
    assert ok, msg
    assert f"{KEY}={tmp_path / 'state' / 'local-models'}" in (infra / ".env").read_text().splitlines()
    assert (tmp_path / "state" / "local-models").is_dir()


def test_install_keeps_the_directory_the_file_already_names(tmp_path, monkeypatch):
    monkeypatch.delenv(KEY, raising=False)
    infra = tmp_path / "infrastructure"
    infra.mkdir()
    (infra / ".env").write_text(f"{KEY}={tmp_path / 'mine'}\nOTHER=1\n")
    ok, msg = compose_env.write_infrastructure_env(infra, {})
    assert ok, msg
    text = (infra / ".env").read_text()
    assert text.count(f"{KEY}=") == 1 and f"{KEY}={tmp_path / 'mine'}" in text and "OTHER=1" in text
    assert (tmp_path / "mine").is_dir()


def test_an_exported_value_wins_and_is_not_written(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY, str(tmp_path / "exported"))
    assert KEY not in compose_env.compose_substitution_env({}, infra_dir=tmp_path)


# ── host-side resolution ────────────────────────────────────────────────────


def test_local_models_dir_reads_the_env_file_and_refuses_what_it_cannot_write(tmp_path):
    infra = tmp_path / "infrastructure"
    infra.mkdir()
    with pytest.raises(pp.ProvisionError, match="install.py --update"):
        pw.local_models_dir(infra, {})
    (infra / ".env").write_text(f"{KEY}=first\n{KEY}='{tmp_path / 'models dir'}'\n")
    assert pw.local_models_dir(infra, {}) == tmp_path / "models dir"  # last wins, quotes stripped
    assert pw.local_models_dir(infra, {KEY: "./rel"}) == infra / "rel"  # the shell env wins
    assert pw.local_models_dir(infra, {KEY: "~/m"}) == Path(os.path.expanduser("~/m"))
    with pytest.raises(pp.ProvisionError, match="names a container volume"):
        pw.local_models_dir(infra, {KEY: "some_volume"})


def test_models_mount_names_the_host_directory_or_the_volume_compose_mounts(tmp_path):
    """The launcher's Volume location row shows THIS (review L2-M1): the
    host directory when the knob names one, the stand-in volume only when
    that really is the mount. Same precedence as :func:`local_models_dir`.

    RED-PROOF: ``models_mount`` did not exist before the fix."""
    infra = tmp_path / "infrastructure"
    infra.mkdir()
    (infra / "docker-compose.yml").write_text(COMPOSE.read_text(encoding="utf-8"), encoding="utf-8")
    # unset -> compose's default key -> the stand-in volume (key AND real name)
    stand_in = {"kind": "volume", "volume_key": pw.LOCAL_MODELS_VOLUME_KEY,
                "volume": pw.LOCAL_MODELS_VOLUME}
    assert pw.models_mount(infra, {}) == stand_in
    assert pw.models_mount(infra, {KEY: pw.LOCAL_MODELS_VOLUME_KEY}) == stand_in
    # a key the compose chain does not declare: compose refuses it, and so does this
    with pytest.raises(pp.ProvisionError, match="my_models"):
        pw.models_mount(infra, {KEY: "my_models"})
    # the .env install writes (last wins) and the shell env over it
    (infra / ".env").write_text(f"{KEY}=first\n{KEY}='{tmp_path / 'models dir'}'\n")
    assert pw.models_mount(infra, {}) == {"kind": "bind", "path": str(tmp_path / "models dir")}
    assert pw.models_mount(infra, {KEY: "./rel"}) == {"kind": "bind", "path": str(infra / "rel")}
    # nothing is created
    assert not (tmp_path / "models dir").exists()


def test_the_models_mount_volume_key_matches_the_compose_file():
    """``LOCAL_MODELS_VOLUME_KEY`` is the knob's compose default and the
    top-level key carrying ``LOCAL_MODELS_VOLUME`` (the Rust copy of the
    name is pinned by ``storage_ux``'s parity test)."""
    doc = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    mount = f"${{{KEY}:-{pw.LOCAL_MODELS_VOLUME_KEY}}}:{ps.MODELS_MOUNT}:ro"
    assert mount in doc["services"]["local_models"]["volumes"]
    assert doc["volumes"][pw.LOCAL_MODELS_VOLUME_KEY] == {"name": pw.LOCAL_MODELS_VOLUME}


def test_the_models_mount_cli_prints_the_json_reply(tmp_path, capsys, monkeypatch):
    """The seam the launcher calls (``vco_lib_bridge::local_models_mount``)."""
    infra = tmp_path / "infrastructure"
    infra.mkdir()
    (infra / ".env").write_text(f"{KEY}={tmp_path / 'gguf'}\n")
    monkeypatch.delenv(KEY, raising=False)
    assert pw.main(["models-mount", "--infra-dir", str(infra), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "ok": True, "kind": "bind", "path": str(tmp_path / "gguf")}


def test_the_mounted_store_is_the_bind_sources_models_folder_or_unknown(tmp_path):
    source = str(tmp_path / "srv")  # a drive of its own on Windows
    assert pw.mounted_ollama_store(tmp_path, {pw.OLLAMA_DATA_SOURCE_KEY: source}) == (tmp_path / "srv" / "models").resolve()
    assert pw.mounted_ollama_store(tmp_path, {pw.OLLAMA_DATA_SOURCE_KEY: "vco_ollama_data"}) is None
    assert pw.mounted_ollama_store(tmp_path, {}) is None
    assert pw.is_host_path("C:\\models") and pw.is_host_path("./x") and not pw.is_host_path("vol")


# ── the provision callable (the adapter) ────────────────────────────────────


def test_an_hf_row_is_downloaded_verified_and_skipped_on_a_rerun(tmp_path, hub, monkeypatch):
    monkeypatch.setattr(pw, "_spec", lambda m: TINY_SPEC if m == TINY_SPEC.id else None)
    dest = tmp_path / "local-models"
    prov = pw.ModelProvisioner(dest=dest, hf_base_url=hub["url"])
    prov(TINY_SPEC.id)
    placed = dest / TINY_SPEC.file
    assert placed.read_bytes() == TINY and prov.results[TINY_SPEC.id].status == pv.STATUS_DOWNLOADED
    inode = placed.stat().st_ino
    prov(TINY_SPEC.id)  # idempotent: present and correct → nothing fetched, nothing rewritten
    assert prov.results[TINY_SPEC.id].status == pv.STATUS_PRESENT
    assert hub["requests"] == [TINY_PATH] and placed.stat().st_ino == inode
    assert sorted(p.name for p in dest.iterdir()) == [TINY_SPEC.file]  # no temp left


def test_a_failed_row_is_pull_failed_naming_why_and_nothing_is_placed(tmp_path, hub, monkeypatch):
    bad = dataclasses.replace(TINY_SPEC, sources=(dataclasses.replace(TINY_SPEC.sources[0], sha256="0" * 64),))
    monkeypatch.setattr(pw, "_spec", lambda m: bad)
    dest = tmp_path / "local-models"
    prov = pw.ModelProvisioner(dest=dest, hf_base_url=hub["url"])
    with pytest.raises(op.PullFailed, match="expected sha256 0000"):
        prov(bad.id)
    assert prov.results[bad.id].status == pv.STATUS_FAILED
    assert list(dest.iterdir()) == []


def test_a_provision_error_from_the_directory_becomes_pull_failed(monkeypatch):
    monkeypatch.setattr(pw, "_spec", lambda m: TINY_SPEC)

    def no_dir() -> Path:
        raise pp.ProvisionError("VCT_LOCAL_MODELS_SOURCE is not set")

    with pytest.raises(op.PullFailed, match="is not set"):
        pw.ModelProvisioner(dest=no_dir)(TINY_SPEC.id)


def test_unknown_and_unloadable_models_fail_without_touching_anything(tmp_path, monkeypatch):
    calls: list[Any] = []
    prov = pw.ModelProvisioner(dest=tmp_path, provision_fn=lambda *a, **k: calls.append(a) or ())
    with pytest.raises(op.PullFailed, match="not in VCO's model table"):
        prov("someone-elses-model:7b")
    monkeypatch.setattr(pw, "_spec", lambda m: dataclasses.replace(TINY_SPEC, loads_on_pinned_build=False))
    with pytest.raises(op.PullFailed):
        prov(TINY_SPEC.id)
    assert calls == [] and list(tmp_path.iterdir()) == []


def _embed_provisioner(monkeypatch, tmp_path: Path, hub: dict[str, Any], **kw: Any) -> tuple[Any, list[str]]:
    monkeypatch.setattr(pw, "_spec", lambda m: EMBED_SPEC if m == EMBED_SPEC.id else None)
    lines: list[str] = []
    kw.setdefault("hint_store", tmp_path / "no-other-store")
    prov = pw.ModelProvisioner(dest=tmp_path / "local-models", hf_base_url=hub["url"], out=lines.append, **kw)
    return prov, lines


def test_a_blob_row_is_hardlinked_from_the_mounted_store_into_models(tmp_path, hub, monkeypatch):
    """The blob is placed where the router reads it — ``/models`` — for free
    (a hardlink), the store is left as it was, nothing is downloaded, and the
    log line says so.

    RED-PROOF: the pre-change provisioner only checked the blob in the store
    (status ``already_present``, path = the blob) and placed nothing."""
    store = tmp_path / "ollama" / "models"
    blob = _store_with_blob(store, EMBED_SPEC, EMBED)
    before = _snapshot(store)
    prov, lines = _embed_provisioner(monkeypatch, tmp_path, hub, ollama_store=store)

    prov(EMBED_SPEC.id)

    placed = tmp_path / "local-models" / EMBED_SPEC.file
    result = prov.results[EMBED_SPEC.id]
    assert result.status == pv.STATUS_REUSED and result.path == str(placed)
    assert placed.stat().st_ino == blob.stat().st_ino, "the model file IS the blob (no bytes copied)"
    assert _snapshot(store) == before and hub["requests"] == []
    assert lines == [f"    {EMBED_SPEC.id}: hardlinked from the Ollama store (free: nothing copied or "
                     f"downloaded) -> {placed}: hardlink of {blob}"]


def test_a_blob_the_disk_refuses_to_link_is_copied_and_the_line_says_what_it_cost(tmp_path, hub, monkeypatch):
    import errno

    store = tmp_path / "ollama" / "models"
    blob = _store_with_blob(store, EMBED_SPEC, EMBED)
    prov, lines = _embed_provisioner(monkeypatch, tmp_path, hub, ollama_store=store)

    def refusing_link(src: Any, dst: Any) -> None:
        raise OSError(errno.EXDEV, os.strerror(errno.EXDEV))

    monkeypatch.setattr(os, "link", refusing_link)
    prov(EMBED_SPEC.id)

    placed = tmp_path / "local-models" / EMBED_SPEC.file
    assert prov.results[EMBED_SPEC.id].status == pv.STATUS_COPIED and placed.read_bytes() == EMBED
    assert placed.stat().st_ino != blob.stat().st_ino and hub["requests"] == []
    (line,) = lines
    assert "copied from the Ollama store (0 MB written: the disk layout refused a hardlink)" in line
    assert f"copy of {blob}" in line


def test_a_store_the_host_cannot_read_falls_through_to_the_download_and_says_why(tmp_path, hub, monkeypatch):
    """The mounted store is a named volume (``ollama_store=None``): the blob
    source is not used, the download is, and the line names the blob source,
    why it was not used, the cost and — when another store on the machine has
    the blob — how to reuse it instead."""
    other = tmp_path / "native" / ".ollama" / "models"
    _store_with_blob(other, EMBED_SPEC, EMBED)
    prov, lines = _embed_provisioner(monkeypatch, tmp_path, hub, ollama_store=None, hint_store=other)

    prov(EMBED_SPEC.id)

    placed = tmp_path / "local-models" / EMBED_SPEC.file
    assert prov.results[EMBED_SPEC.id].status == pv.STATUS_DOWNLOADED and placed.read_bytes() == EMBED
    assert hub["requests"] == [EMBED_PATH]
    (line,) = lines
    assert line.startswith(f"    {EMBED_SPEC.id}: downloaded 0 MB -> {placed}: from {hub['url']}{EMBED_PATH}; "
                           "not used: ollama-blob:library/tiny-embed:1b (")
    assert pw.NO_READABLE_STORE in line and ps.OLLAMA_STORE_MOUNT in line
    assert line.endswith(f". The Ollama store at {other} holds the blob (sha256-{EMBED_SPEC.sources[0].sha256}): "
                         f"point the container's store ({pw.OLLAMA_DATA_SOURCE_KEY}) at {other.parent} to reuse it")


def test_both_sources_missing_fails_loudly_naming_both(tmp_path, hub, monkeypatch):
    """No blob in the mounted store and no file on the hub: ``PullFailed``
    naming BOTH sources in order with their reasons (and the other store that
    has the blob); nothing is placed.

    RED-PROOF: the pre-change provisioner failed on the blob alone and never
    named a download source."""
    mounted = tmp_path / "mounted" / "models"
    mounted.mkdir(parents=True)
    other = tmp_path / "native" / ".ollama" / "models"
    _store_with_blob(other, EMBED_SPEC, EMBED)
    hub["missing"].add(EMBED_PATH)
    prov, lines = _embed_provisioner(monkeypatch, tmp_path, hub, ollama_store=mounted, hint_store=other)

    with pytest.raises(op.PullFailed) as ei:
        prov(EMBED_SPEC.id)

    text = str(ei.value)
    assert text.startswith(f"model {EMBED_SPEC.id!r}: none of its 2 sources provided {EMBED_SPEC.file} — ")
    first = text.index("[1] ollama-blob:library/tiny-embed:1b: ")
    second = text.index("[2] hf:vendor/Tiny-GGUF/Tiny-Embed.gguf: ")
    assert first < second and str(mounted) in text[first:second] and "HTTP 404" in text[second:]
    assert str(other) in text and pw.OLLAMA_DATA_SOURCE_KEY in text and str(other.parent) in text
    assert prov.results[EMBED_SPEC.id].status == pv.STATUS_FAILED and lines == []
    assert not (tmp_path / "local-models" / EMBED_SPEC.file).exists()

    with pytest.raises(op.PullFailed, match=ps.OLLAMA_STORE_MOUNT):  # a named-volume store says so
        _embed_provisioner(monkeypatch, tmp_path, hub, ollama_store=None)[0](EMBED_SPEC.id)


@pytest.mark.real_model_provisioning
def test_the_machine_provisioner_reads_the_installs_mounts(tmp_path, monkeypatch):
    monkeypatch.delenv(KEY, raising=False)
    monkeypatch.delenv(pw.OLLAMA_DATA_SOURCE_KEY, raising=False)
    infra = tmp_path / "infrastructure"
    infra.mkdir()
    (infra / ".env").write_text(f"{KEY}={tmp_path / 'lm'}\n{pw.OLLAMA_DATA_SOURCE_KEY}={tmp_path / 'o'}\n")
    prov = pw.machine_provisioner(tmp_path)
    assert prov.ollama_store == tmp_path / "o" / "models"
    assert callable(prov.dest) and prov.dest() == tmp_path / "lm"


def test_tests_get_a_refusing_machine_provisioner():
    with pytest.raises(op.PullFailed, match="blocked in tests"):
        pw.machine_provisioner(REPO_ROOT)(GEMMA)


# ── ensure: one reload after placing files, then the listing decides ────────


def test_ensure_reloads_once_after_placing_and_verifies_the_listing():
    gemma = registry.lookup(GEMMA)
    assert gemma is not None
    fake = FakeServer(readable={_qwen().served_as})
    placed: list[str] = []

    def provision(model: str) -> None:
        placed.append(model)
        fake.placed.add(gemma.served_as)

    res = op.ensure(BASE, [QWEN, GEMMA], http=fake, out=lambda _l: None,
                    provision=provision, after_provision=fake.reload)
    assert placed == [GEMMA] and res.pulled == [GEMMA] and not res.failed
    assert fake.reloads == 1


def test_ensure_does_not_reload_when_nothing_was_placed():
    fake = FakeServer(readable={_qwen().served_as})

    def provision(model: str) -> None:
        raise op.PullFailed("no such file on the hub")

    res = op.ensure(BASE, [QWEN, GEMMA], http=fake, out=lambda _l: None,
                    provision=provision, after_provision=fake.reload)
    assert fake.reloads == 0 and "no such file" in res.failed[GEMMA]


def test_a_reload_that_fails_still_ends_in_a_loud_failure_naming_the_file():
    fake = FakeServer(readable={_qwen().served_as})

    def reload_fails() -> None:
        raise op.OllamaNotReadyError(BASE, 1.0)

    res = op.ensure(BASE, [GEMMA], http=fake, out=lambda _l: None,
                    provision=lambda _m: None, after_provision=reload_fails)
    assert res.pulled == [] and "does not list it as readable" in res.failed[GEMMA]
    assert "/models/" in res.failed[GEMMA] and "install.py --update" in res.failed[GEMMA]


def test_reload_restarts_only_through_the_owned_restart_and_waits_for_it(tmp_path):
    fake = FakeServer(readable=set())
    lines: list[str] = []
    seen: list[Any] = []
    op.reload_owned_server(tmp_path, "podman", None, BASE, http=fake, out=lines.append,
                           restart=lambda *a: seen.append(a) or (op.RESTARTED, "restarted vco_ollama"))
    assert seen == [(tmp_path, "podman", None)] and "restarted vco_ollama" in lines[0]
    op.reload_owned_server(tmp_path, "podman", None, "http://127.0.0.1:1", http=fake, out=lines.append,
                           restart=lambda *a: (op.NOT_OWNED, "adopted, left alone"))
    assert "left alone" in lines[-1]  # no wait on a server VCO did not restart


# ── the launcher's ensure + install step 7 hand missing models over ────────


def test_ensure_for_machine_provisions_and_reports_how(tmp_path, monkeypatch, hub):
    from vco_lib import service_endpoints

    monkeypatch.setattr(service_endpoints, "machine_service_urls", lambda _db=None: {"ollama_url": BASE})
    gemma = registry.lookup(GEMMA)
    assert gemma is not None
    # The gemma row, but its bytes are the tiny file the loopback hub serves.
    stand_in = dataclasses.replace(TINY_SPEC, id=GEMMA, served_as=gemma.served_as)
    monkeypatch.setattr(pw, "_spec", lambda m: stand_in if m == GEMMA else registry.lookup(m))
    fake = FakeServer(readable={_qwen().served_as})
    fake.placed.add(gemma.served_as)  # listed as readable once the server reloads
    prov = pw.ModelProvisioner(dest=tmp_path / "lm", hf_base_url=hub["url"])
    out = op.ensure_for_machine(PullPlan(embedding=(QWEN,), inference=(GEMMA,)), tmp_path,
                                quiet=True, http=fake, provision=prov, after_provision=fake.reload)
    assert out["ok"], out
    assert out["present"] == [QWEN] and out["pulled"] == [GEMMA] and fake.reloads == 1
    assert out["provisioned"][GEMMA].startswith(f"{pv.STATUS_DOWNLOADED}: from {hub['url']}")
    assert (tmp_path / "lm" / stand_in.file).read_bytes() == TINY
    assert op.provisioned_summary(lambda _m: None) == {}  # a plain callable reports nothing


def test_ensure_for_machine_defaults_to_the_machine_provisioner(tmp_path, monkeypatch):
    from vco_lib import service_endpoints

    monkeypatch.setattr(service_endpoints, "machine_service_urls", lambda _db=None: {"ollama_url": BASE})
    out = op.ensure_for_machine(PullPlan(embedding=(QWEN,), inference=(GEMMA,)), tmp_path,
                                quiet=True, http=FakeServer(readable={_qwen().served_as}))
    assert not out["ok"] and "blocked in tests" in out["failed"][GEMMA]  # it WAS handed over
    assert out["deferral"] == op.PULL_FAILED_CID and out["provisioned"] == {}


def test_install_step_7_hands_missing_models_to_the_machine_provisioner(monkeypatch, tmp_path):
    import install
    from vco_lib.deferral_report import DeferralReport

    fake = FakeServer(readable={_qwen().served_as})
    gemma = registry.lookup(GEMMA)
    assert gemma is not None
    asked: list[Any] = []

    def machine_provision(root, base, **kw):
        asked.append((root, base, kw["runtime"](), kw["row"]()))

        def provision(model: str) -> None:
            fake.placed.add(gemma.served_as)
        return provision, fake.reload

    monkeypatch.setattr(op, "machine_provision", machine_provision)
    monkeypatch.setattr(op, "UrllibHttp", lambda **_kwargs: fake)
    monkeypatch.setattr(op.time, "sleep", lambda _s: None)
    monkeypatch.setattr(install, "HEALTH_TIMEOUT", 0)
    monkeypatch.setattr(install, "_service_endpoint_urls", lambda: {"ollama_url": BASE, "code_embed_url": None})
    monkeypatch.setattr(install, "_log_install_event", lambda *a, **k: None)
    monkeypatch.setattr(install, "_inference_models_for_capability", lambda _s: [])
    monkeypatch.setattr(install._embedding_pull_plan, "plan_for_install",
                        lambda *a, **k: PullPlan(embedding=(QWEN,), inference=(GEMMA,)))
    monkeypatch.setitem(install._SERVICE_ENDPOINTS, "rows", {})
    monkeypatch.setitem(install._SERVICE_ENDPOINTS, "ollama_owed", False)
    report = DeferralReport()
    sysinfo = type("S", (), {"container_cmd": "podman"})()
    assert install._ollama_models_step({}, sysinfo, report) is None
    assert asked == [(install.PROJECT_ROOT, BASE, "podman", None)]
    assert fake.reloads == 1 and not report.has_condition(op.PULL_FAILED_CID)
