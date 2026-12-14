# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111: the atomic ".tmp" leak contract — stale-sibling sweep + kill-path cleanup.

The module promised "No ``.tmp`` leaks on any code path" while a writer
killed between ``mkstemp`` and ``os.replace`` (an MCP server SIGKILLed at
session end) left its ``<name>.<8 chars>.tmp`` sibling behind forever.
These tests pin the precise contract:

* exception paths — including ``KeyboardInterrupt`` / ``SystemExit``, which
  the byte writer's old ``except Exception`` missed — clean up inline;
* an ``atexit`` registry covers a normal interpreter exit with a live temp;
* the NEXT atomic write to the same target sweeps stale siblings, and only
  them: the exact mkstemp shape for that target (or its ``tmp_prefix``),
  regular files only, never symlinks, never directories, never other names;
  a removal failure is logged, never raised;
* :func:`sweep_state_dir` + ``python -m vco_lib.atomic sweep`` do the same
  on demand for a whole VCO state dir (doctor / session-start material).
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from vco_lib import atomic

#: Back-dating for a "stale" sibling — well past STALE_TMP_AGE_S (600 s).
OLD = 3600.0


def _age(path: Path, seconds: float, *, follow_symlinks: bool = True) -> None:
    past = time.time() - seconds
    os.utime(path, (past, past), follow_symlinks=follow_symlinks)


def _sibling(tmp_path: Path, name: str, *, age_s: float = OLD) -> Path:
    p = tmp_path / name
    p.write_text("leftover", encoding="utf-8")
    _age(p, age_s)
    return p


# ── the act: the next write reclaims a killed writer's leak ──


def test_next_write_sweeps_a_killed_writers_leak(tmp_path):
    target = tmp_path / "rl_project_identity_cache.json"
    leak = _sibling(tmp_path, "rl_project_identity_cache.json.abcd1234.tmp")
    atomic.atomic_write_json(target, {"roots": {}})
    assert not leak.exists(), "a stale mkstemp sibling must be swept by the next write"
    assert target.read_text(encoding="utf-8").startswith("{")


def test_stream_writer_sweeps_stale_sibling(tmp_path):
    target = tmp_path / "big.jsonl"
    leak = _sibling(tmp_path, "big.jsonl.abcd1234.tmp")
    with atomic.atomic_text_stream(target) as fh:
        fh.write("line\n")
    assert not leak.exists()
    assert target.read_text(encoding="utf-8") == "line\n"


def test_custom_tmp_prefix_sweeps_only_its_own_scheme(tmp_path):
    # agent_alerts' dot-led prefix: its own temps are swept, the default
    # scheme's leftovers (a DIFFERENT writer's) are not this write's business.
    target = tmp_path / "queue.delivering.123"
    own = _sibling(tmp_path, ".alerts-abcd1234.tmp")
    other = _sibling(tmp_path, "queue.delivering.123.abcd1234.tmp")
    atomic.atomic_write_bytes(target, b"rows", tmp_prefix=".alerts-")
    assert not own.exists()
    assert other.exists()


# ── the leave-alone cases, on the write path ──


def test_fresh_sibling_is_kept(tmp_path):
    target = tmp_path / "cache.json"
    fresh = _sibling(tmp_path, "cache.json.abcd1234.tmp", age_s=0)
    atomic.atomic_write_text(target, "body")
    assert fresh.exists(), "a live writer's seconds-old temp must never be swept"


def test_differently_named_files_are_kept(tmp_path):
    target = tmp_path / "cache.json"
    kept = [
        _sibling(tmp_path, "cache.json.notes.tmp"),      # not 8 mkstemp chars
        _sibling(tmp_path, "cache.json.ABCDEFGH.tmp"),   # uppercase: not the alphabet
        _sibling(tmp_path, "cache.json.abcd12345.tmp"),  # 9 chars
        _sibling(tmp_path, "other.json.abcd1234.tmp"),   # different target
        _sibling(tmp_path, "cache.json.tmp"),            # no random part
        _sibling(tmp_path, "cache.json.lock"),           # the lock sidecar
    ]
    atomic.atomic_write_text(target, "body")
    for p in kept:
        assert p.exists(), f"sweep touched a file outside its own scheme: {p.name}"


@pytest.mark.skipif(
    os.utime not in os.supports_follow_symlinks,
    reason="cannot back-date a symlink itself on this platform",
)
def test_symlink_sibling_is_kept_and_never_followed(tmp_path):
    target = tmp_path / "cache.json"
    victim = _sibling(tmp_path, "victim.bin")
    link = tmp_path / "cache.json.abcd1234.tmp"
    os.symlink(victim, link)
    _age(link, OLD, follow_symlinks=False)
    atomic.atomic_write_text(target, "body")
    assert link.is_symlink(), "a symlink matching the pattern must be left alone"
    assert victim.exists()
    assert victim.read_text(encoding="utf-8") == "leftover"


def test_directory_sibling_is_kept(tmp_path):
    target = tmp_path / "cache.json"
    d = tmp_path / "cache.json.abcd1234.tmp"
    d.mkdir()
    _age(d, OLD)
    atomic.atomic_write_text(target, "body")
    assert d.is_dir(), "a directory matching the pattern must be left alone"


def test_sweep_failure_is_logged_not_raised(tmp_path, monkeypatch, capsys):
    target = tmp_path / "cache.json"
    leak = _sibling(tmp_path, "cache.json.abcd1234.tmp")
    real_unlink = os.unlink

    def refuse(path):
        if str(path).endswith("cache.json.abcd1234.tmp"):
            raise OSError("permission denied")
        return real_unlink(path)

    monkeypatch.setattr(os, "unlink", refuse)
    atomic.atomic_write_text(target, "body")  # must NOT raise
    assert target.read_text(encoding="utf-8") == "body"
    assert leak.exists()
    assert "could not remove stale temp" in capsys.readouterr().err


# ── the kill path: exceptions beyond Exception, and the atexit registry ──


@pytest.mark.parametrize("exc", [KeyboardInterrupt, SystemExit])
def test_byte_writer_cleans_temp_on_control_flow_exception(tmp_path, monkeypatch, exc):
    target = tmp_path / "cache.json"

    def boom(*args, **kwargs):
        raise exc()

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(exc):
        atomic.atomic_write_bytes(target, b"data")
    assert list(tmp_path.glob("*.tmp")) == [], (
        "SIGINT/SystemExit mid-write must not leak the tempfile"
    )


def test_atexit_registry_unlinks_registered_temps(tmp_path):
    p = tmp_path / "live.json.abcd1234.tmp"
    p.write_text("x", encoding="utf-8")
    atomic._LIVE_TEMPS.add(str(p))
    try:
        atomic._cleanup_live_temps()
        assert not p.exists()
        assert str(p) not in atomic._LIVE_TEMPS
    finally:
        atomic._LIVE_TEMPS.discard(str(p))


def test_completed_write_leaves_nothing_registered(tmp_path):
    target = tmp_path / "cache.json"
    atomic.atomic_write_bytes(target, b"data")
    assert not [s for s in atomic._LIVE_TEMPS if s.startswith(str(tmp_path))]


# ── the sweep functions themselves ──


def test_sweep_stale_tmp_removes_only_stale_exact_shape(tmp_path):
    target = tmp_path / "cache.json"
    stale = _sibling(tmp_path, "cache.json.abcd1234.tmp")
    fresh = _sibling(tmp_path, "cache.json.efgh5678.tmp", age_s=0)
    kept = _sibling(tmp_path, "cache.json.notes.tmp")
    removed = atomic.sweep_stale_tmp(target)
    assert removed == [stale]
    assert not stale.exists()
    assert fresh.exists()
    assert kept.exists()


def test_sweep_stale_tmp_max_age_override(tmp_path):
    target = tmp_path / "cache.json"
    fresh = _sibling(tmp_path, "cache.json.abcd1234.tmp", age_s=0)
    assert atomic.sweep_stale_tmp(target, max_age_s=0) == [fresh]
    assert not fresh.exists()


def test_sweep_never_raises_on_unlistable_dir(tmp_path):
    assert atomic.sweep_state_dir(tmp_path / "nope") == []
    assert atomic.sweep_stale_tmp(tmp_path / "nope" / "x.json") == []


@pytest.mark.skipif(
    os.utime not in os.supports_follow_symlinks,
    reason="cannot back-date a symlink itself on this platform",
)
def test_sweep_state_dir_conservative_and_top_level_only(tmp_path):
    stale = _sibling(tmp_path, "a.json.abcd1234.tmp")
    fresh = _sibling(tmp_path, "b.json.efgh5678.tmp", age_s=0)
    plain = _sibling(tmp_path, "notes.txt")
    victim = _sibling(tmp_path, "victim.bin")
    link = tmp_path / "c.json.abcd1234.tmp"
    os.symlink(victim, link)
    _age(link, OLD, follow_symlinks=False)
    d = tmp_path / "d.json.abcd1234.tmp"
    d.mkdir()
    _age(d, OLD)
    sub = tmp_path / "sub"
    sub.mkdir()
    nested = _sibling(sub, "e.json.abcd1234.tmp")

    removed = atomic.sweep_state_dir(tmp_path)
    assert removed == [stale]
    assert not stale.exists()
    for p in (fresh, plain, victim, nested):
        assert p.exists()
    assert link.is_symlink()
    assert d.is_dir()


def test_sweep_state_dir_dry_run_removes_nothing(tmp_path):
    stale = _sibling(tmp_path, "a.json.abcd1234.tmp")
    assert atomic.sweep_state_dir(tmp_path, dry_run=True) == [stale]
    assert stale.exists()


# ── the CLI a doctor pass / session-start hook can call ──


def test_cli_sweep_dry_run_then_real(tmp_path, capsys):
    stale = _sibling(tmp_path, "a.json.abcd1234.tmp")
    assert atomic._main(["sweep", "--root", str(tmp_path), "--dry-run"]) == 0
    assert stale.exists()
    out = capsys.readouterr().out
    assert "would remove 1" in out
    assert str(stale) in out
    assert atomic._main(["sweep", "--root", str(tmp_path)]) == 0
    assert not stale.exists()
    assert "removed 1" in capsys.readouterr().out
