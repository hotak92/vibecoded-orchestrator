# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.111 context-index lane: docs/ + documents/ + .claude/context/ in the
Development collection, the orphan / moved-into-archive cleanups, the
retired DocumentChunks class, and the KG reviewer's archive requests.

Every Weaviate collection here is an in-memory fake the shared cursor can
page; no test talks to a server (WEAVIATE_URL is the suite's sentinel).
"""
from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
import time
import types
import uuid as _uuid
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.common.pwsh import PWSH_BASE_FLAGS

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from vco_lib import dev_doc_index as ddi  # noqa: E402
from vco_lib import doc_row_reconcile as drr  # noqa: E402
from vco_lib import kg_reviewer_archive as kra  # noqa: E402
from vco_lib import legacy_document_chunks as ldc  # noqa: E402

HOOKS_DIR = REPO_ROOT / "templates" / "hooks"
ROUTE_SH = HOOKS_DIR / "_lib" / "route-touched-path.sh"
ROUTE_PS1 = HOOKS_DIR / "_lib" / "route-touched-path.ps1"
BWT_SH = HOOKS_DIR / "_lib" / "bash-write-targets.sh"
BWT_PS1 = HOOKS_DIR / "_lib" / "bash-write-targets.ps1"
_PWSH = shutil.which("pwsh")
_BASH = shutil.which("bash")


# ── in-memory collection the shared cursor can page ──────────────────────


@dataclass
class _Obj:
    uuid: str
    properties: dict


@dataclass
class _Coll:
    name: str
    rows: "dict[str, dict]" = field(default_factory=dict)
    deleted: list = field(default_factory=list)

    def __post_init__(self):
        coll = self

        class _Q:
            def fetch_objects(self, *, limit, after=None, return_properties=None, **kw):
                keys = sorted(k for k in coll.rows if after is None or k > str(after))
                return SimpleNamespace(objects=[
                    _Obj(k, {p: coll.rows[k].get(p)
                             for p in (return_properties or coll.rows[k])})
                    for k in keys[:limit]])

        class _D:
            def delete_by_id(self, uuid=None, **kw):
                uuid = kw.get("uuid", uuid)
                coll.deleted.append(uuid)
                coll.rows.pop(uuid, None)

        self.query = _Q()
        self.data = _D()

    def seed(self, n: int, **props) -> str:
        uid = f"00000000-0000-0000-0000-{n:012d}"
        self.rows[uid] = props
        return uid


def _write(root: Path, rel: str, text: str = "# t\n\nbody\n") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# ── 1. the one home: what is indexed, and its table ───────────────────────

CORPUS = {
    "docs/a.md": "doc",
    "docs/sub/b.MD": "doc",
    "docs/a.pdf": None,                      # docs/ stays Markdown-only
    "documents/paper/x.pdf": "document",
    "documents/notes.md": "document",
    "documents/sheet.xlsx": None,
    ".claude/context/plans/PLAN-1.md": "context",
    ".claude/context/reviews/r.md": "context",
    ".claude/context/archive/old.md": "context",   # name-level; archived later
    ".claude/context/UPDATE_DEFERRED.md": None,
    ".claude/context/UPDATE_DEFERRED.json": None,
    ".claude/context/CONTEXT_STATE_abc.md": None,
    ".claude/context/pre-compact-snapshot.md": None,
    ".claude/context/EMBEDDING_FAILURES.md": None,
    ".claude/context/pruned-context-summary.md": None,
    ".claude/context/templates/CLAUDE.md.reference.md": None,
    ".claude/context/audits/x.jsonl": None,
    ".claude/CONTEXT_STATE.md": None,
    ".claude/state/scratch/x.md": None,
    "knowledge/n.md": None,
    "docs-archive/a.md": None,
    "documentsX/a.md": None,
    "src/main.py": None,
}


def test_committed_table_is_rendered_from_the_one_home():
    """RED before the lane: there was no table and no home."""
    assert ddi.check(), "run `python -m vco_lib.dev_doc_index render`"
    assert b"\r" not in (REPO_ROOT / ddi.TABLE_RELPATH).read_bytes()


@pytest.mark.parametrize("rel,kind", sorted(CORPUS.items()))
def test_classify_rel(rel, kind):
    target = ddi.classify_rel(rel, env={})
    assert (target.kind if target else None) == kind


def test_dev_docs_root_override_renames_the_docs_folder():
    env = {"DEV_DOCS_ROOT": "documentation"}
    assert ddi.classify_rel("documentation/a.md", env).kind == "doc"
    assert ddi.classify_rel("docs/a.md", env) is None


def test_archived_reason_uses_the_shared_predicate_on_the_relative_path(tmp_path):
    root = tmp_path / "archive" / "proj"      # an `archive` ABOVE the project
    live = ddi.classify(root, root / "docs/a.md", env={})
    assert ddi.archived_reason(live, "# a\n") == ""
    assert ddi.archived_reason(live, "---\nstatus: superseded\n---\n# a\n")
    moved = ddi.classify(root, root / ".claude/context/plans/archive/p.md", env={})
    assert ddi.archived_reason(moved, None)


def test_indexable_listing_leaves_out_archived_and_excluded(tmp_path):
    for rel in ("docs/a.md", "docs/archive/old.md", ".claude/context/plans/p.md",
                ".claude/context/UPDATE_DEFERRED.md", "documents/d.md"):
        _write(tmp_path, rel)
    _write(tmp_path, "docs/gone.md", "---\nstatus: archived\n---\n# g\n")
    assert ddi.indexable_listing(tmp_path, env={}) == {
        "docs/a.md", ".claude/context/plans/p.md", "documents/d.md"}


def test_pdf_text_and_its_two_failures(tmp_path, monkeypatch):
    pdf = tmp_path / "documents" / "x.pdf"
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(b"%PDF-fake")

    class _Page:
        def __init__(self, text):
            self.text = text

        def extract_text(self):
            return self.text

    def _reader(pages):
        return types.SimpleNamespace(PdfReader=lambda _p: SimpleNamespace(
            is_encrypted=False, pages=[_Page(t) for t in pages]))

    monkeypatch.setitem(sys.modules, "pypdf", _reader(["one", "", "two"]))
    assert ddi.read_document_text(pdf) == "one\n\ntwo"
    monkeypatch.setitem(sys.modules, "pypdf", _reader(["", "  "]))
    with pytest.raises(ddi.DocumentTextUnavailable) as scanned:
        ddi.read_document_text(pdf)
    assert not scanned.value.broken_install
    monkeypatch.setitem(sys.modules, "pypdf", None)   # import fails
    with pytest.raises(ddi.DocumentTextUnavailable) as broken:
        ddi.read_document_text(pdf)
    assert broken.value.broken_install


def test_pypdf_is_a_declared_dependency():
    assert "pypdf>=" in (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8")


# ── 2. the edit hooks read the same rule (rule B parity) ──────────────────


def _bash_kinds(root: Path, paths, env_extra=None):
    script = [f'. "{ROUTE_SH}"', f'vco_route_init "{HOOKS_DIR}" "{root.as_posix()}" "{sys.executable}"']
    for p in paths:
        script.append(f'k="$(_vco_route_doc_kind "{(root / p).as_posix()}")"; echo "$?|$k"')
    env = {**os.environ, **(env_extra or {})}
    env.pop("DEV_DOCS_ROOT", None) if not env_extra else None
    out = subprocess.run(["bash", "-c", "\n".join(script)], capture_output=True,
                         text=True, timeout=60, env=env, check=True).stdout.splitlines()
    return [(line.split("|", 1)[1] or None) if line.startswith("0|") else None
            for line in out]


@pytest.mark.skipif(not _BASH, reason="bash required")
def test_bash_reader_matches_the_python_rule(tmp_path):
    rels = sorted(CORPUS)
    got = _bash_kinds(tmp_path, rels)
    assert dict(zip(rels, got)) == CORPUS


@pytest.mark.skipif(not _BASH, reason="bash required")
def test_bash_reader_honours_the_override(tmp_path):
    got = _bash_kinds(tmp_path, ["documentation/a.md", "docs/a.md"],
                      {"DEV_DOCS_ROOT": "documentation"})
    assert got == ["doc", None]


@pytest.mark.skipif(not _BASH, reason="bash required")
def test_bash_reader_reports_a_missing_table(tmp_path):
    hooks = tmp_path / "hooks"
    shutil.copytree(HOOKS_DIR / "_lib", hooks / "_lib")
    (hooks / "_lib" / "dev-doc-roots.txt").unlink()
    script = (f'. "{hooks}/_lib/route-touched-path.sh"\n'
              f'vco_route_init "{hooks}" "{tmp_path}" "{sys.executable}"\n'
              f'_vco_route_doc_kind "{tmp_path}/docs/a.md"; echo "rc=$?"')
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                         timeout=60, check=True).stdout
    assert "rc=2" in out


@pytest.mark.skipif(not _PWSH, reason="pwsh required")
def test_powershell_reader_matches_the_python_rule(tmp_path):
    rels = sorted(CORPUS)
    lines = [f'. "{ROUTE_PS1}"',
             f'$script:VcoRouteHooksDir = "{HOOKS_DIR}"',
             f'$script:VcoRouteProjectRoot = "{tmp_path}"']
    for rel in rels:
        lines.append(f'$k = Get-VcoRouteDocKind -Path "{tmp_path / rel}"; '
                     f'Write-Output ("[" + $k + "]")')
    env = {k: v for k, v in os.environ.items() if k != "DEV_DOCS_ROOT"}
    out = subprocess.run([_PWSH, *PWSH_BASE_FLAGS, "-Command", "\n".join(lines)],
                         capture_output=True, text=True, timeout=120, env=env)
    got = [ln.strip()[1:-1] or None for ln in out.stdout.splitlines()
           if ln.strip().startswith("[")]
    assert dict(zip(rels, got)) == CORPUS, out.stderr


@pytest.mark.skipif(not _BASH, reason="bash required")
@pytest.mark.parametrize("cmd,want", [
    ("python gen.py --out documents/a.md", True),
    ("python gen.py .claude/context/plans/p.md", True),
    ("python gen.py docs/a.md", True),
    ("python gen.py other/a.md", False),
    ("cat documents/a.md", False),
])
def test_shell_prefilters_name_every_indexed_folder(cmd, want):
    """RED before the lane: an opaque (interpreter) write naming documents/
    or .claude/context/ never reached the parser or the mtime scan."""
    out = subprocess.run(
        ["bash", "-c", f'. "{BWT_SH}"; vco_bash_write_prefilter "$1" && echo Y || echo N',
         "_", cmd], capture_output=True, text=True, timeout=30, check=True).stdout.strip()
    assert (out == "Y") == want
    if _PWSH:
        ps = subprocess.run(
            [_PWSH, *PWSH_BASE_FLAGS, "-Command",
             f'. "{BWT_PS1}"; if (Test-VcoWriteSuspicious -Command $env:VCO_T_CMD) '
             f'{{ "Y" }} else {{ "N" }}'],
            capture_output=True, text=True, timeout=120,
            env={**os.environ, "VCO_T_CMD": cmd}).stdout.strip()
        assert (ps == "Y") == want


@pytest.mark.parametrize("cmd,want", [
    ("cp a documents/x.md", True),
    ("cp a .claude/context/plans/x.md", True),
    ("cp a other/x.md", False),
])
def test_fallback_scan_mentions_every_indexed_folder(cmd, want):
    from vco_lib import bash_write_targets as bwt

    assert bwt.should_fallback_scan(cmd, []) == want
    assert set(bwt._SCAN_SUBDIRS) == {"knowledge", "docs", "documents", ".claude/context"}


def test_bundle_change_states_a_sync_for_every_indexed_folder():
    from vco_lib import bundle_kg_change as bkc

    assert bkc.is_synced_kg_path("documents/a.pdf")
    assert bkc.is_synced_kg_path(".claude/context/plans/p.md")
    # the reference copies a bundle update writes queue nothing
    assert not bkc.is_synced_kg_path(".claude/context/templates/CLAUDE.md.reference.md")


# ── 3. removed / moved / archived rows leave (the ONE orphan core) ────────


def test_dev_sweep_removes_gone_moved_and_archived_rows(tmp_path):
    """ACT. RED before the lane: no sweep walked the Development collection."""
    _write(tmp_path, "docs/live.md")
    _write(tmp_path, ".claude/context/plans/p.md")
    _write(tmp_path, "docs/archive/moved.md")
    _write(tmp_path, "docs/flagged.md", "---\nstatus: deprecated\n---\n# f\n")
    coll = _Coll("P_Development")
    live = coll.seed(1, file_path="docs/live.md")
    ctx = coll.seed(2, file_path=".claude/context/plans/p.md")
    gone = coll.seed(3, file_path="docs/deleted.md")
    moved = coll.seed(4, file_path="docs/moved.md")
    flagged = coll.seed(5, file_path="docs/flagged.md")
    outside = coll.seed(6, file_path="/srv/elsewhere/x.md")

    res = drr.sweep_development_collection(coll, tmp_path)

    assert res.outcome == "ok", res
    assert sorted(coll.deleted) == sorted([gone, moved, flagged])
    assert {live, ctx, outside} <= set(coll.rows), "live and foreign rows kept"


def test_dev_sweep_deletes_nothing_on_an_unreadable_listing(tmp_path):
    """LEAVE-ALONE: no authoritative listing, no delete."""
    _write(tmp_path, "docs/live.md")
    coll = _Coll("P_Development")
    coll.seed(1, file_path="docs/deleted.md")

    def _boom(_root):
        raise OSError("unreadable")

    res = drr.sweep_development_collection(coll, tmp_path, listing=_boom)
    assert res.outcome == "listing_unreadable" and coll.deleted == []


def test_dev_sweep_keeps_everything_when_every_path_vanished(tmp_path):
    """LEAVE-ALONE: a moved or replaced root is not a mass deletion."""
    _write(tmp_path, "docs/new.md")
    coll = _Coll("P_Development")
    coll.seed(1, file_path="docs/a.md")
    coll.seed(2, file_path="docs/b.md")
    res = drr.sweep_development_collection(coll, tmp_path)
    assert res.outcome == "all_paths_missing" and coll.deleted == []


def test_moved_into_archive_rows_are_removed(tmp_path):
    """ACT. RED before the lane: the old-path rows lingered."""
    _write(tmp_path, "knowledge/concepts/archive/foo.md")
    _write(tmp_path, "knowledge/concepts/archive/2026-12-10-bar.md")
    _write(tmp_path, "knowledge/concepts/live.md")
    coll = _Coll("P_KnowledgeGraph")
    foo = coll.seed(1, file_path="knowledge/concepts/foo.md")
    bar = coll.seed(2, file_path="knowledge/concepts/bar.md")
    live = coll.seed(3, file_path="knowledge/concepts/live.md")

    res = drr.remove_archived_move_rows(
        coll, tmp_path, ["knowledge/concepts/archive/foo.md",
                         "knowledge/concepts/archive/2026-12-10-bar.md"])
    assert sorted(coll.deleted) == sorted([foo, bar]) and live in coll.rows, res


def test_moved_into_archive_leaves_unexplained_and_present_rows(tmp_path):
    """LEAVE-ALONE: a missing file the archive does not explain keeps the
    confirmation-gated path; a same-named file still on disk is kept; on a
    shared-identity class a row needs the archived file's hash."""
    _write(tmp_path, "knowledge/concepts/archive/foo.md")
    _write(tmp_path, "knowledge/other/foo.md")         # same name, still there
    coll = _Coll("P_KnowledgeGraph")
    other = coll.seed(1, file_path="knowledge/other/foo.md")
    unexplained = coll.seed(2, file_path="knowledge/concepts/never-archived.md")
    shared_twin = coll.seed(3, file_path="knowledge/concepts/foo.md",
                            content_hash="theirs")
    coll.seed(9, file_path="knowledge/concepts/live.md")
    _write(tmp_path, "knowledge/concepts/live.md")

    drr.remove_archived_move_rows(coll, tmp_path, ["knowledge/concepts/archive/foo.md"],
                                  require_hashes={"mine"})
    assert coll.deleted == []
    assert {other, unexplained, shared_twin} <= set(coll.rows)

    drr.remove_archived_move_rows(coll, tmp_path, ["knowledge/concepts/archive/foo.md"],
                                  require_hashes={"theirs"})
    assert coll.deleted == [shared_twin]


# ── 4. the sync: doc_kind, exclusions, archive, PDF failures ──────────────


def _load_sync(project_root: Path, monkeypatch):
    for k, v in {"KG_BASE_DIR": str(project_root), "KG_COLLECTION": "T_KnowledgeGraph",
                 "DEVELOPMENT_COLLECTION": "T_Development",
                 "DUAL_EMBEDDING_ENABLED": "false", "VCT_DISABLE_HUB_RESOLVER": "1",
                 "VCT_ORCHESTRATOR_ROOT": str(REPO_ROOT)}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("DEV_DOCS_ROOT", raising=False)
    name = f"_sync_ctxidx_{_uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(
        name, REPO_ROOT / "templates" / "scripts" / "sync_knowledge_graph.py")
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, mod)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "PROJECT_ROOT", project_root)
    monkeypatch.setattr(mod, "KNOWLEDGE_ROOT", project_root / "knowledge")
    monkeypatch.setattr(mod, "DEV_COLLECTION_NAME", "T_Development")
    return mod


class _SyncColl(_Coll):
    """Adds what sync_doc needs: schema props, insert, filtered reads."""

    def __init__(self, name, props):
        super().__init__(name)
        self.inserted: list = []
        outer = self
        self.config = SimpleNamespace(get=lambda: SimpleNamespace(
            properties=[SimpleNamespace(name=p) for p in props],
            vector_config={"qwen3_embed": object()}))
        base_fetch = self.query.fetch_objects

        def fetch(*, limit=100, after=None, return_properties=None, filters=None, **kw):
            res = base_fetch(limit=limit, after=after, return_properties=return_properties)
            for o in res.objects:
                o.properties.setdefault("file_path", outer.rows.get(o.uuid, {}).get("file_path"))
                o.vector = {}
            return res

        self.query.fetch_objects = fetch

        def insert(*, properties, vector=None):
            uid = str(_uuid.uuid4())
            outer.rows[uid] = dict(properties)
            outer.inserted.append(dict(properties))
            return uid

        self.data.insert = insert


def _server(coll):
    return SimpleNamespace(
        text_vector_slot="qwen3_embed",
        client=SimpleNamespace(collections=SimpleNamespace(get=lambda _n: coll)))


@pytest.fixture
def sync_env(tmp_path, monkeypatch):
    mod = _load_sync(tmp_path, monkeypatch)
    coll = _SyncColl("T_Development", ["title", "content", "file_path", "content_hash",
                                       "chunk_num", "total_chunks", "doc_kind"])
    monkeypatch.setattr(mod, "_plan_for", lambda *a, **k: SimpleNamespace(is_single=True, chunks=[]))
    monkeypatch.setattr(mod, "_embed_node_rows", lambda server, texts, name: [
        (t, None, {"qwen3_embed": [0.1]}, []) for t in texts])
    monkeypatch.setattr(mod, "_PROP_SCHEMA_CACHE", {})
    monkeypatch.setattr(mod, "_archived_move_cleanup", lambda *a, **k: None)
    return mod, coll, _server(coll), tmp_path


def test_sync_writes_doc_kind_per_folder(sync_env):
    """RED before the lane: documents/ and .claude/context/ were never
    synced, and no row said where it came from."""
    mod, coll, server, root = sync_env
    for rel, kind in ((".claude/context/plans/p.md", "context"),
                      ("documents/d.md", "document"), ("docs/a.md", "doc")):
        out = mod.sync_doc(server, _write(root, rel))
        assert out.status == mod.OUTCOME_SYNCED, out.reason
        assert coll.inserted[-1]["doc_kind"] == kind
        assert coll.inserted[-1]["file_path"] == rel


def test_sync_skips_excluded_context_files(sync_env):
    """LEAVE-ALONE: VCO's own files in .claude/context/ are never indexed."""
    mod, coll, server, root = sync_env
    out = mod.sync_doc(server, _write(root, ".claude/context/UPDATE_DEFERRED.md"))
    assert out.status == mod.OUTCOME_EXCLUDED_SKIPPED and coll.inserted == []


def test_sync_removes_a_status_archived_doc(sync_env):
    """ACT: frontmatter status archives a doc (before: docs ignored status)."""
    mod, coll, server, root = sync_env
    coll.seed(1, file_path="docs/a.md")
    out = mod.sync_doc(server, _write(root, "docs/a.md", "---\nstatus: archived\n---\n# a\n"))
    assert out.status == mod.OUTCOME_ARCHIVED_SKIPPED and coll.rows == {}


def test_sync_pdf_failures(sync_env, monkeypatch):
    """A scanned PDF is skipped (rows removed); a missing pypdf FAILS loudly."""
    mod, coll, server, root = sync_env
    pdf = root / "documents" / "s.pdf"
    pdf.parent.mkdir(parents=True, exist_ok=True)
    pdf.write_bytes(b"%PDF")
    coll.seed(1, file_path="documents/s.pdf")
    monkeypatch.setitem(sys.modules, "pypdf", types.SimpleNamespace(
        PdfReader=lambda _p: SimpleNamespace(is_encrypted=False, pages=[])))
    out = mod.sync_doc(server, pdf)
    assert out.status == mod.OUTCOME_EXCLUDED_SKIPPED and coll.rows == {}
    monkeypatch.setitem(sys.modules, "pypdf", None)
    assert mod.sync_doc(server, pdf).status == mod.OUTCOME_FAILED


def test_prune_missing_removes_a_gone_doc(sync_env, monkeypatch):
    mod, coll, server, root = sync_env
    coll.seed(1, file_path="docs/gone.md")
    monkeypatch.setattr(mod, "_PRUNE_MISSING", True)
    out = mod.sync_doc(server, root / "docs" / "gone.md")
    assert out.status == mod.OUTCOME_EXCLUDED_SKIPPED and coll.rows == {}


# ── 5. process_documents: summary node kept, DocumentChunks retired ───────


def _pd():
    scripts = str(REPO_ROOT / "templates" / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import process_documents

    return process_documents


def test_process_documents_writes_no_collection():
    src = (REPO_ROOT / "templates" / "scripts" / "process_documents.py").read_text(
        encoding="utf-8")
    assert "collections.create" not in src and "data.insert" not in src


def test_summary_node_refresh_keeps_the_users_part(tmp_path):
    pd = _pd()
    kr = tmp_path / "knowledge"
    node = pd.create_knowledge_node("My Paper", "first", "documents/paper/p.pdf", "paper",
                                    ["Other"], 3, kr, today="2026-12-10")
    assert node == kr / "research" / "my-paper.md"
    text = node.read_text()
    assert text.startswith("---\ntitle:") and "[[relatedTo::Other]]" in text
    node.write_text(text.replace("## Notes\n", "## Notes\nmy own note\n"))
    pd.create_knowledge_node("My Paper", "second", "documents/paper/p.pdf", "paper",
                             [], 3, kr, today="2026-12-11")
    after = node.read_text()
    assert "second" in after and "first" not in after and "my own note" in after


def test_summary_node_never_overwrites_a_foreign_node(tmp_path):
    """LEAVE-ALONE: a node at that path without the markers is the user's."""
    pd = _pd()
    kr = tmp_path / "knowledge"
    own = _write(kr, "tools/guide.md", "# Guide\n\nmine\n")
    assert pd.create_knowledge_node("Guide", "s", "documents/g.md", "guide", [], 2, kr) is None
    assert own.read_text() == "# Guide\n\nmine\n"


def test_legacy_class_is_named_never_dropped():
    from vco_lib.weaviate_helpers import ProbeResult

    present = ldc.probe(Path("."), None, {}, weaviate_url="http://w:1",
                        listing=lambda: ProbeResult.present(["DocumentChunks", "X"], what="c"),
                        schema=lambda: _VCO_DC_SCHEMA)
    assert present[0].status == "problem"
    assert present[0].command == ldc.drop_command("http://w:1")
    assert present[0].command.endswith(" -X DELETE http://w:1/v1/schema/DocumentChunks")
    absent = ldc.probe(Path("."), None, {}, weaviate_url="http://w:1",
                       listing=lambda: ProbeResult.present(["X"], what="c"))
    assert absent[0].status == "ok" and not absent[0].command
    unknown = ldc.probe(Path("."), None, {}, weaviate_url="http://w:1",
                        listing=lambda: ProbeResult.unknown("down", what="c"))
    assert unknown[0].status == "unknown"
    from vco_lib import doctor

    assert doctor.PROBES["legacy_document_chunks"][1] == (doctor.SCOPE_FULL,)


# ── 6. the KG reviewer: context input + archive requests ──────────────────


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                          check=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    if not shutil.which("git"):
        pytest.skip("git required")
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@example.invalid")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / ".gitignore").write_text(".claude/\n")
    _write(tmp_path, "knowledge/concepts/old.md", "---\ntitle: Old\n---\n# Old\n")
    _write(tmp_path, "knowledge/concepts/new.md", "---\ntitle: New\n---\n# New\n")
    _write(tmp_path, "knowledge/concepts/adr.md",
           "---\ntitle: ADR\ntags: [decision]\n---\n# ADR\n")
    _write(tmp_path, "docs/old-design.md")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    return tmp_path


def test_parse_directives():
    text = ("Changed nodes: x\n"
            "ARCHIVE: docs/old-design.md | superseded by: docs/new-design.md\n"
            "- `ARCHIVE: .claude/context/plans/p.md` | superseded by: abc1234\n"
            "DELETE: knowledge/concepts/old.md | successor: knowledge/concepts/new.md\n"
            "ARCHIVE: docs/old-design.md | superseded by: dup\n"
            "ARCHIVE docs/no-colon.md\n")
    got = [(d.action, d.rel, d.because) for d in kra.parse_directives(text)]
    assert got == [("ARCHIVE", "docs/old-design.md", "docs/new-design.md"),
                   ("ARCHIVE", ".claude/context/plans/p.md", "abc1234"),
                   ("DELETE", "knowledge/concepts/old.md", "knowledge/concepts/new.md")]


def test_archive_requests_act_and_commit(repo):
    """ACT. RED before the lane: the reviewer could neither move nor ask."""
    ctx = _write(repo, ".claude/context/plans/p.md")       # untracked (ignored)
    old_t = time.time() - 60
    for p in (ctx, repo / "docs/old-design.md", repo / "knowledge/concepts/old.md"):
        os.utime(p, (old_t, old_t))
    logs: list = []
    directives = kra.parse_directives(
        "ARCHIVE: docs/old-design.md | superseded by: x\n"
        "ARCHIVE: .claude/context/plans/p.md | superseded by: y\n"
        "DELETE: knowledge/concepts/old.md | successor: knowledge/concepts/new.md\n")
    out = kra.execute(repo, directives, dirty_before={}, run_started=time.time(),
                      log=logs.append)
    assert out.refused == [], logs
    assert (repo / "docs/archive/old-design.md").is_file()
    assert (repo / ".claude/context/plans/archive/p.md").is_file()
    assert not (repo / "knowledge/concepts/old.md").exists()
    backups = list((repo / ".claude" / "backups").rglob("old.md"))
    assert backups, "a deleted node is backed up first"
    sha = kra.commit(repo, out, block=None, short="abc1234", subject="s", model="m",
                     log=logs.append)
    assert sha and _git(repo, "log", "-1", "--format=%s").startswith("kg-sync:")
    files = _git(repo, "show", "--name-status", "--format=", "HEAD")
    assert "docs/archive/old-design.md" in files and "knowledge/concepts/old.md" in files
    assert set(out.touched()) >= {"docs/old-design.md", "docs/archive/old-design.md",
                                  "knowledge/concepts/old.md"}


def test_archive_requests_leave_alone(repo):
    """LEAVE-ALONE: locked, edited during the run, user-dirty, no successor,
    outside the monitored folders, already archived."""
    _write(repo, "src/x.md")
    (repo / "docs/old-design.md").write_text("# changed by the user\n")
    old_t = time.time() - 60
    for p in ("knowledge/concepts/adr.md", "knowledge/concepts/old.md", "src/x.md"):
        os.utime(repo / p, (old_t, old_t))
    os.utime(repo / "docs/old-design.md", (old_t, old_t))
    logs: list = []
    directives = kra.parse_directives(
        "ARCHIVE: knowledge/concepts/adr.md | superseded by: x\n"
        "ARCHIVE: docs/old-design.md | superseded by: x\n"
        "DELETE: knowledge/concepts/old.md | successor: knowledge/concepts/missing.md\n"
        "ARCHIVE: src/x.md | superseded by: x\n"
        "ARCHIVE: knowledge/concepts/new.md | superseded by: x\n")
    out = kra.execute(repo, directives, dirty_before={"docs/old-design.md": "sha"},
                      run_started=time.time() - 30, log=logs.append)
    assert out.moved == [] and out.deleted == []
    reasons = dict(out.refused)
    assert "locked" in reasons["knowledge/concepts/adr.md"]
    assert "changed after the review started" in reasons["knowledge/concepts/new.md"]
    assert "successor" in reasons["knowledge/concepts/old.md"]
    assert "monitored" in reasons["src/x.md"]
    assert "uncommitted" in reasons["docs/old-design.md"]
    assert (repo / "knowledge/concepts/adr.md").is_file()


def test_prompt_lists_context_files_and_the_archive_rule(repo):
    from vco_lib import kg_reviewer_prompt as kp

    _write(repo, "src/a.py", "x = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "second")
    _write(repo, ".claude/context/plans/fresh.md")
    _write(repo, ".claude/context/UPDATE_DEFERRED.md")
    stale = _write(repo, ".claude/context/plans/stale.md")
    os.utime(stale, (1, 1))
    commit = kp.collect_commit(repo)
    paths, more = kp.context_files(repo, commit)
    assert paths == [".claude/context/plans/fresh.md"] and more == 0
    prompt = kp.build_prompt(commit, repo, context=(paths, more))
    assert "`.claude/context/plans/fresh.md`" in prompt
    assert "ARCHIVE: <project-relative path> | superseded by:" in prompt
    assert "DELETE: knowledge/<path>.md | successor: knowledge/<path>.md" in prompt
    # Round 2 (L2-M2): the prompt no longer promises a commit for every move.
    assert "committed for the user to see" not in prompt
    assert "reported to the user's session" in prompt


# ── 7. round-2 review fixes (V02111-ROUND2-OPUS-REVIEW, lane 2) ───────────

_VCO_DC_SCHEMA = {"class": "DocumentChunks", "properties": [
    {"name": n} for n in ("content", "chunk_number", "total_chunks", "token_count",
                          "source_id", "source_title", "source_path",
                          "document_type", "created_at")]}


def _ldc_probe(schema):
    from vco_lib.weaviate_helpers import ProbeResult

    return ldc.probe(Path("."), None, {}, weaviate_url="http://w:1",
                     listing=lambda: ProbeResult.present(["DocumentChunks"], what="c"),
                     schema=schema)


def test_m1_foreign_document_chunks_gets_no_destructive_command():
    """L2-M1 RED before: any class NAMED DocumentChunks got the DELETE command."""
    foreign = _ldc_probe(lambda: {"class": "DocumentChunks",
                                  "properties": [{"name": "text"}, {"name": "page"}]})
    assert foreign[0].status == "ok" and not foreign[0].command
    unreadable = _ldc_probe(lambda: (_ for _ in ()).throw(RuntimeError("HTTP 500")))
    assert unreadable[0].status == "unknown" and not unreadable[0].command
    vco = _ldc_probe(lambda: _VCO_DC_SCHEMA)
    assert vco[0].status == "problem" and "DELETE" in vco[0].command


def test_l3_drop_command_works_in_windows_powershell():
    """L2-L3 RED before: `curl -X` is Invoke-WebRequest in PowerShell 5.1."""
    assert ldc.drop_command("http://w:1", windows=True).startswith("curl.exe -X DELETE ")
    assert ldc.drop_command("http://w:1", windows=False).startswith("curl -X DELETE ")


@pytest.mark.skipif(not _PWSH, reason="pwsh required")
def test_m3_powershell_root_prefix_is_case_insensitive_on_windows(tmp_path):
    """L2-M3 RED before: an Ordinal root compare lost every doc sync when the
    path's case differed from the project root's (Windows drive letters)."""
    root = tmp_path / "Proj"
    rels = sorted(CORPUS)
    lines = [f'. "{ROUTE_PS1}"',
             f'$script:VcoRouteHooksDir = "{HOOKS_DIR}"',
             f'$script:VcoRouteProjectRoot = "{root}"']
    for rel in rels:
        other_case = str(tmp_path / "pROJ" / rel)
        lines.append(f'$k = Get-VcoRouteDocKind -Path "{other_case}"; '
                     f'Write-Output ("[" + $k + "]")')
    env = {k: v for k, v in os.environ.items() if k != "DEV_DOCS_ROOT"}
    env["OS"] = "Windows_NT"   # the helper's Windows test (as project-root.ps1)
    out = subprocess.run([_PWSH, *PWSH_BASE_FLAGS, "-Command", "\n".join(lines)],
                         capture_output=True, text=True, timeout=120, env=env)
    got = [ln.strip()[1:-1] or None for ln in out.stdout.splitlines()
           if ln.strip().startswith("[")]
    assert dict(zip(rels, got)) == CORPUS, out.stderr
    # ...and on a case-sensitive OS a differently-cased root is another folder.
    env.pop("OS")
    out = subprocess.run([_PWSH, *PWSH_BASE_FLAGS, "-Command", "\n".join(lines)],
                         capture_output=True, text=True, timeout=120, env=env)
    got = [ln.strip()[1:-1] or None for ln in out.stdout.splitlines()
           if ln.strip().startswith("[")]
    if sys.platform != "win32":  # Windows is never case-sensitive here
        assert set(got) == {None}, out.stderr


def _settings(root: Path, env: dict, name: str = "settings.json") -> None:
    import json

    path = root / ".claude" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"env": env}), encoding="utf-8")


def test_m5_sweep_reads_the_persisted_docs_root(tmp_path, monkeypatch):
    """L2-M5 RED before: a run without DEV_DOCS_ROOT in its env deleted every
    row of the renamed docs folder."""
    monkeypatch.delenv("DEV_DOCS_ROOT", raising=False)
    _settings(tmp_path, {"DEV_DOCS_ROOT": "documentation"})
    _write(tmp_path, "documentation/a.md")
    _write(tmp_path, ".claude/context/p.md")
    coll = _Coll("P_Development")
    keep = coll.seed(1, file_path="documentation/a.md")
    ctx = coll.seed(2, file_path=".claude/context/p.md")
    gone = coll.seed(3, file_path="documentation/deleted.md")
    res = drr.sweep_development_collection(coll, tmp_path)
    assert res.outcome == "ok", res
    assert coll.deleted == [gone] and {keep, ctx} <= set(coll.rows)
    # every caller sees the same folder
    assert ddi.effective_env(tmp_path, {})["DEV_DOCS_ROOT"] == "documentation"
    assert ddi.classify(tmp_path, tmp_path / "documentation" / "b.md", None).kind == "doc"


def test_m5_sweep_does_nothing_when_the_docs_root_is_not_positively_resolved(tmp_path):
    """LEAVE-ALONE: an ambient value that is not the persisted one, or an
    unreadable settings file, deletes nothing (with a log line)."""
    _write(tmp_path, "docs/a.md")
    _write(tmp_path, ".claude/context/p.md")
    coll = _Coll("P_Development")
    coll.seed(1, file_path="docs/a.md")
    coll.seed(2, file_path="docs/deleted.md")
    logs: list = []
    res = drr.sweep_development_collection(coll, tmp_path,
                                           env={"DEV_DOCS_ROOT": "documentation"},
                                           log=logs.append)
    assert res.outcome == drr.DOCS_ROOT_UNRESOLVED and coll.deleted == []
    assert logs and "documentation" in logs[0]
    (tmp_path / ".claude").mkdir(exist_ok=True)
    (tmp_path / ".claude" / "settings.json").write_text("{not json", encoding="utf-8")
    res = drr.sweep_development_collection(coll, tmp_path, env={})
    assert res.outcome == drr.DOCS_ROOT_UNRESOLVED and coll.deleted == []
    # the persisted value and the ambient one agree -> resolved
    _settings(tmp_path, {"DEV_DOCS_ROOT": "docs"})
    _settings(tmp_path, {}, "settings.local.json")
    res = drr.sweep_development_collection(coll, tmp_path, env={"DEV_DOCS_ROOT": "docs"})
    assert res.outcome == "ok" and len(coll.deleted) == 1


def test_l1_move_is_explained_only_by_the_same_folders_archive(tmp_path):
    """L2-L1 RED before: archiving kg-index.md "explained" every missing
    index.md anywhere."""
    coll = _Coll("P_KnowledgeGraph")
    elsewhere = coll.seed(1, file_path="knowledge/b/index.md")
    own = coll.seed(2, file_path="knowledge/a/index.md")
    coll.seed(3, file_path="knowledge/b/keep.md")
    _write(tmp_path, "knowledge/a/archive/kg-index.md")
    _write(tmp_path, "knowledge/a/archive/index.md")
    _write(tmp_path, "knowledge/b/keep.md")
    drr.remove_archived_move_rows(coll, tmp_path, ["knowledge/a/archive/kg-index.md",
                                                   "knowledge/a/archive/index.md"])
    assert coll.deleted == [own] and elsewhere in coll.rows
    archived = ["knowledge/a/archive/kg-index.md"]
    assert not drr.move_explained("knowledge/b/index.md", archived)
    assert not drr.move_explained("knowledge/a/index.md", ["knowledge/z/archive/index.md"])
    assert drr.move_explained("knowledge/a/kg-index.md", archived)
    assert drr.move_explained("knowledge/a/plan.md", ["knowledge/a/_archive/2026-12-10-plan.md"])
    assert drr.move_explained("top.md", ["archive/top.md"])


# L2-M4: the summary node goes through the ladder, respects locks, and
# backlinks never touch locked / shared / curated nodes.


def test_m4_document_summary_goes_through_the_shared_ladder(tmp_path, monkeypatch):
    """RED before: a direct Ollama /api/generate post, and a placeholder
    "Document about X" node when it failed."""
    pd = _pd()
    import summary_backends as sb

    prompts: list = []
    monkeypatch.setattr(sb, "call_llm",
                        lambda prompt, **kw: prompts.append((prompt, kw)) or " Summary. ")
    body_text = "The scheduler retries a failed job. " * 20
    assert pd.generate_document_summary(None, "T", body_text) == "Summary."
    assert prompts and "Document Title: T" in prompts[0][0]

    def _down(prompt, **kw):
        raise RuntimeError("no backend available")

    monkeypatch.setattr(sb, "call_llm", _down)
    assert pd.generate_document_summary(None, "T", body_text) is None
    kr = tmp_path / "knowledge"
    out = pd.refresh_summary_node(None, kg_collection="K", title="Paper",
                                  content="x", rel_path="documents/paper/p.pdf",
                                  chunk_count=3, knowledge_root=kr)
    assert out == [] and not kr.exists(), "no node with a placeholder summary"
    src = (REPO_ROOT / "templates" / "scripts" / "process_documents.py").read_text()
    body = src[src.index("def generate_document_summary"):src.index("def find_relevant_nodes")]
    assert "requests" not in body and 'f"Document about' not in src


def test_m4_backlinks_skip_locked_shared_and_curated_nodes(tmp_path):
    pd = _pd()
    kr = tmp_path / "knowledge"
    _write(kr, "concepts/plain.md", "---\ntitle: Plain\n---\n# Plain\n")
    locked = _write(kr, "concepts/adr.md", "---\ntitle: Adr\ntags: [decision]\n---\n# A\n")
    shared = _write(kr, "concepts/sh.md", "---\ntitle: Sh\nscope: shared\n---\n# S\n")
    curated = _write(kr, "concepts/cur.md", "---\ntitle: Cur\n---\n# C\n")
    before = {p: p.read_text() for p in (locked, shared, curated)}
    changed = pd.update_linked_nodes(["Plain", "Adr", "Sh", "Cur"], "Doc", kr,
                                     curated={"concepts/cur.md"})
    assert changed == [kr / "concepts" / "plain.md"]
    assert all(p.read_text() == t for p, t in before.items())
    # an unreadable curated registry refuses every backlink
    _write(kr, "concepts/plain2.md", "---\ntitle: Plain2\n---\n# P\n")
    assert pd.update_linked_nodes(["Plain2"], "Doc", kr, curated=None) == []


def test_m4_locked_summary_node_is_not_refreshed(tmp_path):
    pd = _pd()
    kr = tmp_path / "knowledge"
    node = pd.create_knowledge_node("Paper", "first", "documents/paper/p.pdf", "paper",
                                    [], 3, kr, today="2026-12-10")
    node.write_text(node.read_text().replace("tags: [", "tags: [decision, "))
    text = node.read_text()
    assert pd.create_knowledge_node("Paper", "second", "documents/paper/p.pdf", "paper",
                                    [], 3, kr) is None
    assert node.read_text() == text


# Owner ruling: an archived `scope: shared` node's SHARED rows leave too.


def test_archived_node_hashes_cover_the_pre_archive_text():
    from vco_lib.knowledge_residue import content_signature_excluding_updated as sig

    before = "---\ntitle: N\nstatus: active\n---\n# N\nbody\n"
    absent = "---\ntitle: N\n---\n# N\nbody\n"
    after = "---\ntitle: N\nstatus: archived\n---\n# N\nbody\n"
    hashes = drr.archived_node_hashes(after)
    assert {sig(before), sig(absent), sig(after)} <= hashes
    assert sig("---\ntitle: N\n---\n# N\nother\n") not in hashes


def test_archived_shared_node_rows_leave_the_shared_collection(tmp_path, monkeypatch):
    """RED before: the shared rows stayed, with only a notice."""
    from vco_lib.knowledge_residue import content_signature_excluding_updated as sig

    mod = _load_sync(tmp_path, monkeypatch)
    shared = _SyncColl("Shared_KG", ["file_path", "content_hash"])
    own = _SyncColl("T_KnowledgeGraph", ["file_path", "content_hash"])
    monkeypatch.setattr(mod, "SHARED_COLLECTION_NAME", "Shared_KG")
    monkeypatch.setattr(mod, "COLLECTION_NAME", "T_KnowledgeGraph")
    monkeypatch.delenv("SHARED_KG_WRITE_DISABLED", raising=False)
    monkeypatch.delenv("SHARED_KG_OPT_OUT", raising=False)
    server = SimpleNamespace(text_vector_slot="qwen3_embed", client=SimpleNamespace(
        collections=SimpleNamespace(
            get=lambda n: shared if n == "Shared_KG" else own,
            exists=lambda n: True)))
    live = "---\ntitle: N\nscope: shared\n---\n# N\nbody\n"
    archived = live.replace("scope: shared\n", "scope: shared\nstatus: archived\n")
    mine = shared.seed(1, file_path="knowledge/c/n.md", content_hash=sig(live))
    sibling = shared.seed(2, file_path="knowledge/c/n.md", content_hash="theirs")
    moved = shared.seed(3, file_path="knowledge/c/m.md", content_hash=sig(live))
    other_dir = shared.seed(4, file_path="knowledge/x/m.md", content_hash=sig(live))
    _write(tmp_path, "knowledge/c/archive/m.md", archived)
    removed = mod._remove_archived_shared_rows(server, "knowledge/c/n.md", archived)
    assert removed == 1 and mine in shared.deleted
    assert sibling in shared.rows, "a sibling project's same-path row stays"
    removed = mod._remove_archived_shared_rows(server, "knowledge/c/archive/m.md", archived)
    assert removed == 1 and moved in shared.deleted and other_dir in shared.rows
    # shared writes disabled: this project never embedded there -> untouched
    monkeypatch.setenv("SHARED_KG_WRITE_DISABLED", "true")
    assert mod._remove_archived_shared_rows(server, "knowledge/c/n.md", archived) == 0
    assert sibling in shared.rows


def test_archived_node_hashes_cover_every_live_previous_status():
    """A2-L1: archived from `status: idea` / `draft` (not only active)."""
    from vco_lib.kg_node_status import LIVE_STATUS_VALUES
    from vco_lib.knowledge_residue import content_signature_excluding_updated as sig

    after = "---\ntitle: N\nstatus: deprecated\n---\n# N\nbody\n"
    hashes = drr.archived_node_hashes(after)
    for live in ("idea", "draft", "open", "in-progress"):
        assert live in LIVE_STATUS_VALUES
        assert sig(after.replace("deprecated", live)) in hashes, live
    # never an ARCHIVED value it did not have, never other content
    assert sig(after.replace("deprecated", "nonsense")) not in hashes
    assert sig(after.replace("body", "other")) not in hashes


def test_archived_node_hashes_cover_the_prior_texts():
    from vco_lib.knowledge_residue import content_signature_excluding_updated as sig

    before = "---\ntitle: N\nstatus: idea\n---\n# N\nold body\n"
    after = "---\ntitle: N\nstatus: archived\n---\n# N\nnew body\n"
    assert sig(before) not in drr.archived_node_hashes(after)
    assert sig(before) in drr.archived_node_hashes(after, prior_texts=[before, None])


def _shared_server(mod, monkeypatch):
    shared = _SyncColl("Shared_KG", ["file_path", "content_hash"])
    own = _SyncColl("T_KnowledgeGraph", ["file_path", "content_hash"])
    monkeypatch.setattr(mod, "SHARED_COLLECTION_NAME", "Shared_KG")
    monkeypatch.setattr(mod, "COLLECTION_NAME", "T_KnowledgeGraph")
    monkeypatch.delenv("SHARED_KG_WRITE_DISABLED", raising=False)
    monkeypatch.delenv("SHARED_KG_OPT_OUT", raising=False)
    server = SimpleNamespace(text_vector_slot="qwen3_embed", client=SimpleNamespace(
        collections=SimpleNamespace(
            get=lambda n: shared if n == "Shared_KG" else own,
            exists=lambda n: True)))
    return shared, server


def test_archived_and_edited_shared_node_rows_leave_via_the_committed_text(repo, monkeypatch):
    """A2-L1: archived AND edited in the same change (from `status: idea`).
    The row carries the hash of the text this project last committed at that
    path; RED before: it stayed. A sibling row stays either way."""
    from vco_lib.knowledge_residue import content_signature_excluding_updated as sig

    mod = _load_sync(repo, monkeypatch)
    shared, server = _shared_server(mod, monkeypatch)
    live = "---\ntitle: N\nscope: shared\nstatus: idea\n---\n# N\nbody\n"
    _write(repo, "knowledge/c/n.md", live)
    _write(repo, "knowledge/c/m.md", live.replace("# N", "# M"))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "shared nodes")
    archived = live.replace("status: idea", "status: archived").replace("body", "rewritten")
    _write(repo, "knowledge/c/n.md", archived)
    mine = shared.seed(1, file_path="knowledge/c/n.md", content_hash=sig(live))
    sibling = shared.seed(2, file_path="knowledge/c/n.md", content_hash="theirs")
    removed = mod._remove_archived_shared_rows(server, "knowledge/c/n.md", archived)
    assert removed == 1 and mine in shared.deleted and sibling in shared.rows
    # moved into archive/ AND edited: the pre-move path's committed text
    m_live = live.replace("# N", "# M")
    (repo / "knowledge/c/m.md").unlink()
    m_arch = m_live.replace("body", "rewritten too")
    _write(repo, "knowledge/c/archive/m.md", m_arch)
    moved = shared.seed(3, file_path="knowledge/c/m.md", content_hash=sig(m_live))
    elsewhere = shared.seed(4, file_path="knowledge/x/m.md", content_hash=sig(m_live))
    removed = mod._remove_archived_shared_rows(server, "knowledge/c/archive/m.md", m_arch)
    assert removed == 1 and moved in shared.deleted and elsewhere in shared.rows


def test_archived_shared_node_without_a_committed_text_removes_nothing_unproven(repo, monkeypatch):
    """Leave-alone: never committed (no prior text) and edited -> the row's
    hash matches nothing provable: it stays (named by the notice)."""
    from vco_lib.knowledge_residue import content_signature_excluding_updated as sig

    mod = _load_sync(repo, monkeypatch)
    shared, server = _shared_server(mod, monkeypatch)
    live = "---\ntitle: U\nscope: shared\nstatus: idea\n---\n# U\nbody\n"
    archived = live.replace("status: idea", "status: archived").replace("body", "edited")
    _write(repo, "knowledge/c/u.md", archived)
    row = shared.seed(1, file_path="knowledge/c/u.md", content_hash=sig(live))
    assert mod._remove_archived_shared_rows(server, "knowledge/c/u.md", archived) == 0
    assert row in shared.rows


# L2-M2: every archive act is visible, nothing is left staged.


def _staged(repo: Path) -> str:
    return _git(repo, "diff", "--cached", "--name-only")


def _age(repo: Path, *rels: str) -> None:
    t = time.time() - 60
    for rel in rels:
        os.utime(repo / rel, (t, t))


def test_m2_blocked_commit_moves_no_tracked_file(repo):
    """RED before: tracked moves were staged, then the blocked commit left
    them in the user's index."""
    ctx = _write(repo, ".claude/context/plans/p.md")
    _age(repo, "docs/old-design.md", ".claude/context/plans/p.md")
    logs: list = []
    out = kra.execute(repo, kra.parse_directives(
        "ARCHIVE: docs/old-design.md | superseded by: x\n"
        "ARCHIVE: .claude/context/plans/p.md | superseded by: y\n"),
        dirty_before={}, run_started=time.time(), log=logs.append,
        commit_block=lambda paths: "HEAD moved")
    assert (repo / "docs/old-design.md").is_file() and _staged(repo) == ""
    assert "HEAD moved" in dict(out.refused)["docs/old-design.md"]
    assert not ctx.exists() and out.untracked == [".claude/context/plans/p.md"]


def test_m2_failed_commit_is_rolled_back(repo):
    _age(repo, "docs/old-design.md", "knowledge/concepts/old.md")
    logs: list = []
    out = kra.execute(repo, kra.parse_directives(
        "ARCHIVE: docs/old-design.md | superseded by: x\n"
        "DELETE: knowledge/concepts/old.md | successor: knowledge/concepts/new.md\n"),
        dirty_before={}, run_started=time.time(), log=logs.append)
    assert _staged(repo)
    hook = repo / ".git" / "hooks" / "pre-commit"     # the user's hook refuses
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    assert kra.commit(repo, out, block=None, short="abc", subject="s", model="m",
                      log=logs.append) is None
    assert _staged(repo) == "" and _git(repo, "status", "--porcelain") == ""
    assert (repo / "knowledge/concepts/old.md").is_file()
    assert {r for r, _ in out.rolled_back} == {"docs/old-design.md",
                                              "knowledge/concepts/old.md"}


def test_m2_a_roll_back_that_cannot_run_is_reported_not_silent(repo):
    """An index.lock fails the commit AND the roll-back: what stays staged
    is named in the session record, never silent."""
    from vco_lib import kg_reviewer_pending as kp

    _age(repo, "docs/old-design.md")
    out = kra.execute(repo, kra.parse_directives(
        "ARCHIVE: docs/old-design.md | superseded by: x\n"),
        dirty_before={}, run_started=time.time(), log=lambda _m: None)
    (repo / ".git" / "index.lock").write_text("")
    try:
        kra.commit(repo, out, block=None, short="abc", subject="s", model="m",
                   log=lambda _m: None)
    finally:
        (repo / ".git" / "index.lock").unlink()
    events = out.events({"docs/old-design.md": "ARCHIVE"})
    assert [e["outcome"] for e in events] == [kp.ARCHIVE_LEFT_STAGED]
    kp.record_archive_events(repo, events, short="abc")
    assert "left staged" in kp.status_line(repo)


def test_m2_untracked_node_is_never_deleted(repo):
    _write(repo, "knowledge/concepts/loose.md", "---\ntitle: L\n---\n# L\n")
    _age(repo, "knowledge/concepts/loose.md")
    out = kra.execute(repo, kra.parse_directives(
        "DELETE: knowledge/concepts/loose.md | successor: knowledge/concepts/new.md\n"),
        dirty_before={}, run_started=time.time(), log=lambda _m: None)
    assert "not tracked" in dict(out.refused)["knowledge/concepts/loose.md"]
    assert (repo / "knowledge/concepts/loose.md").is_file()


def test_m2_every_outcome_reaches_the_session_once(repo, monkeypatch):
    from vco_lib import kg_reviewer_pending as kp

    _write(repo, ".claude/context/plans/p.md")
    _age(repo, "docs/old-design.md", ".claude/context/plans/p.md")
    directives = kra.parse_directives(
        "ARCHIVE: docs/old-design.md | superseded by: x\n"
        "ARCHIVE: .claude/context/plans/p.md | superseded by: y\n"
        "ARCHIVE: src/nope.md | superseded by: z\n")
    out = kra.execute(repo, directives, dirty_before={}, run_started=time.time(),
                      log=lambda _m: None)
    kra.commit(repo, out, block=None, short="abc", subject="s", model="m",
               log=lambda _m: None)
    assert kp.record_archive_events(
        repo, out.events({d.rel: d.action for d in directives}), short="abc") == 3
    line = kp.status_line(repo)
    assert "docs/old-design.md" in line and "not committed" in line \
        and "src/nope.md refused" in line
    filed: list = []
    import vco_lib.agent_alerts as aa

    monkeypatch.setattr(aa, "append_alert", lambda *a: filed.append(a) or "id")
    assert kp.surface(repo, "sess", None) is True
    assert "kg-reviewer archive requests (3)" in filed[0][-1]
    assert kp.surface(repo, "sess", None) is False, "delivered once"
    assert kp.status_line(repo) == ""
