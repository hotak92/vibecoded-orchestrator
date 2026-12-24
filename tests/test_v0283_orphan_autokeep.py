# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.83 PLAN-v0283 B-F5: orphan auto-keep + manifest-entry retirement —
narrowed by the owner ruling of 2026-12-22.

When the orchestrator stops shipping a file the user MODIFIED (upstream
deletion + hash-diverged local copy), pre-.83 emitted a
`bundle_user_modified_deletion_preserved` deferral and kept the manifest entry
forever. B-F5 replaced that with AUTO-KEEP + RETIRE. The owner ruling of
2026-12-22 ("those were retired and should have been removed") takes the
managed `.claude/` kinds out of B-F5: an edited hook/script/agent/skill is
backed up and removed (pinned in test_install_bundle_user_modified_orphan).
B-F5 still governs everything else — here a curated `knowledge/**` node at the
orchestrator root:

  * ACT: the node stays on disk (NEVER deleted, no backup), the manifest entry
    is RETIRED, it lands in `orphan-retired`, NO deferral is emitted, and an
    auto-resolutions.jsonl line is recorded.
  * ACT (managed kind): an edited retired hook is NOT kept — `orphan-deleted`.
  * LEAVE-ALONE: a file the user modified that is STILL shipped (not an orphan)
    is adopted — B-F5 does not touch that path.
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

from tests._v0283_deferral_emit_fake import (  # noqa: E402
    install_fake_deferral_emit,
    read_auto_resolutions,
)

install_fake_deferral_emit()

from vco_lib import project_init  # noqa: E402
from vco_lib.deferral_report import DeferralReport  # noqa: E402
from tests.test_install_bundle import _make_fake_orchestrator  # noqa: E402


class OrphanAutoKeepTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vct-b2-orphan-"))
        self.orch = self.tmp / "orchestrator"
        self.proj = self.tmp / "project"
        self.orch.mkdir()
        self.proj.mkdir()
        _make_fake_orchestrator(self.orch)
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

    def _delete_foo_from_orchestrator(self) -> None:
        for ext in ("sh", "ps1"):
            tmpl = self.orch / "templates" / "hooks" / f"foo.{ext}"
            if tmpl.exists():
                tmpl.unlink()

    def _rel(self) -> str:
        ext = "ps1" if platform.system() == "Windows" else "sh"
        return (Path(".claude") / "hooks" / f"foo.{ext}").as_posix()

    # -- ACT ----------------------------------------------------------------

    def test_act_edited_root_knowledge_node_kept_manifest_retired_no_deferral(self):
        """`knowledge/**` keeps its own rule: at the root an edited curated
        node VCO stopped shipping stays on disk, its manifest entry retired."""
        kdir = self.orch / "templates" / "knowledge" / "concepts"
        kdir.mkdir(parents=True)
        (kdir / "retired-node.md").write_text("# shipped\n", encoding="utf-8")
        result = project_init.install_project_bundle(
            self.orch, orchestrator_root=self.orch, update_mode=False,
        )
        self.assertEqual(result["errors"], [])
        rel = (Path("knowledge") / "concepts" / "retired-node.md").as_posix()
        node = self.orch / rel
        self.assertTrue(node.is_file(), "fixture precondition: the node shipped")
        node.write_text("# my notes\n", encoding="utf-8")
        (kdir / "retired-node.md").unlink()

        result = project_init.install_project_bundle(
            self.orch, orchestrator_root=self.orch, update_mode=True,
        )

        self.assertIn(rel, result["actions"]["orphan-retired"])
        self.assertNotIn(rel, result["actions"]["orphan-deleted"])
        self.assertEqual(node.read_text(encoding="utf-8"), "# my notes\n")
        self.assertFalse((self.orch / ".claude" / "backups").exists())
        manifest = json.loads(
            (self.orch / ".claude" / ".vco-manifest.json").read_text(encoding="utf-8")
        )
        self.assertNotIn(rel, manifest["files"])
        report = DeferralReport.read(self.orch)
        self.assertFalse(report.has_condition("bundle_user_modified_deletion_preserved"))
        rows = read_auto_resolutions(self.orch)
        self.assertTrue(
            any(
                r["condition_id"] == "bundle_user_modified_deletion_preserved"
                and r["action"] == "retired_orphan_manifest_entry"
                for r in rows
            ),
            f"expected retire auto-resolution row; got {rows}",
        )

    def test_act_edited_managed_hook_is_not_kept(self):
        installed = self._foo_hook_path()
        installed.write_text("# USER CUSTOM\n", encoding="utf-8")
        self._delete_foo_from_orchestrator()
        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=True,
        )
        self.assertIn(self._rel(), result["actions"]["orphan-deleted"])
        self.assertNotIn(self._rel(), result["actions"]["orphan-retired"])
        self.assertFalse(installed.exists())

    def test_act_clears_preexisting_stale_deletion_deferral(self):
        """A pre-.83 stale deletion-preserved entry on disk self-clears on the
        edited-orphan run (still_orphan_preserved stays False)."""
        from vco_lib.deferral_report import DeferralEntry
        seed = DeferralReport.read(self.proj)
        seed.add_entry(DeferralEntry(
            condition_id="bundle_user_modified_deletion_preserved",
            title="stale", detected="stale", why_deferred="stale",
            command_to_apply="noop", severity="info",
        ))
        seed.write(self.proj)

        installed = self._foo_hook_path()
        installed.write_text("# USER CUSTOM\n", encoding="utf-8")
        self._delete_foo_from_orchestrator()

        project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=True,
        )
        self.assertFalse(
            DeferralReport.read(self.proj)
            .has_condition("bundle_user_modified_deletion_preserved"),
            "retire run must clear the pre-existing stale deferral",
        )

    # -- LEAVE-ALONE --------------------------------------------------------

    def test_leave_alone_still_shipped_user_modified_file_adopted_not_orphaned(self):
        """A user-modified file that is STILL shipped (NOT an orphan) goes
        through the per-op loop — B-F5 (orphan auto-keep) must NOT touch it.

        v0.2.84 PLAN-v0284 D7 (P5/R2): the per-op outcome is now `adopt` (was
        `preserve`); the B-F5 invariant this test guards is UNCHANGED — the file
        is NOT orphan-retired and does NOT emit the upstream-DELETION deferral.
        """
        installed = self._foo_hook_path()
        installed.write_text("# USER EDIT\n", encoding="utf-8")
        # NOTE: we do NOT delete foo from the orchestrator — it is still shipped,
        # so it is user-modified-but-not-orphan.

        result = project_init.install_project_bundle(
            self.proj, orchestrator_root=self.orch, update_mode=True,
        )
        rel = self._rel()
        # Per-op adopt (NOT the orphan loop).
        self.assertIn(rel, result["actions"]["adopt"])
        self.assertNotIn(rel, result["actions"]["orphan-retired"])
        report = DeferralReport.read(self.proj)
        # No eternal preserve deferral (adoption retired it) and — the B-F5
        # invariant — no upstream-DELETION deferral either.
        self.assertFalse(report.has_condition("bundle_user_modified_preserved"))
        self.assertFalse(
            report.has_condition("bundle_user_modified_deletion_preserved")
        )


if __name__ == "__main__":
    unittest.main()
