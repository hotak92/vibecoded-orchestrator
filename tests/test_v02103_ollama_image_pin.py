"""Every shipped compose file pins the SAME local model server build (v0.2.103 F3;
v0.2.111 llama.cpp).

v0.2.103 field case (Windows, 2026-10-16): an old Ollama pin refused a tier
model, so a fresh install could not pull its own summary model — the lesson
kept here is "one pin, verified, everywhere". v0.2.111: the `ollama` service
runs llama.cpp `llama-server`; build b13119 is pinned BY DIGEST (llama.cpp
publishes a rolling build per commit), the CPU image in the base files and
the matching GPU build in each overlay. The digests are the ones the P0 spike
verified on 2026-12-10.
"""
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
COMPOSE_FILES = (
    "infrastructure/docker-compose.yml",
    "infrastructure/docker-compose.gpu.yml",
    "infrastructure/podman-compose.gpu.yml",
    "infrastructure/docker-compose.rocm.yml",
    "infrastructure/podman-compose.rocm.yml",
    "infrastructure/docker-compose.amd-rocm.yml",
    "infrastructure/podman-compose.amd-rocm.yml",
    "infrastructure/docker-compose.vulkan.yml",
    "infrastructure/podman-compose.vulkan.yml",
    "claude_mcp_servers/compose.yaml",
)
#: Build b13119 (2026-12-09), the digests verified in the P0 spike.
PINNED = {
    "server": "sha256:e8da32ac2b1806db0afa27c50874d474cd8576437e452da17173991540b4dd41",
    "server-cuda": "sha256:69767ed034dd325226b3981e1ee5a4a54b74cc7de838b1142afc72eda444c061",
    "server-rocm": "sha256:d7040f60a566068c334a51eda2dacf7942ebd5f807f6fd4cc43930d9bef60aa7",
    "server-vulkan": "sha256:3056c94574162f99d1d7e77f49366575bed481388d0ef56348e9b7409597dd4f",
}
_IMAGE = re.compile(r"^\s*image:\s*ghcr\.io/ggml-org/llama\.cpp:(server(?:-[a-z]+)?)@(sha256:[0-9a-f]{64})\s*$",
                    re.M)


def _pins():
    out = {}
    for rel in COMPOSE_FILES:
        text = (REPO / rel).read_text(encoding="utf-8")
        assert "docker.io/ollama/ollama" not in text, f"{rel}: still pins the Ollama image"
        found = _IMAGE.findall(text)
        assert found, f"{rel}: no digest-pinned ghcr.io/ggml-org/llama.cpp image line"
        out[rel] = found
    return out


def test_every_compose_file_pins_the_verified_build_by_digest():
    for rel, found in _pins().items():
        for variant, digest in found:
            assert PINNED.get(variant) == digest, f"{rel}: {variant}@{digest} is not the verified pin"


def test_each_file_runs_the_variant_its_hardware_needs():
    expect = {"gpu": "server-cuda", "rocm": "server-rocm", "vulkan": "server-vulkan"}
    for rel, found in _pins().items():
        want = next((v for k, v in expect.items() if f".{k}.yml" in rel or f"-{k}.yml" in rel), "server")
        assert {variant for variant, _ in found} == {want}, rel
