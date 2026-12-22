# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""A GPU that CUDA reports but this PyTorch build cannot run on means CPU.

Seen on an RTX 5060 Ti (Blackwell, sm_120) under the CUDA 12.6 images:
``torch.cuda.is_available()`` was True, every kernel then failed with
"no kernel image is available for execution on the device", the code-embed
service answered 500 to every ``/embed`` and the code-graph walk waited for
hours. Both services now run one tiny kernel before choosing CUDA. The two
probes are mirrors (separate images), so both are pinned here.

``torch`` is faked: the suite needs no real GPU and no torch wheel.
"""
from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(_REPO_ROOT), str(_REPO_ROOT / "claude_mcp_servers")):
    if _p not in sys.path:
        sys.path.insert(0, _p)


class _Tensor:
    def __add__(self, other):
        return self

    def item(self):
        return 2.0


def _fake_torch(*, available: bool, kernels_run: bool) -> types.ModuleType:
    torch = types.ModuleType("torch")

    def ones(*_a, device=None, **_k):
        if device == "cuda" and not kernels_run:
            raise RuntimeError(
                "CUDA error: no kernel image is available for execution on the device"
            )
        return _Tensor()

    cuda = types.SimpleNamespace(
        is_available=lambda: available,
        get_device_capability=lambda _i=0: (12, 0),
        get_device_name=lambda _i=0: "NVIDIA GeForce RTX 5060 Ti",
        get_arch_list=lambda: ["sm_50", "sm_60", "sm_70", "sm_75", "sm_80", "sm_86", "sm_90"],
    )
    torch.ones = ones
    torch.cuda = cuda
    torch.backends = types.SimpleNamespace(mps=None)
    torch.device = lambda spec: ("device", spec)
    return torch


# ─── code-embed service ─────────────────────────────────────────────────────


@pytest.fixture
def server():
    import claude_mcp_servers.code_embedding_service.server as es

    return es


@pytest.mark.parametrize("requested", ["auto", "cuda"])
def test_code_embed_uses_the_cpu_when_the_gpu_cannot_run_kernels(
    server, monkeypatch, caplog, requested
):
    monkeypatch.setitem(sys.modules, "torch", _fake_torch(available=True, kernels_run=False))
    monkeypatch.setattr(server, "DEVICE", requested)
    with caplog.at_level("WARNING"):
        assert server._resolve_device() == "cpu"
    assert "sm_120" in caplog.text and "Using the CPU" in caplog.text


def test_code_embed_keeps_a_gpu_that_runs_kernels(server, monkeypatch):
    monkeypatch.setitem(sys.modules, "torch", _fake_torch(available=True, kernels_run=True))
    monkeypatch.setattr(server, "DEVICE", "auto")
    assert server._resolve_device() == "cuda"


def test_code_embed_without_cuda_is_cpu(server, monkeypatch):
    monkeypatch.setitem(sys.modules, "torch", _fake_torch(available=False, kernels_run=False))
    monkeypatch.setattr(server, "DEVICE", "auto")
    assert server._resolve_device() == "cpu"


# ─── RL reranker ────────────────────────────────────────────────────────────


@pytest.fixture
def rl_model(monkeypatch):
    rl = pytest.importorskip("claude_mcp_servers.rl_reranker.rl_model")
    if not getattr(rl, "_HAS_TORCH", False):
        # The device resolver short-circuits without torch; pretend it is
        # there so the decision itself is what the test exercises.
        monkeypatch.setattr(rl, "_HAS_TORCH", True)
    return rl


@pytest.mark.parametrize("requested", ["auto", "cuda", "cuda:0"])
def test_reranker_uses_the_cpu_when_the_gpu_cannot_run_kernels(
    rl_model, monkeypatch, caplog, requested
):
    fake = _fake_torch(available=True, kernels_run=False)
    monkeypatch.setitem(sys.modules, "torch", fake)
    monkeypatch.setattr(rl_model, "torch", fake, raising=False)
    with caplog.at_level("WARNING"):
        assert rl_model.RLModel._resolve_device(requested) == ("device", "cpu")
    assert "sm_120" in caplog.text and "Using the CPU" in caplog.text


def test_reranker_keeps_a_gpu_that_runs_kernels(rl_model, monkeypatch):
    fake = _fake_torch(available=True, kernels_run=True)
    monkeypatch.setitem(sys.modules, "torch", fake)
    monkeypatch.setattr(rl_model, "torch", fake, raising=False)
    assert rl_model.RLModel._resolve_device("auto") == ("device", "cuda:0")
