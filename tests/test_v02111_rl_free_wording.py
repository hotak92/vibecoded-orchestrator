# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 B5-L3: the RL reranker is free and bundled (since v0.2.106), so
the surfaces a user or contributor reads must not call it paid / Pro tier.

The list below is the user-facing and contributor-facing text that described
it that way until this release (the Preferences retrieval-data hint, the
licence manager, the new-project ``.env`` scaffold, the troubleshooting and
hook docs, the issue template). Historical notes that say what it WAS
("former paid", "until v0.2.105", "no more paid") are allowed.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]

SURFACES = (
    "launcher/src/routes/preferences/+page.svelte",
    "launcher/src/lib/components/LicenseManagerModal.svelte",
    "launcher/src/lib/types/launcher.ts",
    "launcher/src/lib/module-active-gate.ts",
    "vco_lib/env_template.py",
    "docs/TROUBLESHOOTING.md",
    "docs/features/03-agents-skills-hooks.md",
    "docs/license/KEY_DISCOVERY.md",
    ".github/ISSUE_TEMPLATE/feature_request.md",
)

_RL = r"(?:reranker|RL module|RL retrieval|RL server)"
_PAID = r"(?:\bpaid\b|\bPro[ -]tier\b|\bPro\b)"
_CLAIM = re.compile(rf"(?i){_RL}[^\n]{{0,60}}{_PAID}|{_PAID}[^\n]{{0,60}}{_RL}")
_HISTORY = re.compile(r"(?i)former paid|then paid|no more paid|until v0\.2\.10[56]|"
                      r"is free|and free|free and|retired|superseded")


@pytest.mark.parametrize("rel", SURFACES)
def test_rl_reranker_is_not_described_as_paid(rel: str) -> None:
    text = (REPO / rel).read_text(encoding="utf-8")
    offenders = [ln.strip() for ln in text.splitlines()
                 if _CLAIM.search(ln) and not _HISTORY.search(ln)]
    # Two-line phrasing ("RL\n reranker (a paid module"): join wrapped prose
    # lines — never across a new list item, heading, table row or tag.
    joined = re.sub(r"[ \t]*\n[ \t]*(?![-*#|<]|\d+\.|\n)", " ", text)
    offenders += [m.group(0) for m in _CLAIM.finditer(joined)
                  if not _HISTORY.search(joined[max(0, m.start() - 80):m.end() + 80])
                  and m.group(0) not in offenders]
    assert not offenders, f"{rel} still calls the RL reranker paid: {offenders}"
