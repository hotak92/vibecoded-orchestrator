# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""A changed reranker image must carry a new module version.

An installed machine rebuilds the image only when the version in
``vct-module.json`` changes (the image tag is made of it). v0.2.111-v0.2.113
changed the server and its learner under the same version, so updated machines
kept running the code of 2026-11. This test pins the digest of everything the
Dockerfile copies to the version it was recorded for.

When it fails: raise ``version`` in ``claude_mcp_servers/rl_reranker/vct-module.json``
if the last release already shipped the current one, then run
``python tests/rl_reranker/test_image_version_bump.py`` to record the new digest.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "claude_mcp_servers" / "rl_reranker"
RECORD = Path(__file__).with_name("image_version_record.json")


def copied_files() -> list[Path]:
    """The Dockerfile itself and every checkout file its COPY lines name."""
    dockerfile = MODULE / "Dockerfile"
    out = {dockerfile}
    for line in dockerfile.read_text(encoding="utf-8").splitlines():
        if not line.startswith("COPY ") or "--from=" in line:
            continue
        words = [w for w in line.split()[1:] if not w.startswith("--")]
        for src in words[:-1]:
            path = ROOT / src
            assert path.exists(), f"the Dockerfile copies {src}, which does not exist"
            out.update([path] if path.is_file() else (
                f for f in path.rglob("*") if f.is_file() and "__pycache__" not in f.parts))
    # by text: Path objects sort without regard to case on Windows
    return sorted(out, key=lambda p: p.relative_to(ROOT).as_posix())


def _content(path: Path) -> bytes:
    data = path.read_bytes()
    if path.name == "vct-module.json":  # the version itself is not a change
        data = re.sub(rb'"version": "[^"]*"', b'"version": ""', data, count=1)
    return data.replace(b"\r\n", b"\n")


def current() -> dict[str, str]:
    h = hashlib.sha256()
    for path in copied_files():
        h.update(path.relative_to(ROOT).as_posix().encode() + b"\0")
        h.update(hashlib.sha256(_content(path)).digest())
    version = json.loads((MODULE / "vct-module.json").read_text(encoding="utf-8"))["version"]
    return {"version": version, "digest": h.hexdigest()}


def test_a_changed_image_has_a_recorded_version():
    assert current() == json.loads(RECORD.read_text(encoding="utf-8")), (
        "the files of the reranker image changed: installed machines rebuild it only for a new "
        "version. See the docstring of this file.")


def test_the_digest_covers_the_server_and_its_learner():
    names = {p.name for p in copied_files()}
    assert {"Dockerfile", "rl_server.py", "online_learning.py", "requirements.txt",
            "rl_training_targets.py", "vct-module.json"} <= names


if __name__ == "__main__":
    RECORD.write_text(json.dumps(current(), indent=2) + "\n", encoding="utf-8")
    print(RECORD.read_text(encoding="utf-8"))
