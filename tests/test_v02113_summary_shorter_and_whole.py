# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""A stored summary is strictly shorter than its text and covers all of it
(owner 2026-12-23).

* a note too short to summarize gets no model call: its entry says so, nothing
  reports it as missing, nothing retries it, and readers show its own text;
* an answer as long as the text is asked for once more, then not stored;
* the whole text goes out, fitted to the tier that answers, and the prompt
  says when it was cut;
* an existing entry that breaks the first rule is rewritten once; one that
  keeps it is left alone, whatever part of the note it was written from;
* the same for code summaries.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "templates" / "scripts"

NOTE_180 = ("The build cache lives in one folder per branch. Delete the folder "
            "to force a clean build; nothing else is stored there, and the next "
            "run fills it again from the lockfile alone.").ljust(180, "!")
FIRST, LAST = "FIRST-LINE-OF-THE-NOTE", "LAST-LINE-OF-THE-NOTE"
NOTE_70K = f"{FIRST}\n" + "The scheduler retries a failed job. " * 1950 + f"\n{LAST}"
NOTE_900 = "The scheduler retries a failed job once. " * 22
GOOD = "The scheduler retries a failed job."


def _load(stem: str):
    name = f"_v02113_len_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{stem}.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("VCT_STATE_DIR", str(tmp_path / "vct-state"))
    for key in ("KG_SUMMARY_BACKEND", "CODE_SUMMARY_BACKEND", "OPENAI_API_KEY",
                "ANTHROPIC_API_KEY", "KG_PROJECT_ROOT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.syspath_prepend(str(SCRIPTS))


class Project:
    """A project folder whose generator answers from *answers* (the last one
    repeats) and records every prompt."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch, *answers: str,
                 chunks=()):
        self.root, self.monkeypatch = root, monkeypatch
        self.answers, self.prompts = list(answers) or [GOOD], []
        self.sidecar = root / "knowledge" / ".node_formats.json"
        self.mod = _load("generate-kg-summary")
        monkeypatch.setattr(self.mod, "call_llm", self._answer)
        monkeypatch.setattr(self.mod, "select_backend", lambda: "cli")
        monkeypatch.setattr(self.mod, "get_chunks_from_weaviate", lambda *_a: list(chunks))

    def _answer(self, prompt, **_kw):
        self.prompts.append(prompt)
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]

    def note(self, body: str, name: str = "n") -> Path:
        path = self.root / "knowledge" / f"{name}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\ntitle: Note {name}\nstatus: active\n---\n\n{body}\n",
                        encoding="utf-8")
        return path

    def run(self, *argv: str) -> int:
        self.monkeypatch.setattr(sys, "argv", [
            "generate-kg-summary.py", *argv, "--knowledge-dir", str(self.root / "knowledge")])
        with pytest.raises(SystemExit) as done:
            self.mod.main()
            raise SystemExit(0)
        return int(done.value.code or 0)

    def entry(self, name: str = "n") -> dict:
        return json.loads(self.sidecar.read_text())[f"knowledge/{name}.md"]

    def store(self, path: Path, **texts: str) -> dict:
        entry = {"title": "Note", **texts, "backend": "cli",
                 "generated_at": "2026-01-01T00:00:00+00:00",
                 "content_hash": self.mod.content_hash(path.read_text())}
        self.sidecar.write_text(json.dumps({f"knowledge/{path.name}": entry}))
        return entry


# ── G: strictly shorter ──────────────────────────────────────────────────────

@pytest.mark.parametrize("mode", ["--all", "file"])
def test_a_180_character_note_needs_no_model(tmp_path, monkeypatch, mode, capsys):
    from vco_lib import summary_health
    from vco_lib.summary_length import shows_own_text

    project = Project(tmp_path, monkeypatch)
    path = project.note(NOTE_180)
    argv = ["--all"] if mode == "--all" else [str(path)]
    assert summary_health.scan_pending(tmp_path).total == 0, "never 'missing'"
    assert project.run(*argv) == 0
    assert project.prompts == []
    assert project.mod.OWN_TEXT_MARKER in capsys.readouterr().out
    entry = project.entry()
    assert shows_own_text(entry)
    assert "summary" not in entry and "description" not in entry
    assert summary_health.scan_pending(tmp_path).total == 0

    before = project.sidecar.read_text()
    assert project.run(*argv) == 0
    assert project.sidecar.read_text() == before, "recorded once, not at every sync"


def test_an_answer_too_long_twice_is_not_stored_nor_asked_again(tmp_path, monkeypatch):
    from vco_lib import summary_health
    from vco_lib.summary_length import shows_own_text

    project = Project(tmp_path, monkeypatch, "x" * 2000)
    project.note(NOTE_900)
    assert project.run("--all") == 0
    assert len(project.prompts) == 4, "each of the two texts: one try, one retry"
    assert "too long" in project.prompts[1]
    limit = re.search(r"at most (\d+) characters", project.prompts[0])
    assert limit and int(limit[1]) < len(NOTE_900)
    assert limit[1] in project.prompts[1].split("too long")[1], "the retry names the limit"
    assert shows_own_text(project.entry())
    assert summary_health.scan_pending(tmp_path).total == 0
    assert project.run("--all") == 0
    assert len(project.prompts) == 4


def test_a_shorter_second_answer_is_stored(tmp_path, monkeypatch):
    project = Project(tmp_path, monkeypatch, "x" * 2000, GOOD)
    project.note(NOTE_900)
    project.run("--all")
    assert project.entry()["description"] == project.entry()["summary"] == GOOD
    assert "omitted" not in project.entry()
    assert len(project.prompts) == 3


def test_the_limit_grows_with_the_note(tmp_path, monkeypatch):
    project = Project(tmp_path, monkeypatch)
    project.note(NOTE_900, "a")
    project.note(NOTE_70K, "b")
    project.run("--all")
    limits = [int(m[1]) for p in project.prompts
              if (m := re.search(r"at most (\d+) characters", p))]
    assert len(limits) == 4
    assert limits[0] < limits[2] and limits[1] < limits[3]


# ── H: the whole note ────────────────────────────────────────────────────────

def test_a_70_kb_note_goes_out_whole(tmp_path, monkeypatch):
    project = Project(tmp_path, monkeypatch)
    project.note(NOTE_70K)
    project.run("--all")
    assert len(project.prompts) == 2
    for prompt in project.prompts:
        assert NOTE_70K in prompt and "CUT" not in prompt


def _ladder(monkeypatch, tier: str, call: str, fn):
    sb = _load("summary_backends")
    monkeypatch.setattr(sb, "select_backend", lambda **_kw: tier)
    monkeypatch.setattr(sb, call, fn)
    return sb


def test_the_local_tier_gets_what_its_window_holds(monkeypatch):
    seen: list = []
    sb = _ladder(monkeypatch, "ollama", "call_ollama",
                 lambda p, **_kw: seen.append(p) or GOOD)
    assert sb.call_llm(sb.SourcePrompt("Summarize.\n", NOTE_70K)) == GOOD
    (prompt,) = seen
    assert sb.fits_local_window(prompt)
    assert prompt.startswith("Summarize.\n" + FIRST) and prompt.endswith(LAST)
    assert f"CUT: this text has {len(NOTE_70K)} characters" in prompt


def test_the_local_budget_counts_scripts_that_cost_more_per_character(monkeypatch):
    seen: list = []
    sb = _ladder(monkeypatch, "ollama", "call_ollama",
                 lambda p, **_kw: seen.append(p) or GOOD)
    sb.call_llm(sb.SourcePrompt("Summarize.\n", "要約する文章です。" * 1500))
    assert len(seen[0].encode()) <= sb.LOCAL_PROMPT_CHAR_BUDGET


def test_an_over_window_refusal_is_asked_again_with_half(monkeypatch):
    class Refused(RuntimeError):
        context_overflow = True

    sizes: list = []

    def _local(prompt, **_kw):
        sizes.append(len(prompt))
        if len(sizes) == 1:
            raise Refused("input too large")
        return GOOD

    sb = _ladder(monkeypatch, "ollama", "call_ollama", _local)
    assert sb.call_llm(sb.SourcePrompt("Summarize.\n", "0123456789" * 7000)) == GOOD
    assert sizes[1] <= sb.LOCAL_PROMPT_CHAR_BUDGET // 2 < sizes[0]


def test_a_descent_refits_the_text(monkeypatch):
    """The prompt of the tier that fails is not the one the next tier gets."""
    seen: dict = {}
    sb = _load("summary_backends")
    tiers = iter(["cli", "ollama"])
    monkeypatch.setattr(sb, "select_backend", lambda **_kw: next(tiers))

    def _cli(prompt):
        seen["cli"] = prompt
        raise sb.BackendUnavailable("cli", sb.REASON_QUOTA, "", "out of usage")

    monkeypatch.setattr(sb, "call_cli", _cli)
    monkeypatch.setattr(sb, "call_ollama",
                        lambda p, **_kw: seen.__setitem__("ollama", p) or GOOD)
    assert sb.call_llm(sb.SourcePrompt("Summarize.\n", NOTE_70K)) == GOOD
    assert NOTE_70K in seen["cli"]
    assert sb.fits_local_window(seen["ollama"])


def test_a_chunk_goes_out_whole_and_a_tiny_one_gets_no_call(tmp_path, monkeypatch):
    big = f"{FIRST} " + "Section text. " * 1500 + LAST
    project = Project(tmp_path, monkeypatch, chunks=[(1, big), (2, "## End\nSee above.")])
    project.note(big + "\n## End\nSee above.")
    project.run("--all")
    assert project.entry()["chunk_summaries"] == {"1": GOOD}
    assert len(project.prompts) == 3
    assert big in project.prompts[2]


# ── I: what is already stored ────────────────────────────────────────────────

def test_a_stored_text_as_long_as_its_note_is_rewritten_once(tmp_path, monkeypatch):
    project = Project(tmp_path, monkeypatch)
    project.store(project.note(NOTE_900), description="d" * 950, summary=GOOD)
    project.run("--all")
    assert project.entry()["description"] == GOOD
    calls = len(project.prompts)
    assert calls == 2
    project.run("--all")
    assert len(project.prompts) == calls


@pytest.mark.parametrize("body", [NOTE_180, NOTE_900, NOTE_70K],
                         ids=["short", "medium", "70KB"])
def test_a_stored_text_shorter_than_its_note_is_left_alone(tmp_path, monkeypatch, body):
    project = Project(tmp_path, monkeypatch)
    project.store(project.note(body), description=GOOD * 2, summary=GOOD)
    before = project.sidecar.read_text()
    project.run("--all")
    assert project.prompts == []
    assert project.sidecar.read_text() == before


# ── Readers ──────────────────────────────────────────────────────────────────

OWN = {"omitted": {"description": "source_too_short", "summary": "source_too_short"}}


def _render(monkeypatch, content: str, *, coll=None, truncated=False, entry=None):
    from claude_mcp_servers.weaviate_mcp import kg_query_core as core

    monkeypatch.setattr(core, "_fetch_node_chunks",
                        lambda *_a, **_kw: [(1, NOTE_180 * 2)] if coll else [])
    result = core._format_result_by_tier(
        {"title": "n", "node_type": "concept", "file_path": "knowledge/n.md",
         "content": content, "content_truncated": truncated, "total_chunks": 1},
        "summary", sidecar_db={"knowledge/n.md": entry or OWN}, coll=coll)
    assert result is not None
    return result


def test_the_summary_tier_shows_a_short_note_whole(monkeypatch):
    shown = _render(monkeypatch, NOTE_180 * 2)
    assert shown["content"] == NOTE_180 * 2, "not the 200-character fallback"
    assert shown["coverage"] == "complete"
    # A search result carries a 300-character preview: the whole is fetched.
    shown = _render(monkeypatch, (NOTE_180 * 2)[:300] + "...", truncated=True, coll=object())
    assert shown["content"] == NOTE_180 * 2
    assert shown["coverage"] == "complete"


def test_a_preview_that_cannot_be_completed_is_labelled(monkeypatch):
    shown = _render(monkeypatch, NOTE_180 + "...", truncated=True)
    assert shown["coverage"] == "partial"


def test_one_omitted_text_leaves_the_other_shown(monkeypatch):
    entry = {"summary": GOOD, "omitted": {"description": "answer_not_shorter"}}
    assert _render(monkeypatch, NOTE_900, entry=entry)["summary"] == GOOD


def test_the_mcp_server_serves_the_same_renderer():
    server = pytest.importorskip("claude_mcp_servers.weaviate_mcp.server")
    shown = server._format_result_by_tier(
        {"title": "n", "file_path": "knowledge/n.md", "content": NOTE_180 * 2},
        "summary", sidecar_db={"knowledge/n.md": OWN})
    assert shown["content"] == NOTE_180 * 2


def test_the_launcher_knows_the_marker():
    source = (REPO_ROOT / "launcher/src-tauri/src/commands/kg_summary.rs").read_text()
    marker = re.search(r'const OWN_TEXT_MARKER: &str = "([^"]+)"', source)
    assert marker and marker[1] == _load("generate-kg-summary").OWN_TEXT_MARKER


# ── Code summaries ───────────────────────────────────────────────────────────

BODY_150 = ("def area(w, h):\n    return w * h\n" * 5)[:150]
BODY_300 = ("def area(w, h):\n    # sides\n    return w * h\n" * 9)[:300]
BODY_9K = f"def big():  # {FIRST}\n" + "    step()\n" * 850 + f"    return 1  # {LAST}"


def _row(body: str, name: str = "m.f", total: int = 1) -> dict:
    return {"full_name": name, "file_path": "m.py", "content_hash": "h",
            "_body": body, "total_chunks": total}


@pytest.fixture()
def code(monkeypatch, tmp_path):
    mod = _load("generate-code-summary")
    state = SimpleNamespace(mod=mod, prompts=[], rows=[], chunks=[], root=tmp_path,
                            answer=GOOD)
    monkeypatch.setenv("VCO_CODE_SUMMARY_BATCH_SIZE", "1")
    monkeypatch.setattr(mod, "call_llm",
                        lambda p, **_kw: state.prompts.append(p) or state.answer)
    monkeypatch.setattr(mod, "select_backend", lambda: "cli")
    monkeypatch.setattr(mod, "_collection_prefix", lambda _n: "P")
    monkeypatch.setattr(mod, "_connect_weaviate",
                        lambda: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(mod, "_iter_canonical_rows",
                        lambda _c, _p, base: state.rows if base == "CodeFunction" else [])
    monkeypatch.setattr(mod, "_fetch_chunk_bodies", lambda *_a: state.chunks)
    path = tmp_path / ".claude" / ".code_formats.json"
    state.path = path

    def _run() -> dict:
        assert mod.run("P", project_root=tmp_path, max_per_run=99, force=False) == 0
        return json.loads(path.read_text()) if path.exists() else {}

    state.run = _run
    return state


def test_a_tiny_entity_needs_no_model_and_is_not_pending(code):
    from vco_lib import summary_health

    code.rows = [_row(BODY_150)]
    entry = code.run()["m.py::m.f"]
    assert code.prompts == []
    assert entry["one_liner"] == entry["summary"] == ""
    assert "one_liner" in entry["omitted"]
    assert summary_health.scan_pending(code.root).code_stale == []
    assert code.run()["m.py::m.f"] == entry, "recorded once"


def test_a_stored_code_summary_as_long_as_the_code_goes_without_a_call(code):
    code.rows = [_row(BODY_300)]
    code.path.parent.mkdir(parents=True)
    code.path.write_text(json.dumps({"m.py::m.f": {
        "collection": "CodeFunction", "one_liner": GOOD, "summary": "s" * 320,
        "content_hash": "h", "backend": "cli"}}))
    entry = code.run()["m.py::m.f"]
    assert code.prompts == []
    assert entry["one_liner"] == GOOD and entry["summary"] == ""


def test_code_goes_out_whole_and_a_long_answer_is_not_stored(code):
    code.rows = [_row(BODY_9K)]
    assert code.run()["m.py::m.f"]["summary"] == GOOD
    assert len(code.prompts) == 2 and all(BODY_9K in p for p in code.prompts)

    code.path.unlink()
    code.prompts.clear()
    code.answer = "x" * 10_000
    entry = code.run()["m.py::m.f"]
    assert entry["one_liner"] == "" and "one_liner" in entry["omitted"]
    assert len(code.prompts) == 4
    code.run()
    assert len(code.prompts) == 4, "not asked again"


def test_a_chunked_entity_is_summarized_from_all_its_chunks(code):
    tail = "    step()\n" * 40 + f"    return 1  # {LAST}"
    code.rows = [_row(BODY_9K, total=2)]
    code.chunks = [(0, BODY_9K), (1, tail)]
    assert set(code.run()["m.py::m.f"]["chunk_summaries"]) == {"0", "1"}
    assert BODY_9K in code.prompts[0] and tail in code.prompts[0]


def test_a_batch_carries_the_whole_code_and_refuses_a_long_answer():
    mod = _load("generate-code-summary")
    assert BODY_9K in mod.batch_block("function", _row(BODY_9K), None)
    good = {"one_liner": GOOD, "summary": GOOD}
    assert mod.batch_answer(good, True, [], BODY_9K) is not None
    assert mod.batch_answer({**good, "summary": "s" * 500}, True, [], "c" * 450) is None


def test_the_generator_and_the_pending_scan_read_one_header(tmp_path, monkeypatch):
    """A blank line above the header: the scan took the header for text."""
    from vco_lib import summary_health
    from vco_lib.kg_node_status import split_frontmatter

    project = Project(tmp_path, monkeypatch)
    path = project.note(NOTE_180)
    path.write_text("\n---\ntitle: Real title\nsummary_of: " + "x" * 600
                    + f"\n---\n\n{NOTE_180}\n", encoding="utf-8")
    title, text, body = project.mod.read_node(path)
    assert (title, body) == ("Real title", NOTE_180)
    assert split_frontmatter(text)[1].strip() == body
    assert summary_health.scan_pending(tmp_path).total == 0


# ── the summary node of a long document ──────────────────────────────────────

@pytest.fixture()
def documents(monkeypatch):
    mod = _load("process_documents")
    import summary_backends as sb

    prompts: list = []
    answers = [GOOD]

    def call(prompt, **_kw):
        prompts.append(prompt)
        return answers.pop(0) if len(answers) > 1 else answers[0]

    monkeypatch.setattr(sb, "call_llm", call)
    return SimpleNamespace(mod=mod, prompts=prompts, answers=answers, sb=sb)


def test_a_document_is_summarized_whole(documents):
    assert documents.mod.generate_document_summary(None, "T", NOTE_70K) == GOOD
    prompt = documents.prompts[0]
    assert FIRST in prompt and LAST in prompt
    small = prompt.fitted(documents.sb.LOCAL_PROMPT_CHAR_BUDGET)
    assert LAST in small and "CUT" in small


def test_a_document_summary_as_long_as_the_document_is_not_used(documents):
    documents.answers[:] = ["x" * 2000, GOOD]
    assert documents.mod.generate_document_summary(None, "T", NOTE_900) == GOOD
    documents.answers[:] = ["x" * 2000]
    assert documents.mod.generate_document_summary(None, "T", NOTE_900) is None
