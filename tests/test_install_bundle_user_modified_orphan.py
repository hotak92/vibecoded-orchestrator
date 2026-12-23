"""v0.2.24 §A0 audit (2026-05-22): tests for `install-bundle --update`
when the orchestrator stops shipping a file the user has modified.

Three audit cases per the design doc:

1. User-modified file DELETED upstream → backed up, then removed (owner
   ruling 2026-12-22; v0.2.24 preserved it + emitted
   `bundle_user_modified_deletion_preserved`, v0.2.83 B-F5 kept it on disk).
2. Template references now-deleted file → no fix needed; just doesn't
   appear in `ops`. We verify by inspection (a no-op test).
3. User-added file conflicts with new-shipped path → existing
   `_file_action` flow already emits `bundle_user_modified_preserved`.
   We re-verify the contract holds for the orphan-detection commit.

All tests run fully offline — no Weaviate, no network, no subprocess
fan-out — by stubbing the bundle enumeration via the fake-orchestrator
fixture inherited from `test_install_bundle.py::_make_fake_orchestrator`.
"""

from __future__ import annotations

import json
import platform
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# v0.2.83 PLAN-v0283 WP-B2: install the WP-B1 deferral_emit fake BEFORE
# importing project_init so the function-level `from vco_lib import
# deferral_emit` in the migrated emit paths resolves (the real module lands in
# a parallel worktree). Degrades to a no-op once the real module exists.
from tests._v0283_deferral_emit_fake import install_fake_deferral_emit  # noqa: E402

install_fake_deferral_emit()

from vco_lib import project_init  # noqa: E402
from vco_lib.deferral_report import DeferralReport  # noqa: E402

# Reuse the fake-orchestrator helper from the existing bundle test
# suite. Keeps the fixture single-source-of-truth — if it changes,
# orphan tests pick up the change automatically.
from tests.test_install_bundle import _make_fake_orchestrator  # noqa: E402


# ---------------------------------------------------------------------------
# Audit case #1: user-modified file DELETED upstream
# ---------------------------------------------------------------------------


class OrphanDetectionTests(unittest.TestCase):
    """Verify the v0.2.24 §A0 orphan-detection contract:
    - Files in prior manifest that are NOT in the new ops AND match
      the prior shipped hash → SAFE-DELETE on disk + drop from manifest.
    - Files in prior manifest that are NOT in the new ops AND DIFFER
      from the prior shipped hash → BACKED UP, then removed (owner ruling
      2026-12-22); a failed backup keeps the file and warns.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vct-bundle-orphan-"))
        self.orch = self.tmp / "orchestrator"
        self.proj = self.tmp / "project"
        self.orch.mkdir()
        self.proj.mkdir()
        _make_fake_orchestrator(self.orch)

        # First install — produces a manifest with the full shipped set.
        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=False,
        )
        self.assertEqual(result["errors"], [], f"first install failed: {result}")

    def tearDown(self):
        import shutil
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def _foo_hook_path(self) -> Path:
        ext = "ps1" if platform.system() == "Windows" else "sh"
        return self.proj / ".claude" / "hooks" / f"foo.{ext}"

    def _foo_hook_template(self) -> Path:
        ext = "ps1" if platform.system() == "Windows" else "sh"
        return self.orch / "templates" / "hooks" / f"foo.{ext}"

    def _delete_foo_from_orchestrator(self) -> None:
        """Simulate "upstream removed this file": delete both .sh and
        .ps1 variants so `_enumerate_bundle_files` skips them on the
        next pass."""
        for ext in ("sh", "ps1"):
            tmpl = self.orch / "templates" / "hooks" / f"foo.{ext}"
            if tmpl.exists():
                tmpl.unlink()

    def test_orphan_user_untouched_is_safe_deleted(self):
        """When the orchestrator stops shipping `foo.sh` AND the user
        never edited their installed copy (hash matches prior shipped),
        the orphan-detection logic should SAFE-DELETE the file from
        disk. No deferral — the file was pure VCO content and is
        unambiguously safe to remove."""
        installed = self._foo_hook_path()
        self.assertTrue(installed.exists(), "first install should have written foo")
        # User did NOT modify. Hash on disk = prior shipped hash.

        # Upstream removes foo.sh / foo.ps1.
        self._delete_foo_from_orchestrator()

        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=True,
        )
        ext = "ps1" if platform.system() == "Windows" else "sh"
        rel = (Path(".claude") / "hooks" / f"foo.{ext}").as_posix()

        # Action recorded as orphan-deleted.
        self.assertIn(rel, result["actions"]["orphan-deleted"],
                      f"expected {rel} in orphan-deleted: {result['actions']}")
        # File is gone from disk.
        self.assertFalse(installed.exists(), "foo should have been deleted")
        # Manifest no longer carries the entry.
        manifest = json.loads(
            (self.proj / ".claude" / ".vco-manifest.json").read_text(encoding="utf-8")
        )
        self.assertNotIn(rel, manifest["files"],
                         "manifest should drop the orphan entry")
        # No deferral entry — safe delete is silent.
        report = DeferralReport.read(self.proj)
        self.assertFalse(report.has_condition("bundle_user_modified_deletion_preserved"))
        # An unchanged copy is VCO's bytes: removed WITHOUT a backup.
        self.assertEqual(self._backups(), [])
        self.assertNotIn("edited_orphans_removed", result)

    def _backups(self) -> list:
        root = self.proj / ".claude" / "backups" / "bundle-adoptions"
        return [p for p in root.rglob("*") if p.is_file()] if root.is_dir() else []

    def test_orphan_user_modified_is_backed_up_and_removed(self):
        """Owner ruling 2026-12-22 (replaces v0.2.83 B-F5's keep-on-disk):
        when the orchestrator stops shipping `foo.sh` AND the user edited
        their installed copy, the copy is BACKED UP under
        `.claude/backups/bundle-adoptions/<ts>/` and then REMOVED — a VCO
        file VCO retired leaves the project. Reported under `orphan-deleted`
        and in the `bundle_leftover_removed` row with its backup path; no
        `bundle_user_modified_deletion_preserved` deferral."""
        installed = self._foo_hook_path()
        installed.write_text("# USER CUSTOM CONTENT\n", encoding="utf-8")
        self._delete_foo_from_orchestrator()

        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=True,
        )
        ext = "ps1" if platform.system() == "Windows" else "sh"
        rel = (Path(".claude") / "hooks" / f"foo.{ext}").as_posix()

        self.assertIn(rel, result["actions"]["orphan-deleted"], result["actions"])
        self.assertNotIn(rel, result["actions"]["orphan-retired"])
        self.assertNotIn(rel, result["actions"]["orphan-preserved"])
        self.assertFalse(installed.exists(), "an edited retired VCO file must leave")
        backups = self._backups()
        self.assertEqual([b.name for b in backups], [f"foo.{ext}"])
        self.assertEqual(backups[0].read_text(encoding="utf-8"),
                         "# USER CUSTOM CONTENT\n", "backup = the edited bytes")
        manifest = json.loads(
            (self.proj / ".claude" / ".vco-manifest.json").read_text(encoding="utf-8")
        )
        self.assertNotIn(rel, manifest["files"])
        self.assertEqual(result["edited_orphans_removed"], [f".claude/hooks/foo.{ext}"])
        self.assertTrue(any("you had edited" in n for n in result.get("notes", [])))
        report = DeferralReport.read(self.proj)
        self.assertFalse(report.has_condition("bundle_user_modified_deletion_preserved"))
        row = next(e for e in report.entries if e.condition_id == "bundle_leftover_removed")
        self.assertIn(f".claude/hooks/foo.{ext}", row.detected)
        self.assertIn("backup: `.claude/backups/bundle-adoptions/", row.detected)

    def test_an_edited_file_that_still_ships_is_not_a_retirement(self):
        """A gateway agent the project switched off drops out of the delivery
        while its template still ships: the edited copy stays."""
        from vco_lib import bundle_leftovers as bl

        rel = ".claude/agents/lane.md"
        edited = self.proj / rel
        edited.parent.mkdir(parents=True, exist_ok=True)
        edited.write_text("my edit\n", encoding="utf-8")
        template = self.orch / "templates" / "agents" / "module-gateway" / "lane.md"
        template.parent.mkdir(parents=True, exist_ok=True)
        template.write_text("shipped\n", encoding="utf-8")

        def retire() -> bool:
            return bl.retire_edited_orphan(self.proj, rel, {"source": "x"}, bl.LeftoverOutcome(),
                                           root=self.orch, backup_ts=lambda: "ts")

        self.assertFalse(retire())
        self.assertEqual(edited.read_text(encoding="utf-8"), "my edit\n")
        template.unlink()
        self.assertTrue(retire())
        self.assertFalse(edited.exists())

    def test_orphan_user_modified_backup_failure_keeps_file_and_warns(self):
        """A failed backup never deletes: the edited copy stays, the B-F5
        rule applies to it (manifest entry retired, auto-resolution record)
        and the run warns. The next update retries through the leftover
        pass (path VCO shipped and retired)."""
        from unittest import mock

        installed = self._foo_hook_path()
        installed.write_text("# USER CUSTOM CONTENT\n", encoding="utf-8")
        self._delete_foo_from_orchestrator()

        with mock.patch.object(project_init, "_backup_bytes_for_adoption",
                               side_effect=OSError("disk full")):
            result = project_init.install_project_bundle(
                self.proj, orchestrator_root=self.orch, update_mode=True,
            )
        ext = "ps1" if platform.system() == "Windows" else "sh"
        rel = (Path(".claude") / "hooks" / f"foo.{ext}").as_posix()

        self.assertTrue(installed.exists())
        self.assertEqual(installed.read_text(encoding="utf-8"), "# USER CUSTOM CONTENT\n")
        self.assertIn(rel, result["actions"]["orphan-retired"])
        self.assertNotIn(rel, result["actions"]["orphan-deleted"])
        self.assertTrue(any(f".claude/hooks/foo.{ext}" in w and "disk full" in w
                            and "left in place" in w for w in result["warnings"]),
                        result["warnings"])
        self.assertNotIn("edited_orphans_removed", result)
        rows = [json.loads(r) for r in (self.proj / ".claude" / "logs"
                / "auto-resolutions.jsonl").read_text(encoding="utf-8").splitlines()
                if r.strip()]
        self.assertTrue(any(r["action"] == "retired_orphan_manifest_entry" for r in rows))

    def test_orphan_user_modified_dry_run_reports_without_deleting(self):
        installed = self._foo_hook_path()
        installed.write_text("# USER CUSTOM CONTENT\n", encoding="utf-8")
        self._delete_foo_from_orchestrator()

        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=True, dry_run=True,
        )
        ext = "ps1" if platform.system() == "Windows" else "sh"
        rel = (Path(".claude") / "hooks" / f"foo.{ext}").as_posix()
        self.assertIn(rel, result["actions"]["orphan-deleted"])
        self.assertEqual(result["edited_orphans_removed"], [f".claude/hooks/foo.{ext}"])
        self.assertTrue(installed.exists())
        self.assertEqual(self._backups(), [])
        self.assertFalse(DeferralReport.read(self.proj).has_condition("bundle_leftover_removed"))

    def test_orphan_whole_skill_dir_is_pruned_not_left_empty(self):
        """v0.2.92 delivery audit m1: when upstream deletes an ENTIRE skill
        (`templates/skills/architect/`), the update must not leave the empty
        `.claude/skills/architect/` directory behind. Observed live in the
        audit's scratch install (rc-native). The prune walks up while dirs
        are empty and stops at the first non-empty ancestor."""
        skill_dir = self.proj / ".claude" / "skills" / "architect"
        self.assertTrue((skill_dir / "SKILL.md").exists(),
                        "first install should have written the skill")

        # Upstream drops the whole skill directory.
        import shutil
        shutil.rmtree(str(self.orch / "templates" / "skills" / "architect"))

        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=True,
        )
        self.assertEqual(result["errors"], [])
        for rel in (
            (Path(".claude") / "skills" / "architect" / "SKILL.md").as_posix(),
            (Path(".claude") / "skills" / "architect" / "extra.txt").as_posix(),
        ):
            self.assertIn(rel, result["actions"]["orphan-deleted"], rel)
        self.assertFalse(
            skill_dir.exists(),
            "empty skill directory must be pruned with its orphaned files",
        )

    def test_orphan_prune_stops_at_non_empty_ancestors(self):
        """The prune never removes a directory that still has content —
        deleting ONE file from a multi-file directory must leave the
        directory (and every fuller ancestor) in place. rmdir-only-empty
        is the safety property; this pins it against a future
        `shutil.rmtree`-style regression."""
        # Delete only extra.txt upstream; SKILL.md keeps shipping.
        (self.orch / "templates" / "skills" / "architect" / "extra.txt").unlink()

        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=True,
        )
        rel = (Path(".claude") / "skills" / "architect" / "extra.txt").as_posix()
        self.assertIn(rel, result["actions"]["orphan-deleted"])
        skill_dir = self.proj / ".claude" / "skills" / "architect"
        self.assertTrue(
            (skill_dir / "SKILL.md").exists(),
            "still-shipped file must survive",
        )
        self.assertTrue(skill_dir.is_dir(), "non-empty directory must stay")
        # And a user file in the directory blocks the prune of that dir.
        (self.orch / "templates" / "skills" / "architect" / "SKILL.md").unlink()
        keep = self.proj / ".claude" / "skills" / "architect" / "user-notes.md"
        keep.write_text("# user content\n", encoding="utf-8")
        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=True,
        )
        rel2 = (Path(".claude") / "skills" / "architect" / "SKILL.md").as_posix()
        self.assertIn(rel2, result["actions"]["orphan-deleted"])
        self.assertTrue(
            keep.exists() and skill_dir.is_dir(),
            "a directory holding a user file must never be pruned",
        )

    def test_orphan_missing_on_disk_is_silently_dropped(self):
        """If the prior manifest mentions a file the user already
        deleted from disk (e.g. via a manual `rm` between installs),
        the orphan logic should silently drop the manifest entry — NO
        action, NO deferral, NO error."""
        installed = self._foo_hook_path()
        # User pre-deletes the file.
        installed.unlink()

        # Upstream also stops shipping it.
        self._delete_foo_from_orchestrator()

        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=True,
        )
        ext = "ps1" if platform.system() == "Windows" else "sh"
        rel = (Path(".claude") / "hooks" / f"foo.{ext}").as_posix()

        # NOT in orphan-deleted (we don't take credit for what the user
        # already did) and NOT in orphan-preserved (it wasn't on disk).
        self.assertNotIn(rel, result["actions"]["orphan-deleted"])
        self.assertNotIn(rel, result["actions"]["orphan-preserved"])
        # Manifest no longer carries the entry.
        manifest = json.loads(
            (self.proj / ".claude" / ".vco-manifest.json").read_text(encoding="utf-8")
        )
        self.assertNotIn(rel, manifest["files"])
        # No deferral.
        report = DeferralReport.read(self.proj)
        self.assertFalse(report.has_condition("bundle_user_modified_deletion_preserved"))

    def test_orphan_removal_is_one_shot_and_never_deferred(self):
        """The edited-orphan removal (owner ruling 2026-12-22) is one-shot and
        never produces a deletion-preserved deferral: the first update removes
        the file (backed up) and clears a legacy stale deletion-preserved
        entry; a second update has nothing to re-detect."""
        installed = self._foo_hook_path()
        installed.write_text("# USER CUSTOM\n", encoding="utf-8")
        self._delete_foo_from_orchestrator()

        _seed = DeferralReport.read(self.proj)
        from vco_lib.deferral_report import DeferralEntry
        _seed.add_entry(DeferralEntry(
            condition_id="bundle_user_modified_deletion_preserved",
            title="legacy stale entry",
            detected="pre-.83 entry",
            why_deferred="pre-.83",
            command_to_apply="noop",
            severity="info",
        ))
        _seed.write(self.proj)

        project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=True,
        )
        self.assertFalse(
            DeferralReport.read(self.proj)
            .has_condition("bundle_user_modified_deletion_preserved"),
            "the removal run must clear any pre-existing deletion-preserved "
            "deferral and emit none",
        )
        self.assertFalse(installed.exists())
        self.assertEqual(len(self._backups()), 1)

        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=True,
        )
        self.assertFalse(
            DeferralReport.read(self.proj)
            .has_condition("bundle_user_modified_deletion_preserved"),
        )
        self.assertNotIn("edited_orphans_removed", result)
        self.assertEqual(len(self._backups()), 1)


# ---------------------------------------------------------------------------
# Audit case #2: template references now-deleted file (verified by spec)
# ---------------------------------------------------------------------------


class TemplateReferencingDeletedFileTests(unittest.TestCase):
    """v0.2.24 §A0 audit case #2: template references a now-deleted file.

    The orchestrator's bundle enumeration walks `templates/` directly
    via `_enumerate_bundle_files` — there's no separate "template
    manifest" that could go stale. When upstream deletes a template
    file, it simply doesn't appear in the next `ops` list. The
    `_install_bundle_files` function never sees it; nothing to error
    on.

    This test verifies the by-design behavior holds (it would catch a
    regression where someone added a side index of expected templates
    and forgot to keep it in sync).
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vct-bundle-tmpl-"))
        self.orch = self.tmp / "orchestrator"
        self.proj = self.tmp / "project"
        self.orch.mkdir()
        self.proj.mkdir()
        _make_fake_orchestrator(self.orch)

    def tearDown(self):
        import shutil
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def test_deletion_of_template_file_does_not_error(self):
        """Delete an entire template subtree (skills/architect/) and
        verify install-bundle still succeeds with errors=[]."""
        # First install pulls everything including skills/architect.
        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=False,
        )
        self.assertEqual(result["errors"], [])

        # Now upstream "deletes" the entire skills/architect tree.
        import shutil
        shutil.rmtree(self.orch / "templates" / "skills" / "architect")

        # Second install: no error.
        result2 = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=True,
        )
        self.assertEqual(result2["errors"], [],
                         f"upstream deletion shouldn't error: {result2}")
        # The deleted templates' installed counterparts become orphans
        # (and since the user never modified them, they get SAFE-DELETED).
        # Verify by checking they're no longer on disk.
        self.assertFalse(
            (self.proj / ".claude" / "skills" / "architect" / "SKILL.md").exists(),
            "untouched orphan should be removed",
        )


# ---------------------------------------------------------------------------
# Audit case #3: user-added file conflicts with new-shipped path
# ---------------------------------------------------------------------------


class UserAddedFileConflictsWithNewShippedPathTests(unittest.TestCase):
    """v0.2.24 §A0 audit case #3: user-added file conflicts with a
    path the new shipped manifest wants to install.

    Two sub-cases:
    (a) update_mode (re-install): the user's pre-existing file has no
        prior manifest entry, so `_file_action` returns `preserve` and
        emits `bundle_user_modified_preserved`.
    (b) first-install mode: the user's pre-existing file goes through
        `skip-existing` and emits `bundle_skipped_existing_files`.

    Both paths already existed before A0; the orphan-detection commit
    must not regress them.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vct-bundle-conflict-"))
        self.orch = self.tmp / "orchestrator"
        self.proj = self.tmp / "project"
        self.orch.mkdir()
        self.proj.mkdir()
        _make_fake_orchestrator(self.orch)

    def tearDown(self):
        import shutil
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def test_first_install_user_pre_existing_file_goes_to_skip_existing(self):
        """User has a pre-existing `.claude/scripts/notify.py` with
        their own content before VCO ever installs. First-install
        must NOT overwrite — emits `bundle_skipped_existing_files`."""
        target = self.proj / ".claude" / "scripts" / "notify.py"
        target.parent.mkdir(parents=True)
        target.write_text("# PRE-EXISTING USER\n", encoding="utf-8")

        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=False,
        )
        rel = (Path(".claude") / "scripts" / "notify.py").as_posix()
        self.assertIn(rel, result["actions"]["skip-existing"],
                      f"expected skip-existing: {result['actions']}")
        # User content untouched.
        self.assertEqual(target.read_text(encoding="utf-8"), "# PRE-EXISTING USER\n")
        # Deferral entry emitted.
        report = DeferralReport.read(self.proj)
        self.assertTrue(
            report.has_condition("bundle_skipped_existing_files"),
            f"missing deferral; entries: {[e.condition_id for e in report.entries]}",
        )

    def test_update_mode_user_pre_existing_file_without_manifest_entry_adopted(self):
        """v0.2.84 PLAN-v0284 D7 (P5/R2): a manifest-LESS file at a shipped
        destination (`.claude/scripts/`) whose bytes match no history is now
        ADOPTED (refreshed to shipped bytes + timestamped backup + one-time
        notice), NOT frozen-forever `preserve`. This is the EXACT P5 incident
        shape (pre-manifest / pre-history-rewrite stale files). (Was
        `test_update_mode_user_pre_existing_file_without_manifest_entry_preserved`.)

        We still guard the orphan-detection invariant: a re-shipped file goes
        through the per-op loop (adopt), NOT the orphan loop.
        """
        # First install with the fake orchestrator's set.
        project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=False,
        )
        # User pre-creates a file that the orchestrator's NEW bundle
        # adds. Simulate "new shipping" by writing a brand-new
        # orchestrator-side template file with the same target path
        # that the user already has.
        new_target = self.proj / ".claude" / "scripts" / "fresh_helper.py"
        new_target.write_text("# USER OWNS THIS\n", encoding="utf-8")
        # Orchestrator now ships it too:
        (self.orch / "templates" / "scripts" / "fresh_helper.py").write_text(
            "# orchestrator version\n", encoding="utf-8",
        )

        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=True,
        )
        rel = (Path(".claude") / "scripts" / "fresh_helper.py").as_posix()
        # No prior manifest entry + no history match → adopt (P5).
        self.assertIn(rel, result["actions"]["adopt"],
                      f"expected adopt for manifest-less shipped file: {result['actions']}")
        # Shipped bytes on disk; user's prior bytes captured in the backup.
        self.assertEqual(new_target.read_text(encoding="utf-8"), "# orchestrator version\n")
        backup = self.proj / result["adopt_backup_dir"] / ".claude" / "scripts" / "fresh_helper.py"
        self.assertTrue(backup.exists())
        self.assertEqual(backup.read_text(encoding="utf-8"), "# USER OWNS THIS\n")
        # NO eternal deferral.
        report = DeferralReport.read(self.proj)
        self.assertFalse(report.has_condition("bundle_user_modified_preserved"))


# ---------------------------------------------------------------------------
# v0.2.81: knowledge-retirement branch (curated nodes go root-only)
# ---------------------------------------------------------------------------


class KnowledgeRetirementTests(unittest.TestCase):
    """v0.2.81 data-safety branch: on a NON-root project's first post-.81
    update, prior curated `knowledge/**` manifest entries that are no longer
    shipped must NOT be orphan-deleted (mass-delete) NOR orphan-preserved
    (113-file deferral). They go into `knowledge-retired`: file left on disk
    UNTOUCHED, manifest entry pruned, NO deferral. Root targets are exempt —
    a curated node genuinely removed from templates/knowledge/ still
    orphan-processes normally at the root."""

    def _make_orch_with_knowledge(self, root: Path) -> None:
        _make_fake_orchestrator(root)
        kg = root / "templates" / "knowledge"
        kg.mkdir(parents=True, exist_ok=True)
        (kg / "TAG_HIERARCHY.md").write_text("# tags\nv1\n", encoding="utf-8")
        concepts = kg / "concepts"
        concepts.mkdir(exist_ok=True)
        (concepts / "alpha.md").write_text("# Alpha\nshipped-v1\n", encoding="utf-8")
        (concepts / "beta.md").write_text("# Beta\nshipped-v1\n", encoding="utf-8")

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vct-bundle-kgretire-"))
        self.orch = self.tmp / "orchestrator"
        self.orch.mkdir()
        self._make_orch_with_knowledge(self.orch)

    def tearDown(self):
        import shutil
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def _seed_pre81_nonroot_project(self, proj: Path) -> tuple[str, str]:
        """Simulate a project installed BEFORE v0.2.81: curated knowledge
        files on disk + recorded in the manifest. Returns the two curated
        rels (hash-matching, user-modified)."""
        # Install as if this WERE the root once to lay down curated nodes +
        # a manifest that lists them, then re-target as non-root on update.
        # Simplest deterministic path: force the enumerator to include
        # curated by installing with folder == orch (root) into a temp, then
        # copy the resulting knowledge/ + manifest into the non-root project.
        root_stage = self.tmp / "root_stage"
        root_stage.mkdir()
        self._make_orch_with_knowledge(root_stage)  # its own templates
        project_init.install_project_bundle(
            root_stage, orchestrator_root=root_stage, update_mode=False,
        )
        import shutil
        # Copy knowledge/ + the manifest into the non-root project.
        shutil.copytree(root_stage / "knowledge", proj / "knowledge")
        (proj / ".claude").mkdir(parents=True, exist_ok=True)
        shutil.copy2(
            root_stage / ".claude" / ".vco-manifest.json",
            proj / ".claude" / ".vco-manifest.json",
        )
        return "knowledge/concepts/alpha.md", "knowledge/concepts/beta.md"

    def test_retirement_act_leaves_disk_prunes_manifest_no_deferral(self):
        """The ACT case of the destructive-gate: a curated node whose hash
        still matches the shipped baseline (would be orphan-DELETED) and a
        user-modified one (would be orphan-PRESERVED + deferred) BOTH stay on
        disk, land in `knowledge-retired`, are pruned from the manifest, and
        emit NO deletion deferral."""
        proj = self.tmp / "nonroot_project"
        proj.mkdir()
        rel_untouched, rel_modified = self._seed_pre81_nonroot_project(proj)

        # User modifies one of the two curated copies.
        modified_disk = proj / Path(rel_modified)
        modified_disk.write_text("# Beta\nUSER EDIT\n", encoding="utf-8")
        untouched_disk = proj / Path(rel_untouched)
        untouched_before = untouched_disk.read_text(encoding="utf-8")

        result = project_init.install_project_bundle(
            proj, orchestrator_root=self.orch, update_mode=True,
        )

        # Both curated rels retired.
        self.assertIn(rel_untouched, result["actions"]["knowledge-retired"])
        self.assertIn(rel_modified, result["actions"]["knowledge-retired"])
        # NEITHER in orphan buckets.
        self.assertNotIn(rel_untouched, result["actions"]["orphan-deleted"])
        self.assertNotIn(rel_untouched, result["actions"]["orphan-preserved"])
        self.assertNotIn(rel_modified, result["actions"]["orphan-deleted"])
        self.assertNotIn(rel_modified, result["actions"]["orphan-preserved"])
        # BOTH files still on disk, bytes untouched (leave-alone).
        self.assertTrue(untouched_disk.exists())
        self.assertEqual(untouched_disk.read_text(encoding="utf-8"), untouched_before)
        self.assertTrue(modified_disk.exists())
        self.assertEqual(modified_disk.read_text(encoding="utf-8"), "# Beta\nUSER EDIT\n")
        # Manifest pruned of both.
        manifest = json.loads(
            (proj / ".claude" / ".vco-manifest.json").read_text(encoding="utf-8")
        )
        self.assertNotIn(rel_untouched, manifest["files"])
        self.assertNotIn(rel_modified, manifest["files"])
        # NO deletion deferral for these files.
        report = DeferralReport.read(proj)
        self.assertFalse(
            report.has_condition("bundle_user_modified_deletion_preserved"),
            "retirement must NOT emit an orphan-deletion deferral",
        )

    def test_retirement_matches_windows_shaped_manifest_keys(self):
        """FINAL-REVIEW B1 (Windows-only silent mass-delete): pre-v0.2.81
        manifest keys are raw `dest_rel` = `str(Path("knowledge") / rel)`,
        so on Windows they are backslash-shaped (`knowledge\\concepts\\a.md`).
        The retirement branch must normalize the separator BEFORE its
        `startswith("knowledge/")` test — otherwise a Windows non-root
        project's first post-.81 update MISSES retirement, the curated copies
        fall into the orphan machinery, and get MASS-DELETED (+ deferrals +
        re-embed). Runs on POSIX by rewriting the manifest keys to the
        Windows form; the fix makes retirement fire before any disk logic, so
        the assertion is deterministic cross-OS."""
        proj = self.tmp / "nonroot_win_project"
        proj.mkdir()
        rel_untouched, rel_modified = self._seed_pre81_nonroot_project(proj)

        # Rewrite the manifest so the curated keys are BACKSLASH-shaped, as a
        # real Windows pre-.81 install would have recorded them. Disk paths
        # stay POSIX (this test host); only the manifest keys are Windows-form.
        manifest_path = proj / ".claude" / ".vco-manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        win_untouched = rel_untouched.replace("/", "\\")
        win_modified = rel_modified.replace("/", "\\")
        for posix_key, win_key in ((rel_untouched, win_untouched),
                                   (rel_modified, win_modified)):
            if posix_key in manifest["files"]:
                manifest["files"][win_key] = manifest["files"].pop(posix_key)
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        untouched_disk = proj / Path(rel_untouched)
        untouched_before = untouched_disk.read_text(encoding="utf-8")

        result = project_init.install_project_bundle(
            proj, orchestrator_root=self.orch, update_mode=True,
        )

        # Windows-shaped keys must land in retirement, NOT the orphan buckets.
        # v0.2.113: reported with `/`, the one spelling of a manifest key.
        self.assertIn(rel_untouched, result["actions"]["knowledge-retired"])
        self.assertIn(rel_modified, result["actions"]["knowledge-retired"])
        for key in (win_untouched, win_modified, rel_untouched, rel_modified):
            self.assertNotIn(key, result["actions"]["orphan-deleted"])
        # File NOT deleted (the mass-delete the bug would have caused).
        self.assertTrue(untouched_disk.exists())
        self.assertEqual(untouched_disk.read_text(encoding="utf-8"), untouched_before)
        # No deletion deferral.
        report = DeferralReport.read(proj)
        self.assertFalse(
            report.has_condition("bundle_user_modified_deletion_preserved"),
            "Windows-shaped retirement must NOT emit an orphan-deletion deferral",
        )

    def test_retirement_leave_alone_inverse_root_orphan_still_deletes(self):
        """The LEAVE-ALONE inverse of the exemption: at the ROOT, a curated
        node genuinely removed from templates/knowledge/ is orphan-DELETED
        normally (hash-matching) — proving the retirement branch is
        non-root-scoped, not a blanket knowledge exemption."""
        root = self.tmp / "root_target"
        root.mkdir()
        self._make_orch_with_knowledge(root)
        project_init.install_project_bundle(
            root, orchestrator_root=root, update_mode=False,
        )
        # Upstream removes concepts/beta.md from the root's own templates.
        (root / "templates" / "knowledge" / "concepts" / "beta.md").unlink()

        result = project_init.install_project_bundle(
            root, orchestrator_root=root, update_mode=True,
        )
        rel = "knowledge/concepts/beta.md"
        # Root target → NOT retired; normal orphan semantics (hash-matching
        # → safe delete).
        self.assertNotIn(rel, result["actions"]["knowledge-retired"])
        self.assertIn(rel, result["actions"]["orphan-deleted"])
        self.assertFalse((root / Path(rel)).exists())

    def test_retirement_allowlist_files_never_retired(self):
        """Allowlisted per-project files (TAG_HIERARCHY.md) are in ops for
        every target, so they're re-shipped/preserved normally and never
        land in `knowledge-retired`."""
        proj = self.tmp / "nonroot_allowlist"
        proj.mkdir()
        self._seed_pre81_nonroot_project(proj)

        result = project_init.install_project_bundle(
            proj, orchestrator_root=self.orch, update_mode=True,
        )
        rel = "knowledge/TAG_HIERARCHY.md"
        self.assertNotIn(rel, result["actions"]["knowledge-retired"])
        # It IS re-shipped (still on disk).
        self.assertTrue((proj / Path(rel)).exists())


class DisabledSideRetirementTests(unittest.TestCase):
    """v0.2.101 catalogue plan §2.3 — a retired agent/skill the launcher's
    toggle moved to ``.claude/agents.disabled/`` must not linger forever.

    The enabled-side copy is already gone (the toggle MOVED it), so the orphan
    loop's case (a) runs; the leftover pass never walks ``.disabled``. Without
    the §2.3 fix the disabled copy would survive every update. The fix retires
    it there under the ``--remove-pack`` rule: unmodified → removed; edited →
    backed up first, then removed. The disable choice does not make a VCO file
    the user's.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vct-l1-disabled-retire-"))
        self.orch = self.tmp / "orchestrator"
        self.proj = self.tmp / "project"
        self.orch.mkdir()
        self.proj.mkdir()
        _make_fake_orchestrator(self.orch)
        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=False)
        self.assertEqual(result["errors"], [], result)
        self.agent = self.proj / ".claude" / "agents" / "example-agent.md"
        self.assertTrue(self.agent.is_file())

    def tearDown(self):
        import shutil
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def _disable_agent(self) -> Path:
        """Simulate the launcher's enable/disable toggle (a file MOVE)."""
        dis = self.proj / ".claude" / "agents.disabled" / "example-agent.md"
        dis.parent.mkdir(parents=True, exist_ok=True)
        self.agent.rename(dis)
        return dis

    def _retire_from_orchestrator(self) -> None:
        (self.orch / "templates" / "agents" / "free" / "example-agent.md").unlink()

    def test_retired_disabled_agent_unmodified_is_removed_no_backup(self):
        dis = self._disable_agent()
        pre_bytes = dis.read_bytes()
        self._retire_from_orchestrator()

        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=True)

        self.assertFalse(dis.exists(), "disabled-side retired copy removed")
        dis_rel = Path(".claude/agents.disabled/example-agent.md").as_posix()
        self.assertIn(dis_rel, result["actions"]["orphan-deleted"])
        # Unmodified (hash matches manifest) → no backup of VCO's own bytes.
        backups = [b for b in (self.proj / ".claude/backups/bundle-adoptions").rglob("example-agent.md")] \
            if (self.proj / ".claude/backups/bundle-adoptions").exists() else []
        self.assertFalse(backups, backups)
        # Sanity: the bytes really were the shipped ones (premise held).
        self.assertIn(b"Example agent", pre_bytes)

    def test_retired_disabled_agent_edited_is_backed_up_then_removed(self):
        dis = self._disable_agent()
        edited = dis.read_text(encoding="utf-8") + "\n# MY DISABLED NOTES\n"
        dis.write_text(edited, encoding="utf-8")
        self._retire_from_orchestrator()

        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=True)

        self.assertFalse(dis.exists(), "edited disabled copy removed after backup")
        backups = [b for b in
                   (self.proj / ".claude/backups/bundle-adoptions").rglob("example-agent.md")]
        self.assertEqual(len(backups), 1, backups)
        self.assertEqual(backups[0].read_text(encoding="utf-8"), edited)
        self.assertIn(Path(".claude/agents.disabled/example-agent.md").as_posix(),
                      result["actions"]["orphan-deleted"])

    def test_still_shipped_disabled_agent_is_never_retired(self):
        # Leave-alone inverse: a DISABLED agent whose template still ships is
        # NOT an orphan (it is skip-disabled, the FS-disable contract) — the
        # §2.3 fix must only touch copies upstream actually retired.
        dis = self._disable_agent()
        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=True)
        self.assertTrue(dis.exists(), "a still-shipped disabled agent survives")
        self.assertNotIn(Path(".claude/agents.disabled/example-agent.md").as_posix(),
                         result["actions"]["orphan-deleted"])
        # And it was NOT resurrected on the enabled side (skip-disabled).
        self.assertFalse(self.agent.exists())


if __name__ == "__main__":
    unittest.main()
