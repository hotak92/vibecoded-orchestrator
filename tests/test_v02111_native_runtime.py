# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 PN-3: the native local model server runtime (Windows / macOS).

Plan PLAN-V02111-NATIVE-GPU §8.1 rows extract / native / consent. No network,
no real llama.cpp: every download is a fake ``fetch`` serving archives built
here, and ``llama-server`` is a small Python script inside those archives that
prints canned ``--list-devices`` output, executed by a fake ``run`` through
this interpreter.
"""
from __future__ import annotations

import os
import hashlib
import io
import json
import re
import stat
import subprocess
import sys
import tarfile
import zipfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from vco_lib import embedding_pull_plan, install_prompts, launcher_acquire, uninstall_artifacts, uninstall_state
from vco_lib.local_model_server import native
from vco_lib.local_model_server.launch import RUNTIME_DIRNAME
from vco_lib.safe_extract import UnsafeArchive, safe_extract
from tests.common.child_env import child_env

REPO = Path(__file__).resolve().parents[1]

CUDA = "llama-b13043-bin-win-cuda-12.4-x64.zip"
CUDART = "cudart-llama-bin-win-cuda-12.4-x64.zip"
ROCM = "llama-b13043-bin-win-rocm-10.0-x64.zip"
VULKAN = "llama-b13043-bin-win-vulkan-x64.zip"
CPU = "llama-b13043-bin-win-cpu-x64.zip"
MAC_ARM = "llama-b13043-bin-macos-arm64.tar.gz"

NONE = "Available devices:\n  (none)\n"


def _devices(*lines: str) -> str:
    return "Available devices:\n" + "".join(f"  {ln}\n" for ln in lines)


def _script(output: str, rc: int = 0) -> bytes:
    return ("import sys\nif '--list-devices' in sys.argv:\n"
            f"    sys.stdout.write({output!r})\n"
            f"    sys.exit({rc})\n").encode()


def _zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _tgz(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class World:
    """Fake network + fake process runner + a runtime root under tmp."""

    def __init__(self, tmp: Path, archives: dict[str, bytes]):
        self.tmp = tmp
        self.archives = dict(archives)
        real = native.load_pins()
        self.pins = replace(real, assets=tuple(
            replace(a, size=len(archives[a.name]), sha256=_sha(archives[a.name])) if a.name in archives else a
            for a in real.assets))
        self.served = dict(archives)  # what the "network" returns (tests corrupt it)
        self.fail: set[str] = set()
        self.fetched: list[str] = []
        self.ran: list[list[str]] = []
        self.opened: list[str] = []
        self.asked: list[str] = []
        self.logs: list[str] = []
        self.vct = tmp / "vct"
        self.orc = tmp / "orc"
        self.models = tmp / "models"

    def fetch(self, url: str):
        name = url.rsplit("/", 1)[1]
        self.fetched.append(name)
        if name in self.fail:
            raise OSError("connection reset")
        return io.BytesIO(self.served[name])

    def run(self, argv, *, cwd=None, timeout=120):
        argv = list(argv)
        self.ran.append(argv)
        if Path(argv[0]).name.startswith("llama-server"):
            proc = subprocess.run([sys.executable, *argv], cwd=cwd, capture_output=True, text=True,
                                  timeout=60, check=False, env=child_env())
            return proc.returncode, proc.stdout + proc.stderr
        if argv[0] == "xattr" and argv[1] == "-p":
            return 0, "0081;0;Python;"
        if argv[0] == "codesign":
            return 1, "code object is not signed at all"
        return 0, ""

    def provision(self, host: native.Host, *, answer: bool = True, interactive: bool = True):
        def consent(text: str) -> bool:
            self.asked.append(text)
            return answer if interactive else False

        return native.provision(host, consent=consent, interactive=interactive, record_root=self.orc,
                                vct_root=self.vct, models_dir=self.models, fetch=self.fetch, run=self.run,
                                opener=self.opened.append, log=self.logs.append, pins=self.pins)

    @property
    def root(self) -> Path:
        return self.vct / RUNTIME_DIRNAME

    def record(self) -> dict:
        return json.loads((self.orc / embedding_pull_plan.RECORD_REL).read_text())

    def ran_server(self) -> list[list[str]]:
        return [a for a in self.ran if Path(a[0]).name.startswith("llama-server")]


NVIDIA = native.Host(os="windows", arch="x64", gpu_vendor="nvidia", gpu_name="RTX 4080", nvidia_driver="552.22")
AMD = native.Host(os="windows", arch="x64", gpu_vendor="amd", gpu_name="RX 7900")
NOGPU = native.Host(os="windows", arch="x64")
MAC = native.Host(os="macos", arch="arm64", gpu_vendor="metal")


def _windows_archives(cuda_out: str = _devices("CUDA0: NVIDIA GeForce RTX 4080 (16375 MiB, 15000 MiB free)"),
                      rocm_out: str = NONE, vulkan_out: str = _devices("Vulkan0: AMD Radeon (16368 MiB, 16000 MiB free)"),
                      ) -> dict[str, bytes]:
    return {
        CUDA: _zip({"llama-server.exe": _script(cuda_out), "ggml-cuda.dll": b"cuda"}),
        CUDART: _zip({"cudart64_12.dll": b"rt", "cublas64_12.dll": b"blas"}),
        ROCM: _zip({"llama-server.exe": _script(rocm_out), "rocm_kpack.dll": b"k"}),
        VULKAN: _zip({"llama-server.exe": _script(vulkan_out), "ggml-vulkan.dll": b"v"}),
        CPU: _zip({"llama-server.exe": _script(NONE), "ggml-cpu.dll": b"c"}),
    }


def _cids(result: native.ProvisionResult) -> list[str]:
    return [e.condition_id for e in result.deferrals]


# --------------------------------------------------------------------------
# safe_extract
# --------------------------------------------------------------------------

def _raw_zip(entries: list[tuple[zipfile.ZipInfo, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for info, data in entries:
            zf.writestr(info, data)
    return buf.getvalue()


def _raw_tar(members: list[tuple[tarfile.TarInfo, bytes]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for info, data in members:
            if info.isreg():
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            else:
                tf.addfile(info)
    return buf.getvalue()


def _tinfo(name: str, kind: bytes = tarfile.REGTYPE, link: str = "") -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = link
    info.mode = 0o644
    return info


def _symlink_zipinfo(name: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name)
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    return info


BAD_ZIPS = {
    "dotdot": [(zipfile.ZipInfo("ok.txt"), b"ok"), (zipfile.ZipInfo("../x"), b"evil")],
    "absolute": [(zipfile.ZipInfo("ok.txt"), b"ok"), (zipfile.ZipInfo("/tmp/x"), b"evil")],
    "drive": [(zipfile.ZipInfo("C:/x"), b"evil")],
    "backslash": [(zipfile.ZipInfo("..\\x"), b"evil")],
    "symlink": [(zipfile.ZipInfo("ok.txt"), b"ok"), (_symlink_zipinfo("link"), b"../../outside")],
    "symlink-chain-escape": [(_symlink_zipinfo("l"), b"."), (_symlink_zipinfo("e"), b"l/..")],
}

BAD_TARS = {
    "dotdot": [(_tinfo("ok.txt"), b"ok"), (_tinfo("sub/../../x"), b"evil")],
    "absolute": [(_tinfo("ok.txt"), b"ok"), (_tinfo("/tmp/x"), b"evil")],
    "symlink-out": [(_tinfo("ok.txt"), b"ok"), (_tinfo("link", tarfile.SYMTYPE, "../outside"), b"")],
    "symlink-abs": [(_tinfo("link", tarfile.SYMTYPE, "/etc/passwd"), b"")],
    "hardlink-out": [(_tinfo("ok.txt"), b"ok"), (_tinfo("hl", tarfile.LNKTYPE, "../outside"), b"")],
    "hardlink-abs": [(_tinfo("hl", tarfile.LNKTYPE, "/etc/passwd"), b"")],
    "hardlink-forward": [(_tinfo("ok.txt"), b"ok"), (_tinfo("hl", tarfile.LNKTYPE, "later.txt"), b""),
                         (_tinfo("later.txt"), b"x")],
    "hardlink-to-link": [(_tinfo("l", tarfile.SYMTYPE, "x"), b""), (_tinfo("hl", tarfile.LNKTYPE, "l"), b"")],
    "through-link": [(_tinfo("d", tarfile.SYMTYPE, "."), b""), (_tinfo("d/x"), b"evil")],
    "symlink-chain-escape": [(_tinfo("l", tarfile.SYMTYPE, "."), b""),
                             (_tinfo("e", tarfile.SYMTYPE, "l/.."), b"")],
    "device": [(_tinfo("dev", tarfile.CHRTYPE), b"")],
    "fifo": [(_tinfo("fifo", tarfile.FIFOTYPE), b"")],
}


def _box(tmp_path: Path) -> tuple[Path, Path]:
    box = tmp_path / "box"
    staging = box / "staging"
    staging.mkdir(parents=True)
    return box, staging


@pytest.mark.parametrize("case", sorted(BAD_ZIPS))
def test_safe_extract_refuses_a_bad_zip_and_writes_nothing(tmp_path, case):
    box, staging = _box(tmp_path)
    archive = tmp_path / "a.zip"
    archive.write_bytes(_raw_zip(BAD_ZIPS[case]))
    with pytest.raises(UnsafeArchive):
        safe_extract(archive, staging)
    assert sorted(p.name for p in box.rglob("*")) == ["staging"]
    assert not (tmp_path / "x").exists() and not (tmp_path / "outside").exists()


@pytest.mark.parametrize("case", sorted(BAD_TARS))
def test_safe_extract_refuses_a_bad_tar_and_writes_nothing(tmp_path, case):
    box, staging = _box(tmp_path)
    archive = tmp_path / "a.tar.gz"
    archive.write_bytes(_raw_tar(BAD_TARS[case]))
    with pytest.raises(UnsafeArchive):
        safe_extract(archive, staging)
    assert sorted(p.name for p in box.rglob("*")) == ["staging"]


def test_safe_extract_extracts_clean_archives(tmp_path):
    _, staging = _box(tmp_path)
    archive = tmp_path / "a.zip"
    archive.write_bytes(_zip({"bin/llama-server": b"x", "lib/a.dll": b"y"}))
    written = safe_extract(archive, staging)
    assert sorted(p.relative_to(staging).as_posix() for p in written) == ["bin/llama-server", "lib/a.dll"]
    assert (staging / "lib" / "a.dll").read_bytes() == b"y"

    staging2 = tmp_path / "s2"
    staging2.mkdir()
    tgz = tmp_path / "b.tar.gz"
    setuid = _tinfo("bin/llama-server")
    setuid.mode = 0o4777
    tgz.write_bytes(_raw_tar([
        (_tinfo("lib/libggml.0.dylib"), b"lib"),
        (_tinfo("lib/libggml.dylib", tarfile.SYMTYPE, "libggml.0.dylib"), b""),
        (_tinfo("lib/copy.dylib", tarfile.LNKTYPE, "lib/libggml.0.dylib"), b""),
        (setuid, b"exe"),
    ]))
    safe_extract(tgz, staging2)
    assert (staging2 / "lib" / "libggml.dylib").is_symlink()
    assert (staging2 / "lib" / "libggml.dylib").read_bytes() == b"lib"
    assert (staging2 / "lib" / "copy.dylib").read_bytes() == b"lib"
    if os.name == "posix":  # Windows files have no mode bits
        assert stat.S_IMODE((staging2 / "bin" / "llama-server").stat().st_mode) == 0o755  # no setuid, no o+w


def test_safe_extract_accepts_the_pinned_macos_dylib_symlink_chain(tmp_path):
    """The real arm64 asset's two- and three-level names: a SONAME link and
    the linker-name link above it. The last hop is checked as its own member."""
    _, staging = _box(tmp_path)
    archive = tmp_path / "macos.tar.gz"
    archive.write_bytes(_raw_tar([
        (_tinfo("llama-b13043/libggml.1.2.0.dylib"), b"library"),
        (_tinfo("llama-b13043/libggml.1.dylib", tarfile.SYMTYPE, "libggml.1.2.0.dylib"), b""),
        (_tinfo("llama-b13043/libggml.dylib", tarfile.SYMTYPE, "libggml.1.dylib"), b""),
    ]))
    safe_extract(archive, staging)
    root = staging / "llama-b13043"
    assert (root / "libggml.1.dylib").is_symlink()
    assert (root / "libggml.dylib").is_symlink()
    assert (root / "libggml.dylib").read_bytes() == b"library"


def test_safe_extract_second_archive_lands_beside_but_never_replaces(tmp_path):
    _, staging = _box(tmp_path)
    first, second, clash = tmp_path / "1.zip", tmp_path / "2.zip", tmp_path / "3.zip"
    first.write_bytes(_zip({"a.dll": b"1"}))
    second.write_bytes(_zip({"b.dll": b"2"}))
    clash.write_bytes(_zip({"a.dll": b"evil"}))
    safe_extract(first, staging)
    with pytest.raises(UnsafeArchive):
        safe_extract(second, staging)  # require_empty by default
    safe_extract(second, staging, require_empty=False)
    with pytest.raises(UnsafeArchive):
        safe_extract(clash, staging, require_empty=False)
    assert (staging / "a.dll").read_bytes() == b"1"


#: Names that are one path on a case-insensitive file system (Windows,
#: default macOS): every pair must be refused BEFORE the first write.
COLLIDING_ZIPS = {
    "file-file": [(zipfile.ZipInfo("A.dll"), b"1"), (zipfile.ZipInfo("a.dll"), b"2")],
    "exact-duplicate": [(zipfile.ZipInfo("a.dll"), b"1"), (zipfile.ZipInfo("a.dll"), b"2")],
    "dir-file": [(zipfile.ZipInfo("Lib/x.dll"), b"1"), (zipfile.ZipInfo("lib"), b"2")],
    "file-dir": [(zipfile.ZipInfo("lib"), b"1"), (zipfile.ZipInfo("LIB/x.dll"), b"2")],
    "explicit-dir-file": [(zipfile.ZipInfo("Bin/"), b""), (zipfile.ZipInfo("bin"), b"2")],
}

COLLIDING_TARS = {
    "link-path": [(_tinfo("real/x"), b"1"), (_tinfo("Lib", tarfile.SYMTYPE, "real"), b""),
                  (_tinfo("lib/y"), b"evil")],
    "link-file": [(_tinfo("libggml.0.dylib"), b"1"),
                  (_tinfo("LIBGGML.0.DYLIB", tarfile.SYMTYPE, "libggml.0.dylib"), b"")],
    "hardlink-file": [(_tinfo("a"), b"1"), (_tinfo("A", tarfile.LNKTYPE, "a"), b"")],
}


@pytest.mark.parametrize("case", sorted(COLLIDING_ZIPS))
def test_safe_extract_refuses_a_case_colliding_zip_and_writes_nothing(tmp_path, case):
    box, staging = _box(tmp_path)
    archive = tmp_path / "a.zip"
    archive.write_bytes(_raw_zip(COLLIDING_ZIPS[case]))
    with pytest.raises(UnsafeArchive):
        safe_extract(archive, staging)
    assert sorted(p.name for p in box.rglob("*")) == ["staging"]


@pytest.mark.parametrize("case", sorted(COLLIDING_TARS))
def test_safe_extract_refuses_a_case_colliding_tar_and_writes_nothing(tmp_path, case):
    box, staging = _box(tmp_path)
    archive = tmp_path / "a.tar.gz"
    archive.write_bytes(_raw_tar(COLLIDING_TARS[case]))
    with pytest.raises(UnsafeArchive):
        safe_extract(archive, staging)
    assert sorted(p.name for p in box.rglob("*")) == ["staging"]


@pytest.mark.parametrize("existing,incoming", [
    ({"a.dll": b"1"}, {"b.dll": b"new", "A.DLL": b"evil"}),       # file/file
    ({"lib/x.dll": b"1"}, {"b.dll": b"new", "LIB": b"evil"}),     # dir/file
    ({"lib": b"1"}, {"b.dll": b"new", "Lib/x.dll": b"evil"}),     # file/dir
])
def test_safe_extract_second_archive_refuses_a_case_collision_with_what_is_there(tmp_path, existing, incoming):
    _, staging = _box(tmp_path)
    first, second = tmp_path / "1.zip", tmp_path / "2.zip"
    first.write_bytes(_zip(existing))
    second.write_bytes(_zip(incoming))
    safe_extract(first, staging)
    before = sorted(p.relative_to(staging).as_posix() for p in staging.rglob("*"))
    with pytest.raises(UnsafeArchive):
        safe_extract(second, staging, require_empty=False)
    assert sorted(p.relative_to(staging).as_posix() for p in staging.rglob("*")) == before


def test_safe_extract_still_accepts_case_distinct_and_shared_dirs(tmp_path):
    _, staging = _box(tmp_path)
    archive = tmp_path / "ok.zip"
    archive.write_bytes(_zip({"bin/a.dll": b"1", "bin/b.dll": b"2", "lib/a.dll": b"3"}))
    safe_extract(archive, staging)
    more = tmp_path / "more.zip"
    more.write_bytes(_zip({"bin/c.dll": b"4"}))
    safe_extract(more, staging, require_empty=False)  # a shared directory is not a collision
    assert (staging / "bin" / "c.dll").read_bytes() == b"4"


# --------------------------------------------------------------------------
# the pin table
# --------------------------------------------------------------------------

def _compose_builds() -> set[str]:
    base = (REPO / "infrastructure" / "docker-compose.yml").read_text(encoding="utf-8")
    found = set(re.findall(r"rolling build per commit; (b\d+)", base))
    for rel in ("docker-compose.gpu.yml", "podman-compose.gpu.yml", "docker-compose.rocm.yml",
                "podman-compose.rocm.yml", "docker-compose.vulkan.yml", "podman-compose.vulkan.yml"):
        found |= set(re.findall(r"build \((b\d+)\)", (REPO / "infrastructure" / rel).read_text(encoding="utf-8")))
    return found


def test_pin_table_is_complete_and_matches_the_image_build():
    pins = native.load_pins()
    raw_release = re.search(r'^release = "(b\d+)"', native.PIN_TABLE.read_text(encoding="utf-8"), re.M)
    assert raw_release and raw_release.group(1) == pins.release
    assert _compose_builds() == {pins.release}, "native pins and the compose image build moved apart"
    prefix = f"https://github.com/ggml-org/llama.cpp/releases/download/{pins.release}/"
    assert {a.name for a in pins.assets} == {CUDA, CUDART, ROCM, VULKAN, CPU, MAC_ARM,
                                              "llama-b13043-bin-macos-x64.tar.gz"}
    for a in pins.assets:
        assert re.fullmatch(r"[0-9a-f]{64}", a.sha256), a.name
        assert a.size > 0, a.name
        assert a.url == prefix + a.name
        assert pins.release in a.name or a.name.startswith("cudart-"), a.name
    assert [a.name for a in pins.for_backend("windows", "x64", "cuda")] == [CUDA, CUDART]


def test_one_device_prefix_table_and_one_parser():
    """Kimi review 2026-12-16 merge checklist: the `--list-devices` parser and
    the prefix table live once, in vco_lib.gpu_verify; the pin table carries
    no second copy and native.py no parser of its own."""
    from vco_lib import gpu_verify as gv

    assert "device_prefixes" not in native.PIN_TABLE.read_text(encoding="utf-8")
    assert not hasattr(native.load_pins(), "device_prefixes")
    assert not hasattr(native, "parse_list_devices") and not hasattr(native, "_has_device")
    for gpu in native.GPU_BACKENDS:
        assert gv.GPU_DEVICE_PREFIXES[gpu], gpu


def test_pin_table_validation_refuses_a_foreign_url(tmp_path):
    bad = tmp_path / "pins.toml"
    bad.write_text(native.PIN_TABLE.read_text(encoding="utf-8").replace(
        "download/b13043/llama-b13043-bin-win-cpu-x64.zip", "download/b13043/../../evil.zip"), encoding="utf-8")
    with pytest.raises(native.PinTableError):
        native.load_pins(bad)


# --------------------------------------------------------------------------
# verify_sha256(expected_sha256=…)
# --------------------------------------------------------------------------

def test_verify_sha256_against_an_expected_digest(tmp_path):
    f = tmp_path / "a.zip"
    f.write_bytes(b"payload")
    ok, _ = launcher_acquire.verify_sha256(f, expected_sha256=_sha(b"payload").upper())
    assert ok == launcher_acquire.VERIFY_OK
    bad, msg = launcher_acquire.verify_sha256(f, expected_sha256=_sha(b"other"))
    assert bad == launcher_acquire.VERIFY_MISMATCH and "mismatch" in msg
    assert launcher_acquire.verify_sha256(f, expected_sha256="nothex")[0] == launcher_acquire.VERIFY_UNVERIFIABLE
    side = tmp_path / "a.zip.sha256"
    side.write_text(f"{_sha(b'payload')}  a.zip\n")
    assert launcher_acquire.verify_sha256(f, side, expected_sha256=_sha(b"payload"))[0] \
        == launcher_acquire.VERIFY_UNVERIFIABLE  # exactly one source of truth
    assert launcher_acquire.verify_sha256(f, side, "a.zip")[0] == launcher_acquire.VERIFY_OK


# --------------------------------------------------------------------------
# provision()
# --------------------------------------------------------------------------

def test_correct_prefix_is_promoted_and_recorded(tmp_path):
    w = World(tmp_path, _windows_archives())
    res = w.provision(NVIDIA)
    assert res.backend == "cuda" and res.gpu == "cuda" and _cids(res) == []
    placed = w.root / "cuda"
    assert (placed / "llama-server.exe").is_file() and (placed / "cudart64_12.dll").is_file()
    assert w.fetched == [CUDA, CUDART]
    rec = w.record()
    assert rec["backend"] == "native" and rec["gpu"] == "cuda" and rec["release"] == "b13043"
    assert rec["asset"] == CUDA and rec["sha256"] == _sha(w.archives[CUDA])
    assert rec["exe"] == str(placed / "llama-server.exe")
    launch = json.loads((w.models / "launch.json").read_text())
    assert launch["exe"] == str(placed / "llama-server.exe") and launch["cwd"] == str(placed)
    # the row's port (conftest seeds every row at the unroutable sentinel); on
    # Windows (this world's host) every interface, key-gated (v0.2.111 NETX)
    from vco_lib.service_endpoints import machine_service_urls

    row_port = machine_service_urls()["local_models_port"]
    assert launch["port"] == row_port
    assert launch["argv"][launch["argv"].index("--port") + 1] == str(row_port)
    assert launch["argv"][launch["argv"].index("--host") + 1] == "0.0.0.0"
    from vco_lib.local_model_server import api_key

    assert launch["argv"][launch["argv"].index("--api-key-file") + 1] == str(api_key.key_path())
    assert api_key.read_key() not in json.dumps(launch)
    # the check ran FROM STAGING, never from the placed dir
    assert len(w.ran_server()) == 1 and native.STAGING_DIRNAME in w.ran_server()[0][0]
    assert list((w.root / native.STAGING_DIRNAME / native.DOWNLOADS_DIRNAME).iterdir()) == []


def test_rerun_with_the_same_pins_downloads_nothing(tmp_path):
    w = World(tmp_path, _windows_archives())
    w.provision(NVIDIA)
    w.fetched.clear()
    w.asked.clear()
    w.ran.clear()
    res = w.provision(NVIDIA)
    assert res.backend == "cuda" and w.fetched == [] and w.asked == [] and w.ran_server() == []
    # a pin bump (new sha) is NOT "already placed"
    w.pins = replace(w.pins, assets=tuple(replace(a, sha256="0" * 64) if a.name == CUDART else a
                                          for a in w.pins.assets))
    assert native._placed(w.root, "cuda", w.pins, w.pins.for_backend("windows", "x64", "cuda")) is None


def test_checksum_mismatch_places_nothing_and_runs_nothing(tmp_path):
    w = World(tmp_path, _windows_archives())
    for name, data in w.archives.items():  # same size, different bytes
        w.served[name] = bytes([data[0] ^ 1]) + data[1:]
    res = w.provision(NVIDIA)
    assert res.backend is None and res.exe is None and res.gpu == "cpu"
    assert not (w.root / "cuda").exists() and not (w.root / "cpu").exists()
    assert w.ran_server() == []  # nothing unverified was executed
    assert native.CID_RUNTIME_MISSING in _cids(res)
    rec = w.record()
    assert rec["gpu"] == "cpu" and rec["exe"] is None and rec["sha256"] is None
    staging = w.root / native.STAGING_DIRNAME
    assert [p.name for p in staging.iterdir()] == [native.DOWNLOADS_DIRNAME]
    assert list((staging / native.DOWNLOADS_DIRNAME).iterdir()) == []


def test_cuda_checksum_mismatch_falls_to_cpu_with_a_deferral(tmp_path):
    w = World(tmp_path, _windows_archives())
    w.served[CUDART] = b"\0" * len(w.archives[CUDART])
    res = w.provision(NVIDIA)
    assert res.backend == "cpu" and res.gpu == "cpu" and not (w.root / "cuda").exists()
    assert _cids(res) == [native.CID_RUNTIME_MISSING]
    assert w.record()["gpu"] == "cpu"


def test_size_mismatch_is_refused(tmp_path):
    w = World(tmp_path, _windows_archives())
    w.served[CUDA] = w.archives[CUDA][:-1]  # short
    res = w.provision(NVIDIA)
    assert not (w.root / "cuda").exists() and res.gpu == "cpu"
    assert native.CID_RUNTIME_MISSING in _cids(res)
    assert "the pin says" in res.deferrals[0].detected  # refused on size, before hashing
    assert CUDART not in w.fetched  # stopped at the first bad asset


class _Endless(io.RawIOBase):
    """An oversized response (bounded only so a broken cap cannot hang the
    suite): counts what the downloader pulled."""

    def __init__(self, limit: int):
        self.pulled = 0
        self.limit = limit

    def readable(self) -> bool:
        return True

    def read(self, n: int = -1) -> bytes:
        n = min(native._CHUNK if n is None or n < 0 else n, self.limit - self.pulled)
        self.pulled += n
        return b"\0" * n


def test_size_cap_stops_an_oversized_download_while_streaming(tmp_path):
    w = World(tmp_path, _windows_archives())
    endless = _Endless(len(w.archives[CPU]) + 8 * native._CHUNK)
    w.fetch = lambda url: endless  # type: ignore[method-assign]
    res = w.provision(NOGPU)
    assert res.backend is None and native.CID_RUNTIME_MISSING in _cids(res)
    assert endless.pulled <= len(w.archives[CPU]) + native._CHUNK
    assert "more than the pinned" in res.deferrals[0].detected


def test_fetch_failure_falls_to_cpu_with_a_deferral(tmp_path):
    w = World(tmp_path, _windows_archives())
    w.fail.add(CUDA)
    res = w.provision(NVIDIA)
    assert res.backend == "cpu" and _cids(res) == [native.CID_RUNTIME_MISSING]
    assert "connection reset" in res.deferrals[0].detected


def test_cuda_listing_none_is_never_promoted(tmp_path):
    w = World(tmp_path, _windows_archives(cuda_out=NONE))
    res = w.provision(NVIDIA)
    assert not (w.root / "cuda").exists()
    assert res.backend == "cpu" and res.gpu == "cpu"
    assert _cids(res) == [native.CID_GPU_UNAVAILABLE]
    assert not any(p.name != native.DOWNLOADS_DIRNAME for p in (w.root / native.STAGING_DIRNAME).iterdir())


def test_hip_none_tries_vulkan(tmp_path):
    w = World(tmp_path, _windows_archives(rocm_out=NONE))
    res = w.provision(AMD)
    assert w.fetched == [ROCM, VULKAN]
    assert res.backend == "vulkan" and res.gpu == "vulkan" and _cids(res) == []
    assert not (w.root / "hip").exists() and (w.root / "vulkan" / "llama-server.exe").is_file()
    assert len(w.asked) == 1 and "AMD HIP SDK terms" in w.asked[0] and "rocm_kpack.dll" in w.asked[0]


def test_hip_and_vulkan_none_end_on_cpu_with_gpu_unavailable(tmp_path):
    w = World(tmp_path, _windows_archives(rocm_out=NONE, vulkan_out=NONE))
    res = w.provision(AMD)
    assert res.backend == "cpu" and _cids(res) == [native.CID_GPU_UNAVAILABLE]


def test_hip_device_prefix_promotes_hip(tmp_path):
    w = World(tmp_path, _windows_archives(rocm_out=_devices("ROCm0: AMD Radeon RX 7900 XTX (24560 MiB, 24000 MiB free)")))
    assert w.provision(AMD).gpu == "hip" and w.fetched == [ROCM]


def test_no_gpu_downloads_the_cpu_build_without_asking(tmp_path):
    w = World(tmp_path, _windows_archives())
    res = w.provision(NOGPU, interactive=False)
    assert res.backend == "cpu" and w.asked == [] and w.fetched == [CPU] and _cids(res) == []


def test_old_nvidia_driver_opens_the_vendor_page_and_a_no_stops(tmp_path):
    old = replace(NVIDIA, nvidia_driver="512.15")
    w = World(tmp_path, _windows_archives())
    res = w.provision(old, answer=False)
    assert res.abort and w.opened == [native.NVIDIA_DRIVER_URL] and w.fetched == []
    assert "Continue on CPU for now?" in w.asked[0] and "512.15" in w.asked[0]

    w2 = World(tmp_path / "unattended", _windows_archives())
    res2 = w2.provision(old, interactive=False)
    assert not res2.abort and w2.opened == [] and w2.fetched == [CPU]
    assert sorted(_cids(res2)) == sorted([native.CID_RUNTIME_MISSING, native.CID_GPU_UNAVAILABLE])

    w3 = World(tmp_path / "yes", _windows_archives())
    res3 = w3.provision(replace(NVIDIA, nvidia_driver=None), answer=True)
    assert res3.backend == "cpu" and CUDA not in w3.fetched


def test_macos_clears_quarantine_only_on_verified_files_and_warns_on_codesign(tmp_path):
    archives = {MAC_ARM: _tgz({"build/bin/llama-server": _script(_devices("MTL0: Apple M2 Max (49152 MiB, 49151 MiB free)")),
                               "build/bin/libggml.dylib": b"lib"})}
    w = World(tmp_path, archives)
    res = w.provision(MAC)
    assert res.gpu == "metal" and res.backend == "metal"
    cleared = [a[3] for a in w.ran if a[:2] == ["xattr", "-d"]]
    assert sorted(Path(p).name for p in cleared) == ["libggml.dylib", "llama-server"]
    assert all(native.STAGING_DIRNAME in p for p in cleared)  # extracted from the verified archive
    assert any("Open Anyway" in line for line in w.logs)
    assert "marks it as trusted" in w.asked[0]


def test_macos_metal_without_a_device_is_placed_on_cpu_with_a_deferral(tmp_path):
    w = World(tmp_path, {MAC_ARM: _tgz({"llama-server": _script(NONE)})})
    res = w.provision(MAC)
    assert res.backend == "metal" and res.gpu == "cpu" and _cids(res) == [native.CID_GPU_UNAVAILABLE]


# --------------------------------------------------------------------------
# consent (install_prompts + install step [2c])
# --------------------------------------------------------------------------

@pytest.mark.parametrize("args,tty,answer,expected", [
    (SimpleNamespace(yes=False, quiet=False), True, "", True),
    (SimpleNamespace(yes=False, quiet=False), True, "y", True),
    (SimpleNamespace(yes=False, quiet=False), True, "n", False),
    (SimpleNamespace(yes=True, quiet=False), True, "y", False),
    (SimpleNamespace(yes=False, quiet=True), True, "y", False),
    (SimpleNamespace(yes=False, quiet=False), False, "y", False),
])
def test_consent_rule(args, tty, answer, expected):
    asked: list[str] = []

    def ask(text: str) -> str:
        asked.append(text)
        return answer

    assert install_prompts.consent(args, "q? [Y/n] ", input_fn=ask, stdin_isatty=tty) is expected
    assert bool(asked) == (tty and not args.yes and not args.quiet)


class _Tty:
    def __init__(self, tty: bool):
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


class _Report:
    def __init__(self):
        self.entries: list = []
        self.resolved: list = []

    def add_entry(self, entry) -> None:
        self.entries.append(entry)

    def mark_resolved(self, cid) -> None:
        self.resolved.append(cid)


@pytest.mark.parametrize("flags,tty,answer,downloads", [
    ({}, True, "y", True),
    ({}, True, "n", False),
    ({"yes": True}, True, "y", False),
    ({"quiet": True}, True, "y", False),
    ({}, False, "y", False),
])
def test_install_step_consent(tmp_path, monkeypatch, flags, tty, answer, downloads):
    archives = {MAC_ARM: _tgz({"llama-server": _script(_devices("MTL0: Apple M1 (16384 MiB, 16383 MiB free)"))})}
    w = World(tmp_path, archives)
    monkeypatch.setattr(sys, "stdin", _Tty(tty))
    monkeypatch.setattr("builtins.input", lambda _text: answer)
    args = SimpleNamespace(**{"yes": False, "quiet": False, **flags})
    report = _Report()
    sysinfo = SimpleNamespace(os_name="Darwin", gpu_vendor="metal", gpu_name="")
    res = native.install_step(args, sysinfo, report, record_root=w.orc, machine="arm64", run=w.run,
                              vct_root=w.vct, models_dir=w.models, fetch=w.fetch, opener=w.opened.append,
                              log=w.logs.append, pins=w.pins)
    assert bool(w.fetched) is downloads
    if downloads:
        assert res.gpu == "metal" and report.entries == []
    else:
        assert res.backend is None and w.record()["gpu"] == "cpu"
        assert [e.condition_id for e in report.entries] == [native.CID_RUNTIME_MISSING]


def test_install_step_windows_decline_fetches_no_gpu_runtime(tmp_path, monkeypatch):
    w = World(tmp_path, _windows_archives())
    monkeypatch.setattr(sys, "stdin", _Tty(False))
    report = _Report()
    sysinfo = SimpleNamespace(os_name="Windows", gpu_vendor="nvidia", gpu_name="RTX")

    def run(argv, *, cwd=None, timeout=120):
        if argv[0] == "nvidia-smi":
            return 0, "552.22\n"
        return w.run(argv, cwd=cwd, timeout=timeout)

    res = native.install_step(SimpleNamespace(yes=True, quiet=False), sysinfo, report, record_root=w.orc,
                              machine="AMD64", run=run, vct_root=w.vct, models_dir=w.models, fetch=w.fetch,
                              log=w.logs.append, pins=w.pins)
    assert w.fetched == [CPU] and res.gpu == "cpu"
    assert [e.condition_id for e in report.entries] == [native.CID_RUNTIME_MISSING]


def test_install_step_is_a_no_op_on_linux_and_stops_on_a_driver_no(tmp_path, monkeypatch):
    calls: list = []
    monkeypatch.setattr(native, "provision", lambda *a, **k: calls.append(a) or native.ProvisionResult())
    native.install_step(SimpleNamespace(yes=False, quiet=False), SimpleNamespace(os_name="Linux"),
                        record_root=tmp_path)
    assert calls == []
    monkeypatch.setattr(native, "provision", lambda *a, **k: native.ProvisionResult(abort=True))
    with pytest.raises(SystemExit):
        native.install_step(SimpleNamespace(yes=False, quiet=False),
                            SimpleNamespace(os_name="Windows", gpu_vendor="", gpu_name=""),
                            record_root=tmp_path, machine="AMD64")


class _Flow:
    def __init__(self, **_kw):
        self.report = _Report()
        self.folder = None

    def arm(self):
        pass


class _Gate:
    def __init__(self, _mode):
        pass

    def begin(self):
        pass


def test_install_runs_step_2c_after_the_system_detection(monkeypatch):
    """The wiring: install.py's main() reaches the step with the detected
    system and the run's deferral report (the step itself is tested above).
    Same harness as test_v02106_compose_prereq's main() test."""
    import install
    from vco_lib import compose_prereq, install_companions, install_resume

    noop = lambda *a, **k: None  # noqa: E731
    for name in ("_adopt_post_venv_handoff", "_ensure_running_under_mcp_venv",
                 "validate_source_repo", "_normalise_parsed_args", "_seed_run_report",
                 "_check_global_lean_ctx_hooks", "_check_windows_shell_prereqs",
                 "_audit_and_offer_env_secret_migration", "_log_install_event",
                 "_print_system_info", "_detect_optional_companions"):
        monkeypatch.setattr(install, name, noop)
    monkeypatch.setattr(install_companions, "adopt_relaunch", noop)
    monkeypatch.setattr(install_resume, "load_session", noop)
    # main() stores what the stub returns; undone with the rest of the patch.
    monkeypatch.setattr(install, "_RESUME_SESSION", install._RESUME_SESSION)
    monkeypatch.setattr(install, "InstallDeferralFlow", _Flow)
    monkeypatch.setattr(install, "InstallUpdateGate", _Gate)
    monkeypatch.setattr(install, "_resolve_adopt_project_mode", lambda *a, **k: "auto")
    monkeypatch.setattr(install, "_resume_verified", lambda *a, **k: True)
    sysinfo = install.SystemInfo(os_name="Windows", has_gpu=False, has_metal=False, container_cmd="",
                                 gpu_name="")
    monkeypatch.setattr(install, "_detect_system", lambda args, rep: sysinfo)
    monkeypatch.setattr(compose_prereq, "install_preflight", lambda *a, **k: True)
    seen: list = []

    def fake_step(args, info, report, *, record_root):
        seen.append((info, report, record_root))
        raise SystemExit(7)

    monkeypatch.setattr(install._native_runtime, "install_step", fake_step)
    monkeypatch.setattr(install, "_create_venv", lambda *a: pytest.fail("ran past step 2c"))
    monkeypatch.setattr(sys, "argv", ["install.py", "--yes"])
    with pytest.raises(SystemExit) as exc:
        install.main()
    assert exc.value.code == 7
    assert seen and seen[0][0] is sysinfo and seen[0][2] == install.PROJECT_ROOT
    assert isinstance(seen[0][1], _Report)


# --------------------------------------------------------------------------
# the record and the uninstaller
# --------------------------------------------------------------------------

def test_step7_record_keeps_the_runtime_keys(tmp_path):
    embedding_pull_plan.record_runtime(tmp_path, {"backend": "native", "gpu": "cuda", "release": "b13043",
                                                  "asset": CUDA, "sha256": "a" * 64, "exe": "x"})
    rec = embedding_pull_plan.record_profile(tmp_path, {"text_model": "qwen3"}, ["cpu"])
    assert rec["gpu"] == "cuda" and rec["text_model"] == "qwen3"
    with pytest.raises(ValueError):
        embedding_pull_plan.record_runtime(tmp_path, {"text_model": "x"})


def test_uninstall_plans_the_runtime_root(tmp_path):
    vct = tmp_path / ".vct"
    (vct / RUNTIME_DIRNAME / "cuda").mkdir(parents=True)
    (vct / RUNTIME_DIRNAME / "cuda" / "llama-server.exe").write_bytes(b"MZ")
    plan = uninstall_artifacts.build_plan(os_name="Windows", home=tmp_path, vct_root=vct, env={})
    tree = [r for r in plan.remove if r.path == vct / RUNTIME_DIRNAME]
    assert tree and tree[0].kind == "tree"
    uninstall_artifacts.execute(plan, hub_running=lambda: False, runner=lambda *a, **k: 0)
    assert not (vct / RUNTIME_DIRNAME).exists()
    assert RUNTIME_DIRNAME in uninstall_state.VCO_OWNED_NAMES


def test_uninstall_removes_a_runtime_link_not_its_target(tmp_path):
    vct = tmp_path / ".vct"
    vct.mkdir()
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "keep").write_text("mine")
    (vct / RUNTIME_DIRNAME).symlink_to(target)
    plan = uninstall_artifacts.build_plan(os_name="Linux", home=tmp_path, vct_root=vct, env={})
    uninstall_artifacts.execute(plan, hub_running=lambda: False, runner=lambda *a, **k: 0)
    assert (target / "keep").read_text() == "mine" and not (vct / RUNTIME_DIRNAME).exists()


# --------------------------------------------------------------------------
# PN-3/PN-4 fix round (Kimi review 2026-12-16)
# --------------------------------------------------------------------------

LLVMPIPE_OUT = _devices("Vulkan0: llvmpipe (LLVM 15.0.6, 256 bits) (1024 MiB, 512 MiB free)")


def test_a_software_vulkan_device_is_never_promoted(tmp_path):
    w = World(tmp_path, _windows_archives(rocm_out=NONE, vulkan_out=LLVMPIPE_OUT))
    res = w.provision(AMD)
    assert not (w.root / "vulkan").exists()
    assert res.backend == "cpu" and res.gpu == "cpu"
    assert _cids(res) == [native.CID_GPU_UNAVAILABLE]
    assert "llvmpipe" in res.deferrals[0].detected


def test_a_device_list_from_a_failing_run_is_never_promoted(tmp_path):
    cuda_ok_but_exit_1 = {**_windows_archives(), CUDA: _zip({
        "llama-server.exe": _script(_devices("CUDA0: NVIDIA GeForce RTX 4080 (16375 MiB, 15000 MiB free)"), rc=1),
        "ggml-cuda.dll": b"cuda"})}
    w = World(tmp_path, cuda_ok_but_exit_1)
    res = w.provision(NVIDIA)
    assert not (w.root / "cuda").exists()
    assert res.backend == "cpu" and res.gpu == "cpu"
    assert _cids(res) == [native.CID_RUNTIME_MISSING]
    assert "exit 1" in res.deferrals[0].detected


def _windows_step(w: World, report: Any, monkeypatch, vendor: str = "nvidia"):
    monkeypatch.setattr(sys, "stdin", _Tty(True))
    monkeypatch.setattr("builtins.input", lambda _text: "y")

    def run(argv, *, cwd=None, timeout=120):
        if argv[0] == "nvidia-smi":
            return 0, "552.22\n"
        return w.run(argv, cwd=cwd, timeout=timeout)

    return native.install_step(SimpleNamespace(yes=False, quiet=False),
                               SimpleNamespace(os_name="Windows", gpu_vendor=vendor, gpu_name="GPU"),
                               report, record_root=w.orc, machine="AMD64", run=run, vct_root=w.vct,
                               models_dir=w.models, fetch=w.fetch, log=w.logs.append, pins=w.pins)


def test_install_step_resolves_gpu_unavailable_only_on_a_verified_gpu_build(tmp_path, monkeypatch):
    """`local_models_gpu_unavailable` is paired-resolution (install step [2c]
    AND the session check emit it): install clears it only when THIS run's
    staging `--list-devices` positively listed a GPU device."""
    w = World(tmp_path / "ok", _windows_archives())
    report = _Report()
    assert _windows_step(w, report, monkeypatch).gpu == "cuda"
    assert report.resolved == [native.CID_GPU_UNAVAILABLE]

    report = _Report()  # a re-run on the already-placed build ran no L1: no evidence, no clear
    _windows_step(w, report, monkeypatch)
    assert report.resolved == []

    w2 = World(tmp_path / "none", _windows_archives(cuda_out=NONE))
    report = _Report()
    assert _windows_step(w2, report, monkeypatch).gpu == "cpu"
    assert report.resolved == []
    assert [e.condition_id for e in report.entries] == [native.CID_GPU_UNAVAILABLE]

    w3 = World(tmp_path / "nogpu", _windows_archives())
    report = _Report()
    assert _windows_step(w3, report, monkeypatch, vendor="").gpu == "cpu"
    assert report.resolved == []


def test_session_l1_row_survives_a_linux_update_and_a_verified_gpu_install_clears_it(tmp_path, monkeypatch):
    """Real order (Kimi review 2026-12-16 #7): the session check writes
    `local_models_gpu_unavailable` to the ledger; an `install.py --update` on
    Linux (step [2c] a no-op) must NOT drop it at finalize; a later install
    whose staging check lists a hardware GPU device clears it."""
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    import install
    from vco_lib import deferral_emit, install_deferral_flow as idf
    from vco_lib import gpu_verify as gv
    from vco_lib.deferral_report import DeferralReport

    root = tmp_path / "root"
    (root / ".claude" / "context").mkdir(parents=True)
    verdict = gv.parse_l1(NONE, "cuda")
    entry = gv.l1_deferral_entry(verdict, gpu="cuda")
    assert entry is not None
    deferral_emit.emit(root, entry)

    def ids() -> list[str]:
        return [e.condition_id for e in DeferralReport.read(root).entries]

    def run_install(sysinfo, w=None) -> None:
        flow = idf.InstallDeferralFlow(root, owned_ids=install._INSTALL_OWNED_CONDITION_IDS,
                                       owned_prefixes=install._INSTALL_OWNED_CONDITION_PREFIXES)
        flow.seed()
        if w is None:
            native.install_step(SimpleNamespace(yes=False, quiet=False), sysinfo, flow.report,
                                record_root=tmp_path / "orc")
        else:
            _windows_step(w, flow.report, monkeypatch)
        flow.finalize()

    assert ids() == [native.CID_GPU_UNAVAILABLE]
    run_install(SimpleNamespace(os_name="Linux"))
    assert ids() == [native.CID_GPU_UNAVAILABLE]
    run_install(None, World(tmp_path / "w", _windows_archives()))
    assert ids() == []


def test_real_install_order_activates_native_and_aligns_the_descriptor_port(tmp_path, monkeypatch):
    """Step [2c] runs before [5b]. A taken canonical port must therefore give
    the committed row AND the hub's launch descriptor the same fallback port."""
    from tests.common.launcher_db_fixture import make_launcher_db
    from vco_lib import service_endpoints as se
    from vco_lib import service_reconcile as sr
    from vco_lib.local_model_server import provision_wire

    w = World(tmp_path, _windows_archives())
    report = _Report()
    placed = _windows_step(w, report, monkeypatch)
    assert placed.exe is not None and placed.exe.is_file()
    db = make_launcher_db(tmp_path / "registry" / "launcher.db")
    monkeypatch.setenv("VCT_LAUNCHER_DB_PATH", str(db))
    monkeypatch.setenv("VCT_STATE_DIR", str(w.vct))
    monkeypatch.setattr(provision_wire, "default_local_models_dir", lambda: w.models)
    # The provisioner was explicitly a Windows host; let reconcile read that
    # same fake host without changing the test process's real platform.
    monkeypatch.setattr(native, "sys", SimpleNamespace(platform="win32"), raising=False)

    kwargs = dict(
        # install.py passes retire_for_native=True; only install activates native
        # (the reconcile CLI never moves a container).
        phase="install", retire_for_native=True,
        orchestrator_root=w.orc, runtime=None, db_path=db, env={},
        fetch=lambda _url, _timeout: None, port_free=lambda port: port != 11435,
        apply_kwargs={
            "write_infra_env": lambda *_args: None,
            "reproject": lambda *_args: None,
            "register_mcps": lambda *_args: True,
            "rerender_root": lambda *_args: None,
        },
    )
    result = sr.reconcile(**kwargs)
    assert not result.abort
    row = se.load_rows(db)["local_models"]  # the row the hub supervisor reads
    descriptor = json.loads((w.models / "launch.json").read_text(encoding="utf-8"))
    assert descriptor["port"] == row.port == 11436
    assert descriptor["argv"][descriptor["argv"].index("--port") + 1] == "11436"
    assert (row.mode, row.backend, row.port) == ("vco_managed", "native", 11436)
    assert row.enabled and row.autostart  # the hub supervision predicate's remaining conditions

    # A later update keeps the native backend even after the port is free.
    kwargs["phase"] = "update"
    kwargs["port_free"] = lambda _port: True
    again = sr.reconcile(**kwargs)
    kept = se.load_rows(db)["local_models"]
    assert not again.abort and kept.backend == "native" and kept.port == 11436


def test_a_linux_reconcile_ignores_a_native_install_record(tmp_path, monkeypatch):
    w = World(tmp_path, _windows_archives())
    w.provision(NVIDIA)
    monkeypatch.setattr(native, "sys", SimpleNamespace(platform="linux"), raising=False)
    assert native.placed_native_exe(w.orc) is None


def test_the_launch_descriptor_follows_a_moved_local_models_row(tmp_path, monkeypatch):
    """PN-2 bug (found by PN-5): the descriptor listened on the container port
    11434 while every client reaches the row's port. A moved row moves it."""
    from tests.common.launcher_db_fixture import make_launcher_db
    from vco_lib import service_endpoints as se

    db = make_launcher_db(tmp_path / "moved" / "launcher.db")
    se.write_rows([se.EndpointRow(service="local_models", mode="vco_managed", host="127.0.0.1",
                                  port=23456, source="install_probe", backend="native")], db_path=db)
    monkeypatch.setenv("VCT_LAUNCHER_DB_PATH", str(db))
    w = World(tmp_path, _windows_archives())
    w.provision(NVIDIA)
    launch = json.loads((w.models / "launch.json").read_text())
    assert launch["port"] == 23456
    assert launch["argv"][launch["argv"].index("--port") + 1] == "23456"


def test_an_explicit_port_wins_over_the_row(tmp_path):
    w = World(tmp_path, _windows_archives())
    native.provision(NVIDIA, consent=lambda _t: True, interactive=True, record_root=w.orc,
                     vct_root=w.vct, models_dir=w.models, fetch=w.fetch, run=w.run,
                     opener=w.opened.append, log=w.logs.append, pins=w.pins, local_models_port=31337)
    assert json.loads((w.models / "launch.json").read_text())["port"] == 31337


def test_the_runtime_root_has_one_home():
    """The runtime dir name and root are launch's (the module the hub's
    ``paths --json`` serves); native, the uninstaller and quiesce use it."""
    from vco_lib.local_model_server import launch

    assert native.runtime_root is launch.runtime_root
    assert not hasattr(native, "RUNTIME_DIRNAME")
    assert uninstall_state.RUNTIME_DIRNAME is launch.RUNTIME_DIRNAME
    assert launch.RUNTIME_DIRNAME in uninstall_state.VCO_OWNED_NAMES
