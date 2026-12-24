"""Tests for vco_lib.project_init.install_project_bundle and
bootstrap_collections (PR 4).

Covers:
  - Hash-based update behavior (preserve user-modified, overwrite shipped).
  - Manifest round-trip (write, read, schema_version=1, files map).
  - OS-aware hook selection (.sh on POSIX, .ps1 on Windows).
  - Smart-merge of settings.json (merge hooks, preserve user keys).
  - Soft-fail on Weaviate-down: deferral entry written, exit clean.
  - Dry-run produces no filesystem mutations.
  - Idempotency: second run is noop.
  - Substitutions applied to agent .md files.
  - Skill recursive copy preserves directory structure.
  - Bootstrap idempotency: existing collections left alone.

Live Weaviate integration is intentionally NOT exercised here (kept in
test_vco_lib_migrate.py's LiveMigrateIntegrationTest). These tests run
fully offline by stubbing out network paths.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.common.child_env import child_env  # noqa: E402
from tests.common.module_gateway import MODULE_GATEWAY_AGENT_FILES  # noqa: E402
from vco_lib import project_init  # noqa: E402
from vco_lib.deferral_report import DeferralReport  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_fake_orchestrator(root: Path) -> None:
    """Build a minimal fake orchestrator tree for bundle tests.

    Layout written:
        <root>/vct-module.json                 — repo-root marker
        <root>/templates/hooks/foo.sh
        <root>/templates/hooks/foo.ps1
        <root>/templates/hooks/_lib/find-python.sh
        <root>/templates/hooks/_lib/find-python.ps1
        <root>/templates/scripts/kg-search
        <root>/templates/scripts/notify.py
        <root>/templates/agents/free/example-agent.md (with {{ORCHESTRATOR_ROOT}})
        <root>/templates/skills/architect/SKILL.md (with {{HOME}})
        <root>/templates/skills/architect/extra.txt
        <root>/templates/settings.json.linux.template
        <root>/templates/settings.json.windows.template
        <root>/infrastructure/docker-compose.yml
        <root>/infrastructure/podman-compose.gpu.yml
    """
    (root / "vct-module.json").write_text("{}\n", encoding="utf-8")

    hooks = root / "templates" / "hooks"
    hooks.mkdir(parents=True)
    (hooks / "foo.sh").write_text("#!/bin/sh\necho v1\n", encoding="utf-8")
    (hooks / "foo.ps1").write_text("Write-Host 'v1'\n", encoding="utf-8")

    lib = hooks / "_lib"
    lib.mkdir()
    (lib / "find-python.sh").write_text("# find-python v1\n", encoding="utf-8")
    (lib / "find-python.ps1").write_text("# find-python.ps1 v1\n", encoding="utf-8")

    scripts = root / "templates" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "kg-search").write_text("#!/usr/bin/env python3\nprint('search')\n", encoding="utf-8")
    (scripts / "notify.py").write_text("def notify(): pass\n", encoding="utf-8")
    (scripts / "claude_token_counter.py").write_text("def count(): return 0\n", encoding="utf-8")

    agents = root / "templates" / "agents" / "free"
    agents.mkdir(parents=True)
    # Neutral fixture name — no shipped-catalogue meaning (retired in v0.2.101).
    (agents / "example-agent.md").write_text(
        "# Example agent\n"
        "Orchestrator at {{ORCHESTRATOR_ROOT}}\n"
        "Projects under {{PROJECTS_ROOT}}\n"
        "Home {{HOME}}\n",
        encoding="utf-8",
    )

    skills = root / "templates" / "skills"
    arch = skills / "architect"
    arch.mkdir(parents=True)
    (arch / "SKILL.md").write_text(
        "# Architect skill\nHome: {{HOME}}\n", encoding="utf-8",
    )
    (arch / "extra.txt").write_text("not-a-markdown-file\n", encoding="utf-8")

    settings = {
        "$schema": "test",
        "permissions": {"allow": ["Bash"]},
        "hooks": {
            "PreToolUse": [
                {"matcher": "*", "hooks": [{"type": "command", "command": "vco-foo"}]},
            ],
        },
    }
    (root / "templates" / "settings.json.linux.template").write_text(
        json.dumps(settings, indent=2), encoding="utf-8",
    )
    (root / "templates" / "settings.json.windows.template").write_text(
        json.dumps(settings, indent=2), encoding="utf-8",
    )

    infra = root / "infrastructure"
    infra.mkdir()
    (infra / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    (infra / "podman-compose.gpu.yml").write_text("services: {gpu: {}}\n", encoding="utf-8")
    (infra / "README.md").write_text("ignored\n", encoding="utf-8")  # non-compose file


# ---------------------------------------------------------------------------
# install_project_bundle tests
# ---------------------------------------------------------------------------


class InstallBundleFreshTests(unittest.TestCase):
    """First-install on an empty project folder."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vct-bundle-"))
        self.orch = self.tmp / "orchestrator"
        self.proj = self.tmp / "project"
        self.orch.mkdir()
        self.proj.mkdir()
        _make_fake_orchestrator(self.orch)

    def tearDown(self):
        import shutil
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def test_machine_local_compose_override_is_not_replicated(self):
        """v0.2.92 delivery audit m7: `docker-compose.override.yml` is the
        launcher's MACHINE-LOCAL volume-location config (gitignored, with
        per-machine paths) written into the orchestrator clone. The compose
        filter must not replicate it into project trees — observed doing so
        in the audit's scratch install; harmless there only because the
        override happened to say `services: {}`."""
        # The launcher writes this file into the clone after install.
        (self.orch / "infrastructure" / "docker-compose.override.yml").write_text(
            "services:\n  weaviate:\n    volumes:\n"
            "      - /this-machine/storage/weaviate_data:/var/lib/weaviate\n",
            encoding="utf-8",
        )
        result = project_init.install_project_bundle(
            self.proj,
            orchestrator_root=self.orch,
            update_mode=False,
        )
        self.assertEqual(result["errors"], [])
        shipped = str(Path("infrastructure") / "docker-compose.override.yml")
        self.assertFalse(
            (self.proj / "infrastructure" / "docker-compose.override.yml").exists(),
            "machine-local compose override was replicated into the project",
        )
        self.assertNotIn(shipped, result["actions"]["create"])
        # v0.2.100 (owner Q3, WP-15): no compose file ships into a project at
        # all any more (the override included, a fortiori).
        self.assertFalse((self.proj / "infrastructure" / "docker-compose.yml").exists())

    def test_fresh_install_creates_all_categories(self):
        result = project_init.install_project_bundle(
            self.proj,
            orchestrator_root=self.orch,
            update_mode=False,
        )
        self.assertEqual(result["errors"], [])
        # Hooks are picked OS-actively. On Linux: foo.sh + _lib/find-python.sh.
        # On Windows: foo.ps1 + _lib/find-python.ps1.
        is_windows = platform.system() == "Windows"
        ext = "ps1" if is_windows else "sh"
        # Hook present (not _lib) goes through "create"
        self.assertIn(
            (Path(".claude") / "hooks" / f"foo.{ext}").as_posix(),
            result["actions"]["create"],
        )
        # _lib goes through "always-overwrite"
        self.assertIn(
            (Path(".claude") / "hooks" / "_lib" / f"find-python.{ext}").as_posix(),
            result["actions"]["always-overwrite"],
        )
        # Scripts are extension-agnostic.
        self.assertIn(
            (Path(".claude") / "scripts" / "kg-search").as_posix(),
            result["actions"]["create"],
        )
        self.assertIn(
            (Path(".claude") / "scripts" / "notify.py").as_posix(),
            result["actions"]["create"],
        )
        self.assertIn(
            (Path(".claude") / "scripts" / "claude_token_counter.py").as_posix(),
            result["actions"]["create"],
        )
        # Agents.
        self.assertIn(
            (Path(".claude") / "agents" / "example-agent.md").as_posix(),
            result["actions"]["create"],
        )
        # Skills (recursive — note the relative path includes the skill dirname).
        self.assertIn(
            (Path(".claude") / "skills" / "architect" / "SKILL.md").as_posix(),
            result["actions"]["create"],
        )
        self.assertIn(
            (Path(".claude") / "skills" / "architect" / "extra.txt").as_posix(),
            result["actions"]["create"],
        )
        # v0.2.100 (owner Q3, WP-15): compose files no longer ship into a
        # project — nothing under `infrastructure/` is created.
        self.assertFalse(any(p.replace("\\", "/").startswith("infrastructure/")
                             for p in result["actions"]["create"]))
        self.assertFalse((self.proj / "infrastructure").exists())
        # settings.json template merged → "created".
        self.assertEqual(result["settings_action"], "created")
        # Manifest written.
        self.assertTrue(result["manifest_written"])
        manifest_path = self.proj / ".claude" / ".vco-manifest.json"
        self.assertTrue(manifest_path.exists())
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        # Schema v2 (2026-05-13, deferral-ux-polish item 5): bumped from 1
        # to add the `preserved_files` section. Reader code defaults the
        # section to `{}` for v1 manifests, so no migration is required.
        self.assertEqual(manifest["schema_version"], 2)
        self.assertIn("vco_version", manifest)
        self.assertIn("installed_at", manifest)
        self.assertIn("files", manifest)
        self.assertIn("preserved_files", manifest)
        self.assertIsInstance(manifest["preserved_files"], dict)
        # Manifest entries carry sha256 + source.
        for rel, info in manifest["files"].items():
            self.assertIn("sha256", info)
            self.assertIn("source", info)
            self.assertEqual(len(info["sha256"]), 64)  # hex SHA256

    def test_agent_substitutions_applied(self):
        project_init.install_project_bundle(
            self.proj,
            orchestrator_root=self.orch,
            update_mode=False,
        )
        agent_text = (self.proj / ".claude" / "agents" / "example-agent.md").read_text(
            encoding="utf-8",
        )
        self.assertIn(str(self.orch), agent_text)
        self.assertIn(str(self.orch.parent), agent_text)
        self.assertIn(str(Path.home()), agent_text)
        self.assertNotIn("{{ORCHESTRATOR_ROOT}}", agent_text)
        self.assertNotIn("{{PROJECTS_ROOT}}", agent_text)
        self.assertNotIn("{{HOME}}", agent_text)

    def test_skill_md_substituted_text_files_byte_copied(self):
        project_init.install_project_bundle(
            self.proj,
            orchestrator_root=self.orch,
            update_mode=False,
        )
        skill_md = (self.proj / ".claude" / "skills" / "architect" / "SKILL.md").read_text(
            encoding="utf-8",
        )
        self.assertIn(str(Path.home()), skill_md)
        self.assertNotIn("{{HOME}}", skill_md)
        # extra.txt is NOT a .md file → byte-copy, no substitution.
        extra = (self.proj / ".claude" / "skills" / "architect" / "extra.txt").read_text(
            encoding="utf-8",
        )
        self.assertEqual(extra, "not-a-markdown-file\n")

    def test_first_install_skips_existing_files(self):
        # Pre-create a file the user customized.
        is_windows = platform.system() == "Windows"
        ext = "ps1" if is_windows else "sh"
        target = self.proj / ".claude" / "hooks" / f"foo.{ext}"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("USER CUSTOM\n", encoding="utf-8")

        result = project_init.install_project_bundle(
            self.proj,
            orchestrator_root=self.orch,
            update_mode=False,
        )
        self.assertIn(
            (Path(".claude") / "hooks" / f"foo.{ext}").as_posix(),
            result["actions"]["skip-existing"],
        )
        # User content preserved.
        self.assertEqual(target.read_text(encoding="utf-8"), "USER CUSTOM\n")

    def test_skip_existing_emits_deferral_entry(self):
        """Per coordinator directive 2026-05-01: when first-install hits a
        target that exists with different content, leave a single
        per-project deferral entry (`bundle_skipped_existing_files`)
        listing all such files so Claude Code on next session knows the
        bundle install was incomplete.

        Critical assertions:
        - File untouched (user content preserved).
        - UPDATE_DEFERRED.md exists.
        - Deferral has condition_id `bundle_skipped_existing_files`.
        - The skipped file's relative path appears in the entry body.
        """
        is_windows = platform.system() == "Windows"
        ext = "ps1" if is_windows else "sh"
        target = self.proj / ".claude" / "hooks" / f"foo.{ext}"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("USER CUSTOM\n", encoding="utf-8")

        project_init.install_project_bundle(
            self.proj,
            orchestrator_root=self.orch,
            update_mode=False,
        )
        # File untouched.
        self.assertEqual(target.read_text(encoding="utf-8"), "USER CUSTOM\n")
        # Deferral entry written to the project's UPDATE_DEFERRED.md.
        deferred = self.proj / ".claude" / "context" / "UPDATE_DEFERRED.md"
        self.assertTrue(deferred.exists(),
                        "UPDATE_DEFERRED.md must exist after skip-existing")
        report = DeferralReport.read(self.proj)
        self.assertTrue(
            report.has_condition("bundle_skipped_existing_files"),
            "deferral with condition_id `bundle_skipped_existing_files` "
            "must be present when first-install skipped pre-existing files",
        )
        # Body lists the skipped file's relative path.
        body = deferred.read_text(encoding="utf-8")
        rel = (Path(".claude") / "hooks" / f"foo.{ext}").as_posix()
        self.assertIn(rel, body,
                      f"deferral body must list the skipped file ({rel}):\n{body}")

    def test_skip_existing_grouped_per_project_one_entry(self):
        """Even when multiple files are skipped, only ONE deferral entry
        is emitted (per coordinator: per-project grouping, not per-file).

        We read the raw markdown to assert all files are listed — the
        deferral_report parser captures only the first line of multi-line
        fields like `Detected:` so reparsing the bullet-list back out is
        not currently round-trip-able. The on-disk file IS the canonical
        source for Claude Code on next session.
        """
        is_windows = platform.system() == "Windows"
        ext = "ps1" if is_windows else "sh"
        # Pre-create TWO files with custom content.
        for name in (f"foo.{ext}", "kg-search"):
            t = self.proj / ".claude" / ("hooks" if name.endswith(("." + ext)) else "scripts") / name
            t.parent.mkdir(parents=True, exist_ok=True)
            t.write_text(f"USER {name}\n", encoding="utf-8")

        project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=False,
        )
        # Exactly one entry with the right condition_id.
        report = DeferralReport.read(self.proj)
        skip_entries = [e for e in report.entries
                        if e.condition_id == "bundle_skipped_existing_files"]
        self.assertEqual(len(skip_entries), 1,
                         f"expected exactly 1 grouped entry, got {len(skip_entries)}")
        # Both files listed in the markdown body.
        body = (self.proj / ".claude" / "context" / "UPDATE_DEFERRED.md") \
            .read_text(encoding="utf-8")
        # Section header.
        self.assertIn("## bundle_skipped_existing_files (info)", body)
        # Both file paths in the bullet-list.
        self.assertIn(f"foo.{ext}", body)
        self.assertIn("kg-search", body)

    def test_skip_existing_no_deferral_when_nothing_skipped(self):
        """Clean first-install (empty folder) should NOT emit the
        skipped-existing deferral entry."""
        project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=False,
        )
        report = DeferralReport.read(self.proj)
        self.assertFalse(report.has_condition("bundle_skipped_existing_files"))

    def test_dry_run_makes_no_mutations(self):
        result = project_init.install_project_bundle(
            self.proj,
            orchestrator_root=self.orch,
            update_mode=False,
            dry_run=True,
        )
        # No files written, manifest not written.
        self.assertFalse((self.proj / ".claude" / "hooks").exists())
        self.assertFalse((self.proj / ".claude" / ".vco-manifest.json").exists())
        self.assertFalse(result["manifest_written"])
        # But the action plan must still contain entries.
        self.assertGreater(len(result["actions"]["create"]), 0)

    def test_idempotent_second_run_is_noop(self):
        # First install.
        project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=False,
        )
        # Second install — nothing should change.
        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=False,
        )
        # Files are now present; with update_mode=False, all should be skip-existing or noop.
        self.assertEqual(result["actions"]["create"], [])
        # Settings is "unchanged" on identical re-merge.
        self.assertIn(result["settings_action"], ("unchanged", ""))


class ModuleGatewayAgentDeliveryTests(unittest.TestCase):
    """v0.2.96 WP-10 — `templates/agents/module-gateway/` delivery legs.

    The gated set (tests/common/module_gateway.py is the ONE home for its
    file list) carries hardcoded `claude-gw/*` frontmatter model ids. v0.2.100
    (WP-10): an explicit `model_gateway` row decides (on → deliver, off →
    skip); with NO row — including an unregistered folder — the MACHINE
    gateway signal decides (`vco_lib.module_gated_delivery`'s table). The
    gate resolves folder→UUID before the active-check
    (survey §2 key-divergence; the resolver itself is pinned in
    test_conditional_template.py::ModuleGatewayDeliveryKeyTests). These are
    the DELIVERY legs: enumerate → install → on-disk bytes.
    """

    UUID = "0f1e2d3c-4b5a-6978-8976-a5b4c3d2e1f0"
    GATED = MODULE_GATEWAY_AGENT_FILES

    def setUp(self):
        import shutil

        self._saved_db_override = os.environ.get("VCT_LAUNCHER_DB_PATH")
        self.tmp = Path(tempfile.mkdtemp(prefix="vct-bundle-gw-"))
        self.orch = self.tmp / "orchestrator"
        self.proj = self.tmp / "project"
        self.orch.mkdir()
        self.proj.mkdir()
        _make_fake_orchestrator(self.orch)
        # Ship the REAL gated definitions (byte-fidelity is part of the
        # delivery contract: the frontmatter model ids are the payload).
        gated_src = REPO_ROOT / "templates" / "agents" / "module-gateway"
        gated_dst = self.orch / "templates" / "agents" / "module-gateway"
        gated_dst.mkdir(parents=True)
        for name in self.GATED:
            shutil.copyfile(gated_src / name, gated_dst / name)

    def tearDown(self):
        import shutil

        if self._saved_db_override is None:
            os.environ.pop("VCT_LAUNCHER_DB_PATH", None)
        else:
            os.environ["VCT_LAUNCHER_DB_PATH"] = self._saved_db_override
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def _fixture_db(self, *, enabled: int, register: bool) -> None:
        """Real-schema launcher.db (tests/common/launcher_db_fixture — no
        hand-rolled DDL) with the project registered + module row set."""
        from tests.common.launcher_db_fixture import insert_rows, make_launcher_db

        projects = [{
            "project_id": self.UUID,
            "name": "Project",
            "folder_path": self.proj,
        }] if register else []
        db = make_launcher_db(self.tmp / "db", projects=projects)
        insert_rows(db, "project_modules", [{
            "project_id": self.UUID,
            "module_name": "model_gateway",
            "enabled": enabled,
        }])
        os.environ["VCT_LAUNCHER_DB_PATH"] = str(db)

    def _dest(self, name: str) -> str:
        return (Path(".claude") / "agents" / name).as_posix()

    def test_module_active_delivers_all_definitions_byte_identical(self):
        self._fixture_db(enabled=1, register=True)
        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=False,
        )
        for name in self.GATED:
            self.assertIn(self._dest(name), result["actions"]["create"])
            delivered = self.proj / ".claude" / "agents" / name
            self.assertTrue(delivered.exists(), f"{name} not delivered")
            source = (
                REPO_ROOT / "templates" / "agents" / "module-gateway" / name
            )
            self.assertEqual(
                delivered.read_bytes(), source.read_bytes(),
                f"{name} must land byte-identical (no placeholders to expand)",
            )

    def test_module_inactive_does_not_deliver(self):
        """enabled=0 is an explicit opt-out; the set stays out of the
        enumeration entirely (never created, never on disk)."""
        self._fixture_db(enabled=0, register=True)
        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=False,
        )
        for name in self.GATED:
            self.assertNotIn(self._dest(name), result["actions"]["create"])
            self.assertFalse((self.proj / ".claude" / "agents" / name).exists())
        # The free bucket is untouched by the gate either way.
        self.assertIn(
            (Path(".claude") / "agents" / "example-agent.md").as_posix(),
            result["actions"]["create"],
        )

    def _with_machine_signal(self, configured):
        """Pin the machine gateway signal — never the real machine's."""
        from types import SimpleNamespace

        from vco_lib import module_gated_delivery

        return mock.patch.object(
            module_gated_delivery, "_default_machine_signal",
            return_value=SimpleNamespace(configured=configured, reason="test"),
        )

    def test_unregistered_folder_does_not_deliver(self):
        """A module row for ANOTHER project's UUID never leaks onto this
        folder: unregistered here, so no per-project row applies and the
        MACHINE gateway signal decides (v0.2.100 WP-10). A machine that does
        not route through the gateway → SKIP, whatever the other project's
        row says. (The configured-machine leg is the next test.)"""
        self._fixture_db(enabled=1, register=False)
        with self._with_machine_signal(False):
            result = project_init.install_project_bundle(
                self.proj, orchestrator_root=self.orch, update_mode=False,
            )
        for name in self.GATED:
            self.assertNotIn(self._dest(name), result["actions"]["create"])
            self.assertFalse((self.proj / ".claude" / "agents" / name).exists())

    def test_unregistered_folder_follows_a_configured_machine(self):
        """The other leg of the same rule: unregistered + a machine that
        DOES route through the gateway → the definitions follow the machine.
        The foreign project's row (enabled=0 here) is still never consulted."""
        self._fixture_db(enabled=0, register=False)
        with self._with_machine_signal(True):
            result = project_init.install_project_bundle(
                self.proj, orchestrator_root=self.orch, update_mode=False,
            )
        for name in self.GATED:
            self.assertIn(self._dest(name), result["actions"]["create"])
            self.assertTrue((self.proj / ".claude" / "agents" / name).exists())


class InstallBundleUpdateModeTests(unittest.TestCase):
    """Update mode: hash-based drift detection."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vct-bundle-update-"))
        self.orch = self.tmp / "orchestrator"
        self.proj = self.tmp / "project"
        self.orch.mkdir()
        self.proj.mkdir()
        _make_fake_orchestrator(self.orch)
        # Initial install seeds the manifest.
        project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=False,
        )

    def tearDown(self):
        import shutil
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def _foo_path(self) -> Path:
        ext = "ps1" if platform.system() == "Windows" else "sh"
        return self.proj / ".claude" / "hooks" / f"foo.{ext}"

    def _bump_orchestrator_foo(self, new_content: str) -> None:
        """Simulate a new orchestrator release shipping a new foo.sh."""
        ext = "ps1" if platform.system() == "Windows" else "sh"
        (self.orch / "templates" / "hooks" / f"foo.{ext}").write_text(
            new_content, encoding="utf-8",
        )

    def test_update_overwrites_unmodified_files(self):
        # Bump orchestrator template.
        self._bump_orchestrator_foo("#!/bin/sh\necho v2\n")
        # User has NOT touched the file. Update should overwrite.
        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=True,
        )
        is_windows = platform.system() == "Windows"
        ext = "ps1" if is_windows else "sh"
        self.assertIn(
            (Path(".claude") / "hooks" / f"foo.{ext}").as_posix(),
            result["actions"]["overwrite"],
        )
        new_content = "#!/bin/sh\necho v2\n" if not is_windows else "#!/bin/sh\necho v2\n"
        # The fake orchestrator wrote the new content; the user's installed
        # copy now matches the bumped template.
        self.assertEqual(self._foo_path().read_text(encoding="utf-8"), new_content)

    def test_update_adopts_user_modified_files(self):
        # v0.2.84 PLAN-v0284 D7 (P5/R2): a user-modified file at a VCO-shipped
        # destination is now ADOPTED (refreshed to shipped bytes) with a
        # timestamped backup of the prior bytes — NOT frozen forever + nagged.
        # (Was `test_update_preserves_user_modified_files`, which asserted the
        # pre-.84 preserve+deferral semantics R2 explicitly retired.)
        self._foo_path().write_text("USER EDIT\n", encoding="utf-8")
        # Orchestrator also bumped.
        self._bump_orchestrator_foo("#!/bin/sh\necho v2\n")

        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=True,
        )
        is_windows = platform.system() == "Windows"
        ext = "ps1" if is_windows else "sh"
        rel = (Path(".claude") / "hooks" / f"foo.{ext}").as_posix()
        self.assertIn(rel, result["actions"]["adopt"])
        self.assertNotIn(rel, result["actions"]["preserve"])
        # Shipped bytes now on disk (the divergent stale file was refreshed).
        self.assertEqual(self._foo_path().read_text(encoding="utf-8"),
                         "#!/bin/sh\necho v2\n")
        # Prior bytes captured under the run's backup dir.
        backup_dir = result["adopt_backup_dir"]
        backup = self.proj / backup_dir / ".claude" / "hooks" / f"foo.{ext}"
        self.assertTrue(backup.exists(), f"backup missing at {backup}")
        self.assertEqual(backup.read_text(encoding="utf-8"), "USER EDIT\n")
        # NO eternal deferral — adoption is a one-time notice.
        report = DeferralReport.read(self.proj)
        self.assertFalse(report.has_condition("bundle_user_modified_preserved"))

    def test_force_overwrites_user_modifications(self):
        self._foo_path().write_text("USER EDIT\n", encoding="utf-8")
        self._bump_orchestrator_foo("#!/bin/sh\necho v3\n")

        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=True, force=True,
        )
        is_windows = platform.system() == "Windows"
        ext = "ps1" if is_windows else "sh"
        # With --force, preserve becomes overwrite.
        self.assertIn(
            (Path(".claude") / "hooks" / f"foo.{ext}").as_posix(),
            result["actions"]["overwrite"],
        )
        self.assertEqual(self._foo_path().read_text(encoding="utf-8"), "#!/bin/sh\necho v3\n")
        # No deferral emitted under --force.
        report = DeferralReport.read(self.proj)
        self.assertFalse(report.has_condition("bundle_user_modified_preserved"))

    def test_lib_files_always_overwrite(self):
        # _lib files should be unconditionally overwritten on update.
        is_windows = platform.system() == "Windows"
        ext = "ps1" if is_windows else "sh"
        lib_target = self.proj / ".claude" / "hooks" / "_lib" / f"find-python.{ext}"
        # User modifies the lib file (shouldn't be persisted on update).
        lib_target.write_text("USER LIB EDIT\n", encoding="utf-8")
        # Orchestrator hasn't changed it.
        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=True,
        )
        self.assertIn(
            (Path(".claude") / "hooks" / "_lib" / f"find-python.{ext}").as_posix(),
            result["actions"]["always-overwrite"],
        )
        # Content reverted to shipped version.
        self.assertNotIn("USER LIB EDIT", lib_target.read_text(encoding="utf-8"))

    def test_manifest_round_trip_advances_hash_on_adopt(self):
        # v0.2.84 PLAN-v0284 D7 (P5/R2): a user-modified file is now ADOPTED,
        # so the manifest entry ADVANCES to the newly-shipped hash (the file on
        # disk IS the shipped version after adoption) — the pre-.84 "carry the
        # prior v1 hash so preserve can recognize the baseline" contract is gone
        # because there is no preserve anymore. (Was
        # `test_manifest_round_trip_preserves_prior_hash_on_preserve`.)
        self._foo_path().write_text("USER EDIT\n", encoding="utf-8")
        new_body = "v2 content\n"
        self._bump_orchestrator_foo(new_body)
        project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=True,
        )
        manifest = json.loads(
            (self.proj / ".claude" / ".vco-manifest.json").read_text(encoding="utf-8")
        )
        ext = "ps1" if platform.system() == "Windows" else "sh"
        rel = (Path(".claude") / "hooks" / f"foo.{ext}").as_posix()
        self.assertIn(rel, manifest["files"])
        # Manifest hash now matches the SHIPPED bytes (adoption wrote them).
        import hashlib
        expected = hashlib.sha256(new_body.encode("utf-8")).hexdigest()
        self.assertEqual(manifest["files"][rel]["sha256"], expected)

    def test_update_picks_up_newly_shipped_file(self):
        """PR 5 (2026-05-01): a file that the orchestrator only ships
        in the *new* bundle (i.e. wasn't present at first-install time
        — analogous to today's `claude_token_counter.py`) MUST be
        created on update. The manifest from the prior install lists no
        entry for it; `_file_action` falls into the `create` branch
        because the target path doesn't exist on disk.
        """
        is_windows = platform.system() == "Windows"
        ext = "ps1" if is_windows else "sh"

        # Simulate "newly shipped" by writing a brand-new template hook
        # that wasn't part of setUp's first-install. Use the OS-correct
        # extension so `_hook_glob_for_os()` picks it up.
        new_hook = self.orch / "templates" / "hooks" / f"new_hook.{ext}"
        new_hook_body = "#!/bin/sh\necho new\n" if not is_windows else "Write-Host new\n"
        new_hook.write_text(new_hook_body, encoding="utf-8")

        # Sanity: the target doesn't exist before the update.
        target = self.proj / ".claude" / "hooks" / f"new_hook.{ext}"
        self.assertFalse(target.exists())

        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=True,
        )
        rel = (Path(".claude") / "hooks" / f"new_hook.{ext}").as_posix()
        self.assertIn(rel, result["actions"]["create"],
                      f"new_hook.{ext} should be in create[]: {result['actions']}")
        # File deposited on disk with the shipped content.
        self.assertTrue(target.exists())
        self.assertEqual(target.read_text(encoding="utf-8"), new_hook_body)
        # Manifest now records the new file's hash.
        manifest = json.loads(
            (self.proj / ".claude" / ".vco-manifest.json").read_text(encoding="utf-8")
        )
        self.assertIn(rel, manifest["files"])
        self.assertEqual(len(manifest["files"][rel]["sha256"]), 64)

    def test_update_overwrites_unmodified_file(self):
        """PR 5 (2026-05-01): explicit case for the `overwrite` branch.

        Setup leaves the on-disk hook matching the prior-shipped hash
        (= user has not touched it). The orchestrator bumps the hook
        content. The update MUST overwrite — and the manifest's hash
        entry MUST advance to the new shipped hash so the next update
        re-computes the same `overwrite` decision against the latest
        baseline.

        This is distinct from `test_update_overwrites_unmodified_files`
        above (PR 4) — that one verifies the action; this one ALSO
        verifies the manifest hash advances.
        """
        is_windows = platform.system() == "Windows"
        ext = "ps1" if is_windows else "sh"
        rel = (Path(".claude") / "hooks" / f"foo.{ext}").as_posix()
        # Snapshot the manifest's prior-shipped hash for foo.{ext}.
        manifest_before = json.loads(
            (self.proj / ".claude" / ".vco-manifest.json").read_text(encoding="utf-8")
        )
        prior_hash = manifest_before["files"][rel]["sha256"]
        self.assertEqual(len(prior_hash), 64)

        # User left the file alone — bump orchestrator template only.
        new_body = "#!/bin/sh\necho v_overwrite\n"
        self._bump_orchestrator_foo(new_body)
        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=True,
        )
        self.assertIn(rel, result["actions"]["overwrite"])
        # File now has the new shipped content.
        self.assertEqual(self._foo_path().read_text(encoding="utf-8"), new_body)

        # Manifest's hash entry advanced to the new shipped hash.
        manifest_after = json.loads(
            (self.proj / ".claude" / ".vco-manifest.json").read_text(encoding="utf-8")
        )
        new_hash = manifest_after["files"][rel]["sha256"]
        self.assertEqual(len(new_hash), 64)
        self.assertNotEqual(new_hash, prior_hash,
                            "manifest must advance to the new shipped hash on overwrite")

    def test_update_adopts_user_modified_with_notice_not_deferral(self):
        """v0.2.84 PLAN-v0284 D7 (P5/R2): a user-modified bundle file is ADOPTED
        with a timestamped backup and a ONE-TIME notice — NOT an eternal
        `bundle_user_modified_preserved` deferral. (Was
        `test_update_preserves_user_modified_with_deferral_entry`, which pinned
        the pre-.84 preserve+deferral semantics R2 retired.) The JSONL
        auto-resolution trail records the adoption per file.
        """
        is_windows = platform.system() == "Windows"
        ext = "ps1" if is_windows else "sh"
        rel = (Path(".claude") / "hooks" / f"foo.{ext}").as_posix()

        # User edits the installed file — diverges from prior-shipped hash.
        self._foo_path().write_text("MY CUSTOM HOOK\n", encoding="utf-8")
        # Orchestrator also bumped (so we're not in the noop branch).
        new_body = "#!/bin/sh\necho v_pr5\n"
        self._bump_orchestrator_foo(new_body)

        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=True,
        )
        self.assertIn(rel, result["actions"]["adopt"],
                      f"user-modified file should be adopted: {result['actions']}")
        # On-disk content refreshed to shipped bytes.
        self.assertEqual(self._foo_path().read_text(encoding="utf-8"), new_body)
        # Prior bytes captured in the backup.
        backup = self.proj / result["adopt_backup_dir"] / ".claude" / "hooks" / f"foo.{ext}"
        self.assertTrue(backup.exists())
        self.assertEqual(backup.read_text(encoding="utf-8"), "MY CUSTOM HOOK\n")

        # NO eternal preserve deferral. The reconciler self-clears (no file
        # landed in user_modified_paths this run).
        report = DeferralReport.read(self.proj)
        self.assertFalse(report.has_condition("bundle_user_modified_preserved"))

        # Adoption is recorded in the auto-resolutions.jsonl trail.
        jsonl = self.proj / ".claude" / "logs" / "auto-resolutions.jsonl"
        self.assertTrue(jsonl.exists(), f"expected JSONL trail at {jsonl}")
        rows = [json.loads(ln) for ln in jsonl.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertTrue(
            any(r["action"] == "adopted_shipped_file" and f"foo.{ext}" in r["detail"]
                for r in rows),
            f"expected an adopted_shipped_file row; got {rows}",
        )

    def test_update_force_overwrites_user_modified(self):
        """PR 5 (2026-05-01): `force=True` + `update_mode=True` → user-modified
        file is overwritten with the new shipped version, manifest hash
        advances, and NO `bundle_user_modified_preserved` entry is
        emitted (force is the explicit consent path).
        """
        is_windows = platform.system() == "Windows"
        ext = "ps1" if is_windows else "sh"
        rel = (Path(".claude") / "hooks" / f"foo.{ext}").as_posix()

        # User-modified + orchestrator bumped.
        self._foo_path().write_text("USER VERSION\n", encoding="utf-8")
        new_body = "#!/bin/sh\necho v_forced\n"
        self._bump_orchestrator_foo(new_body)

        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=True, force=True,
        )
        # With force, the action flips from preserve → overwrite.
        self.assertIn(rel, result["actions"]["overwrite"])
        self.assertNotIn(rel, result["actions"].get("preserve", []))
        # File now has the new shipped content (user edits discarded).
        self.assertEqual(self._foo_path().read_text(encoding="utf-8"), new_body)

        # Manifest advanced to the new hash.
        manifest = json.loads(
            (self.proj / ".claude" / ".vco-manifest.json").read_text(encoding="utf-8")
        )
        self.assertIn(rel, manifest["files"])

        # No bundle_user_modified_preserved deferral entry.
        report = DeferralReport.read(self.proj)
        self.assertFalse(
            report.has_condition("bundle_user_modified_preserved"),
            "force=True is the explicit consent path; preserve deferral must not be emitted",
        )

    def test_update_dry_run_no_mutations(self):
        """PR 5 (2026-05-01): `dry_run=True` with full update mode classifies
        every action without touching the filesystem. The on-disk files
        keep their pre-run content; the manifest is not rewritten; no
        deferral entry is added.
        """
        is_windows = platform.system() == "Windows"
        ext = "ps1" if is_windows else "sh"

        # Set up a mixed scenario: one user-modified file, one new shipped file.
        user_content = "I EDITED THIS\n"
        self._foo_path().write_text(user_content, encoding="utf-8")
        self._bump_orchestrator_foo("#!/bin/sh\necho v_new\n")

        new_hook = self.orch / "templates" / "hooks" / f"dryrun_new.{ext}"
        new_hook_body = "echo dryrun new\n"
        new_hook.write_text(new_hook_body, encoding="utf-8")
        new_target = self.proj / ".claude" / "hooks" / f"dryrun_new.{ext}"

        # Snapshot manifest before.
        manifest_before = (self.proj / ".claude" / ".vco-manifest.json").read_bytes()
        # v0.2.103: setUp's real install may already have written the ledger
        # (`local_git_repo_pending` — the fixture folder is not a git repo);
        # the contract is that the DRY run changes nothing in it.
        deferral_path = self.proj / ".claude" / "context" / "UPDATE_DEFERRED.md"
        deferral_before = deferral_path.read_bytes() if deferral_path.exists() else None

        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch,
            update_mode=True, dry_run=True,
        )
        # Classification still happens — dry_run only blocks mutations.
        # v0.2.84 D7 (P5/R2): the user-modified file classifies as `adopt` now
        # (classification is mode-independent; dry_run only blocks the FS write
        # + backup below).
        rel_foo = (Path(".claude") / "hooks" / f"foo.{ext}").as_posix()
        rel_new = (Path(".claude") / "hooks" / f"dryrun_new.{ext}").as_posix()
        self.assertIn(rel_foo, result["actions"]["adopt"])
        self.assertIn(rel_new, result["actions"]["create"])
        # On-disk: foo untouched.
        self.assertEqual(self._foo_path().read_text(encoding="utf-8"), user_content)
        # On-disk: new file NOT created.
        self.assertFalse(new_target.exists(),
                         f"dry_run must not write {new_target}")
        # Manifest byte-for-byte identical (no rewrite).
        manifest_after = (self.proj / ".claude" / ".vco-manifest.json").read_bytes()
        self.assertEqual(manifest_before, manifest_after,
                         "dry_run must not rewrite the manifest")
        # `manifest_written=False` reflects the no-write state.
        self.assertFalse(result["manifest_written"])
        # No deferral written or changed.
        deferral_after = deferral_path.read_bytes() if deferral_path.exists() else None
        self.assertEqual(deferral_before, deferral_after,
                         "dry_run must not emit deferral .md")

    def test_multiple_user_modified_files_adopted_under_one_backup_dir(self):
        """v0.2.84 PLAN-v0284 D7 (P5/R2): when multiple bundle files diverge,
        all are ADOPTED under ONE per-run backup dir with no eternal deferral.
        (Was `test_user_modified_deferral_grouped_per_project`, which pinned the
        pre-.84 single-grouped-deferral semantics R2 retired.)

        Critical assertions:
        - both files land in `actions["adopt"]`.
        - both prior copies land under the SAME `adopt_backup_dir`.
        - NO `bundle_user_modified_preserved` deferral entry.
        """
        is_windows = platform.system() == "Windows"
        ext = "ps1" if is_windows else "sh"
        # User edits TWO different files post-install.
        foo = self.proj / ".claude" / "hooks" / f"foo.{ext}"
        foo.write_text("USER FOO\n", encoding="utf-8")
        kg = self.proj / ".claude" / "scripts" / "kg-search"
        kg.write_text("USER KG\n", encoding="utf-8")
        # Orchestrator bumped both.
        self._bump_orchestrator_foo("v2 foo\n")
        (self.orch / "templates" / "scripts" / "kg-search").write_text(
            "v2 kg\n", encoding="utf-8",
        )

        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=True,
        )
        # Both files refreshed to shipped bytes.
        self.assertEqual(foo.read_text(encoding="utf-8"), "v2 foo\n")
        self.assertEqual(kg.read_text(encoding="utf-8"), "v2 kg\n")
        rel_foo = (Path(".claude") / "hooks" / f"foo.{ext}").as_posix()
        rel_kg = (Path(".claude") / "scripts" / "kg-search").as_posix()
        self.assertIn(rel_foo, result["actions"]["adopt"])
        self.assertIn(rel_kg, result["actions"]["adopt"])
        # ONE per-run backup dir holds BOTH prior copies.
        backup_root = self.proj / result["adopt_backup_dir"]
        self.assertEqual(
            (backup_root / ".claude" / "hooks" / f"foo.{ext}").read_text(encoding="utf-8"),
            "USER FOO\n",
        )
        self.assertEqual(
            (backup_root / ".claude" / "scripts" / "kg-search").read_text(encoding="utf-8"),
            "USER KG\n",
        )
        # No eternal deferral.
        report = DeferralReport.read(self.proj)
        self.assertFalse(report.has_condition("bundle_user_modified_preserved"))


class SmartMergeSettingsTests(unittest.TestCase):
    """settings.json template smart-merge."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vct-bundle-merge-"))
        self.orch = self.tmp / "orchestrator"
        self.proj = self.tmp / "project"
        self.orch.mkdir()
        self.proj.mkdir()
        _make_fake_orchestrator(self.orch)

    def tearDown(self):
        import shutil
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def test_existing_user_keys_preserved_on_merge(self):
        # Pre-create a user settings.json with custom env + new permissions.
        claude_dir = self.proj / ".claude"
        claude_dir.mkdir()
        existing = {
            "permissions": {"allow": ["UserCustom"]},
            "env": {"USER_KEY": "value"},
        }
        (claude_dir / "settings.json").write_text(
            json.dumps(existing, indent=2), encoding="utf-8",
        )

        project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=False,
        )
        merged = json.loads(
            (claude_dir / "settings.json").read_text(encoding="utf-8")
        )
        # User env block survived (smart-merge: user wins on scalar/dict).
        self.assertEqual(merged["env"]["USER_KEY"], "value")
        # User permission preserved (user wins on lists too — they're scalars
        # to the merge logic).
        self.assertEqual(merged["permissions"]["allow"], ["UserCustom"])
        # Template hooks block injected.
        self.assertIn("hooks", merged)
        self.assertIn("PreToolUse", merged["hooks"])

    def test_hooks_block_appends_template_when_user_has_different_command(self):
        claude_dir = self.proj / ".claude"
        claude_dir.mkdir()
        existing = {
            "hooks": {
                "PreToolUse": [
                    {"matcher": "*", "hooks": [{"type": "command", "command": "user-only"}]},
                ],
            },
        }
        (claude_dir / "settings.json").write_text(
            json.dumps(existing, indent=2), encoding="utf-8",
        )

        project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=False,
        )
        merged = json.loads((claude_dir / "settings.json").read_text(encoding="utf-8"))
        # Both user-only AND vco-foo entries should now be present.
        cmds: list[str] = []
        for entry in merged["hooks"]["PreToolUse"]:
            for h in entry.get("hooks", []):
                cmds.append(h.get("command", ""))
        self.assertIn("user-only", cmds)
        self.assertIn("vco-foo", cmds)


class HookMergeSupersedeTests(unittest.TestCase):
    """v0.2.70 (Stream G): `_merge_hooks_for_bundle` must SUPERSEDE a stale
    VCO-shipped hook command (same `.claude/hooks/<name>` identity, different
    string) instead of STACKING the new command next to the broken one — while
    NEVER touching a user's own custom hook. This pins the backslash->forward-
    slash heal (the Windows silent-hook-fail case) and generalizes to any
    shipped-command change."""

    @staticmethod
    def _cmds(merged: dict, event: str) -> list:
        out = []
        for entry in merged.get(event, []):
            for h in entry.get("hooks", []):
                if isinstance(h, dict) and h.get("command"):
                    out.append(h["command"])
        return out

    # ── normalizer ────────────────────────────────────────────────────────

    def test_identity_normalizes_path_separator(self):
        bs = "powershell -NoProfile -ExecutionPolicy Bypass -File .claude\\hooks\\ensure-containers.ps1"
        fs = "powershell -NoProfile -ExecutionPolicy Bypass -File .claude/hooks/ensure-containers.ps1"
        self.assertEqual(
            project_init._vco_hook_script_identity(bs),
            project_init._vco_hook_script_identity(fs),
        )
        self.assertEqual(
            project_init._vco_hook_script_identity(fs), "ensure-containers.ps1"
        )

    def test_identity_handles_quoting_and_varexpansion(self):
        quoted = "bash '.claude/hooks/pre-tool-use.sh'"
        guarded = '[ -n "$VCT_DISABLE_HOOKS" ] || bash .claude/hooks/pre-tool-use.sh'
        self.assertEqual(
            project_init._vco_hook_script_identity(quoted), "pre-tool-use.sh"
        )
        self.assertEqual(
            project_init._vco_hook_script_identity(guarded), "pre-tool-use.sh"
        )

    def test_identity_none_for_non_vco_hook(self):
        # A user's own custom hook (script NOT under .claude/hooks/).
        self.assertIsNone(
            project_init._vco_hook_script_identity("bash ./scripts/my-own-hook.sh")
        )
        # An inline command, not a script reference at all.
        self.assertIsNone(
            project_init._vco_hook_script_identity("echo hello && do-thing")
        )
        # A _lib sourced helper is not a directly-invoked hook identity.
        self.assertIsNone(
            project_init._vco_hook_script_identity(
                "bash .claude/hooks/_lib/find-python.sh"
            )
        )

    # ── BLOCKER G-1: a VCO hook path as an ARGUMENT / pipe operand is NOT an
    #    invocation → identity None → the user command is PRESERVED, never
    #    superseded/destroyed. ──────────────────────────────────────────────

    def test_identity_none_when_vco_hook_path_is_an_argument(self):
        # User's own wrapper that PASSES a VCO hook path as a --target arg.
        # The invoked script is `my-wrapper.sh`, NOT the .claude/hooks path.
        self.assertIsNone(
            project_init._vco_hook_script_identity(
                "bash my-wrapper.sh --target .claude/hooks/pre-tool-use.sh"
            ),
            "a VCO hook path passed as an argument must NOT resolve an identity",
        )

    def test_identity_none_when_vco_hook_path_is_a_pipe_operand(self):
        # `cat .claude/hooks/x.sh | grep foo` — the hook path is an operand of
        # `cat`, not the invoked hook. Must be preserved.
        self.assertIsNone(
            project_init._vco_hook_script_identity(
                "cat .claude/hooks/pre-tool-use.sh | grep foo"
            ),
            "a VCO hook path as a cat/pipe operand must NOT resolve an identity",
        )

    def test_identity_resolves_after_disable_guard_prefix(self):
        # The VCO disable-guard prefix is the pre-v0.2.97 shipped shape —
        # installs from earlier releases carry it, and identity must still
        # resolve through it (`bash` after the `||` IS the interpreter) so
        # the supersede pass can heal those installs on bundle update.
        guarded = '[ -n "$VCT_DISABLE_HOOKS" ] || bash .claude/hooks/ensure-containers.sh'
        self.assertEqual(
            project_init._vco_hook_script_identity(guarded), "ensure-containers.sh"
        )

    def test_user_wrapper_referencing_vco_hook_arg_is_preserved_in_merge(self):
        # End-to-end: a user wrapper command that references a VCO hook path as
        # an argument must SURVIVE the merge (never superseded), and the real
        # VCO hook is appended alongside it.
        user_wrapper = "bash my-wrapper.sh --target .claude/hooks/pre-tool-use.sh"
        vco_current = "bash .claude/hooks/pre-tool-use.sh"
        user_hooks = {
            "PreToolUse": [
                {"matcher": "*", "hooks": [{"type": "command", "command": user_wrapper}]},
            ],
        }
        template_hooks = {
            "PreToolUse": [
                {"matcher": "*", "hooks": [{"type": "command", "command": vco_current}]},
            ],
        }
        merged = project_init._merge_hooks_for_bundle(user_hooks, template_hooks)
        cmds = self._cmds(merged, "PreToolUse")
        self.assertIn(
            user_wrapper, cmds,
            "user wrapper referencing a VCO hook path as an arg must be preserved",
        )
        self.assertIn(vco_current, cmds, "the real VCO hook is appended alongside")

    def test_user_cat_pipe_referencing_vco_hook_is_preserved_in_merge(self):
        user_cat = "cat .claude/hooks/pre-tool-use.sh | grep foo"
        vco_current = "bash .claude/hooks/pre-tool-use.sh"
        user_hooks = {
            "PreToolUse": [
                {"matcher": "*", "hooks": [{"type": "command", "command": user_cat}]},
            ],
        }
        template_hooks = {
            "PreToolUse": [
                {"matcher": "*", "hooks": [{"type": "command", "command": vco_current}]},
            ],
        }
        merged = project_init._merge_hooks_for_bundle(user_hooks, template_hooks)
        cmds = self._cmds(merged, "PreToolUse")
        self.assertIn(user_cat, cmds, "user cat|grep command must be preserved")
        self.assertIn(vco_current, cmds, "the real VCO hook is appended alongside")

    # ── POSITIVE: supersede the stale backslash command ─────────────────────

    def test_supersede_stale_backslash_ps1_command(self):
        stale = "powershell -NoProfile -ExecutionPolicy Bypass -File .claude\\hooks\\ensure-containers.ps1"
        current = "powershell -NoProfile -ExecutionPolicy Bypass -File .claude/hooks/ensure-containers.ps1"
        user_hooks = {
            "SessionStart": [
                {"matcher": "", "hooks": [{"type": "command", "command": stale}]},
            ],
        }
        template_hooks = {
            "SessionStart": [
                {"matcher": "", "hooks": [{"type": "command", "command": current}]},
            ],
        }
        merged = project_init._merge_hooks_for_bundle(user_hooks, template_hooks)
        cmds = self._cmds(merged, "SessionStart")
        # Exactly ONE entry for that hook, with the forward-slash command.
        self.assertEqual(
            cmds.count(current), 1, f"current command must appear once; got {cmds}"
        )
        # The stale backslash command is GONE.
        self.assertNotIn(stale, cmds, "stale backslash command must be removed")
        self.assertEqual(len(cmds), 1, f"no duplicate stacking; got {cmds}")

    # ── POSITIVE: idempotent when already current ───────────────────────────

    def test_already_current_is_unchanged(self):
        current = "bash .claude/hooks/pre-tool-use.sh"
        user_hooks = {
            "PreToolUse": [
                {"matcher": "*", "hooks": [{"type": "command", "command": current}]},
            ],
        }
        template_hooks = {
            "PreToolUse": [
                {"matcher": "*", "hooks": [{"type": "command", "command": current}]},
            ],
        }
        merged = project_init._merge_hooks_for_bundle(user_hooks, template_hooks)
        cmds = self._cmds(merged, "PreToolUse")
        self.assertEqual(cmds, [current], f"idempotent — no churn; got {cmds}")

    # ── NEGATIVE: a user's own custom hook is preserved ─────────────────────

    def test_user_custom_hook_preserved_not_replaced(self):
        custom = "bash ./scripts/my-own-hook.sh"
        vco_current = "bash .claude/hooks/pre-tool-use.sh"
        user_hooks = {
            "PreToolUse": [
                {"matcher": "*", "hooks": [{"type": "command", "command": custom}]},
            ],
        }
        template_hooks = {
            "PreToolUse": [
                {"matcher": "*", "hooks": [{"type": "command", "command": vco_current}]},
            ],
        }
        merged = project_init._merge_hooks_for_bundle(user_hooks, template_hooks)
        cmds = self._cmds(merged, "PreToolUse")
        # User's own hook preserved byte-for-byte.
        self.assertIn(custom, cmds, "user's own custom hook must be preserved")
        # And the genuinely-new VCO hook is appended alongside.
        self.assertIn(vco_current, cmds, "new VCO hook must be appended")

    def test_user_hook_sharing_basename_not_under_claude_hooks_preserved(self):
        # A user hook that references a same-basename script NOT under
        # .claude/hooks/ must NOT be superseded.
        user_cmd = "bash /opt/mine/ensure-containers.ps1"
        vco_cmd = "powershell -File .claude/hooks/ensure-containers.ps1"
        user_hooks = {
            "SessionStart": [
                {"matcher": "", "hooks": [{"type": "command", "command": user_cmd}]},
            ],
        }
        template_hooks = {
            "SessionStart": [
                {"matcher": "", "hooks": [{"type": "command", "command": vco_cmd}]},
            ],
        }
        merged = project_init._merge_hooks_for_bundle(user_hooks, template_hooks)
        cmds = self._cmds(merged, "SessionStart")
        self.assertIn(user_cmd, cmds, "non-.claude/hooks script must be preserved")
        self.assertIn(vco_cmd, cmds, "the real VCO hook is appended alongside")

    # ── NEGATIVE: a genuinely new VCO hook is appended (today's behavior) ────

    def test_new_vco_hook_appended(self):
        existing = "bash .claude/hooks/pre-tool-use.sh"
        new_hook = "bash .claude/hooks/kg-update-nudge.sh"
        user_hooks = {
            "SessionStart": [
                {"matcher": "", "hooks": [{"type": "command", "command": existing}]},
            ],
        }
        template_hooks = {
            "SessionStart": [
                {"matcher": "", "hooks": [{"type": "command", "command": existing}]},
                {"matcher": "", "hooks": [{"type": "command", "command": new_hook}]},
            ],
        }
        merged = project_init._merge_hooks_for_bundle(user_hooks, template_hooks)
        cmds = self._cmds(merged, "SessionStart")
        self.assertIn(existing, cmds)
        self.assertIn(new_hook, cmds, "genuinely new VCO hook must be appended")
        self.assertEqual(cmds.count(existing), 1, "no duplicate of the existing hook")

    def test_new_event_added_wholesale(self):
        user_hooks = {}
        template_hooks = {
            "Stop": [
                {"matcher": "", "hooks": [{"type": "command", "command": "bash .claude/hooks/notify-stop.sh"}]},
            ],
        }
        merged = project_init._merge_hooks_for_bundle(user_hooks, template_hooks)
        self.assertEqual(
            self._cmds(merged, "Stop"), ["bash .claude/hooks/notify-stop.sh"]
        )

    # ── PER-COMMAND GRANULARITY (pre-existing bug, A3): adding a new inner-hook
    #    to a multi-hook template event group must NOT re-append the whole group
    #    (which would duplicate the already-present commands). Only the new
    #    inner-hook is appended. ───────────────────────────────────────────────

    def test_new_inner_hook_in_existing_group_no_sibling_duplication(self):
        # The real shipped shape: the template `Stop` group carries 3 inner
        # hooks; a project on a prior bundle has only the first 2. Updating
        # must add stop-drain-citations EXACTLY ONCE and NOT re-introduce
        # stop-codegraph-reminder / notify-stop as a duplicate second entry.
        reminder = "bash .claude/hooks/stop-codegraph-reminder.sh"
        notify = "bash .claude/hooks/notify-stop.sh"
        drain = "bash .claude/hooks/stop-drain-citations.sh"
        user_hooks = {
            "Stop": [
                {
                    "matcher": "",
                    "hooks": [
                        {"type": "command", "command": reminder},
                        {"type": "command", "command": notify},
                    ],
                },
            ],
        }
        template_hooks = {
            "Stop": [
                {
                    "matcher": "",
                    "hooks": [
                        {"type": "command", "command": reminder},
                        {"type": "command", "command": notify},
                        {"type": "command", "command": drain},
                    ],
                },
            ],
        }
        merged = project_init._merge_hooks_for_bundle(user_hooks, template_hooks)
        cmds = self._cmds(merged, "Stop")
        self.assertEqual(
            cmds.count(reminder), 1, f"stop-codegraph-reminder must not be duplicated; got {cmds}"
        )
        self.assertEqual(
            cmds.count(notify), 1, f"notify-stop must not be duplicated; got {cmds}"
        )
        self.assertEqual(
            cmds.count(drain), 1, f"new stop-drain-citations added once; got {cmds}"
        )
        self.assertEqual(len(cmds), 3, f"exactly the 3 distinct commands; got {cmds}")

    def test_new_inner_hook_append_preserves_per_hook_config(self):
        # The appended inner-hook must carry its own timeout/async, not the
        # sibling's, and not the whole template group.
        reminder = "bash .claude/hooks/stop-codegraph-reminder.sh"
        drain = "bash .claude/hooks/stop-drain-citations.sh"
        user_hooks = {
            "Stop": [
                {"matcher": "", "hooks": [{"type": "command", "command": reminder, "timeout": 5}]},
            ],
        }
        template_hooks = {
            "Stop": [
                {
                    "matcher": "",
                    "hooks": [
                        {"type": "command", "command": reminder, "timeout": 5},
                        {"type": "command", "command": drain, "timeout": 30, "async": True},
                    ],
                },
            ],
        }
        merged = project_init._merge_hooks_for_bundle(user_hooks, template_hooks)
        drain_hooks = [
            h
            for entry in merged["Stop"]
            for h in entry.get("hooks", [])
            if h.get("command") == drain
        ]
        self.assertEqual(len(drain_hooks), 1, "drain appended exactly once")
        self.assertEqual(drain_hooks[0].get("timeout"), 30)
        self.assertTrue(drain_hooks[0].get("async"))

    def test_inner_hook_merge_is_idempotent(self):
        # Re-running the merge against an already-up-to-date project must not
        # grow the command list.
        reminder = "bash .claude/hooks/stop-codegraph-reminder.sh"
        notify = "bash .claude/hooks/notify-stop.sh"
        drain = "bash .claude/hooks/stop-drain-citations.sh"
        stop_group = {
            "matcher": "",
            "hooks": [
                {"type": "command", "command": reminder},
                {"type": "command", "command": notify},
                {"type": "command", "command": drain},
            ],
        }
        # First merge brings the project current.
        once = project_init._merge_hooks_for_bundle(
            {"Stop": [{"matcher": "", "hooks": [
                {"type": "command", "command": reminder},
                {"type": "command", "command": notify},
            ]}]},
            {"Stop": [stop_group]},
        )
        # Second merge (same template) must be a no-op on command counts.
        twice = project_init._merge_hooks_for_bundle(once, {"Stop": [stop_group]})
        cmds_once = sorted(self._cmds(once, "Stop"))
        cmds_twice = sorted(self._cmds(twice, "Stop"))
        self.assertEqual(cmds_once, cmds_twice, "merge is idempotent — no growth")
        self.assertEqual(cmds_twice.count(reminder), 1)
        self.assertEqual(cmds_twice.count(notify), 1)
        self.assertEqual(cmds_twice.count(drain), 1)

    def test_user_custom_inner_hook_in_group_preserved_when_inner_appended(self):
        # A user's OWN custom Stop command coexisting with VCO commands in the
        # same group must survive while the new VCO inner-hook is added.
        reminder = "bash .claude/hooks/stop-codegraph-reminder.sh"
        drain = "bash .claude/hooks/stop-drain-citations.sh"
        custom = "bash ./scripts/my-own-stop-hook.sh"
        user_hooks = {
            "Stop": [
                {
                    "matcher": "",
                    "hooks": [
                        {"type": "command", "command": reminder},
                        {"type": "command", "command": custom},
                    ],
                },
            ],
        }
        template_hooks = {
            "Stop": [
                {
                    "matcher": "",
                    "hooks": [
                        {"type": "command", "command": reminder},
                        {"type": "command", "command": drain},
                    ],
                },
            ],
        }
        merged = project_init._merge_hooks_for_bundle(user_hooks, template_hooks)
        cmds = self._cmds(merged, "Stop")
        self.assertIn(custom, cmds, "user's own Stop hook must be preserved")
        self.assertEqual(cmds.count(custom), 1, "user hook not duplicated")
        self.assertEqual(cmds.count(reminder), 1, "shared reminder hook not duplicated")
        self.assertEqual(cmds.count(drain), 1, "new VCO inner-hook appended once")

    def test_inner_granularity_does_not_regress_supersede(self):
        # Stream-G supersede must still replace a stale backslash command even
        # when the per-command append path is exercised: the template Stop
        # group has a current reminder hook + a new drain; the user has a STALE
        # backslash reminder. Uses the real shipped command shapes (full
        # PowerShell flag string) so the `-File` value resolves an identity.
        # Result: stale gone, current reminder once, drain appended once.
        stale_reminder = (
            "powershell -NoProfile -ExecutionPolicy Bypass -File "
            ".claude\\hooks\\stop-codegraph-reminder.ps1"
        )
        current_reminder = (
            "powershell -NoProfile -ExecutionPolicy Bypass -File "
            ".claude/hooks/stop-codegraph-reminder.ps1"
        )
        drain = (
            "powershell -NoProfile -ExecutionPolicy Bypass -File "
            ".claude/hooks/stop-drain-citations.ps1"
        )
        user_hooks = {
            "Stop": [
                {"matcher": "", "hooks": [{"type": "command", "command": stale_reminder}]},
            ],
        }
        template_hooks = {
            "Stop": [
                {
                    "matcher": "",
                    "hooks": [
                        {"type": "command", "command": current_reminder},
                        {"type": "command", "command": drain},
                    ],
                },
            ],
        }
        merged = project_init._merge_hooks_for_bundle(user_hooks, template_hooks)
        cmds = self._cmds(merged, "Stop")
        self.assertNotIn(stale_reminder, cmds, "stale backslash command superseded")
        self.assertEqual(cmds.count(current_reminder), 1, "current reminder hook once")
        self.assertEqual(cmds.count(drain), 1, "new drain inner-hook appended once")
        self.assertEqual(len(cmds), 2, f"exactly current-reminder + drain; got {cmds}")


# ---------------------------------------------------------------------------
# Manifest tests
# ---------------------------------------------------------------------------


class DeferralCommandPortabilityTests(unittest.TestCase):
    """Item 4 / Gap 7 (deferral-ux-polish 2026-05-13): the `command_to_apply`
    in every bundle deferral must reference `$VCT_ORCHESTRATOR_ROOT` (env
    var sourced from `.claude/env`), NOT a baked literal path. Otherwise
    the command breaks when the project is synced to another machine.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vct-cmdport-"))
        self.orch = self.tmp / "orchestrator"
        self.proj = self.tmp / "project"
        self.orch.mkdir()
        self.proj.mkdir()
        _make_fake_orchestrator(self.orch)

    def tearDown(self):
        import shutil
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def test_skip_existing_command_uses_env_var(self):
        """Pre-fix: command embedded `/tmp/.../orchestrator` literal.
        Post-fix: command references `$VCT_ORCHESTRATOR_ROOT`.
        """
        is_windows = platform.system() == "Windows"
        ext = "ps1" if is_windows else "sh"
        target = self.proj / ".claude" / "hooks" / f"foo.{ext}"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("USER CUSTOM\n", encoding="utf-8")

        project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=False,
        )
        deferral = (self.proj / ".claude" / "context" / "UPDATE_DEFERRED.md") \
            .read_text(encoding="utf-8")
        # Env-var form is present (the literal `$VCT_ORCHESTRATOR_ROOT`
        # string survives shell quoting because we emit it inside double
        # quotes for portability).
        self.assertIn("$VCT_ORCHESTRATOR_ROOT", deferral)
        # Literal orchestrator path is NOT in the deferral.
        self.assertNotIn(str(self.orch), deferral,
                         f"orchestrator path leaked: deferral contains {self.orch!s}")

    def test_user_modified_adopted_emits_no_preserve_deferral(self):
        """v0.2.84 PLAN-v0284 D7 (P5/R2): an update-mode user-modified bundle
        file is ADOPTED — so there is NO `bundle_user_modified_preserved`
        deferral to leak an orchestrator-path literal. (Was
        `test_user_modified_command_uses_env_var`, which pinned the pre-.84
        preserve-deferral path-portability invariant; the first-install
        skip-existing sibling `test_skip_existing_command_uses_env_var` still
        exercises the env-var invariant on the producer that survives, and the
        backup-failure fallback keeps the same producer — see
        tests/test_v0284_bundle_adoption_leavealone.py.)
        """
        is_windows = platform.system() == "Windows"
        ext = "ps1" if is_windows else "sh"
        # Seed install + user modification.
        project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=False,
        )
        foo = self.proj / ".claude" / "hooks" / f"foo.{ext}"
        foo.write_text("USER EDIT\n", encoding="utf-8")
        (self.orch / "templates" / "hooks" / f"foo.{ext}").write_text(
            "v2\n", encoding="utf-8",
        )
        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=True,
        )
        rel = (Path(".claude") / "hooks" / f"foo.{ext}").as_posix()
        self.assertIn(rel, result["actions"]["adopt"])
        report = DeferralReport.read(self.proj)
        self.assertFalse(report.has_condition("bundle_user_modified_preserved"))


class DeferralFileListCapTests(unittest.TestCase):
    """Item 3 / Gap 2 (deferral-ux-polish 2026-05-13): the file-list cap in
    `_format_file_list_md` was 20, which silently truncated a real user's 36-file
    deferral. Bumped to 100 so realistic preserve/skip lists land inline.
    """

    def test_thirtyfive_paths_all_land_inline(self):
        """Pre-fix: only the first 20 of 35 paths rendered; the rest were
        hidden behind `... and N more`. Post-fix: all 35 inline, no
        truncation trailer."""
        paths = [f"a/b/file_{i:03d}.txt" for i in range(35)]
        rendered = project_init._format_file_list_md(paths)
        # Every path present.
        for p in paths:
            self.assertIn(f"`{p}`", rendered,
                          f"path {p} missing from rendered list")
        # No truncation trailer.
        self.assertNotIn("and ", rendered.split("\n")[-1].lower(),
                         f"unexpected trailer in:\n{rendered}")
        # Sanity: 35 lines, one per path (34 newlines between them).
        self.assertEqual(rendered.count("\n"), 34)

    def test_oversize_list_still_truncates(self):
        """Sanity: a pathological 150-entry list still caps at 100 with
        the trailer (cap bumped to 100, not removed)."""
        paths = [f"x/{i}.txt" for i in range(150)]
        rendered = project_init._format_file_list_md(paths)
        # Trailer present, naming the overflow count.
        self.assertIn("... and 50 more", rendered)
        # First 100 included; entries 100-149 absent.
        self.assertIn("`x/0.txt`", rendered)
        self.assertIn("`x/99.txt`", rendered)
        self.assertNotIn("`x/100.txt`", rendered)


class DeferralReconcileTests(unittest.TestCase):
    """Gap 11 fix (deferral-ux-polish 2026-05-13, item 1): when an install
    fully resolves a deferral condition, the stale entry must be removed
    from UPDATE_DEFERRED.md (and the file unlinked if no entries remain).
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vct-reconcile-"))
        self.orch = self.tmp / "orchestrator"
        self.proj = self.tmp / "project"
        self.orch.mkdir()
        self.proj.mkdir()
        _make_fake_orchestrator(self.orch)
        # v0.2.103: a git repo, so the only deferrals in play are the bundle
        # conditions under test (a repo-less folder also gets
        # `local_git_repo_pending`, which would keep the file alive).
        subprocess.run(["git", "init", "-q", str(self.proj)], check=True)

    def tearDown(self):
        import shutil
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def _deferral_path(self) -> Path:
        return self.proj / ".claude" / "context" / "UPDATE_DEFERRED.md"

    def test_force_update_clears_stale_skipped_existing_deferral(self):
        """The Smoking-gun bug: first-install preserves files →
        UPDATE_DEFERRED.md written with bundle_skipped_existing_files. User
        then runs --update --force which overwrites every preserved file.
        Pre-fix: the deferral .md still exists with the stale entry,
        because the emit function is guarded behind a non-empty list.
        Post-fix: the reconcile pass detects that no skipped paths remain
        and unlinks the file.
        """
        is_windows = platform.system() == "Windows"
        ext = "ps1" if is_windows else "sh"
        target = self.proj / ".claude" / "hooks" / f"foo.{ext}"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("USER CUSTOM\n", encoding="utf-8")

        # First install: emits deferral.
        project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=False,
        )
        self.assertTrue(self._deferral_path().exists(),
                        "fresh-install with skipped file should emit deferral")
        report = DeferralReport.read(self.proj)
        self.assertTrue(report.has_condition("bundle_skipped_existing_files"))

        # Resolve with --update --force: every file now matches shipped.
        project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch,
            update_mode=True, force=True,
        )
        # Post-fix: deferral file is unlinked because the sole bundle
        # condition has been resolved.
        self.assertFalse(
            self._deferral_path().exists(),
            "--update --force must clear stale bundle_skipped_existing_files deferral",
        )

    def test_stale_user_modified_deferral_self_clears_on_adopt(self):
        """v0.2.84 PLAN-v0284 D7 (P5/R2): a pre-existing (stale)
        `bundle_user_modified_preserved` entry — e.g. left by a pre-.84 install
        — SELF-CLEARS on the next normal --update run, because adoption never
        populates `user_modified_paths` so the reconciler's
        `still_user_modified` is False. (Was
        `test_force_update_clears_stale_user_modified_deferral`, which relied on
        a non-force update EMITTING the deferral; adoption retired that path, so
        we seed the stale entry directly and prove the natural self-clear.)
        """
        from vco_lib.deferral_report import DeferralEntry, DeferralReport as DR
        is_windows = platform.system() == "Windows"
        ext = "ps1" if is_windows else "sh"
        # Seed.
        project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=False,
        )
        # Simulate a pre-.84 stale preserve deferral on disk.
        report = DR.read(self.proj)
        report.add_entry(DeferralEntry(
            condition_id="bundle_user_modified_preserved",
            title="stale pre-.84 preserve",
            detected="stale",
            why_deferred="stale",
            command_to_apply="noop",
            severity="info",
        ))
        report.write(self.proj)
        self.assertTrue(
            DR.read(self.proj).has_condition("bundle_user_modified_preserved"))

        # User modifies + orchestrator bumps → --update ADOPTS (no preserve),
        # and the reconciler self-clears the stale entry.
        foo = self.proj / ".claude" / "hooks" / f"foo.{ext}"
        foo.write_text("USER EDIT\n", encoding="utf-8")
        (self.orch / "templates" / "hooks" / f"foo.{ext}").write_text(
            "v2\n", encoding="utf-8",
        )
        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=True,
        )
        self.assertIn((Path(".claude") / "hooks" / f"foo.{ext}").as_posix(),
                      result["actions"]["adopt"])
        self.assertFalse(
            DR.read(self.proj).has_condition("bundle_user_modified_preserved"),
            "stale preserve deferral must self-clear after adoption",
        )

    def test_reconcile_preserves_unrelated_conditions(self):
        """Only `bundle_*` condition_ids are owned by install_bundle. Other
        conditions (e.g. schema_migration_required, written by a separate
        code path) must NOT be touched by the reconcile pass.
        """
        from vco_lib.deferral_report import DeferralEntry, DeferralReport as DR
        # Seed clean install.
        project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=False,
        )
        # Inject an unrelated deferral entry that this install can't see.
        report = DR.read(self.proj)
        report.add_entry(DeferralEntry(
            condition_id="schema_migration_required",
            title="Pretend migration",
            detected="Pretend.",
            why_deferred="Pretend.",
            command_to_apply="echo nope",
            severity="warning",
        ))
        report.write(self.proj)
        self.assertTrue(self._deferral_path().exists())

        # Re-run install with nothing skipped. Reconcile should leave
        # the unrelated entry alone.
        project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=True,
        )
        self.assertTrue(
            self._deferral_path().exists(),
            "unrelated condition_id must NOT be cleared by bundle reconcile",
        )
        report_after = DR.read(self.proj)
        self.assertTrue(report_after.has_condition("schema_migration_required"))

    def test_partial_resolution_keeps_remaining_entries(self):
        """If a previous run wrote BOTH bundle conditions to the deferral
        and the current run only resolves ONE of them, the surviving
        condition_id keeps its entry in the deferral file (file is
        rewritten, not unlinked).

        We construct this state by seeding both entries manually, then
        running an install that only resolves one of them.
        """
        # Seed install.
        project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=False,
        )
        # v0.2.84 PLAN-v0284 D7 (P5/R2): adoption retired the non-force
        # preserve-deferral path, so seed BOTH stale bundle deferrals directly
        # (simulates a pre-.84 run that left them behind — the starting
        # condition this test exercises).
        from vco_lib.deferral_report import DeferralEntry, DeferralReport as DR
        report = DR.read(self.proj)
        report.add_entry(DeferralEntry(
            condition_id="bundle_user_modified_preserved",
            title="Pretend stale preserve",
            detected="Pretend.",
            why_deferred="Pretend.",
            command_to_apply="echo replay",
            severity="info",
        ))
        report.add_entry(DeferralEntry(
            condition_id="bundle_skipped_existing_files",
            title="Pretend stale skipped",
            detected="Pretend.",
            why_deferred="Pretend.",
            command_to_apply="echo replay",
            severity="info",
        ))
        report.write(self.proj)
        self.assertTrue(self._deferral_path().exists())

        # Now run --update --force: resolves the user-modified entry only.
        # The stale skipped-existing entry should be cleared too (its
        # condition is also empty: 0 skipped paths this run).
        project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch,
            update_mode=True, force=True,
        )
        # Both conditions resolved → file unlinked.
        self.assertFalse(self._deferral_path().exists())


def _ship_project_level_templates(root: Path) -> None:
    """Add the three project-level template stubs to a fake orchestrator.

    Mirrors what VCO actually ships under `templates/` for item 7 / Obs 7.
    Kept separate from `_make_fake_orchestrator` so tests that don't care
    about templates aren't paying for the extra fixture surface.
    """
    templates = root / "templates"
    templates.mkdir(exist_ok=True)
    (templates / "CLAUDE.md.template").write_text(
        "# {{PROJECT_NAME}} — Project Instructions\n"
        "\n"
        "Project root: {{PROJECT_ROOT}}\n"
        "Orchestrator: {{ORCHESTRATOR_ROOT}}\n"
        "\n"
        "## SESSION START\n"
        "Read .claude/CONTEXT_STATE.md first.\n",
        encoding="utf-8",
    )
    (templates / "CONTEXT_STATE.md.template").write_text(
        "# {{PROJECT_NAME}} — Context State\n"
        "\n"
        "## Current Status\n"
        "_(Describe what's currently being worked on...)_\n",
        encoding="utf-8",
    )
    (templates / "MEMORY.md.template").write_text(
        "# Memory — {{PROJECT_NAME}}\n"
        "\n"
        "## Index\n"
        "_(none yet — add entries as the project accumulates stable patterns.)_\n",
        encoding="utf-8",
    )


class ProjectLevelTemplatesTests(unittest.TestCase):
    """Item 7 / Obs 7 (deferral-ux-polish 2026-05-13): VCO ships minimal
    stubs for the three project-level files (CLAUDE.md, CONTEXT_STATE.md,
    MEMORY.md). Missing → install stub as the live file. Present → write
    a `.reference.md` sidecar under `.claude/context/templates/` and emit
    a `template_review_pending` deferral when meaningfully diverged.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vct-templates-"))
        self.orch = self.tmp / "orchestrator"
        self.proj = self.tmp / "MyTestProject"
        self.orch.mkdir()
        self.proj.mkdir()
        _make_fake_orchestrator(self.orch)
        _ship_project_level_templates(self.orch)

    def tearDown(self):
        import shutil
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def test_missing_files_get_substituted_stubs(self):
        """Pre-fix: a fresh project had no CLAUDE.md / CONTEXT_STATE.md /
        MEMORY.md unless project-bootstrapper ran. Post-fix: VCO ships
        minimal substituted stubs so the project is self-sufficient
        on first install."""
        # Sanity: none of the three exist yet.
        self.assertFalse((self.proj / "CLAUDE.md").exists())
        self.assertFalse((self.proj / ".claude" / "CONTEXT_STATE.md").exists())
        self.assertFalse((self.proj / "MEMORY.md").exists())

        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=False,
        )
        # All three live files present after install.
        claude_md = (self.proj / "CLAUDE.md").read_text(encoding="utf-8")
        ctx_md = (self.proj / ".claude" / "CONTEXT_STATE.md").read_text(encoding="utf-8")
        mem_md = (self.proj / "MEMORY.md").read_text(encoding="utf-8")
        # Substitution applied: project name = folder basename ("MyTestProject").
        self.assertIn("MyTestProject", claude_md)
        self.assertIn("MyTestProject", ctx_md)
        self.assertIn("MyTestProject", mem_md)
        # Placeholders fully replaced — no leftover braces.
        for body in (claude_md, ctx_md, mem_md):
            self.assertNotIn("{{PROJECT_NAME}}", body)
            self.assertNotIn("{{PROJECT_ROOT}}", body)
        # Result dict surfaces the new install.
        self.assertIn("templates", result)
        self.assertIn("CLAUDE.md", result["templates"]["live_created"])
        self.assertIn((Path(".claude") / "CONTEXT_STATE.md").as_posix(),
                      result["templates"]["live_created"])
        # When the live file is freshly created, no .reference.md is
        # written (the live file IS the reference at this moment).
        ref_path = self.proj / ".claude" / "context" / "templates" / "CLAUDE.md.reference.md"
        self.assertFalse(ref_path.exists(),
                         "fresh install: reference sidecar should not be written")
        # And no template_review_pending deferral (nothing diverged yet).
        report = DeferralReport.read(self.proj)
        self.assertFalse(report.has_condition("template_review_pending"))

    def test_existing_file_gets_reference_sidecar_only(self):
        """If CLAUDE.md already exists in the project, VCO MUST NOT
        overwrite it. Instead, the substituted template lands at
        `.claude/context/templates/CLAUDE.md.reference.md` so the user can
        diff."""
        original = "# My Existing Custom CLAUDE.md\n\nUser content.\n"
        (self.proj / "CLAUDE.md").write_text(original, encoding="utf-8")

        project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=False,
        )
        # On-disk CLAUDE.md is byte-identical to what the user had.
        # (Modulo any reminder-block injection from Item 2 — verify the
        # USER CONTENT survives.)
        body = (self.proj / "CLAUDE.md").read_text(encoding="utf-8")
        self.assertIn("# My Existing Custom CLAUDE.md", body)
        self.assertIn("User content.", body)
        # Reference sidecar present, substituted.
        ref = (self.proj / ".claude" / "context" / "templates"
               / "CLAUDE.md.reference.md").read_text(encoding="utf-8")
        self.assertIn("MyTestProject", ref)
        self.assertNotIn("{{PROJECT_NAME}}", ref)  # substituted, not literal
        # Diverged → template_review_pending deferral emitted.
        report = DeferralReport.read(self.proj)
        self.assertTrue(report.has_condition("template_review_pending"))

    def test_matching_file_no_deferral(self):
        """If the user's existing file already matches the reference
        template byte-for-byte (modulo trailing whitespace), no
        `template_review_pending` deferral is emitted — there's nothing
        to nudge them about."""
        # Pre-place the existing file as a substituted copy of the
        # CLAUDE.md template — same shape VCO would ship.
        existing = (
            "# MyTestProject — Project Instructions\n"
            "\n"
            f"Project root: {self.proj}\n"
            f"Orchestrator: {self.orch}\n"
            "\n"
            "## SESSION START\n"
            "Read .claude/CONTEXT_STATE.md first.\n"
        )
        (self.proj / "CLAUDE.md").write_text(existing, encoding="utf-8")

        project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=False,
        )
        # No template_review_pending entry — the existing CLAUDE.md is
        # already aligned with the reference shape.
        report = DeferralReport.read(self.proj)
        # CONTEXT_STATE.md and MEMORY.md don't exist → they get installed
        # fresh; only CLAUDE.md matches. With only CLAUDE.md aligned and
        # the other two newly-installed (so not "diverged" — they're the
        # SAME as reference because we just wrote them), the deferral
        # should NOT fire.
        self.assertFalse(
            report.has_condition("template_review_pending"),
            "unexpected template deferral; diverged set should be empty",
        )

    def test_whitespace_only_diff_does_not_flag(self):
        """A file that only differs from the reference in trailing
        whitespace / trailing newlines is NOT considered diverged."""
        # Same content + trailing whitespace and an extra blank line.
        existing = (
            "# MyTestProject — Project Instructions   \n"  # trailing spaces
            "\n"
            f"Project root: {self.proj}\n"
            f"Orchestrator: {self.orch}\n"
            "\n"
            "## SESSION START\n"
            "Read .claude/CONTEXT_STATE.md first.\n"
            "\n\n\n"  # extra blank lines at EOF
        )
        (self.proj / "CLAUDE.md").write_text(existing, encoding="utf-8")

        project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=False,
        )
        report = DeferralReport.read(self.proj)
        # Whitespace-only diff → no deferral.
        self.assertFalse(report.has_condition("template_review_pending"))

    def test_dry_run_no_template_writes(self):
        """Dry-run must not mutate the filesystem — no live install, no
        sidecar write."""
        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch,
            update_mode=False, dry_run=True,
        )
        # No files written.
        self.assertFalse((self.proj / "CLAUDE.md").exists())
        self.assertFalse((self.proj / "MEMORY.md").exists())
        self.assertFalse((self.proj / ".claude" / "context" / "templates").exists())
        # But the classification still ran (templates result populated).
        self.assertIn("templates", result)

    def test_diverged_then_resolved_clears_deferral(self):
        """Item 1 reconcile pass also clears `template_review_pending`
        when the project's CLAUDE.md catches up with the reference (or
        the reference catches up with the project)."""
        # Diverged: user has a non-template CLAUDE.md.
        (self.proj / "CLAUDE.md").write_text(
            "# Diverged content\n", encoding="utf-8",
        )
        project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=False,
        )
        report = DeferralReport.read(self.proj)
        self.assertTrue(report.has_condition("template_review_pending"))

        # Now align CLAUDE.md with the reference. Read the reference,
        # write it back to the live file. Item 2's reminder block
        # may have been injected (Item 1 deferral is also active);
        # to keep this test focused on item 7's reconcile, just write
        # the same exact reference content back.
        ref = (self.proj / ".claude" / "context" / "templates"
               / "CLAUDE.md.reference.md").read_text(encoding="utf-8")
        (self.proj / "CLAUDE.md").write_text(ref, encoding="utf-8")

        # Re-run install → template_review_pending should be cleared.
        project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=False,
        )
        report2 = DeferralReport.read(self.proj)
        self.assertFalse(
            report2.has_condition("template_review_pending"),
            "reconcile pass should clear template_review_pending when the "
            "live file aligns with the reference",
        )


class ManifestPreservedFilesTests(unittest.TestCase):
    """Schema v2 (deferral-ux-polish 2026-05-13, item 5): the manifest tracks
    preserved files so a future install (or auditor) can answer "did VCO ever
    try to install file X here?" after the deferral is resolved.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vct-manifest-preserved-"))
        self.orch = self.tmp / "orchestrator"
        self.proj = self.tmp / "project"
        self.orch.mkdir()
        self.proj.mkdir()
        _make_fake_orchestrator(self.orch)

    def tearDown(self):
        import shutil
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def _manifest(self) -> dict:
        return json.loads(
            (self.proj / ".claude" / ".vco-manifest.json").read_text(encoding="utf-8")
        )

    def test_fresh_install_writes_schema_v2_with_empty_preserved(self):
        """Bug-scenario pre-fix: a v1 manifest had no permanent record of
        preserved files. Post-fix: every install emits schema_version=2 with
        a `preserved_files` section (empty on the happy path)."""
        project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=False,
        )
        m = self._manifest()
        self.assertEqual(m["schema_version"], 2)
        self.assertIn("preserved_files", m)
        self.assertEqual(m["preserved_files"], {})

    def test_skip_existing_records_preserved_entry(self):
        """First-install with a pre-existing custom file → `preserved_files`
        records the entry with reason='skip-existing'.
        """
        is_windows = platform.system() == "Windows"
        ext = "ps1" if is_windows else "sh"
        target = self.proj / ".claude" / "hooks" / f"foo.{ext}"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("USER CUSTOM\n", encoding="utf-8")

        project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=False,
        )
        m = self._manifest()
        rel = (Path(".claude") / "hooks" / f"foo.{ext}").as_posix()
        self.assertIn(rel, m["preserved_files"])
        entry = m["preserved_files"][rel]
        self.assertEqual(entry["reason"], "skip-existing")
        self.assertEqual(len(entry["shipped_sha256"]), 64)
        self.assertTrue(entry["preserved_at"].endswith("Z"))
        # Source rel is recorded so an auditor can re-derive what would
        # have shipped at install time.
        self.assertIn(f"foo.{ext}", entry["shipped_source"])

    def test_adopt_in_update_mode_records_no_preserved_entry(self):
        """v0.2.84 PLAN-v0284 D7 (P5/R2): `--update` with a user-modified file
        now ADOPTS it, so `preserved_files` does NOT record a `reason='preserve'`
        entry (the file was refreshed, not preserved) and its `files` hash
        advances to the shipped bytes. (Was
        `test_preserve_in_update_mode_records_preserved_entry`.)
        """
        is_windows = platform.system() == "Windows"
        ext = "ps1" if is_windows else "sh"
        # Seed install.
        project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=False,
        )
        # User edits foo.sh, orchestrator bumps it too.
        foo = self.proj / ".claude" / "hooks" / f"foo.{ext}"
        foo.write_text("USER EDIT\n", encoding="utf-8")
        new_body = "#!/bin/sh\necho v_pf\n"
        (self.orch / "templates" / "hooks" / f"foo.{ext}").write_text(
            new_body, encoding="utf-8",
        )

        project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=True,
        )
        m = self._manifest()
        rel = (Path(".claude") / "hooks" / f"foo.{ext}").as_posix()
        # NOT preserved — adopted.
        self.assertNotIn(rel, m["preserved_files"])
        # `files` hash advanced to shipped bytes.
        import hashlib
        self.assertEqual(
            m["files"][rel]["sha256"],
            hashlib.sha256(new_body.encode("utf-8")).hexdigest(),
        )

    def test_force_resolves_preserved_entry_in_manifest(self):
        """`--update --force` overwrites a preserved file → the manifest's
        `preserved_files` section no longer references it on the next run.
        Each install run rebuilds the section from scratch, so converged
        files automatically fall off.
        """
        is_windows = platform.system() == "Windows"
        ext = "ps1" if is_windows else "sh"
        target = self.proj / ".claude" / "hooks" / f"foo.{ext}"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("USER CUSTOM\n", encoding="utf-8")

        # First install: file preserved.
        project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=False,
        )
        rel = (Path(".claude") / "hooks" / f"foo.{ext}").as_posix()
        self.assertIn(rel, self._manifest()["preserved_files"])

        # Force-resolve: file overwritten → preserved_files entry gone.
        project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch,
            update_mode=True, force=True,
        )
        self.assertNotIn(rel, self._manifest()["preserved_files"])

    def test_v1_manifest_read_back_defaults_preserved_to_empty(self):
        """Forward-compat: a manifest written by an old VCO (schema v1, no
        `preserved_files` key) reads back with an empty preserved_files
        dict so callers can treat the shape uniformly."""
        claude = self.proj / ".claude"
        claude.mkdir()
        # Hand-roll a v1-shaped manifest (no preserved_files key).
        (claude / ".vco-manifest.json").write_text(
            json.dumps({
                "schema_version": 1,
                "vco_version": "abc1234",
                "installed_at": "2026-04-01T00:00:00Z",
                "files": {"a.txt": {"sha256": "deadbeef", "source": "t/a.txt"}},
            }),
            encoding="utf-8",
        )
        m = project_init._read_manifest(self.proj)
        self.assertEqual(m["preserved_files"], {})
        # Original v1 data still accessible.
        self.assertIn("a.txt", m["files"])


class ManifestRoundTripTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vct-manifest-"))

    def tearDown(self):
        import shutil
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def test_read_returns_empty_when_missing(self):
        m = project_init._read_manifest(self.tmp)
        # Schema bumped to v2 on 2026-05-13 (deferral-ux-polish item 5).
        self.assertEqual(m["schema_version"], 2)
        self.assertEqual(m["files"], {})
        # preserved_files section is part of v2's empty-manifest shape.
        self.assertEqual(m["preserved_files"], {})

    def test_write_atomic_creates_directory(self):
        # No .claude/ yet — writer must mkdir.
        project_init._write_manifest_atomic(
            self.tmp,
            {"schema_version": 1, "files": {"a.txt": {"sha256": "x", "source": "y"}}},
        )
        path = self.tmp / ".claude" / ".vco-manifest.json"
        self.assertTrue(path.exists())
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(data["files"]["a.txt"]["sha256"], "x")

    def test_corrupt_manifest_treated_as_empty(self):
        (self.tmp / ".claude").mkdir()
        (self.tmp / ".claude" / ".vco-manifest.json").write_text(
            "{ not json", encoding="utf-8",
        )
        m = project_init._read_manifest(self.tmp)
        self.assertEqual(m["files"], {})


# ---------------------------------------------------------------------------
# bootstrap_collections tests
# ---------------------------------------------------------------------------


class BootstrapCollectionsTests(unittest.TestCase):
    """Soft-fail policy + idempotency. No live Weaviate required."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vct-bootstrap-"))
        self.proj = self.tmp / "project"
        self.proj.mkdir()

    def tearDown(self):
        import shutil
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def test_soft_fail_writes_deferral_when_weaviate_down(self):
        # Stub all network paths to simulate Weaviate unreachable AND
        # restart fail.
        with mock.patch.object(project_init, "_is_weaviate_reachable", return_value=False), \
             mock.patch.object(project_init, "_attempt_container_restart", return_value=False):
            result = project_init.bootstrap_collections(
                "VideoFrames",
                weaviate_url="http://localhost:8081",
                project_folder=self.proj,
            )
        self.assertFalse(result["weaviate_reachable"])
        self.assertTrue(result["restart_attempted"])
        self.assertFalse(result["restart_succeeded"])
        self.assertTrue(result["deferred"])
        self.assertEqual(result["errors"], [])
        # Deferral file written.
        deferral = self.proj / ".claude" / "context" / "UPDATE_DEFERRED.md"
        self.assertTrue(deferral.exists())
        report = DeferralReport.read(self.proj)
        self.assertTrue(report.has_condition("weaviate_unreachable_at_bootstrap"))

    def test_dry_run_skips_restart_attempt_and_deferral(self):
        # Dry-run mode: no restart attempt, no deferral .md write. Pure
        # planning preview — operator can preview "would-create" entries
        # against an up Weaviate, or just see "weaviate_reachable: False"
        # against a down one.
        with mock.patch.object(project_init, "_is_weaviate_reachable", return_value=False), \
             mock.patch.object(project_init, "_attempt_container_restart") as restart, \
             mock.patch.object(project_init, "_fetch_schema", return_value=None):
            result = project_init.bootstrap_collections(
                "VideoFrames",
                project_folder=self.proj,
                dry_run=True,
            )
        restart.assert_not_called()
        self.assertFalse(result["weaviate_reachable"])
        self.assertFalse(result["restart_attempted"])
        self.assertFalse(result["deferred"])
        # No deferral .md written.
        deferral = self.proj / ".claude" / "context" / "UPDATE_DEFERRED.md"
        self.assertFalse(deferral.exists())

    def test_creates_missing_collections_when_reachable(self):
        # Stub: weaviate up, neither collection exists yet, _create_class
        # records calls.
        created: list[str] = []

        def _fake_create(payload, weaviate_url=None):
            created.append(payload["class"])

        with mock.patch.object(project_init, "_is_weaviate_reachable", return_value=True), \
             mock.patch.object(project_init, "_fetch_schema", return_value=None), \
             mock.patch.object(project_init, "_create_class", side_effect=_fake_create):
            result = project_init.bootstrap_collections(
                "VideoFrames", project_folder=self.proj,
            )
        self.assertTrue(result["weaviate_reachable"])
        self.assertEqual(result["errors"], [])
        # Three classes: per-project KG, per-project Dev, shared KG.
        self.assertIn("VideoFrames_KnowledgeGraph", created)
        self.assertIn("VideoFrames_Development", created)
        self.assertIn("VibeCodedOrchestrator_KnowledgeGraph", created)

    def test_idempotent_when_collections_exist(self):
        # Bug-1 v0.2.4 (2026-05-12): the existence check now also probes
        # for schema-compatibility — a pre-existing collection with a
        # divergent shape (legacy single-vector, missing slots, missing
        # indexNullState) triggers a regen. To keep this test focused on
        # the idempotency invariant ("if a compatible collection already
        # exists, don't touch it"), the stub now returns an at-target
        # schema. The previous `{"class": "stub"}` stub is no longer
        # realistic — that shape would correctly trigger a regen.
        def at_target(name, weaviate_url=None):
            # Return the canonical target schema for whichever class is
            # being probed. Same schema works for both KG and Dev for the
            # purposes of compat (Dev is a subset).
            return project_init.kg_class_definition(name)

        with mock.patch.object(project_init, "_is_weaviate_reachable", return_value=True), \
             mock.patch.object(project_init, "_fetch_schema", side_effect=at_target), \
             mock.patch.object(project_init, "_create_class") as create:
            result = project_init.bootstrap_collections(
                "VideoFrames", project_folder=self.proj,
            )
        # Existence check returned a compatible schema for each → no creates.
        create.assert_not_called()
        self.assertEqual(result["errors"], [])
        # No regen on compatible schema.
        self.assertEqual(result.get("regenerated", []), [])
        # All three actions are "exists".
        for action in result["actions"]:
            self.assertEqual(action["action"], "exists")
            self.assertTrue(action["ok"])

    def test_kg_only_skips_dev_but_keeps_shared(self):
        # The kg_only flag must NOT skip the shared KG (per coordinator
        # directive: every project always reads shared KG, so creation is
        # unconditional).
        created: list[str] = []
        with mock.patch.object(project_init, "_is_weaviate_reachable", return_value=True), \
             mock.patch.object(project_init, "_fetch_schema", return_value=None), \
             mock.patch.object(project_init, "_create_class",
                               side_effect=lambda p, weaviate_url=None: created.append(p["class"])):
            project_init.bootstrap_collections(
                "VideoFrames", project_folder=self.proj, kg_only=True,
            )
        self.assertIn("VideoFrames_KnowledgeGraph", created)
        self.assertIn("VibeCodedOrchestrator_KnowledgeGraph", created)
        self.assertNotIn("VideoFrames_Development", created)

    def test_restart_succeeds_then_bootstrap_continues(self):
        # First reachability probe fails, restart succeeds, second probe
        # succeeds → bootstrap proceeds.
        probe_returns = iter([False, True])  # first call → False, then True

        def _probe(url, *, timeout=5.0):
            return next(probe_returns)

        # _wait_for_weaviate_ready calls _is_weaviate_reachable internally —
        # patch _wait_for_weaviate_ready directly to simulate the restart->ready path.
        with mock.patch.object(project_init, "_is_weaviate_reachable",
                               side_effect=lambda url, **kw: False), \
             mock.patch.object(project_init, "_attempt_container_restart", return_value=True), \
             mock.patch.object(project_init, "_wait_for_weaviate_ready", return_value=True), \
             mock.patch.object(project_init, "_fetch_schema", return_value={"class": "x"}):
            result = project_init.bootstrap_collections(
                "VideoFrames", project_folder=self.proj,
            )
        self.assertTrue(result["restart_attempted"])
        self.assertTrue(result["restart_succeeded"])
        self.assertTrue(result["weaviate_reachable"])
        self.assertFalse(result["deferred"])


# ---------------------------------------------------------------------------
# CLI tests
# ---------------------------------------------------------------------------


class BundleCliTests(unittest.TestCase):
    """Subprocess test of `python -m vco_lib.project_init install-bundle`."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vct-bundle-cli-"))
        self.orch = self.tmp / "orchestrator"
        self.proj = self.tmp / "project"
        self.orch.mkdir()
        self.proj.mkdir()
        _make_fake_orchestrator(self.orch)

    def tearDown(self):
        import shutil
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def test_install_bundle_json_output(self):
        result = subprocess.run(
            [sys.executable, "-m", "vco_lib.project_init",
             "install-bundle",
             "--folder", str(self.proj),
             "--orchestrator-root", str(self.orch),
             "--json"],
            capture_output=True, text=True,
            cwd=str(REPO_ROOT),
            timeout=30,
            env=child_env(),
        )
        self.assertEqual(result.returncode, 0,
                         msg=f"stderr={result.stderr}\nstdout={result.stdout}")
        payload = json.loads(result.stdout)
        self.assertIn("actions", payload)
        self.assertIn("manifest_written", payload)
        self.assertTrue(payload["manifest_written"])

    def test_dry_run_via_cli(self):
        result = subprocess.run(
            [sys.executable, "-m", "vco_lib.project_init",
             "install-bundle",
             "--folder", str(self.proj),
             "--orchestrator-root", str(self.orch),
             "--dry-run", "--json"],
            capture_output=True, text=True,
            cwd=str(REPO_ROOT),
            timeout=30,
            env=child_env(),
        )
        self.assertEqual(result.returncode, 0)
        payload = json.loads(result.stdout)
        self.assertTrue(payload["dry_run"])
        self.assertFalse(payload["manifest_written"])
        # No files actually written.
        self.assertFalse((self.proj / ".claude" / "hooks").exists())

    def test_folder_must_match_project_folder_when_both_given(self):
        result = subprocess.run(
            [sys.executable, "-m", "vco_lib.project_init",
             "install-bundle",
             "--folder", str(self.proj),
             "--project-folder", str(self.tmp / "different"),
             "--orchestrator-root", str(self.orch),
             "--json"],
            capture_output=True, text=True,
            cwd=str(REPO_ROOT),
            timeout=10,
            env=child_env(),
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("must refer to the same path", result.stderr)


class BootstrapCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vct-boot-cli-"))
        self.proj = self.tmp / "project"
        self.proj.mkdir()

    def tearDown(self):
        import shutil
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def test_bootstrap_dry_run_against_unreachable(self):
        # Use an obviously-unreachable port so we don't need Weaviate.
        # Dry-run should NOT defer.
        result = subprocess.run(
            [sys.executable, "-m", "vco_lib.project_init",
             "bootstrap-collections",
             "--name", "VideoFrames",
             "--weaviate-url", "http://127.0.0.1:1",  # unreachable
             "--dry-run",
             "--project-folder", str(self.proj),
             "--json"],
            capture_output=True, text=True,
            cwd=str(REPO_ROOT),
            timeout=10,
            env=child_env(),
        )
        # Dry-run is exit 0 even when unreachable.
        self.assertEqual(result.returncode, 0,
                         msg=f"stderr={result.stderr}\nstdout={result.stdout}")
        payload = json.loads(result.stdout)
        self.assertTrue(payload["dry_run"])
        self.assertFalse(payload["weaviate_reachable"])
        # In dry-run we don't restart or defer.
        self.assertFalse(payload["restart_attempted"])
        self.assertFalse(payload["deferred"])


class MigrateRequiredDeferralTests(unittest.TestCase):
    """PR 5 (2026-05-01): `_emit_migrate_required_deferral` writes a
    `schema_migration_required` deferral entry when a pre-update
    `migrate-collections --dry-run` reveals copy/rebuild actions. The
    Rust update_project_v2 wraps this CLI so destructive Weaviate
    migrations require explicit user consent (preserves data).
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vct-migrate-required-"))
        self.proj = self.tmp / "project"
        self.proj.mkdir()
        # `_cmd_migrate_collections` name-scopes by WRITING KG_COLLECTION /
        # DEVELOPMENT_COLLECTION / DIAGRAMS_COLLECTION into os.environ from
        # `--name` (documented side effect). The CLI tests below invoke it
        # with name="Foo" / "VideoFrames", so without this backup/restore the
        # process-global KG_COLLECTION would leak into later-collected tests
        # (e.g. test_stage1_projectinit_v0273.py reads it via
        # _live_kg_collection_binding() and mis-excludes a legacy candidate).
        self._env_backup = {
            k: os.environ.get(k)
            for k in ("KG_COLLECTION", "DEVELOPMENT_COLLECTION",
                      "DIAGRAMS_COLLECTION")
        }

    def tearDown(self):
        import shutil
        shutil.rmtree(str(self.tmp), ignore_errors=True)
        for k, v in self._env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_emit_migrate_required_deferral_rebuild_only_contract_v0270(self):
        # v0.2.70: the gate (`_cmd_migrate_collections`) now filters the plan
        # to `action == "rebuild"` BEFORE calling this emitter — additive
        # `copy` is lossless and auto-applied, never deferred. The emitter is
        # therefore only ever invoked with lossy rebuild entries and renders
        # every entry as **rebuild** (with the --force-rebuild escape). This
        # test pins the new contract by passing the rebuild action the gate
        # would forward.
        plan = [{"collection": "VideoFrames_KnowledgeGraph", "action": "rebuild"}]
        project_init._emit_migrate_required_deferral(
            self.proj,
            project_name="VideoFrames",
            weaviate_url="http://localhost:8081",
            plan_entries=plan,
        )
        deferral_path = self.proj / ".claude" / "context" / "UPDATE_DEFERRED.md"
        self.assertTrue(deferral_path.exists())
        body = deferral_path.read_text(encoding="utf-8")
        self.assertIn("schema_migration_required", body)
        self.assertIn("VideoFrames_KnowledgeGraph", body)
        self.assertIn("rebuild", body)
        self.assertIn("migrate-collections", body)
        # The lossy-rebuild deferral surfaces the --force-rebuild escape.
        self.assertIn("--force-rebuild", body)
        # v0.2.70 lockstep string fix: the false "copy drops the collection
        # mid-swap" claim must be gone, replaced by the rebuild re-embeds
        # framing.
        self.assertNotIn("drops the collection mid-swap", body)
        self.assertIn("re-embeds every object via the local model server", body)

    def test_emit_migrate_required_deferral_rebuild_action(self):
        plan = [{"collection": "ArcAgi_KnowledgeGraph", "action": "rebuild"}]
        project_init._emit_migrate_required_deferral(
            self.proj,
            project_name="ArcAgi",
            weaviate_url="http://localhost:8081",
            plan_entries=plan,
        )
        body = (self.proj / ".claude" / "context" / "UPDATE_DEFERRED.md") \
            .read_text(encoding="utf-8")
        self.assertIn("schema_migration_required", body)
        self.assertIn("ArcAgi_KnowledgeGraph", body)
        self.assertIn("rebuild", body)
        # Rebuild plan ALSO surfaces the --force-rebuild escape hatch.
        self.assertIn("--force-rebuild", body)

    def test_emit_migrate_required_deferral_empty_plan_noop(self):
        # No destructive actions → no deferral file written.
        project_init._emit_migrate_required_deferral(
            self.proj,
            project_name="Whatever",
            weaviate_url="http://localhost:8081",
            plan_entries=[],
        )
        deferral_path = self.proj / ".claude" / "context" / "UPDATE_DEFERRED.md"
        self.assertFalse(deferral_path.exists(),
                         "empty plan_entries must NOT write a deferral")

    def test_migrate_cli_no_deferral_on_copy_drift_v0270(self):
        """v0.2.70: end-to-end CLI: migrate-collections --dry-run with
        --project-folder AND a fake-Weaviate response that classifies a
        collection as needing additive `copy` MUST NOT emit a
        `schema_migration_required` deferral — additive copy is lossless and
        is auto-applied (the launcher's WET follow-up does the apply). The
        clean-additive dry-run also falls into the stale-clear else branch.

        Stubs the migrate dispatcher (we don't have a live Weaviate); verifies
        the CLI integration does NOT write a deferral and clears any stale one.

        v0.2.18: uses argparse.Namespace (not Mock) because the new
        `--all-projects` flag is read via `getattr(args, "all_projects",
        False)` and a Mock() auto-creates that attribute as a truthy
        sub-mock, which would skip the per-project dispatch. Namespace
        with explicit False mirrors what argparse produces.
        """
        with mock.patch.object(project_init, "migrate_collections") as mc:
            mc.return_value = {
                "plan": [
                    {"collection": "VideoFrames_KnowledgeGraph",
                     "action": "copy",
                     "objects_copied": 0,
                     "elapsed_ms": 0},
                ],
                "dry_run": True,
                "errors": [],
            }
            ns = argparse.Namespace(
                name="VideoFrames",
                dry_run=True,
                force_rebuild=False,
                weaviate_url="http://localhost:8081",
                project_folder=str(self.proj),
                json=False,
                # v0.2.18 additions — explicit False so they don't
                # short-circuit the per-project KG/Dev path.
                all_projects=False,
                # Disable the v0.2.18 helper for THIS test because it
                # would try to walk live collections via the real
                # `enumerate_kg_collections` (no easy stub); the test's
                # focus is the deferral write, not the helper.
                include_code=False,
            )
            rc = project_init._cmd_migrate_collections(ns)
            self.assertEqual(rc, 0)
        deferral_path = self.proj / ".claude" / "context" / "UPDATE_DEFERRED.md"
        self.assertFalse(
            deferral_path.exists(),
            "additive copy drift must NOT emit a schema_migration_required "
            "deferral (it is lossless and auto-applied)",
        )

    def test_migrate_cli_no_deferral_on_noop_plan(self):
        """A plan composed of only `noop` / `create` / `patch_props` actions
        is non-destructive — no deferral entry.
        """
        with mock.patch.object(project_init, "migrate_collections") as mc:
            mc.return_value = {
                "plan": [
                    {"collection": "Foo_KnowledgeGraph",
                     "action": "noop", "objects_copied": 0, "elapsed_ms": 0},
                    {"collection": "Foo_Development",
                     "action": "patch_props", "objects_copied": 0, "elapsed_ms": 0},
                ],
                "dry_run": True,
                "errors": [],
            }
            ns = argparse.Namespace(
                name="Foo",
                dry_run=True,
                force_rebuild=False,
                weaviate_url="http://localhost:8081",
                project_folder=str(self.proj),
                json=False,
                # v0.2.18 additions — see sibling test rationale.
                all_projects=False,
                include_code=False,
            )
            rc = project_init._cmd_migrate_collections(ns)
            self.assertEqual(rc, 0)
        deferral_path = self.proj / ".claude" / "context" / "UPDATE_DEFERRED.md"
        self.assertFalse(deferral_path.exists(),
                         "non-destructive plan must NOT emit a deferral")


if __name__ == "__main__":
    unittest.main()
