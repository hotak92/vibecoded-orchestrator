# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.110 P7 — the doctor does not flag code_embed when it is not in the stack.

The ``code_embed`` container is part of the install only on a GPU host serving
a VCO code model (``CODE_EMBED_IN_STACK`` in ``infrastructure/.env``). On a
machine where install wrote ``false`` (or adopted an Ollama-served model), the
container never runs, so a "service down / unknown" finding is noise about a
service this install does not have. Fix: no finding when the marker is False.
A pre-v0.2.102 install has NO marker — keep the old probe behaviour there.

Red pre-fix: the False marker is ignored and a STALE/UNKNOWN finding is emitted.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _root(tmp_path: Path, marker: str | None) -> Path:
    (tmp_path / "vco_lib").mkdir()
    (tmp_path / "vco_lib" / "__init__.py").write_text("", encoding="utf-8")
    if marker is not None:
        infra = tmp_path / "infrastructure"
        infra.mkdir()
        (infra / ".env").write_text(f"CODE_EMBED_IN_STACK={marker}\n", encoding="utf-8")
    return tmp_path


def _res(verdict_state):
    from vco_lib import code_embed_image, doctor

    return doctor.DoctorResolvers(
        code_embed_state=lambda root: verdict_state,
        code_embed_rebuild_context=lambda: code_embed_image.RebuildContext(),
        infra_declarations=lambda: None,
    )


def test_not_in_stack_emits_no_finding(tmp_path):
    from vco_lib import code_embed_image, doctor

    root = _root(tmp_path, "false")
    stale = code_embed_image.ImageState(code_embed_image.STALE, "old image")
    assert doctor.probe_code_embed_image(root, _res(stale), {}) == []
    unknown = code_embed_image.ImageState(code_embed_image.UNKNOWN, "service down")
    assert doctor.probe_code_embed_image(root, _res(unknown), {}) == []


def test_in_stack_still_reports_stale(tmp_path):
    from vco_lib import code_embed_image, doctor

    root = _root(tmp_path, "true")
    stale = code_embed_image.ImageState(code_embed_image.STALE, "old image")
    findings = doctor.probe_code_embed_image(root, _res(stale), {})
    assert findings and findings[0].status == doctor.STATUS_PROBLEM


def test_absent_marker_keeps_the_old_probe(tmp_path):
    from vco_lib import code_embed_image, doctor

    root = _root(tmp_path, None)
    stale = code_embed_image.ImageState(code_embed_image.STALE, "old image")
    findings = doctor.probe_code_embed_image(root, _res(stale), {})
    assert findings and findings[0].status == doctor.STATUS_PROBLEM