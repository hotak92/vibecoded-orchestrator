# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.113: the Python requirements resolve on an Intel Mac, and only there
do they differ.

PyTorch's last macOS x86_64 wheel is 2.2.2 (CPython 3.8-3.12), so the plain
``torch>=2.11.0`` could never install on an Intel Mac. The markers are checked
here for every platform VCO installs on; that the resulting set really
installs is checked on an Intel runner by ``.github/workflows/intel-mac.yml``.
"""
from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement

REPO_ROOT = Path(__file__).resolve().parent.parent

#: (sys_platform, platform_machine) of every platform that is NOT an Intel Mac.
OTHERS = [("linux", "x86_64"), ("linux", "aarch64"), ("darwin", "arm64"),
          ("win32", "AMD64"), ("win32", "ARM64")]
PYTHONS = ["3.11", "3.12", "3.13", "3.14"]


def _env(plat: str, machine: str, py: str) -> dict[str, str]:
    return {
        "sys_platform": plat, "platform_machine": machine, "python_version": py,
        "python_full_version": f"{py}.1", "implementation_name": "cpython",
        "implementation_version": f"{py}.1", "platform_python_implementation": "CPython",
        "platform_system": {"linux": "Linux", "darwin": "Darwin", "win32": "Windows"}[plat],
        "os_name": "nt" if plat == "win32" else "posix",
        "platform_release": "", "platform_version": "", "extra": "",
    }


def _requirements_txt() -> list[Requirement]:
    out = []
    for raw in (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
        line = re.split(r"\s#", raw, maxsplit=1)[0].strip()
        if line and not line.startswith("#"):
            out.append(Requirement(line))
    return out


def _pyproject_mcp() -> list[Requirement]:
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return [Requirement(r) for r in data["project"]["optional-dependencies"]["mcp"]]


SOURCES = {"requirements.txt": _requirements_txt, "pyproject [mcp]": _pyproject_mcp}


def _active(reqs: list[Requirement], env: dict[str, str]) -> dict[str, str]:
    got: dict[str, str] = {}
    for r in reqs:
        if r.marker is None or r.marker.evaluate(env):
            assert r.name not in got, f"{r.name} is active twice for {env}"
            got[r.name] = str(r.specifier)
    return got


@pytest.mark.parametrize("source", sorted(SOURCES))
@pytest.mark.parametrize("py", PYTHONS)
@pytest.mark.parametrize("plat,machine", OTHERS)
def test_every_other_platform_resolves_as_before(source, py, plat, machine):
    reqs = SOURCES[source]()
    got = _active(reqs, _env(plat, machine, py))
    assert got["torch"] == ">=2.11.0"
    assert got["sentence-transformers"] == ">=5.4.1"
    # The Intel-only caps never reach another platform, and nothing else is
    # conditional: every other name is active.
    assert "numpy" not in got and "cryptography" not in got
    assert set(got) == {r.name for r in reqs} - {"numpy", "cryptography"}


@pytest.mark.parametrize("source", sorted(SOURCES))
@pytest.mark.parametrize("py", ["3.11", "3.12"])
def test_intel_mac_gets_the_last_torch_with_a_wheel(source, py):
    got = _active(SOURCES[source](), _env("darwin", "x86_64", py))
    assert got["torch"] == "==2.2.2"
    assert got["numpy"] == "<2"  # torch 2.2.2 is built against the numpy 1 ABI
    assert got["cryptography"] == "<49"  # 49+ has no macOS x86_64 wheel
    assert got["sentence-transformers"] == ">=5.4.1"


@pytest.mark.parametrize("source", sorted(SOURCES))
@pytest.mark.parametrize("py", ["3.13", "3.14"])
def test_intel_mac_without_any_torch_wheel_skips_it(source, py):
    """No torch exists there; sentence-transformers would drag one in."""
    got = _active(SOURCES[source](), _env("darwin", "x86_64", py))
    assert not {"torch", "sentence-transformers", "numpy"} & set(got)
    assert {"mcp", "weaviate-client", "fastapi", "transformers"} <= set(got)


@pytest.mark.parametrize("py", PYTHONS)
@pytest.mark.parametrize("plat,machine", [*OTHERS, ("darwin", "x86_64")])
def test_both_declarations_agree(plat, machine, py):
    env = _env(plat, machine, py)
    txt, toml = (_active(f(), env) for f in (_requirements_txt, _pyproject_mcp))
    for name in ("torch", "sentence-transformers", "numpy", "cryptography", "transformers"):
        assert txt.get(name) == toml.get(name), name


@pytest.mark.parametrize("ram,cores", [(8.0, 2), (16.0, 6), (64.0, 18)])
def test_the_ladder_picks_the_model_server_on_an_intel_mac(monkeypatch, ram, cores):
    """No nvidia-smi / rocm-smi / lspci there: the code model must be one the
    local model server serves, never the torch-only CodeSage."""
    from vco_lib import code_embed_serving, embedding_selection, gpu_device

    # The conftest pins host_probe's answer, so the real probe layer is read.
    monkeypatch.setattr(gpu_device.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(gpu_device.shutil, "which", lambda *_a, **_k: None)
    card = gpu_device.select_gpu_device(gpu_device.enumerate_gpus())
    assert card is None
    model = embedding_selection.select_code_model_for_host(
        gpu_vram_gb=0.0, ram_gb=ram, cores=cores, gpu_vendor="")
    assert "codesage" not in model.lower()
    assert code_embed_serving.container_pairing(model) == ("ollama", model)
