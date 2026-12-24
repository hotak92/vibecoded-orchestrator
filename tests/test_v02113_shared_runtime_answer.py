"""v0.2.113 (A-044): the three SessionStart container hooks share one
``containers resolve`` answer (:mod:`vco_lib.container_session_answer`)."""
from __future__ import annotations

import dataclasses
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from tests.common.child_env import child_env
from vco_lib import container_session_answer as csa
from vco_lib.containers import RuntimeResolution, RuntimeState

REPO = Path(__file__).resolve().parents[1]
OK = RuntimeResolution(RuntimeState.RESOLVED, "podman", "podman", ["podman-compose"],
                       "standalone", True, "podman usable with podman-compose")
DOWN = RuntimeResolution(RuntimeState.ABSENT, None, "podman", None, None, False, "engine down")


class Resolver:
    def __init__(self, answer: RuntimeResolution, delay: float = 0.0) -> None:
        self.answer, self.delay, self.calls = answer, delay, 0

    def __call__(self) -> RuntimeResolution:
        self.calls += 1
        time.sleep(self.delay)
        return self.answer


@pytest.fixture(autouse=True)
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path))
    return tmp_path


def _together(resolver: Resolver, n: int = 3) -> list[RuntimeResolution]:
    out: list[RuntimeResolution] = []
    threads = [threading.Thread(target=lambda: out.append(csa.resolve_shared(resolver)))
               for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    return out


def test_three_hooks_at_the_same_moment_resolve_once() -> None:
    resolver = Resolver(OK, delay=0.5)
    assert _together(resolver) == [OK] * 3
    assert resolver.calls == 1


def test_a_failed_answer_is_never_shared(state: Path) -> None:
    resolver = Resolver(DOWN, delay=0.2)
    assert _together(resolver) == [DOWN] * 3
    assert resolver.calls == 3
    assert not state.joinpath(*csa.ANSWER_REL).exists()


@pytest.mark.parametrize("change", ["stale", "future", "damaged", "not-resolved", "other-pin"])
def test_an_answer_that_cannot_be_trusted_is_asked_again(
    state: Path, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    csa.resolve_shared(Resolver(OK))
    path = state.joinpath(*csa.ANSWER_REL)
    data = json.loads(path.read_text(encoding="utf-8"))
    if change == "stale":
        data["at"] -= csa.TTL_S + 1
    elif change == "future":
        data["at"] += 3600
    elif change == "not-resolved":
        data["answer"]["state"] = "absent"
    elif change == "other-pin":
        monkeypatch.setenv("VCT_CONTAINER_RUNTIME", "docker")
    path.write_text("{" if change == "damaged" else json.dumps(data), encoding="utf-8")
    fresh = Resolver(dataclasses.replace(OK, reason="asked again"))
    assert csa.resolve_shared(fresh).reason == "asked again" and fresh.calls == 1


def test_a_slow_first_hook_holds_the_others_only_for_their_limit() -> None:
    slow = Resolver(OK, delay=2.0)
    first = threading.Thread(target=csa.resolve_shared, args=(slow,))
    first.start()
    time.sleep(0.3)
    own = Resolver(OK)
    began = time.monotonic()
    csa.resolve_shared(own, wait_s=0.3)
    assert own.calls == 1 and time.monotonic() - began < 1.5
    first.join(30)


@pytest.mark.parametrize("hook", ["ensure-containers", "verify-container-ports",
                                  "ensure-code-embed-service"])
def test_the_hooks_ask_for_the_shared_answer(hook: str) -> None:
    for ext, flag in (("sh", "--shell"), ("ps1", "--json")):
        text = (REPO / f"templates/hooks/{hook}.{ext}").read_text(encoding="utf-8-sig")
        assert f"vco_lib.containers resolve {flag} --shared" in text


def test_the_shared_cli_answer_equals_the_plain_one(tmp_path: Path) -> None:
    """Including the PATH line for a runtime found outside PATH, on the run
    that resolves and on the one that reads; the runtime is asked once."""
    calls = tmp_path / "calls"
    windows = sys.platform == "win32"
    stub = tmp_path / "bin" / ("podman.bat" if windows else "podman")
    stub.parent.mkdir()
    stub.write_text(f'@echo x>>"{calls}"\r\n' if windows else
                    f"#!/bin/sh\necho x >> '{calls}'\n", encoding="utf-8")
    stub.chmod(0o755)
    extra = {"HOME": str(tmp_path), "PATH": str(tmp_path / "empty"),
             "VCT_TOOL_SEARCH_DIRS": str(stub.parent), "VCT_CONTAINER_RUNTIME": "podman"}

    def ask(*flags: str) -> str:
        return subprocess.run(
            [sys.executable, "-m", "vco_lib.containers", "resolve", "--shell", *flags],
            env=child_env(**extra), cwd=REPO, capture_output=True, text=True, encoding="utf-8",
            timeout=60, check=True).stdout

    plain = ask()
    assert plain.startswith("PATH=")
    calls.unlink()
    assert ask("--shared") == plain
    asked = calls.read_text(encoding="utf-8")
    assert ask("--shared") == plain
    assert calls.read_text(encoding="utf-8") == asked
