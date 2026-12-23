# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""One container-runtime answer for the hooks of a session start (v0.2.113, A-044).

``ensure-containers``, ``verify-container-ports`` and
``ensure-code-embed-service`` start at the same moment and each asked
``python -m vco_lib.containers resolve``, which starts the runtime's client
several times (``version``, ``info``, compose detection). With ``--shared`` the
first one writes its answer to a per-user file and the others read it; the
decision itself stays in :func:`vco_lib.containers.resolve`.

An answer is used only when it is a SUCCESS (``resolved``; a refused pin, a
stopped engine or a probe that could not run is asked again every time), at
most :data:`TTL_S` old, and made for the same question (:func:`_question`:
install root, runtime pins, ``PATH``, engine hosts). A hook that finds another
one resolving waits up to :data:`WAIT_S` for it, inside the shortest hook
timeout (15 s), then resolves by itself; so does one whose predecessor failed.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Callable, Optional

from vco_lib.containers import RuntimeResolution, RuntimeState, read_runtime_txt, resolve
from vco_lib.tool_search_dirs import ENV_OVERRIDE

ANSWER_REL = ("state", "container-runtime.json")
TTL_S = 60.0
WAIT_S = 6.0

_ENV_INPUTS = ("PATH", "HOME", "USERPROFILE", "VCT_CONTAINER_RUNTIME", "VCT_ORCHESTRATOR_ROOT",
               "DOCKER_HOST", "DOCKER_CONTEXT", "CONTAINER_HOST", "CONTAINER_CONNECTION",
               "PODMAN_COMPOSE_PROVIDER", ENV_OVERRIDE)


def _question() -> str:
    """Digest of everything the answer depends on besides the engine itself."""
    from vco_lib.python_exe import resolve_install_root  # noqa: PLC0415

    root = resolve_install_root()
    parts = [str(root), str(read_runtime_txt(root)), *(os.environ.get(k, "") for k in _ENV_INPUTS)]
    return hashlib.sha256(json.dumps(parts).encode("utf-8")).hexdigest()


def _read(path: Path, question: str, now: float) -> Optional[RuntimeResolution]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["question"] != question or not 0 <= now - float(data["at"]) < TTL_S:
            return None
        answer = dict(data["answer"])
        answer["state"] = RuntimeState(answer["state"])
        found = RuntimeResolution(**answer)
    except (OSError, ValueError, TypeError, KeyError):
        return None
    return found if found.state is RuntimeState.RESOLVED else None


def resolve_shared(resolver: Callable[[], RuntimeResolution] = resolve,
                   wait_s: float = WAIT_S) -> RuntimeResolution:
    """:func:`vco_lib.containers.resolve`, shared between concurrent hooks."""
    from vco_lib.atomic import LockTimeout, atomic_write_json, exclusive_file_lock  # noqa: PLC0415
    from vco_lib.paths import vct_root_dir  # noqa: PLC0415

    path = vct_root_dir().joinpath(*ANSWER_REL)
    question = _question()

    def _resolve_and_share() -> RuntimeResolution:
        answer = resolver()
        if answer.state is RuntimeState.RESOLVED:
            try:
                atomic_write_json(path, {"at": time.time(), "question": question,
                                         "answer": answer.to_dict()})
            except OSError:
                pass  # the next hook resolves for itself
        return answer

    known = _read(path, question, time.time())
    if known is not None:
        return known
    lock = path.with_name(path.name + ".lock")
    asked = time.monotonic()
    try:
        with exclusive_file_lock(lock, timeout_s=wait_s):
            known = _read(path, question, time.time())
            if known is not None:
                return known
            if time.monotonic() - asked < 0.1:  # nobody was resolving
                return _resolve_and_share()
    except (LockTimeout, OSError):
        pass
    # The hook ahead failed or is slow: ask without the lock, so failures do
    # not queue one behind the other.
    return _resolve_and_share()
