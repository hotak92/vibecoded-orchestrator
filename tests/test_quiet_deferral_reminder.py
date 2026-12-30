# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The CLAUDE.md reminder block only exists when a ledger needs doing."""

from __future__ import annotations

import os
from pathlib import Path

from vco_lib.deferral_report import (
    _DEFERRED_REL,
    _REMINDER_BEGIN,
    DeferralEntry,
    DeferralReport,
    _ensure_claude_md_reminder,
)


def _entry(cid: str, disposition: str | None = None) -> DeferralEntry:
    return DeferralEntry(
        condition_id=cid,
        title="Title",
        detected="Detected",
        why_deferred="Why",
        command_to_apply="python install.py --update",
        severity="info" if disposition in ("informational_record", "environmental") else "warning",
        disposition=disposition,
    )


def _report(*entries: DeferralEntry) -> DeferralReport:
    report = DeferralReport()
    for entry in entries:
        report.add_entry(entry)
    return report


def test_informational_only_ledger_removes_existing_block_and_keeps_ledger(tmp_path: Path) -> None:
    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text("# Project\n", encoding="utf-8")
    assert _report(_entry("bundle_user_modified_preserved", "action_required")).write(tmp_path)
    assert _REMINDER_BEGIN in claude_md.read_text(encoding="utf-8")

    info_only = _report(
        _entry("kg_access_phantom_repaired", "informational_record"),
        _entry("dual_ollama_detected", "environmental"),
    )
    assert info_only.write(tmp_path) is True

    body = claude_md.read_text(encoding="utf-8")
    assert _REMINDER_BEGIN not in body
    assert "Pending VCO action" not in body
    assert body.strip() == "# Project"
    ledger = (tmp_path / _DEFERRED_REL).read_text(encoding="utf-8")
    assert "kg_access_phantom_repaired" in ledger
    assert "dual_ollama_detected" in ledger


def test_explicit_demotion_of_actionable_condition_removes_block(tmp_path: Path) -> None:
    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text("# Project\n", encoding="utf-8")
    assert _report(_entry("bundle_user_modified_preserved")).write(tmp_path)
    assert _REMINDER_BEGIN in claude_md.read_text(encoding="utf-8")

    assert _report(
        _entry("bundle_user_modified_preserved", "informational_record")
    ).write(tmp_path)
    assert _REMINDER_BEGIN not in claude_md.read_text(encoding="utf-8")


def test_auto_retryable_counts_as_actionable_and_keeps_block(tmp_path: Path) -> None:
    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text("# Project\n", encoding="utf-8")
    _report(_entry("kg_sync_no_embedding_backend", "auto_retryable")).write(tmp_path)
    body = claude_md.read_text(encoding="utf-8")
    assert _REMINDER_BEGIN in body
    assert "**1 actionable**" in body


def test_informational_only_without_block_leaves_bytes_and_mtime(tmp_path: Path) -> None:
    claude_md = tmp_path / "CLAUDE.md"
    original = "# Project\n\nOwn notes.\n"
    claude_md.write_text(original, encoding="utf-8")
    stamp = 1_600_000_000_000_000_000
    os.utime(claude_md, ns=(stamp, stamp))
    before = claude_md.stat().st_mtime_ns

    assert _report(_entry("kg_access_phantom_repaired", "informational_record")).write(tmp_path)
    assert claude_md.read_text(encoding="utf-8") == original
    assert claude_md.stat().st_mtime_ns == before


def test_entries_none_still_writes_block(tmp_path: Path) -> None:
    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text("# Project\n", encoding="utf-8")
    _ensure_claude_md_reminder(tmp_path)
    assert _REMINDER_BEGIN in claude_md.read_text(encoding="utf-8")
