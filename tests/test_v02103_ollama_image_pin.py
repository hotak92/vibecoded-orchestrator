"""Every shipped compose file pins the SAME local model server build (v0.2.103 F3;
v0.2.111 llama.cpp).

v0.2.103 field case (Windows, 2026-10-16): an old Ollama pin refused a tier
model, so a fresh install could not pull its own summary model — the lesson
kept here is "one pin, verified, everywhere". v0.2.111: the `ollama` service
runs llama.cpp `llama-server`; build b13043 is pinned BY DIGEST (llama.cpp
publishes a rolling build per commit), the CPU image in the base files and
the matching GPU build in each overlay. b13043 replaced the P0 spike's b13119
pin on 2026-12-15: the newest build that also has a GitHub release (native
assets), with bit-identical embeddings and identical router answers.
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
#: Build b13043 (2026-12-07): the four OCI index digests, verified against the
#: registry's `server*-b13043` tags on 2026-12-15.
PINNED = {
    "server": "sha256:fd349ea1bebb5b2eb1e31987260d955261d6c9f2d72bf7768d7922e76f0dcb1a",
    "server-cuda": "sha256:6bbf1bd33f7f5e12bbeb6d6f08c1df30367bb03727521bc222e286ee083eb5e3",
    "server-rocm": "sha256:05ab2bf849128d7c1da625a3e4ce32a6033ebe04a724b77d35764f9f7906085e",
    "server-vulkan": "sha256:03f40a5a8ad74c8e6e477db85b7a8688ec8a1d53e3a188fb7751dc0366554e13",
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
