# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.112 — the summary ladder is Sonnet (medium) -> GLM-5.3-Flash
(medium) -> DeepSeek V4.1 Flash (medium), then the local / OpenAI / API
tiers unchanged (owner 2026-12-22).

* the ``cli`` tier asks the headless ``claude -p`` for ONE model constant
  at ONE effort constant, in the availability probe AND the real call (a
  probe on another model proves nothing about the model summaries use);
* the cloud vendors' payload carries the effort explicitly — what a vendor
  then SERVES is its documented business (QwenCloud maps ``medium`` to
  ``high`` on DeepSeek itself; ``model_router/effort.py`` rewrites nothing);
* the sidecars record the MODEL beside the backend (additive ``model``
  field): old entries without it stay current, nothing is re-queued.

All synthetic: no CLI, no vendor, no Weaviate, no network. ``sb`` is a
fresh ``summary_backends`` with an isolated VCT state dir (the summary
suite's fixture shape).
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from vco_lib import summary_health as sh  # noqa: E402

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCRIPTS = _REPO_ROOT / "templates" / "scripts"
_SB_PATH = _SCRIPTS / "summary_backends.py"
_CODE_GEN_PATH = _SCRIPTS / "generate-code-summary.py"

_SUMMARY_ENV = (
    "KG_SUMMARY_BACKEND", "CODE_SUMMARY_BACKEND", "KG_SUMMARY_TIMEOUT",
    "VCO_SUMMARY_BREAKER", "VCO_SUMMARY_BREAKER_COOLDOWN",
    "VCO_SUMMARY_BREAKER_CAPACITY_COOLDOWN",
    "VCO_SUMMARY_BREAKER_CAPACITY_STRIKES",
    "VCO_SUMMARY_BREAKER_QUOTA_COOLDOWN",
    "VCO_SUMMARY_BREAKER_OTHER_COOLDOWN",
    "VCO_SUMMARY_BREAKER_OTHER_STRIKES",
    "VCT_ORCHESTRATOR_ROOT", "KG_PROJECT_ROOT",
    "OPENAI_API_KEY", "ANTHROPIC_API_KEY",
)


def _load(name: str, path: Path) -> types.ModuleType:
    sys.modules.pop(name, None)
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def state_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Isolated VCT state dir — the breaker latch and the flag-verdict cache
    must never touch ~/.vct."""
    target = tmp_path / "vct-state"
    target.mkdir()
    monkeypatch.setenv("VCT_STATE_DIR", str(target))
    for key in _SUMMARY_ENV:
        monkeypatch.delenv(key, raising=False)
    return target


@pytest.fixture()
def sb(state_dir: Path):
    """Fresh summary_backends with a captured logger and empty caches."""
    mod = _load("_v02112_sb", _SB_PATH)
    mod.reset_backend_cache()
    mod.reset_breaker(persisted=True)
    lines: list[str] = []
    mod.set_logger(lines.append)
    setattr(mod, "log_lines", lines)  # dynamic test handle
    return mod
_HELP_WITH_EFFORT = (
    "Usage: claude -p [prompt]\n\nOptions:\n"
    "  --model <model>            The model\n"
    "  --effort <level>           Reasoning effort: low, medium, high\n"
    "  --settings <file-or-json>  Path to a settings JSON file or a JSON\n"
    "  --mcp-config <path>        Load MCP servers from a JSON file\n"
    "  add --strict-mcp-config to skip MCP servers too\n"
)
_HELP_WITHOUT_EFFORT = _HELP_WITH_EFFORT.replace(
    "  --effort <level>           Reasoning effort: low, medium, high\n", "")


def _spy_cli(sb, monkeypatch, tmp_path, *, help_text: str) -> dict:
    """A claude binary whose ``--help`` is *help_text*; every ``claude -p``
    spawn is recorded, never run. The binary is a real (empty) file, so its
    fingerprint — the on-disk flag-verdict cache's key — is genuine."""
    fake_cli = tmp_path / "claude"
    fake_cli.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(sb.shutil, "which", lambda name: str(fake_cli))
    monkeypatch.setattr(sb, "_cli_help_text", lambda _path: help_text)
    seen: list[tuple[list, dict]] = []

    def _fake_run(argv, **kwargs):
        seen.append((list(argv), dict(kwargs)))
        return types.SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    return {"cli": str(fake_cli), "seen": seen, "lines": sb.log_lines}


def _pair(argv: list, flag: str):
    assert flag in argv, argv
    return argv[argv.index(flag) + 1]


class _FakeResponse:
    """``urlopen``'s return value: a context manager with ``read()``."""

    def __init__(self, payload):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return json.dumps(self._payload).encode("utf-8")


def _registry(monkeypatch, sb) -> None:
    """A synthetic gateway registry: z.ai + QwenCloud rows, the gateway's own
    cheap-rung model for z.ai, the ``SUMMARY_TIER_MODELS`` override for
    QwenCloud (the same shape ``test_v02103``'s registry uses)."""
    rows = {
        "zai": SimpleNamespace(vendor_id="zai", display_name="Z.ai",
                               display_suffix="",
                               upstream="https://z.example",
                               auth_header="Authorization",
                               auth_scheme="Bearer "),
        "qwen": SimpleNamespace(vendor_id="qwen", display_name="QwenCloud",
                                display_suffix="",
                                upstream="https://q.example",
                                auth_header="Authorization",
                                auth_scheme="Bearer "),
    }
    ladder = (SimpleNamespace(to_vendor_id="zai", to_model_id="glm-5.3-flash"),)

    class _Resolver:
        def resolve(self, vendor):
            return SimpleNamespace(key="k-TEST")

    monkeypatch.setattr(sb, "_load_gateway_registry", lambda: (
        rows, ladder, "2023-06-01", _Resolver()))


# ═══════════════════════════════════════════════════════════════════════════
# The cli tier — Sonnet at medium, in BOTH spawns
# ═══════════════════════════════════════════════════════════════════════════
class TestCliTierSonnetAtMedium:
    def test_the_ladder_constants(self, sb):
        assert sb.CLI_SUMMARY_MODEL == "sonnet"
        assert sb.SUMMARY_EFFORT == "medium"

    def test_probe_and_real_call_ask_for_the_same_model_and_effort(
            self, sb, monkeypatch, tmp_path):
        spy = _spy_cli(sb, monkeypatch, tmp_path, help_text=_HELP_WITH_EFFORT)
        assert sb.cli_available() is True
        probe = spy["seen"][0][0]
        sb.call_cli("node body")
        real = spy["seen"][-1][0]

        for argv in (probe, real):
            assert _pair(argv, "--model") == "sonnet", argv
            assert _pair(argv, "--effort") == "medium", argv
        # ONE constant pair drives both spawns: the probe proves the model
        # (and its quota) the real call then spends.
        assert (_pair(probe, "--model"), _pair(probe, "--effort")) == \
            (_pair(real, "--model"), _pair(real, "--effort"))
        assert probe[2:4] == ["say ok", "--model"]
        assert "--no-session-persistence" in probe and \
            "--no-session-persistence" in real

    def test_the_api_tier_and_its_model_are_untouched(self, sb):
        """The direct pay-per-use API tier is NOT the summary ladder's first
        step: its model id stays exactly what it was."""
        assert sb.ANTHROPIC_MODEL == "claude-haiku-5-5"
        assert sb.CLI_SUMMARY_MODEL != sb.ANTHROPIC_MODEL

    def test_a_cli_without_the_effort_flag_runs_at_its_default_and_says_so(
            self, sb, monkeypatch, tmp_path):
        """Never guessed: an unknown flag would fail EVERY summary call. The
        verdict is read once per binary; the log line is printed once."""
        spy = _spy_cli(sb, monkeypatch, tmp_path,
                       help_text=_HELP_WITHOUT_EFFORT)
        assert sb.cli_available() is True
        sb.call_cli("node body")
        sb.call_cli("another node")
        for argv, _kw in spy["seen"]:
            assert "--effort" not in argv, argv
            assert _pair(argv, "--model") == "sonnet", argv
        effort_notes = [line for line in spy["lines"] if "--effort" in line]
        assert len(effort_notes) == 1, effort_notes
        assert "default effort" in effort_notes[0]

    def test_the_probe_ceiling_fits_a_larger_model(
            self, sb, monkeypatch, tmp_path):
        """A probe timeout reads as "CLI unusable" and moves every summary
        to a fallback tier, so the ceiling is generous, never machine-tuned.
        The real call keeps the shipped per-call timeout."""
        spy = _spy_cli(sb, monkeypatch, tmp_path, help_text=_HELP_WITH_EFFORT)
        assert sb.cli_available() is True
        assert spy["seen"][0][1]["timeout"] == sb.CLI_PROBE_TIMEOUT_S
        assert sb.CLI_PROBE_TIMEOUT_S >= 60
        sb.call_cli("node body")
        assert spy["seen"][-1][1]["timeout"] == sb.TIMEOUT == 180

    def test_the_effort_verdict_rides_the_cached_flag_verdict(
            self, sb, monkeypatch, tmp_path):
        """One process per node: the verdict is persisted beside the
        isolation flags' (keyed by binary fingerprint), so later nodes pay
        no ``--help``. A pre-v0.2.112 cache row (two verdicts) is completed
        by one re-read, never trusted as "no effort flag"."""
        spy = _spy_cli(sb, monkeypatch, tmp_path, help_text=_HELP_WITH_EFFORT)
        cli = spy["cli"]
        fingerprint = sb._cli_binary_fingerprint(cli)
        sb._save_isolation_cache({cli: {
            "fingerprint": fingerprint,
            "verdict": {"strict_mcp": True, "settings": True}}})

        assert sb.cli_effort_args(cli) == ["--effort", "medium"]
        assert sb._load_isolation_cache()[cli]["verdict"] == {
            "strict_mcp": True, "settings": True, "effort": True}
        # A complete row is used as is: no --help read.
        sb.reset_backend_cache()
        monkeypatch.setattr(sb, "_cli_help_text",
                            lambda _path: pytest.fail("--help re-read"))
        assert sb.cli_effort_args(cli) == ["--effort", "medium"]


# ═══════════════════════════════════════════════════════════════════════════
# The cloud tiers — the effort is sent explicitly
# ═══════════════════════════════════════════════════════════════════════════
class TestCloudTiersCarryTheEffort:
    @pytest.mark.parametrize("call, model", [
        ("call_zai", "glm-5.3-flash"),
        ("call_qwen", "deepseek-v4.1-flash-1214"),
    ])
    def test_the_payload_asks_for_medium_explicitly(
            self, sb, monkeypatch, call, model):
        _registry(monkeypatch, sb)
        seen: dict = {}

        def _fake_urlopen(req, timeout=None):
            seen["data"] = json.loads(req.data.decode("utf-8"))
            return _FakeResponse(
                {"content": [{"type": "text", "text": " A summary. "}]})

        monkeypatch.setattr(sb.urllib.request, "urlopen", _fake_urlopen)
        assert getattr(sb, call)("summarise: foo()") == "A summary."
        # What goes on the wire: the model ids are unchanged, the effort is
        # the one new key. No thinking block is added.
        assert seen["data"]["model"] == model
        assert seen["data"]["output_config"] == {"effort": "medium"}
        assert seen["data"]["max_tokens"] == 350
        assert "thinking" not in seen["data"]

    def test_what_is_really_served_is_the_vendors_documented_table(self):
        """``medium`` is SENT on both routes. QwenCloud's own table maps it
        to ``high`` on the DeepSeek family (a vendor-side collapse the
        gateway records and never rewrites); z.ai serves ``medium`` as asked
        on glm-5.3-flash (accepted live). This pins the table the send
        relies on, so a change there is a visible decision."""
        from model_router.effort import EFFORT_POLICIES  # noqa: PLC0415

        qwen = EFFORT_POLICIES[("qwen", "deepseek-v4.1-flash-1214")]
        assert "medium" in qwen.accepted
        assert qwen.translate == {}
        assert qwen.collapses["medium"] == "high"
        zai = EFFORT_POLICIES[("zai", "glm-5.3-flash")]
        assert "medium" in zai.accepted and zai.translate == {}


# ═══════════════════════════════════════════════════════════════════════════
# The sidecars record the model — additively
# ═══════════════════════════════════════════════════════════════════════════
class TestSidecarRecordsTheModel:
    def test_tier_model_names_the_model_each_tier_already_calls(self, sb):
        assert sb.tier_model("cli") == "sonnet"
        assert sb.tier_model("api") == "claude-haiku-5-5"   # untouched
        assert sb.tier_model("nope") == ""

    def test_cloud_tier_models_come_from_the_one_table(self, sb, monkeypatch):
        _registry(monkeypatch, sb)
        assert sb.tier_model("zai") == "glm-5.3-flash"
        assert sb.tier_model("qwen") == sb.SUMMARY_TIER_MODELS["qwen"]

    @pytest.mark.parametrize("extra", [
        {},                        # written before v0.2.112: backend only
        {"model": "haiku"},        # an earlier generation of the cli tier
        {"model": "sonnet"},
    ])
    def test_old_entries_without_the_field_stay_current(self, tmp_path, extra):
        """The proof of "no mass regeneration": a node and a code entry with
        a CURRENT hash and the preferred backend are NOT pending, with or
        without ``model`` — the scan decides on backend and hash alone."""
        root = tmp_path / "proj"
        node = root / "knowledge" / "concepts" / "a.md"
        node.parent.mkdir(parents=True)
        node.write_text("---\ntitle: A\n---\n\nbody\n", encoding="utf-8")
        c_hash = sh._kg_content_hash(node.read_text(encoding="utf-8"))
        (root / "knowledge" / ".node_formats.json").write_text(json.dumps({
            "knowledge/concepts/a.md": {
                "title": "A", "description": "d", "summary": "s",
                "generated_at": "2026-09-20T00:00:00Z",
                "content_hash": c_hash, "backend": "cli", **extra}}),
            encoding="utf-8")
        (root / ".claude").mkdir()
        (root / ".claude" / ".code_formats.json").write_text(json.dumps({
            "src/a.py::mod.f": {
                "one_liner": "f", "summary": "s", "backend": "cli",
                **extra}}), encoding="utf-8")
        assert sh.scan_pending(root).total == 0

    def test_the_code_generator_writes_the_model(self, tmp_path, monkeypatch):
        monkeypatch.setenv("KG_PROJECT_ROOT", str(tmp_path))
        gen = _load("_v02112_code_gen", _CODE_GEN_PATH)
        gen._sb.reset_backend_cache()
        entry = gen.build_entry(
            {"full_name": "m.f", "file_path": "src/m.py", "content_hash": "h1"},
            "CodeFunction", one_liner="o", summary="s", backend="cli")
        assert entry["backend"] == "cli"
        assert entry["model"] == "sonnet"
        assert gen._sb.tier_model("cli") == entry["model"]

    def test_the_kg_generator_writes_the_model_in_both_modes(
            self, tmp_path, monkeypatch, capsys):
        """Bulk (``--all``) and single-file (the hook path) write the same
        entry shape, and both carry the model beside the backend."""
        from tests.test_v02103_nodeformats_merge import (  # noqa: PLC0415
            _load_generator,
            _seed_project,
            _stub_ladder,
        )

        shapes = {}
        for mode in ("bulk", "single"):
            root = tmp_path / mode
            kdir = _seed_project(root)
            # The generator resolves its project root from KG_PROJECT_ROOT at
            # IMPORT: set it before the module is loaded, or a run would
            # aim the sidecar at this checkout's own knowledge/.
            monkeypatch.setenv("KG_PROJECT_ROOT", str(root))
            mod = _load_generator(f"_v02112_kg_{mode}")
            assert Path(mod.FORMATS_PATH).is_relative_to(tmp_path), (
                mod.FORMATS_PATH)
            _stub_ladder(monkeypatch, mod, backend="cli")
            monkeypatch.setattr(mod, "get_chunks_from_weaviate",
                                lambda *_a, **_k: [])
            if mode == "bulk":
                monkeypatch.setattr(sys, "argv", [
                    "generate-kg-summary.py", "--all",
                    "--knowledge-dir", str(kdir)])
                with pytest.raises(SystemExit) as excinfo:
                    mod.main()
                assert excinfo.value.code == 0, capsys.readouterr().out
            else:
                monkeypatch.setattr(sys, "argv", [
                    "generate-kg-summary.py",
                    str(kdir / "concepts" / "node-0.md")])
                mod.main()
            entry = json.loads((kdir / ".node_formats.json")
                               .read_text(encoding="utf-8"))[
                "knowledge/concepts/node-0.md"]
            assert entry["backend"] == "cli"
            assert entry["model"] == "sonnet"
            shapes[mode] = set(entry)
        assert shapes["bulk"] == shapes["single"]


def test_display_names_read_as_model_and_provider(sb, monkeypatch):
    _registry(monkeypatch, sb)
    assert sh.tier_display_name("cli") == "Claude Sonnet (Claude Code) [`cli`]"
    assert sh.tier_display_name("zai") == "GLM-5.3-Flash (Z.ai) [`zai`]"
    assert sh.tier_display_name("qwen") == \
        "DeepSeek V4.1 Flash (QwenCloud) [`qwen`]"
    assert sh.tier_display_name("nope") == "tier `nope`"
