# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 P3 — model files are placed by sha256 (``vco_lib.local_model_server.provision``).

Pins the owner decisions of the llama.cpp migration's provisioning phase:

* a file that is already there with the pinned digest is left alone (a second
  run is a no-op);
* an ``ollama-blob`` row is reused by HARDLINK (a copy only when the
  filesystem refuses the link) and never downloads anything; the Ollama store
  is read and never written — an autouse fixture snapshots it before and after
  EVERY test in this module and fails on any difference in name, bytes, mode
  or inode;
* an ``hf`` row is downloaded into a temporary file in the SAME directory,
  verified against the row's sha256 AND size, and renamed into place only
  then; any failure leaves no temporary file and no target;
* a wrong digest is refused and reported with the row, the expected digest and
  the one received; an existing wrong file is never overwritten unless
  ``--replace`` is given; an unknown source kind or a malformed row fails
  loudly and nothing is guessed;
* ``--dry-run`` writes nothing and opens no connection; ``--json`` has one shape.

Fakes only: an Ollama store with the real manifest/blob layout under
``tmp_path``, and a loopback HTTP server standing in for huggingface.co. No
test reaches a real server or the network.
"""
from __future__ import annotations

import errno
import hashlib
import http.client
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator, Optional

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from vco_lib.local_model_server import provision as pv  # noqa: E402
from vco_lib.local_model_server import provision_plan as pp  # noqa: E402
from tests.common.child_env import child_env  # noqa: E402
from vco_lib.local_model_server import registry  # noqa: E402

QWEN = "qwen3-embedding:0.6b"
JINA = "acme/jina-embeddings-v2-base-code:latest"
CHAT = "qwen3.5:9b"
GEMMA = "gemma4:e4b"
CHAT_FILE = "Chat-9B-Q4_K_M.gguf"
CHAT_SOURCE = "hf:vendor/Chat-9B-GGUF/Chat-9B-Q4_K_M.gguf"
#: An ``hf`` source with a hyphenated file name, for the URL test only.
JINA_HF = "hf:vendor/jina-code-GGUF/jina-code-Q8_0.gguf"
#: What the hub is asked for a row: ``/<namespace>/<repo>/resolve/<revision>/<file>``.
CHAT_PATH = "/vendor/Chat-9B-GGUF/resolve/main/" + CHAT_FILE
GEMMA_PATH = "/vendor/Chat-E4B-GGUF/resolve/main/Chat-E4B-Q4_K_M.gguf"


def _resolve_path(source: str) -> str:
    """The request path a ``hf:<namespace>/<repo>/<file>`` row is fetched from."""
    namespace_repo, _, file = source[3:].rpartition("/")
    return f"/{namespace_repo}/resolve/main/{file}"
MODEL_LAYER = "application/vnd.ollama.image.model"


# ── fakes: bytes, an Ollama store, a loopback stand-in for huggingface.co ──


def _sha(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _payload(seed: str, size: int = 9000) -> bytes:
    """Deterministic bytes with no repeated 4 MiB block (so a digest is checked
    across read-chunk boundaries, not within one)."""
    out = bytearray()
    counter = 0
    while len(out) < size:
        out += hashlib.sha256(f"{seed}:{counter}".encode()).digest()
        counter += 1
    return bytes(out[:size])


def _embed_row(model_id: str, payload: bytes, tag: str) -> dict[str, Any]:
    short = model_id.split("/")[-1].split(":")[0]
    return {
        "id": model_id,
        "role": "embed",
        "served_as": f"{short}-served",
        "file": f"{short}.gguf",
        "sha256": _sha(payload),
        "size_bytes": len(payload),
        "source": f"ollama-blob:{tag}",
        "aliases": ["alias-" + short],
        "dim": 4,
        "slot": f"{short.replace('-', '_')}_embed",
        "context": 16,
        "ubatch": 16,
        "batch": 16,
        "pooling": "mean",
        "embd_normalize": 2,
        "tier": "test",
    }


def _chat_row(model_id: str, payload: bytes, source: str, file: str) -> dict[str, Any]:
    return {
        "id": model_id,
        "role": "chat",
        "served_as": f"{model_id.replace('.', '-').replace(':', '-')}-served",
        "file": file,
        "sha256": _sha(payload),
        "size_bytes": len(payload),
        "source": source,
        "context": 8192,
        "tier": "test",
    }


def _write_blob(store: Path, digest: str, payload: bytes, mode: int = 0o640) -> Path:
    blob = pp.blob_path(store, digest)
    blob.parent.mkdir(parents=True, exist_ok=True)
    blob.write_bytes(payload)
    blob.chmod(mode)
    return blob


def _write_manifest(store: Path, tag: str, layers: list[dict[str, Any]]) -> Path:
    name, _, version = tag.rpartition(":")
    namespace, _, short = name.rpartition("/")
    if not namespace:
        namespace, short = "library", name
    path = store / "manifests" / pp.OLLAMA_REGISTRY_HOST / namespace / short / version
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "schemaVersion": 2,
        "mediaType": "application/vnd.docker.distribution.manifest.v2+json",
        "config": {"mediaType": "application/vnd.docker.container.image.v1+json",
                   "digest": f"sha256:{_sha(b'config')}", "size": 6},
        "layers": layers,
    }), encoding="utf-8")
    return path


def _model_layer(payload: bytes) -> dict[str, Any]:
    return {"mediaType": MODEL_LAYER, "digest": f"sha256:{_sha(payload)}", "size": len(payload)}


_PARAMS_LAYER = {"mediaType": "application/vnd.ollama.image.params",
                 "digest": f"sha256:{_sha(b'params')}", "size": 6}


class FakeHub:
    """Answers ``GET /<namespace>/<repo>/resolve/main/<file>`` from a directory.

    Knobs: ``status[path]`` answers that HTTP status; ``send[path]`` is how
    many bytes of the file to send before closing while advertising the FULL
    length (a truncated download); ``advertise[path]`` overrides the
    Content-Length header. ``requests`` records every path asked for."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.requests: list[str] = []
        self.status: dict[str, int] = {}
        self.send: dict[str, int] = {}
        self.advertise: dict[str, int] = {}
        self.url = ""

    def _file(self, path: str) -> Path:
        """``/<namespace>/<repo>/resolve/<revision>/<file>`` → the file on disk."""
        namespace_repo, _, rest = path.lstrip("/").partition("/resolve/")
        return self.root / namespace_repo / rest.rpartition("/")[2]

    def answer(self, path: str) -> tuple[int, bytes, Optional[int]]:
        code = self.status.get(path, 200)
        body = b""
        if code == 200:
            try:
                body = self._file(path).read_bytes()
            except OSError:
                code = 404
        length: Optional[int] = None
        if path in self.send:
            body = body[: self.send[path]]
            length = self._file(path).stat().st_size
        if path in self.advertise:
            length = self.advertise[path]
        return code, body, length


def _handler_for(hub: FakeHub) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A001 — keep test output quiet
            return

        def do_GET(self) -> None:  # noqa: N802 — http.server API
            hub.requests.append(self.path)
            status, body, length = hub.answer(self.path)
            self.send_response(status)
            self.send_header("Content-Length", str(len(body) if length is None else length))
            self.end_headers()
            self.wfile.write(body)
            if length is not None and length > len(body):
                self.close_connection = True  # the line dropped mid-body

    return Handler


@contextmanager
def _fake_hub(root: Path) -> Iterator[FakeHub]:
    hub = FakeHub(root)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler_for(hub))
    server.daemon_threads = True
    hub.url = f"http://127.0.0.1:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield hub
    finally:
        server.shutdown()
        server.server_close()


@dataclass
class World:
    """Three model rows, their blobs and manifests in a fake Ollama store,
    their files on the fake hub, and the raw table they come from."""

    store: Path
    dest: Path
    hub: FakeHub
    table: dict[str, dict[str, Any]]
    bytes: dict[str, bytes]
    #: The registry module's committed-table loader (what ``shipped_rows`` restores).
    shipped: Any = None

    def specs(self, *model_ids: str) -> tuple[registry.ModelSpec, ...]:
        """The rows named, or the whole table in its order when none is."""
        return registry.parse_registry({"schema": 1, "model": [dict(self.table[i]) for i in model_ids or self.table]})

    def spec(self, model_id: str, **changes: Any) -> registry.ModelSpec:
        row = dict(self.table[model_id])
        row.update(changes)
        return registry.parse_registry({"schema": 1, "model": [row]})[0]

    def target(self, model_id: str) -> Path:
        return self.dest / str(self.table[model_id]["file"])


def _world(tmp_path: Path) -> World:
    store = tmp_path / "ollama-store"
    qwen, jina = _payload("qwen"), _payload("jina")
    big, small = _payload("chat", 4 * 1024 * 1024 + 123), _payload("small")
    for payload in (qwen, jina):
        _write_blob(store, _sha(payload), payload)
    # A params layer comes first: the model layer is found by type, not position.
    _write_manifest(store, "library/qwen3-embedding:0.6b", [_PARAMS_LAYER, _model_layer(qwen)])
    _write_manifest(store, JINA, [_model_layer(jina)])
    root = tmp_path / "hub"
    for path, payload in ((CHAT_SOURCE[3:], big), ("vendor/Chat-E4B-GGUF/Chat-E4B-Q4_K_M.gguf", small)):
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(payload)
    table = {
        QWEN: _embed_row(QWEN, qwen, "qwen3-embedding:0.6b"),
        JINA: _embed_row(JINA, jina, JINA),
        CHAT: _chat_row(CHAT, big, CHAT_SOURCE, CHAT_FILE),
        GEMMA: _chat_row(GEMMA, small, "hf:vendor/Chat-E4B-GGUF/Chat-E4B-Q4_K_M.gguf", "Chat-E4B-Q4_K_M.gguf"),
    }
    return World(store, tmp_path / "models", FakeHub(root), table,
                 {QWEN: qwen, JINA: jina, CHAT: big, GEMMA: small})


def _snapshot(root: Path) -> dict[str, tuple[Any, ...]]:
    """Every entry under ``root``: a file's size, sha256, mode and inode; a
    directory's mode. Link counts are not in it — a hardlink adds a NAME
    elsewhere; the store's own names, bytes, modes and inodes are what must
    never change."""
    out: dict[str, tuple[Any, ...]] = {}
    for path in sorted(root.rglob("*")):
        info = path.stat()
        rel = str(path.relative_to(root))
        out[rel] = (info.st_size, _sha(path.read_bytes()), info.st_mode, info.st_ino) if path.is_file() \
            else (info.st_mode,)
    return out


@pytest.fixture(autouse=True)
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    """The fake world for every test, with the Ollama-store invariant: the
    store is byte-identical (names, bytes, modes, inodes) before and after."""
    w = _world(tmp_path)
    w.shipped = registry.load_registry
    with _fake_hub(w.hub.root) as hub:
        w.hub = hub
        # No test may reach the real host: the provisioner is pointed at the fake.
        monkeypatch.setattr(pv, "HF_BASE_URL", hub.url)
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        # Nor this machine's own Ollama store: a command line run without
        # --ollama-store reads $OLLAMA_MODELS first.
        monkeypatch.setenv("OLLAMA_MODELS", str(tmp_path / "no-default-store"))
        # The command line reads the registry module's loader, so the command
        # line under test sees THIS world's rows (request ``shipped_rows`` for
        # the committed table).
        monkeypatch.setattr(registry, "load_registry", w.specs)
        before = _snapshot(w.store)
        yield w
        after = _snapshot(w.store)
    if after != before:
        changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
        pytest.fail(f"the Ollama store changed during the test: {changed}")


# ── small assertion helpers ────────────────────────────────────────────────


def _no_temp_files(dest: Path) -> None:
    if dest.exists():
        leftovers = [p.name for p in dest.iterdir() if p.name.endswith(".part") or p.name.startswith(".")]
        assert leftovers == [], f"temporary files left behind: {leftovers}"


def _contents(dest: Path) -> dict[str, tuple[bytes, int, int]]:
    return {p.name: (p.read_bytes(), p.stat().st_ino, p.stat().st_mtime_ns)
            for p in sorted(dest.iterdir())} if dest.exists() else {}


def _failed(result: pv.Result) -> pv.Result:
    assert result.status == "failed", result
    return result


def _refuses(result: pv.Result, spec: registry.ModelSpec, received_sha: str) -> None:
    """The refusal names the row, the expected digest and the one received."""
    text = _failed(result).detail
    assert repr(spec.id) in text
    assert spec.sha256 in text
    assert received_sha in text


@pytest.fixture
def dest(world: World) -> Path:
    return world.dest


@pytest.fixture
def shipped_rows(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the command line read the COMMITTED ``model_registry.toml`` again."""
    monkeypatch.setattr(registry, "load_registry", world.shipped)


# ── 1. already present ─────────────────────────────────────────────────────


def test_a_file_with_the_pinned_digest_is_left_alone(world: World, dest: Path):
    target = world.target(QWEN)
    target.parent.mkdir(parents=True)
    blob = pp.blob_path(world.store, world.spec(QWEN).sha256)
    os.link(blob, target)
    stamp = target.stat().st_mtime_ns

    result, = pv.provision(world.specs(QWEN), dest=dest, ollama_store=world.store)

    assert result.status == "already_present" and result.model_id == QWEN
    assert target.read_bytes() == world.bytes[QWEN]
    assert target.stat().st_mtime_ns == stamp, "a present file is not rewritten"
    assert target.stat().st_ino == blob.stat().st_ino, "nor re-created"
    assert world.hub.requests == []
    _no_temp_files(dest)


def test_one_different_byte_means_the_file_is_not_present(world: World, dest: Path):
    """Presence is the whole sha256 of the whole file, never its size or a part."""
    spec = world.spec(QWEN)
    dest.mkdir(parents=True)
    (dest / spec.file).write_bytes(world.bytes[QWEN][:-1] + bytes([world.bytes[QWEN][-1] ^ 1]))

    result, = pv.provision(world.specs(QWEN), dest=dest, ollama_store=world.store)

    assert result.status == "failed"
    _no_temp_files(dest)


# ── 2. the Ollama blob: reuse by hardlink, copy only when the link is refused ──


def test_an_ollama_blob_is_reused_by_hardlink_and_nothing_is_downloaded(world: World, dest: Path):
    spec = world.spec(QWEN)
    blob = pp.blob_path(world.store, spec.sha256)

    results = pv.provision(world.specs(QWEN, JINA), dest=dest, ollama_store=world.store)

    assert [r.status for r in results] == ["reused_ollama_blob", "reused_ollama_blob"]
    for model_id in (QWEN, JINA):
        target = world.target(model_id)
        assert target.read_bytes() == world.bytes[model_id]
        assert target.stat().st_ino == pp.blob_path(world.store, world.spec(model_id).sha256).stat().st_ino, \
            "the model file IS the blob (shared inode)"
        assert target.stat().st_nlink == 2
        if os.name == "posix":
            assert target.stat().st_mode & 0o777 == 0o640, "a linked file keeps the blob's own mode"
    assert "hardlink of" in results[0].detail and str(blob) in results[0].detail
    assert world.hub.requests == [], "reusing a blob never downloads anything"
    _no_temp_files(dest)


def test_a_tag_without_a_namespace_is_librarys_and_one_with_it_is_not(world: World):
    steps = pp.plan(world.specs(QWEN, JINA), dest=world.dest, ollama_store=world.store)
    assert [s.blob for s in steps] == [pp.blob_path(world.store, world.spec(m).sha256) for m in (QWEN, JINA)]
    assert (world.store / "manifests" / pp.OLLAMA_REGISTRY_HOST / "library" / "qwen3-embedding" / "0.6b").is_file()
    assert (world.store / "manifests" / pp.OLLAMA_REGISTRY_HOST / "acme" / "jina-embeddings-v2-base-code" / "latest").is_file()


@pytest.mark.parametrize("code", [errno.EXDEV, errno.EPERM, errno.EACCES, errno.EOPNOTSUPP])
def test_the_blob_is_copied_when_the_filesystem_refuses_the_hardlink(
        world: World, dest: Path, monkeypatch: pytest.MonkeyPatch, code: int):
    spec = world.spec(QWEN)
    blob = pp.blob_path(world.store, spec.sha256)

    def refusing_link(src: Any, dst: Any) -> None:
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(os, "link", refusing_link)
    result, = pv.provision(world.specs(QWEN), dest=dest, ollama_store=world.store)

    assert result.status == "copied_ollama_blob", result
    assert "the filesystem refused the hardlink" in result.detail
    target = world.target(QWEN)
    assert target.read_bytes() == world.bytes[QWEN]
    assert target.stat().st_ino != blob.stat().st_ino, "a copy is a file of VCO's own"
    assert blob.stat().st_nlink == 1
    assert world.hub.requests == []
    _no_temp_files(dest)


@pytest.mark.parametrize("code", [errno.ENOENT, errno.ENOSPC, errno.EROFS])
def test_any_other_link_error_fails_and_never_becomes_a_copy(
        world: World, dest: Path, monkeypatch: pytest.MonkeyPatch, code: int):
    def failing_link(src: Any, dst: Any) -> None:
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(os, "link", failing_link)
    monkeypatch.setattr(pv, "_copy_exclusive", lambda *args: pytest.fail("a copy must not be attempted"))
    result, = pv.provision(world.specs(QWEN), dest=dest, ollama_store=world.store)

    assert repr(QWEN) in _failed(result).detail
    assert os.strerror(code) in result.detail
    assert not world.target(QWEN).exists()
    _no_temp_files(dest)


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name != "posix", reason="needs POSIX symlinks")
def test_the_copy_never_writes_through_a_name_planted_after_the_link_attempt(
        world: World, dest: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The temporary name is freed for ``os.link``; a symlink planted there
    before the fallback copy must be refused, never followed (O_EXCL)."""
    victim = tmp_path / "victim.txt"
    victim.write_bytes(b"someone else's file")

    def planting_link(src: Any, dst: Any) -> None:
        os.symlink(victim, dst)
        raise OSError(errno.EXDEV, os.strerror(errno.EXDEV))

    monkeypatch.setattr(os, "link", planting_link)
    result, = pv.provision(world.specs(QWEN), dest=dest, ollama_store=world.store)

    assert repr(QWEN) in _failed(result).detail
    assert victim.read_bytes() == b"someone else's file", "the copy wrote through the planted symlink"
    assert not world.target(QWEN).exists() and not world.target(QWEN).is_symlink()
    _no_temp_files(dest)


def _broken_store(world: World, tmp_path: Path, kind: str) -> tuple[Path, str]:
    """A store whose manifest of ``QWEN`` is wrong in one way; returns the
    store and the digest the refusal must name."""
    spec = world.spec(QWEN)
    store = tmp_path / f"store-{kind}"
    shutil.copytree(world.store, store)
    manifest = pp.manifest_path(store, pp.parse_source(spec.source, spec))
    other = _payload("other-bytes")
    if kind == "other digest":
        _write_manifest(store, "qwen3-embedding:0.6b", [_model_layer(other)])
        return store, _sha(other)
    if kind == "other size":
        _write_manifest(store, "qwen3-embedding:0.6b", [_PARAMS_LAYER, dict(_model_layer(world.bytes[QWEN]), size=1)])
    elif kind == "no model layer":
        _write_manifest(store, "qwen3-embedding:0.6b", [_PARAMS_LAYER])
    elif kind == "two model layers":
        _write_manifest(store, "qwen3-embedding:0.6b", [_model_layer(world.bytes[QWEN]), _model_layer(other)])
    elif kind == "no manifest":
        manifest.unlink()
    elif kind == "not json":
        manifest.write_text("{not json", encoding="utf-8")
    elif kind == "no blob file":
        pp.blob_path(store, spec.sha256).unlink()
    elif kind == "blob of another size":
        pp.blob_path(store, spec.sha256).write_bytes(world.bytes[QWEN][:-2])
    else:  # pragma: no cover
        raise AssertionError(kind)
    return store, spec.sha256


@pytest.mark.parametrize("kind", [
    "other digest", "other size", "no model layer", "two model layers",
    "no manifest", "not json", "no blob file", "blob of another size",
])
def test_a_store_that_does_not_pin_the_rows_bytes_is_not_used(
        world: World, dest: Path, tmp_path: Path, kind: str):
    """Every way the store can disagree with the row: the blob is NOT used,
    nothing is downloaded in its place, the row fails and says why."""
    spec = world.spec(QWEN)
    store, found = _broken_store(world, tmp_path, kind)

    result, = pv.provision(world.specs(QWEN), dest=dest, ollama_store=store)

    _refuses(result, spec, found)
    assert "qwen3-embedding:0.6b" in result.detail and "NOT used" in result.detail
    assert not world.target(QWEN).exists()
    assert world.hub.requests == []
    _no_temp_files(dest)


def test_a_blob_whose_bytes_are_not_its_digest_is_refused_before_it_is_linked(
        world: World, dest: Path, tmp_path: Path):
    """The manifest pins the row's digest but the file on disk holds other
    bytes: the digest of the BYTES decides, so nothing reaches the target."""
    spec = world.spec(QWEN)
    corrupt = _payload("corrupt", len(world.bytes[QWEN]))
    assert _sha(corrupt) != spec.sha256
    store = tmp_path / "store-corrupt"
    _write_manifest(store, "qwen3-embedding:0.6b", [_model_layer(world.bytes[QWEN])])
    blob = _write_blob(store, spec.sha256, corrupt)

    result, = pv.provision(world.specs(QWEN), dest=dest, ollama_store=store)

    _refuses(result, spec, _sha(corrupt))
    assert not world.target(QWEN).exists()
    assert blob.read_bytes() == corrupt and blob.stat().st_nlink == 1
    _no_temp_files(dest)


def test_an_ollama_row_that_is_absent_fails_without_a_store(world: World, dest: Path):
    result, = pv.provision(world.specs(QWEN), dest=dest)
    assert "--ollama-store" in _failed(result).detail
    assert not dest.exists()

    result, = pv.provision(world.specs(QWEN), dest=dest, ollama_store=dest / "no-such-store")
    assert "no readable manifest" in result.detail and str(dest / "no-such-store") in result.detail
    assert not dest.exists() and world.hub.requests == []


# ── 3. download: temporary file in the same directory, verify, rename ──────


def test_a_chat_file_is_downloaded_verified_and_renamed_into_place(world: World, dest: Path):
    spec = world.spec(CHAT)

    result, = pv.provision(world.specs(CHAT), dest=dest, ollama_store=world.store)

    assert result.status == "downloaded" and result.path == str(world.target(CHAT))
    assert result.detail == f"from {world.hub.url}{CHAT_PATH}"
    assert world.hub.requests == [CHAT_PATH]
    target = world.target(CHAT)
    assert _sha(target.read_bytes()) == spec.sha256 and target.stat().st_size == spec.size_bytes
    if os.name == "posix":
        assert target.stat().st_mode & 0o777 == 0o644, "a downloaded file is readable like any download"
    _no_temp_files(dest)


def test_a_download_is_staged_in_the_target_directory_before_it_is_renamed(
        world: World, dest: Path, monkeypatch: pytest.MonkeyPatch):
    seen: list[tuple[Path, bool]] = []
    real_replace = os.replace

    def spying_replace(src: Any, dst: Any) -> None:
        seen.append((Path(src), Path(dst).exists()))
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spying_replace)
    results = pv.provision(world.specs(GEMMA), dest=dest, ollama_store=world.store)
    assert [r.status for r in results] == ["downloaded"]

    (staged, existed), = seen
    assert staged.parent == dest and staged.name.endswith(".part"), "the temporary file sits beside the target"
    assert staged.name != world.spec(GEMMA).file and not existed, "the target did not exist before the rename"
    _no_temp_files(dest)


def test_the_rename_goes_through_the_atomic_home(world: World, dest: Path, monkeypatch: pytest.MonkeyPatch):
    """``_place`` hands the verified staged file to ``vco_lib.atomic`` — the
    ONE rename home — instead of rolling its own ``os.replace``. The download
    asks for the readable 0644 mode; the hardlink asks for NO mode, because
    chmod would change the Ollama store's file."""
    seen: list[tuple[Path, Path, Any]] = []
    real_home = pv.atomic_replace_staged

    def spying_home(staged: Path, target: Path, *, mode: Any = None) -> None:
        assert Path(staged).is_file(), "the home is handed the staged file, after verification"
        seen.append((Path(staged), Path(target), mode))
        real_home(staged, target, mode=mode)

    monkeypatch.setattr(pv, "atomic_replace_staged", spying_home)
    results = pv.provision(world.specs(GEMMA, QWEN), dest=dest, ollama_store=world.store)
    assert [r.status for r in results] == ["downloaded", "reused_ollama_blob"]

    assert len(seen) == 2, "every placed row's rename goes through the home"
    (g_staged, g_target, g_mode), (q_staged, q_target, q_mode) = seen
    assert g_target == world.target(GEMMA) and g_mode == 0o644
    assert g_staged.parent == dest and g_staged.name.endswith(".part") and g_staged != g_target
    assert q_target == world.target(QWEN) and q_mode is None, "a linked file keeps the blob's mode"
    assert q_staged.parent == dest and q_staged != q_target
    _no_temp_files(dest)


def test_a_download_whose_digest_differs_from_the_row_is_refused(world: World, dest: Path):
    """The hub serves a file of the right size whose bytes are not the pinned ones."""
    spec = world.spec(CHAT)
    other = bytearray(world.bytes[CHAT])
    other[2 * 1024 * 1024] ^= 0xFF  # inside the second read chunk
    path = CHAT_SOURCE[3:]
    (world.hub.root / path).write_bytes(bytes(other))

    result, = pv.provision(world.specs(CHAT), dest=dest, ollama_store=world.store)

    _refuses(result, spec, _sha(bytes(other)))
    assert "refused" in result.detail and str(spec.size_bytes) in result.detail
    assert not world.target(CHAT).exists(), "nothing is written into place"
    _no_temp_files(dest)


@pytest.mark.parametrize("sent", [0, 100, 4 * 1024 * 1024])
def test_a_truncated_download_is_refused(world: World, dest: Path, sent: int):
    """The line drops after ``sent`` bytes while the full length was advertised."""
    spec = world.spec(CHAT)
    world.hub.send[CHAT_PATH] = sent

    result, = pv.provision(world.specs(CHAT), dest=dest, ollama_store=world.store)

    assert result.status == "failed" and repr(CHAT) in result.detail and spec.sha256 in result.detail
    assert not world.target(CHAT).exists()
    _no_temp_files(dest)


def test_a_download_shorter_than_the_registry_says_is_refused(world: World, dest: Path):
    """A consistent but short body (the right length header, the wrong file)."""
    spec = world.spec(GEMMA)
    short = world.bytes[GEMMA][:-3]
    (world.hub.root / "vendor/Chat-E4B-GGUF/Chat-E4B-Q4_K_M.gguf").write_bytes(short)

    result, = pv.provision(world.specs(GEMMA), dest=dest, ollama_store=world.store)

    assert result.status == "failed" and f"{len(short)} bytes" in result.detail and spec.sha256 in result.detail
    assert not world.target(GEMMA).exists()
    _no_temp_files(dest)


@pytest.mark.parametrize("code", [404, 429, 500])
def test_an_http_error_is_refused(world: World, dest: Path, code: int):
    """No bytes, no target, and a message naming the row, its pinned digest and
    the status the hub answered."""
    spec = world.spec(CHAT)
    world.hub.status[CHAT_PATH] = code

    result, = pv.provision(world.specs(CHAT), dest=dest, ollama_store=world.store)

    assert f"model {CHAT!r}: could not obtain {CHAT_FILE}: HTTP {code}" in _failed(result).detail
    assert spec.sha256 in result.detail and str(spec.size_bytes) in result.detail
    assert not world.target(CHAT).exists()
    _no_temp_files(dest)


@pytest.mark.parametrize("failure, text", [
    (urllib.error.URLError("name or service not known"), "name or service not known"),
    (http.client.IncompleteRead(b"partial"), "IncompleteRead"),
    (ConnectionResetError("reset by peer"), "reset by peer"),
    (TimeoutError("timed out"), "timed out"),
])
def test_a_network_failure_leaves_nothing_behind(
        world: World, dest: Path, monkeypatch: pytest.MonkeyPatch, failure: BaseException, text: str):
    # What an earlier run killed mid-download (no in-process cleanup ran)
    # left behind: this run reclaims it even though its own download fails.
    killed = _stale_part(dest, world.spec(GEMMA).file)

    def failing_open(url: Any, timeout: Any = None) -> Any:
        raise failure

    monkeypatch.setattr(pv.urllib.request, "urlopen", failing_open)
    result, = pv.provision(world.specs(GEMMA), dest=dest, ollama_store=world.store)

    assert f"model {GEMMA!r}: could not obtain Chat-E4B-Q4_K_M.gguf: " in _failed(result).detail
    assert text in result.detail and world.spec(GEMMA).sha256 in result.detail
    assert not world.target(GEMMA).exists()
    assert not killed.exists(), "a killed run's stale .part must be swept"
    _no_temp_files(dest)


def _stale_part(dest: Path, file: str, *, rand: str = "abcd1234", age_s: float = 3600.0) -> Path:
    """A ``.part`` of the exact shape ``_place`` stages, back-dated."""
    dest.mkdir(parents=True, exist_ok=True)
    part = dest / f".{file}.{rand}.part"
    part.write_bytes(b"x" * 1024)
    past = time.time() - age_s
    os.utime(part, (past, past))
    return part


def test_a_killed_runs_part_file_is_swept_and_only_that(world: World, dest: Path):
    """The next run for a target reclaims a stale ``.<file>.<8>.part``; a
    fresh one (a live run's), another target's and other names stay."""
    file = world.spec(GEMMA).file
    stale = _stale_part(dest, file)
    fresh = _stale_part(dest, file, rand="efgh5678", age_s=0)
    others = [_stale_part(dest, "Other.gguf"), _stale_part(dest, file, rand="notmkstemp")]
    plain = dest / f"{file}.abcd1234.part"  # no leading dot: not this module's shape
    plain.write_bytes(b"user")
    os.utime(plain, (time.time() - 3600, time.time() - 3600))

    result, = pv.provision(world.specs(GEMMA), dest=dest, ollama_store=world.store)

    assert result.status == "downloaded"
    assert not stale.exists()
    for kept in (fresh, plain, *others):
        assert kept.exists(), kept.name


def test_the_part_file_is_registered_for_the_whole_placement(
        world: World, dest: Path, monkeypatch: pytest.MonkeyPatch):
    """The atexit net (``vco_lib.atomic._LIVE_TEMPS``) holds the ``.part``
    while the bytes are still arriving, not only during the rename."""
    from vco_lib import atomic

    seen: list[bool] = []
    real_stage = pv._stage

    def spying_stage(step: Any, tmp: Path, base: str) -> Any:
        seen.append(str(tmp) in atomic._LIVE_TEMPS)
        return real_stage(step, tmp, base)

    monkeypatch.setattr(pv, "_stage", spying_stage)
    result, = pv.provision(world.specs(GEMMA), dest=dest, ollama_store=world.store)

    assert result.status == "downloaded" and seen == [True]
    assert not [s for s in atomic._LIVE_TEMPS if s.startswith(str(dest))]
    _no_temp_files(dest)


def test_the_download_url_is_built_from_the_validated_repo_and_file(world: World):
    """No address exists in a row but ``repo/file``; the host is the module's
    one constant, the path is ``<repo>/resolve/<revision>/<file>``."""
    source = pp.parse_source(CHAT_SOURCE, world.spec(CHAT))
    assert pv.hf_url(source, "https://huggingface.co/") == "https://huggingface.co/vendor/Chat-9B-GGUF/resolve/main/" + CHAT_FILE
    assert pv.hf_url(pp.parse_source(JINA_HF, world.spec(JINA)), "https://huggingface.co") == \
        "https://huggingface.co/vendor/jina-code-GGUF/resolve/main/jina-code-Q8_0.gguf"


# ── an existing file with the WRONG digest ─────────────────────────────────


@pytest.mark.parametrize("model_id", [QWEN, CHAT])
def test_an_existing_file_with_the_wrong_digest_is_never_overwritten(
        world: World, dest: Path, model_id: str):
    spec = world.spec(model_id)
    dest.mkdir(parents=True)
    wrong = b"a file VCO did not place here"
    (dest / spec.file).write_bytes(wrong)
    before = _contents(dest)

    result, = pv.provision(world.specs(model_id), dest=dest, ollama_store=world.store)

    assert result.status == "failed"
    assert _sha(wrong) in result.detail and spec.sha256 in result.detail and "--replace" in result.detail
    assert _contents(dest) == before, "the wrong file is left exactly as it was"
    assert world.hub.requests == [], "nothing is fetched for a file that will not be replaced"
    _no_temp_files(dest)


def test_a_directory_at_the_target_is_left_alone(world: World, dest: Path):
    spec = world.spec(GEMMA)
    (dest / spec.file).mkdir(parents=True)

    result, = pv.provision(world.specs(GEMMA), dest=dest, ollama_store=world.store)
    assert "not a regular file" in _failed(result).detail and "--replace" not in result.detail
    result, = pv.provision(world.specs(GEMMA), dest=dest, ollama_store=world.store, replace=True)
    assert "not a regular file" in _failed(result).detail, "--replace does not reach a directory either"
    assert (dest / spec.file).is_dir() and list((dest / spec.file).iterdir()) == []
    assert world.hub.requests == [], "nothing is fetched for a target that cannot be replaced"


@pytest.mark.parametrize("model_id", [QWEN, CHAT])
def test_replace_puts_the_pinned_file_in_place_of_a_wrong_one(
        world: World, dest: Path, model_id: str):
    spec = world.spec(model_id)
    dest.mkdir(parents=True)
    (dest / spec.file).write_bytes(b"a file VCO did not place here")

    result, = pv.provision(world.specs(model_id), dest=dest, ollama_store=world.store, replace=True)

    assert result.status in ("downloaded", "reused_ollama_blob")
    assert result.detail.startswith("replaced the file that had the wrong digest; ")
    assert world.target(model_id).read_bytes() == world.bytes[model_id]
    _no_temp_files(dest)


def test_a_wrong_file_stays_when_the_replacement_itself_fails(world: World, dest: Path):
    """``--replace`` never deletes first: a failed download leaves the old file."""
    spec = world.spec(CHAT)
    dest.mkdir(parents=True)
    wrong = b"a file VCO did not place here"
    (dest / spec.file).write_bytes(wrong)
    world.hub.status[CHAT_PATH] = 500

    result, = pv.provision(world.specs(CHAT), dest=dest, ollama_store=world.store, replace=True)

    assert result.status == "failed"
    assert (dest / spec.file).read_bytes() == wrong
    _no_temp_files(dest)


def test_replacing_a_hardlinked_file_never_writes_through_the_link(world: World, dest: Path):
    """The model file IS the Ollama blob (one inode). Replacing it must swap
    the name, never write into the file — the store keeps its bytes and gets
    its link count back."""
    pv.provision(world.specs(QWEN), dest=dest, ollama_store=world.store)
    spec = world.spec(QWEN)
    blob = pp.blob_path(world.store, spec.sha256)
    assert blob.stat().st_nlink == 2
    new = _payload("a new pinned build", len(world.bytes[QWEN]) + 5)
    moved = world.spec(QWEN, sha256=_sha(new), size_bytes=len(new), source="hf:vendor/qwen-embed-GGUF/qwen.gguf")
    (world.hub.root / "vendor/qwen-embed-GGUF").mkdir(parents=True)
    (world.hub.root / "vendor/qwen-embed-GGUF/qwen.gguf").write_bytes(new)

    result, = pv.provision((moved,), dest=dest, ollama_store=world.store, replace=True)

    assert result.status == "downloaded" and result.detail.startswith("replaced")
    assert blob.read_bytes() == world.bytes[QWEN] and blob.stat().st_nlink == 1
    assert world.target(QWEN).read_bytes() == new
    _no_temp_files(dest)


# ── a broken table fails loudly; nothing is guessed ────────────────────────


@pytest.mark.parametrize("source", [
    "s3:bucket/key.gguf",
    "ollama-blob",
    "ollama-blob:../../etc/passwd",
    "ollama-blob:library/..:latest",
    "hf:only-a-name.gguf",
    "hf:namespace/only-repo",
    "hf:vendor/repo/../../etc/passwd",
    "hf:vendor/repo/..",
])
def test_an_unknown_source_kind_or_a_malformed_one_fails_loudly(world: World, dest: Path, source: str):
    spec = world.spec(GEMMA, source=source)

    result, = pv.provision((spec,), dest=dest, ollama_store=world.store)

    assert result.status == "failed" and repr(GEMMA) in result.detail and source in result.detail
    assert "broken install" in result.detail
    assert world.hub.requests == []
    assert not dest.exists(), "nothing is created for a row that cannot be understood"


def test_a_row_without_any_source_never_leaves_the_registry_reader(world: World):
    """An empty ``source`` is refused where the table is read, so no provisioner
    ever sees a row without one."""
    with pytest.raises(RuntimeError, match="source must be a non-empty string"):
        world.spec(GEMMA, source="")


def test_a_row_whose_file_is_not_a_plain_name_fails(world: World, dest: Path, tmp_path: Path):
    spec = world.spec(GEMMA, file="../escape.gguf")

    result, = pv.provision((spec,), dest=dest / "models", ollama_store=world.store)

    assert result.status == "failed" and "plain file name" in result.detail
    assert not (tmp_path / "models").exists() and not (tmp_path / "escape.gguf").exists()
    assert world.hub.requests == []


def test_a_row_is_never_fallen_back_from_one_source_to_another(world: World, dest: Path):
    """A blob the store does not have is fetched from nowhere: an
    ``ollama-blob`` row has no download address, and a chat row whose download
    fails is not looked up in a store."""
    steps = pp.plan(world.specs(QWEN, JINA, CHAT), dest=dest, ollama_store=dest / "no-such-store")
    assert [s.action for s in steps] == [pp.ACTION_FAIL, pp.ACTION_FAIL, pp.ACTION_DOWNLOAD]
    assert [s.blob for s in steps] == [None, None, None]
    world.hub.status[CHAT_PATH] = 404
    results = pv.provision(world.specs(CHAT), dest=dest, ollama_store=world.store)
    assert "HTTP 404" in _failed(results[0]).detail and world.hub.requests != []
    assert not world.target(CHAT).exists()


# ── idempotence, dry run, independence of rows ─────────────────────────────


def test_a_second_run_changes_nothing(world: World, dest: Path):
    first = pv.provision(world.specs(QWEN, CHAT), dest=dest, ollama_store=world.store)
    assert [r.status for r in first] == ["reused_ollama_blob", "downloaded"]
    before, requests = _contents(dest), list(world.hub.requests)

    second = pv.provision(world.specs(QWEN, CHAT), dest=dest, ollama_store=world.store)

    assert [r.status for r in second] == ["already_present", "already_present"]
    assert _contents(dest) == before, "same bytes, same inodes, same timestamps"
    assert world.hub.requests == requests, "nothing is downloaded again"
    assert pp.blob_path(world.store, world.spec(QWEN).sha256).stat().st_nlink == 2
    _no_temp_files(dest)


def test_dry_run_touches_nothing_and_opens_no_connection(world: World, dest: Path, capsys: pytest.CaptureFixture):
    before_store = _snapshot(world.store)

    results = pv.provision(world.specs(QWEN, CHAT, GEMMA), dest=dest, ollama_store=world.store, dry_run=True)

    assert [r.status for r in results] == ["reused_ollama_blob", "downloaded", "downloaded"]
    assert all("hardlink of" in r.detail or "from " + world.hub.url in r.detail for r in results)
    assert not dest.exists(), "a dry run creates nothing, not even the directory"
    assert world.hub.requests == []
    assert _snapshot(world.store) == before_store

    assert pv.main(["--model", CHAT, "--dest", str(dest), "--dry-run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["dry_run"] is True
    assert not dest.exists() and world.hub.requests == []


def test_a_dry_run_of_a_run_that_would_fail_says_so_and_exits_non_zero(world: World, dest: Path, capsys):
    dest.mkdir(parents=True)
    (dest / world.spec(CHAT).file).write_bytes(b"wrong file already there")
    before = _contents(dest)

    code = pv.main(["--model", CHAT, "--dest", str(dest), "--dry-run", "--json"])

    out = capsys.readouterr()
    assert code == 1
    payload = json.loads(out.out)
    assert payload["ok"] is False and payload["dry_run"] is True
    assert payload["results"][0]["status"] == "failed" and "--replace" in payload["results"][0]["detail"]
    assert _contents(dest) == before and world.hub.requests == []


def test_one_failing_row_does_not_stop_the_others(world: World, dest: Path):
    world.hub.status[CHAT_PATH] = 404

    results = pv.provision(world.specs(CHAT, QWEN, GEMMA), dest=dest, ollama_store=world.store)

    assert [r.status for r in results] == ["failed", "reused_ollama_blob", "downloaded"]
    assert world.target(QWEN).exists() and world.target(GEMMA).exists()
    _no_temp_files(dest)


def test_a_filesystem_error_before_staging_is_a_failed_row_not_a_raise(
        world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The model directory cannot be created (its parent is a regular file):
    every row fails with a result naming it — ``provision`` does not raise."""
    blocker = tmp_path / "a-regular-file"
    blocker.write_text("not a directory", encoding="utf-8")

    results = pv.provision(world.specs(QWEN, GEMMA), dest=blocker / "models", ollama_store=world.store)

    assert [r.status for r in results] == ["failed", "failed"]
    assert repr(QWEN) in results[0].detail and repr(GEMMA) in results[1].detail
    assert "could not obtain" in results[0].detail and world.spec(GEMMA).sha256 in results[1].detail


def test_a_temp_file_that_cannot_be_created_fails_only_its_row(
        world: World, dest: Path, monkeypatch: pytest.MonkeyPatch):
    real_mkstemp = pv.tempfile.mkstemp

    def refusing_mkstemp(*args: Any, **kwargs: Any) -> Any:
        if str(kwargs.get("prefix", "")).startswith(f".{CHAT_FILE}."):
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_mkstemp(*args, **kwargs)

    monkeypatch.setattr(pv.tempfile, "mkstemp", refusing_mkstemp)
    results = pv.provision(world.specs(CHAT, QWEN, GEMMA), dest=dest, ollama_store=world.store)

    assert [r.status for r in results] == ["failed", "reused_ollama_blob", "downloaded"]
    assert repr(CHAT) in results[0].detail and "Permission denied" in results[0].detail
    _no_temp_files(dest)


def test_the_default_ollama_store_is_the_environment_then_the_expanded_default(
        world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("OLLAMA_MODELS", raising=False)
    assert pv.default_ollama_store() == tmp_path / "home" / ".ollama" / "models"
    assert "~" not in str(pv.default_ollama_store())

    monkeypatch.setenv("OLLAMA_MODELS", "~/elsewhere/models")
    assert pv.default_ollama_store() == tmp_path / "home" / "elsewhere" / "models"
    monkeypatch.setenv("OLLAMA_MODELS", "")
    assert pv.default_ollama_store() == tmp_path / "home" / ".ollama" / "models"


def test_the_command_line_without_a_store_reads_ollama_models(
        world: World, dest: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    monkeypatch.setenv("OLLAMA_MODELS", str(world.store))
    code = pv.main(["--role", "embed", "--dest", str(dest), "--dry-run", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 0, payload
    assert [r["status"] for r in payload["results"]] == ["reused_ollama_blob", "reused_ollama_blob"]


# ── the command line ───────────────────────────────────────────────────────


def test_json_output_has_one_shape(world: World, dest: Path, capsys: pytest.CaptureFixture):
    dest.mkdir(parents=True)
    (dest / world.spec(GEMMA).file).write_bytes(b"wrong file already there")

    code = pv.main(["--all", "--dest", str(dest), "--ollama-store", str(world.store), "--json"])

    out = capsys.readouterr()
    assert code == 1 and out.err == "", "a --json run prints only JSON on stdout"
    payload = json.loads(out.out)
    assert set(payload) == {"ok", "dry_run", "dest", "results"}
    assert payload["ok"] is False and payload["dry_run"] is False and payload["dest"] == str(dest)
    assert [r["model"] for r in payload["results"]] == [QWEN, JINA, CHAT, GEMMA]
    for row in payload["results"]:
        assert set(row) == {"model", "file", "status", "path", "detail"}
        assert row["status"] in pv.OUTCOMES
        assert row["file"] == Path(row["path"]).name and row["path"] == str(dest / row["file"])
    assert [r["status"] for r in payload["results"]] == ["reused_ollama_blob", "reused_ollama_blob", "downloaded", "failed"]

    # A second run over the chat rows: the placed one is present, the wrong
    # file is still refused — so the run is not ok and says so in its status.
    code = pv.main(["--role", "chat", "--dest", str(dest), "--json"])
    out = capsys.readouterr()
    assert code == 1 and out.err == ""
    payload = json.loads(out.out)
    assert payload["ok"] is False
    assert [r["status"] for r in payload["results"]] == ["already_present", "failed"]
    assert "Traceback" not in out.err, "a failed row is a result, never a traceback"


def test_the_text_output_names_every_row_and_its_verdict(world: World, dest: Path, capsys):
    world.hub.status[GEMMA_PATH] = 500

    code = pv.main(["--role", "chat", "--dest", str(dest)])

    out = capsys.readouterr()
    assert code == 1
    assert f"  {CHAT} ... downloaded -> {world.target(CHAT)}" in out.out
    assert "1 placed, 0 already present, 1 failed" in out.err
    assert f"  {GEMMA} ... FAILED: model {GEMMA!r}: could not obtain Chat-E4B-Q4_K_M.gguf: HTTP 500" in out.err

    code = pv.main(["--model", GEMMA, "--dest", str(dest)])
    out = capsys.readouterr()
    assert code == 1 and f"  {CHAT} ... already present" not in out.out
    assert "0 placed, 0 already present, 1 failed" in out.err

    world.hub.status.clear()
    code = pv.main(["--model", GEMMA, "--dest", str(dest)])
    out = capsys.readouterr()
    assert code == 0
    assert f"  {GEMMA} ... downloaded -> {world.target(GEMMA)}" in out.out
    assert "1 placed, 0 already present, 0 failed" in out.out and out.err == ""


def test_a_dry_run_on_the_command_line_prints_the_plan_and_exits_zero(world: World, dest: Path, capsys):
    code = pv.main(["--role", "embed", "--dest", str(dest), "--ollama-store", str(world.store), "--dry-run"])

    out = capsys.readouterr()
    assert code == 0 and out.err == ""
    for model_id in (QWEN, JINA):
        assert f"  {model_id} ... would reuse the Ollama blob -> {world.target(model_id)}" in out.out
    assert "2 placed, 0 already present, 0 failed" in out.out
    assert not dest.exists() and world.hub.requests == []


def test_the_selection_takes_a_model_an_alias_a_role_or_everything(world: World, dest: Path, capsys):
    """``--model`` resolves an id OR an alias; a role or ``--all`` selects the
    rows in table order; a wrong selection is refused before anything runs."""
    assert [s.id for s in pv._select(JINA, None)] == [JINA]
    assert [s.id for s in pv._select("alias-jina-embeddings-v2-base-code", None)] == [JINA]
    assert [s.id for s in pv._select(None, "embed")] == [QWEN, JINA]
    assert [s.id for s in pv._select(None, "chat")] == [CHAT, GEMMA]
    assert [s.id for s in pv._select(None, None)] == [QWEN, JINA, CHAT, GEMMA]

    assert pv.main(["--model", "no-such-model", "--dest", str(dest)]) == 2
    err = capsys.readouterr().err
    assert "error: 'no-such-model' is not a model VCO ships (known ids: " in err and JINA in err

    # argparse's own refusals: exit status 2 before anything runs.
    for argv in (["--model", CHAT, "--role", "chat", "--dest", str(dest)],
                 ["--role", "chat", "--all", "--dest", str(dest)],
                 ["--dest", str(dest)],
                 ["--role", "summary", "--dest", str(dest)]):
        with pytest.raises(SystemExit) as stopped:
            pv.main(argv)
        assert stopped.value.code == 2, argv
    err = capsys.readouterr().err
    assert "not allowed with argument" in err and "invalid choice: 'summary'" in err
    assert world.hub.requests == [] and not dest.exists()


def test_the_module_runs_as_a_command_with_the_real_argument_parser(world: World, tmp_path: Path, shipped_rows: None):
    """A real ``python -m`` process, the committed table, the real host name in
    the plan. The child's proxies point at an unroutable port on purpose: this
    run must stay a dry run, and should the dry-run branch ever break, the
    child gets a refused connection instead of fetching a real multi-GB file."""
    unreachable = "http://127.0.0.1:9"
    env = child_env(WEAVIATE_URL="http://127.0.0.1:9",
                    http_proxy=unreachable, https_proxy=unreachable, HTTP_PROXY=unreachable, HTTPS_PROXY=unreachable,
                    no_proxy="", NO_PROXY="")
    proc = subprocess.run(
        [sys.executable, "-m", "vco_lib.local_model_server.provision",
         "--model", "qwen3.5:9b", "--dest", str(tmp_path / "cli-models"), "--dry-run", "--json"],
        cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, timeout=120, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    shipped = registry.lookup("qwen3.5:9b")
    assert shipped is not None
    (row,) = payload["results"]
    assert row == {
        "model": shipped.id,
        "file": shipped.file,
        "status": "downloaded",
        "path": str(tmp_path / "cli-models" / shipped.file),
        "detail": "from https://huggingface.co" + _resolve_path(shipped.source),
    }
    assert not (tmp_path / "cli-models").exists()


# ── the shipped registry and this module agree ─────────────────────────────


def test_every_shipped_row_has_a_source_this_module_understands(world: World, shipped_rows: None):
    for spec in registry.load_registry():
        source = pp.parse_source(spec.source, spec)
        # a row's kind is its own: an embedder may come from either (the arctic
        # row is a downloaded file, the others reuse an Ollama blob)
        assert source.kind == spec.source.split(":", 1)[0], spec.id
        # Ollama's ``library/`` namespace is spelled out; everything else is the row's own text.
        expected = spec.source
        if source.kind == "ollama-blob" and "/" not in expected.removeprefix("ollama-blob:").partition(":")[0]:
            expected = expected.replace("ollama-blob:", "ollama-blob:library/", 1)
        assert str(source) == expected
        assert pp._SEGMENT.fullmatch(spec.file), spec.file


def test_the_shipped_embedders_plan_as_blob_reuse_and_the_chat_models_as_downloads(
        world: World, dest: Path, capsys, shipped_rows: None):
    """The real rows, a store that does not exist, a dry run: every blob-reuse
    row fails naming its tag (nothing is fetched), every HF row plans a
    download from the pinned repo and file."""
    code = pv.main(["--all", "--dest", str(dest), "--ollama-store", str(dest / "no-store"),
                    "--dry-run", "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert code == 1 and payload["ok"] is False
    rows = {r["model"]: r for r in payload["results"]}
    all_rows = registry.load_registry()
    assert set(rows) == {s.id for s in all_rows}
    reusers = [s for s in all_rows if s.source.startswith("ollama-blob:")]
    talkers = [s for s in all_rows if s.source.startswith("hf:")]
    assert reusers and talkers and len(reusers) + len(talkers) == len(all_rows)
    assert [rows[s.id]["status"] for s in reusers] == ["failed"] * len(reusers)
    assert [rows[s.id]["status"] for s in talkers] == ["downloaded"] * len(talkers)
    for spec in reusers:
        detail = rows[spec.id]["detail"]
        assert "no readable manifest" in detail and spec.source.removeprefix("ollama-blob:") in detail
        assert spec.sha256 in detail and "NOT used" in detail
    for spec in talkers:
        assert rows[spec.id]["detail"] == f"from {world.hub.url}{_resolve_path(spec.source)}"
    assert not dest.exists() and world.hub.requests == []
