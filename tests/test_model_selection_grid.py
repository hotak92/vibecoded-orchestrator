# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The ``{{MODEL_SELECTION_GRID}}`` renderer — vco_lib/model_selection.py.

Two things are pinned here:

* the FILTER — which rows render for which set of reachable providers
  (Claude always; z.ai adds the GLM rows; the qwen vendor adds its own rows
  AND GLM-5.3, which both vendors serve), and the soft-fail contract (a
  resolution error or a missing gateway package leaves the Claude rows
  standing, one stderr line, no crash);
* the SCORES — the data file must carry exactly the source grid's values
  (the owner-maintained "Model selection — which model for which task"
  table, 2026-10-03 revision), so a regeneration or fat-fingered edit of
  the .toml cannot silently re-rank a model.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

from vco_lib import materialize, model_selection

#: The source grid (medium-effort re-score, 2026-10-03; owner-approved
#: revision 2026-10-08: Haiku 5.5 replaces Haiku 4.5, GLM-5.3 Review 8,
#: DeepSeek V4.1 Flash Docs 7; re-score 2026-10-16: GLM-5.3 Debug 5, DeepSeek
#: Review 7, `*` dropped on Opus Instr / Kimi Review / DeepSeek Instr;
#: v0.2.106, owner 2026-11-10: Fable 5.1 -> Fable 5.2 (Claude Code 2.1.321)
#: re-scored from benchmark evidence — Code/Debug/Review/Plan/Tools 10,
#: Cost 2; v0.2.108, owner 2026-11-23: Qwen3.8-Max -> Qwen4-Max preview,
#: the shipped qwen implementers' new pin, re-scored from 2026-11-17
#: evidence; v0.2.110, 2026-11-27 refresh: GLM-5.4 added (every cell assumed,
#: carried from GLM-5.3), Qwen4-Max replaces the retired preview id (Cost
#: 5 -> 6), Kimi K3.1 Pro loses its dagger; v0.2.111, owner 2026-12-15: Kimi K3.1 Pro,
#: GLM-5.4 and Qwen4-Max re-scored from three lane surveys blended with the
#: owner's sustained use — see the comments above those rows; v0.2.112,
#: owner 2026-12-22: Opus 5.6 / Sonnet 5.6 REPLACE the 5.5 rows — only the
#: newest model of a line is kept — re-scored from the 2026-12-22 model-card
#: research), transcribed verbatim: row id -> the 11
#: column scores, in the source's row ORDER.
#: Columns: Code, Debug, Review, Plan, Bulk, Tools, Instr, LongCtx, Docs,
#: Vision, Cost.
EXPECTED_SCORES = {
    # v0.2.112: `*` = the cells carried from Opus 5.5 (Review, Plan, Bulk,
    # Instr, LongCtx, Docs).
    "opus": ["10", "10", "9", "9*", "5*", "10", "8*", "10*", "9*", "10", "4"],
    "fable": ["10", "10", "10", "10", "3", "10", "6", "10", "10", "10", "2"],
    # v0.2.110: the GLM lanes' new pin; no benchmark yet, so every cell is
    # GLM-5.3's as an assumption, Vision 7* (vendor-stated image input).
    "glm-5.4": ["7", "7", "8", "6", "5", "6", "6", "7", "6", "7", "6"],
    "glm-5.3": ["7", "5", "8", "6", "6", "6", "7*", "7", "7", "—", "8"],
    # v0.2.106 (owner 2026-11-10): K3.1 Pro replaces K3, re-scored from
    # cited benchmark evidence (Code 7 -> 8, Tools 7 -> 8) — see the comment
    # above the row in model_selection.toml.
    "kimi-k3.1-pro": ["8", "9", "9", "7*", "4", "8", "9", "8", "8", "8", "4"],
    # v0.2.113 (owner 2026-12-23): beside K3.1 Pro; v0.2.114: every effort
    # level is measured, Instr 6* -> 7* from own lanes.
    "kimi-k3.2-flash": ["8", "6*", "6*", "6*", "7*", "8", "7*", "7*", "7*", "8", "8"],
    # 2026-12-19: 1214 replaces 1017; scores are the research lane's proposal
    # from DEEPSEEK-NEW-MODEL-RESEARCH-2026-12-19.md, all public results max.
    "deepseek-v4.1-flash": ["8", "6", "7*", "6*", "8", "8", "7*", "8", "7*", "7*", "9"],
    # v0.2.112: `*` = carried from Sonnet 5.5 (Review, Instr, LongCtx) or
    # raised by inference (Debug, Plan, Bulk, Docs).
    "sonnet": ["8", "7*", "7", "6*", "7*", "7", "6*", "7*", "8*", "9", "7"],
    # v0.2.110: the production Qwen4-Max id (the preview id is retired);
    # the 2026-11-17 re-score with Cost 5 -> 6 (independent speed
    # re-measure) — see the comment above the row in model_selection.toml.
    "qwen4-max": ["7", "5", "5*", "7", "3", "7", "8", "7*", "8", "8", "6"],
    "glm-5.3-flash": ["5", "5", "5", "5", "8", "5", "6*", "7", "6*", "8", "8"],
    "qwen3.8-flash": ["5*", "4", "4*", "4*", "7", "4", "8*", "7", "5*", "7", "9"],
    "haiku": ["4", "4", "3*", "3", "8", "5", "6*", "7", "4*", "6", "9"],
}

#: Rows carrying the `†` marker (only xhigh/max benchmark results).
#: GLM-5.3 lost its dagger 2026-10-16 (owner): ~110 own medium-effort lanes.
#: Kimi K3.1 Pro lost it in v0.2.110: a high-effort Terminal-Bench figure and
#: a low-effort agent test now exist. DeepSeek V4.1 Flash 1214 and Kimi K3.2 Flash lost it in
#: v0.2.114: the independent index measures it at high and low effort too.
EXPECTED_DAGGERS = {
    "qwen4-max", "glm-5.3-flash", "qwen3.8-flash",
}

EXPECTED_COLUMNS = ["Code", "Debug", "Review", "Plan", "Bulk", "Tools",
                    "Instr", "LongCtx", "Docs", "Vision", "Cost"]

#: The "What changes the pick:" bullets that belong to ONE model, transcribed
#: verbatim as (row id, note text) pairs, in the source's order. A list, not
#: a dict: one row may carry more than one bullet (GLM-5.3 has a reviewer and
#: an implementer bullet since the 2026-10-08 revision). A TUPLE of row ids
#: is an ``all_of`` comparison note: it renders only when every named row
#: does (v0.2.103 final review L-3).
EXPECTED_NOTES = [
    ('opus',
     '**Opus 5.6** — at medium the strongest model on the board (independent '
     'index 59 at ≈$1.62 and ≈4.6 min per task; ≈$11.56 per task at max) and '
     'far more concise than Opus 5.5. Two regressions to watch: long context '
     '(in a vendor test it ran out of context on 52% of one long coding '
     "benchmark's tasks, but scored 95.4% when shown how many tokens it had "
     'left) and document-style deliverables. As a reviewer it finds the most '
     "of seven models in CodeRabbit's evaluation (73.8% of known issues at "
     'medium), with more comments to sift than Opus 5.5 (about 38% precision).'
     ' Its first-pass lanes still need an independent review.'),
    (('opus', 'fable'),
     "At medium, **Opus 5.6** outscores **Fable 5.2** on the independent "
     "index (59 vs 54 on its v5.1 rescale — a vendor chart, not re-read on "
     "the index's own Fable page)."),
    ('fable',
     "**Fable 5.2** — effort decides both the score and the bill: at "
     "medium ≈$3.80/task; at high "
     "≈$9/task; at max ≈$26.5/task (about twice Fable 5.1, from ~1.7× "
     "the output tokens). Keep final reviews at high, not max. Its own "
     "work still needs an independent review; a Fable delta review after"
     " each fix wave has kept finding issues that every per-lane review "
     "missed."),
    ('sonnet',
     '**Sonnet 5.6** — at medium it codes close to where the previous Opus did'
     ' at medium (independent index 49, against 45 for that Opus on a vendor '
     'chart; CursorBench 51.1% vs 50.0%) at ≈$0.74 and ≈3.5 min per task: the '
     'first Sonnet that can carry a default implementer lane. Its default '
     'effort dropped to medium (5.5 defaulted to high), so numbers quoted '
     'against 5.5 are effort-mismatched unless the effort is set. It is also a'
     " good everyday reviewer: 70.3% of known issues at medium in CodeRabbit's"
     ' evaluation, close to Opus, but only about four comments in ten match a '
     'known issue, so check its findings before acting. One regression: '
     'terminal work, a hair below 5.5.'),
    ('haiku',
     "**Haiku 5.5** — the fastest and cheapest Claude (≈165 tok/s, "
     "≈$0.05 per task at medium) with a 1M window: good for bulk, "
     "classification, extraction and routing. Its headline vendor scores"
     " are at effort max; at medium its code scores are low, so keep "
     "coding, planning and review on larger models."),
    (('haiku', 'deepseek-v4.1-flash'),
     "At medium, **Haiku 5.5** sits below the flash-tier vendor lanes on"
     " code."),
    ('deepseek-v4.1-flash',
     '**DeepSeek V4.1 Flash 1214** — the fastest vendor lane and the default '
     'for research, surveys, bulk and bounded implementation. It runs at ≈220 '
     'tok/s; the independent index has it at 40 at max effort ($1.17 and 22 '
     'minutes per task, very verbose), 37 at high and 35 at low, so little is '
     'lost below max. Its price per token is twice that of the 1017 version. '
     'Keep tasks bounded: users reported fragile tool calls and loops on long '
     "runs with 1017, and third-party reports say Alibaba's "
     "Anthropic-compatible path can hang for DeepSeek models. On VCO's own "
     'lanes (measured on 1017) it was accurate as a read-only verifier of '
     'bounded fix deltas, so `deepseek-researcher` still takes fix-delta '
     'verifications and bounded code reviews.'),
    ('glm-5.4',
     "**GLM-5.4** — Z.ai's first Loop Transformer flagship (image input, 1M "
     'context, about a third fewer plan credits than GLM-5.3) and the model '
     'the GLM lanes pin. In sustained use it is a strong verifier (it '
     'reproduces what it reports, with its own simulations) and competent on '
     'bounded implementation, a step below Opus (measured against 5.5), but '
     'verbose: it says and reasons more than the task needs, which costs '
     'tokens and reading time — ask for terse output in the brief. Name the '
     "project's hard rules (no network, no private names in tests) in every "
     'brief: it has slipped on both. The independent index now lists it: 37 at'
     ' max effort and 27 at low, the most expensive model of its class there '
     '($9.25 per task at max; the Z.ai plan bills by quota instead). GLM-5.3 '
     'stays routable by name as the measured reference.'),
    ('glm-5.3',
     "**GLM-5.3** — the measured reference row for the GLM family: no "
     "shipped agent pins it since v0.2.110 (the GLM lanes moved to the "
     "newer GLM generation), and it stays routable by name on the z.ai "
     "route and on the QwenCloud route; text-only."),
    ('glm-5.3',
     "**GLM-5.3 as implementer** — strong on bounded lanes whose brief "
     "names the files and the acceptance criteria. Its recurring misses "
     "are \"every call-site\" coverage claims (check them with an "
     "independent grep), line-count / ASCII gates, and stray working-"
     "tree edits while proving a test red — name each in the brief. "
     "Fixes to install-order or stateful code can pass their own tests "
     "and still fail in the real order: ask for a real-order check, and "
     "move a fix that two rounds closed only partly to another model "
     "family."),
    ('kimi-k3.1-pro',
     '**Kimi K3.1 Pro** — in sustained use the strongest non-Claude model in '
     'this set: close to Opus (measured against 5.5) on review (its findings '
     'are real and come with a mechanism), coding and debugging, and the '
     'strictest at following a detailed brief: it checks every rule and keeps '
     'at a bug until the cause is found. Ask it to name every problem it saw: '
     'outside tests found final reports that left out something it had '
     'noticed. Two practical limits: it is slow per token (about a third of '
     "Opus's output speed), so a long lane takes long in wall time, and when "
     'an attempt fails it can keep retrying the same thing until prompted. '
     'Give it bounded lanes or audits and put "after two identical failures, '
     'stop and report" in the brief. Its efforts are low / high / max '
     '(`medium` maps to high, thinking cannot be switched off), and the 1M '
     'window needs a higher Kimi Code plan (the Plus plan caps it at 256K).'),
    ('kimi-k3.2-flash',
     '**Kimi K3.2 Flash** — a small, cheap Kimi (1M context, image input; '
     'released 2026-12-21) for bounded coding, surveys and reading images; '
     'K3.1 Pro stays the Kimi for hard work and reviews. The independent index'
     ' has it at 44 at max effort ($1.64 and 35 minutes per task) and 39 at '
     'high ($0.80, 15 minutes), against 40 and 37 for DeepSeek V4.1 Flash '
     '1214; it writes ≈150 tok/s, and at max more text than any other model of'
     " its class. In VCO's own first lanes it kept to the brief, found what "
     'two other models missed in a code survey, and wrote tests that held up '
     'to deliberate breakage; its survey report was three times as long as the'
     " others'. The vendor names three weaknesses: it over-explains, "
     'overthinks at max, and may look at files outside the task — ask for a '
     'short answer and name the folders it may touch. Run it at `medium` like '
     'every other lane: Kimi serves that as high, its own recommendation for '
     'everyday tasks. Thinking cannot be switched off. `kimi-flash-researcher`'
     ' pins it for read-only work; for anything else pick '
     '`claude-gw/kimi/k3.2-flash[1m]` by name.'),
    ('glm-5.3-flash',
     "**GLM-5.3-Flash** suits bulk / first-pass work behind a verifier —"
     " tests, a diff review or a stronger second pass; retries help it, "
     "more effort does not (longer runs helped it only 46% of the time, "
     "below chance). Keep it off shared-component extractions, where one"
     " un-migrated call-site leaves the suite green while defeating the "
     "change, and never give it unsupervised writes to a green test "
     "suite (it broke a passing baseline test in 6.9% of rollouts). "
     "`glm-flash-researcher` takes bounded code reviews and fix-delta "
     "verifications; a large first-pass review stays on `glm-reviewer`."),
    ('qwen4-max',
     "**Qwen4-Max** — a clear step over Qwen3.8-Max on agentic work (on "
     "an independent agent test it passed all 59 hidden tests, where "
     "Qwen3.8-Max finished none; Terminal-Bench 4.0 48.5%: above GLM-5.3"
     " and DeepSeek, below Kimi) at 25% less per token. Verbose and "
     "step-hungry: ≈110 tok/s and ≈60 s to the first answer token on the"
     " independent index — not for bulk. Every published score is at "
     "xhigh while the API default is high and medium maps to high, so "
     "treat the scores as an upper bound. The vendor retired the preview"
     " id (`qwen4-max-preview`) on 2026-11-25; the gateway refuses it by"
     " name and suggests `qwen4-max`. In sustained use it is relatively "
     "good at writing and at coordinating multi-step work (plans, "
     "briefs, synthesis)."),
]

#: The model-INDEPENDENT caveats — rendered for every grid, whatever the
#: reachable providers.
EXPECTED_GENERAL_NOTES = [
    'Code review has a published benchmark only for Opus 5.6 and Sonnet 5.6; '
    "for the other rows that column leans on VCO's own lanes and user "
    'comparison reports.',
    "Re-check a row when that model's minor version changes — scores are tied "
    "to the exact versions above.",
    "Index figures in the notes come from different versions of the independent "
    "index (a v5.1 rescale separates the Opus 5.6 / Sonnet 5.6 figures from the "
    "older ones) — do not compare them across notes.",
]

CLAUDE_ROWS = ("Opus 5.6", "Fable 5.2", "Sonnet 5.6", "Haiku 5.5")


def _rows_rendered(markdown: str) -> set[str]:
    return {line.split(" (`", 1)[0].lstrip("| ")
            for line in markdown.splitlines()
            if line.startswith("| ") and " (`" in line and "reach via" not in line}


class TestProviderFilter:
    def test_claude_only_when_no_vendor_key(self):
        md = model_selection.render_grid(providers=frozenset({"anthropic"}))
        assert _rows_rendered(md) == set(CLAUDE_ROWS)
        # The Claude notes render; every VENDOR note (and row) stays out.
        # (The notes NAME vendor models in prose, so the row/note fragments
        # below are the discriminators, not bare model names.)
        assert "strongest model on the board" in md          # Opus 5.6 note
        assert "59 vs 54 on its v5.1 rescale" in md          # Opus/Fable comparison
        assert "fastest and cheapest Claude" in md   # Haiku 5.5 note
        assert "| Haiku 5.5 (`model: haiku`) | 4 | 4 | 3* |" in md
        assert "Haiku 4.5" not in md
        assert "6.9% of rollouts" not in md          # GLM-5.3-Flash note
        assert "GLM-5.3 as implementer" not in md    # GLM-5.3 note
        assert "fragile tool calls" not in md        # DeepSeek note
        assert "a clear step over" not in md         # Qwen4-Max note
        assert "Loop Transformer" not in md          # GLM-5.4 note
        assert "GLM-5.3-Flash" not in md and "Qwen3.8" not in md

    def test_zai_key_adds_the_glm_rows_only(self):
        md = model_selection.render_grid(providers=frozenset({"anthropic", "zai"}))
        assert _rows_rendered(md) == set(CLAUDE_ROWS) | {
            "GLM-5.4", "GLM-5.3", "GLM-5.3-Flash †",
        }
        assert "Loop Transformer flagship" in md     # GLM-5.4 note
        assert "the measured reference row for the GLM family" in md
        assert "GLM-5.3 as implementer" in md
        assert "6.9% of rollouts" in md
        assert "DeepSeek V4.1 Flash 1214 (`" not in md and "Qwen3.8" not in md
        assert "fragile tool calls" not in md

    def test_qwen_key_adds_qwen_vendor_rows_including_glm_5_3(self):
        """The qwen vendor serves GLM-5.3 too, but NOT GLM-5.3-Flash
        (z.ai-only) — the row that proves the providers are per-row, not
        per-vendor-block."""
        md = model_selection.render_grid(providers=frozenset({"anthropic", "qwen"}))
        assert _rows_rendered(md) == set(CLAUDE_ROWS) | {
            "GLM-5.3", "DeepSeek V4.1 Flash 1214", "Qwen4-Max †",
            "Qwen3.8-Flash †",
        }
        assert "GLM-5.3-Flash" not in md
        # GLM-5.4 is served by z.ai only: neither its row nor its note.
        assert "GLM-5.4" not in md
        assert "a clear step over Qwen3.8-Max on agentic work" in md

    def test_kimi_key_adds_the_kimi_rows_only(self):
        md = model_selection.render_grid(providers=frozenset({"anthropic", "kimi"}))
        assert _rows_rendered(md) == set(CLAUDE_ROWS) | {"Kimi K3.1 Pro", "Kimi K3.2 Flash"}
        assert "thinking cannot be switched off" in md
        assert "GLM-5.3" not in md.split("Columns:")[0].split("|---|")[1]
        assert "fragile tool calls" not in md

    def test_no_kimi_key_keeps_the_kimi_row_and_note_out(self):
        md = model_selection.render_grid(
            providers=frozenset({"anthropic", "zai", "qwen"}))
        assert "Kimi K3" not in md
        assert "thinking cannot be switched off" not in md

    def test_both_keys_render_every_row(self):
        md = model_selection.render_grid(
            providers=frozenset({"anthropic", "zai", "qwen", "kimi"}))
        all_models = {f"{r.model} †" if r.dagger else r.model
                      for r in model_selection.load_grid().rows}
        assert _rows_rendered(md) == all_models


class TestSoftFail:
    def test_key_probe_exception_leaves_claude_rows_and_never_crashes(
            self, tmp_path, capsys):
        def boom(_vendor_id: str) -> bool:
            raise RuntimeError("hub exploded")

        providers = model_selection.reachable_providers(
            key_probe=boom, state_path=tmp_path / "no-record.json",
            sleeper=lambda _s: None)
        assert providers == model_selection.ALWAYS_PROVIDERS
        err = capsys.readouterr().err
        # v0.2.103: a raising probe is UNAVAILABLE (tri-state) — retried,
        # then, with no last-known record, absent. One failure line + one
        # no-record line per vendor.
        assert err.count("RuntimeError") == 3
        assert err.count("no last-known record") == 3
        # The warning names only the exception TYPE: an exception message could
        # one day carry a resolved key value, which must never reach a message.
        assert "hub exploded" not in err
        md = model_selection.render_grid(providers=providers)
        assert _rows_rendered(md) == set(CLAUDE_ROWS)

    def test_gateway_not_importable_renders_claude_only(self, monkeypatch, capsys):
        # An import of `model_router.secrets` answered by None in sys.modules
        # raises ImportError — the "gateway not installed/active" case.
        monkeypatch.setitem(sys.modules, "model_router", None)
        monkeypatch.setitem(sys.modules, "model_router.secrets", None)
        providers = model_selection.reachable_providers()
        assert providers == model_selection.ALWAYS_PROVIDERS
        assert "model gateway not importable" in capsys.readouterr().err


class TestGridData:
    def test_scores_match_the_source_grid(self):
        grid = model_selection.load_grid()
        assert list(grid.columns) == EXPECTED_COLUMNS
        # dict-from-rows compares ids AND scores; the list() around it pins
        # the source's row ORDER too.
        assert {row.id: list(row.scores) for row in grid.rows} == EXPECTED_SCORES
        assert [row.id for row in grid.rows] == list(EXPECTED_SCORES)

    def test_dagger_markers_match_the_source_grid(self):
        grid = model_selection.load_grid()
        assert {row.id for row in grid.rows if row.dagger} == EXPECTED_DAGGERS
        md = model_selection.render_grid(providers=frozenset({"anthropic", "zai"}))
        assert "| GLM-5.3-Flash † (" in md and "| GLM-5.3 (" in md and "**`†`**" in md

    def test_notes_match_the_source_grid(self):
        """The per-model notes AND the model-independent general notes are the
        source grid's "What changes the pick" bullets, verbatim — so a
        regeneration cannot silently drop a guardrail or a caveat."""
        grid = model_selection.load_grid()
        assert [(list(n.models), n.all_of, n.text) for n in grid.notes] == [
            ((list(rid), True, text) if isinstance(rid, tuple)
             else ([rid], False, text))
            for rid, text in EXPECTED_NOTES
        ]
        assert list(grid.general_notes) == EXPECTED_GENERAL_NOTES

    def test_general_notes_render_for_every_grid(self):
        """The general notes are not tied to a row: every render carries them."""
        for providers in (
            frozenset({"anthropic"}),
            frozenset({"anthropic", "zai"}),
            frozenset({"anthropic", "qwen"}),
            frozenset({"anthropic", "zai", "qwen"}),
            frozenset({"anthropic", "kimi"}),
        ):
            md = model_selection.render_grid(providers=providers)
            assert "What changes the pick:" in md
            for note in EXPECTED_GENERAL_NOTES:
                assert note in md, (providers, note)

    def test_comparison_notes_never_name_a_model_the_grid_lacks(self):
        """L-3: an Anthropic-only (or partial-vendor) grid renders the
        vendor-neutral Sonnet/Haiku notes but never a sentence comparing
        them with rows it does not show; the full grid renders both."""
        claude_only = model_selection.render_grid(providers=frozenset({"anthropic"}))
        assert "Sonnet 5.6** — at medium it codes close to" in claude_only
        assert "fastest and cheapest Claude" in claude_only
        for absent in ("GLM-5.3", "DeepSeek", "flash-tier vendor lanes"):
            assert absent not in claude_only, absent
        # z.ai only: GLM rows render, DeepSeek does not -> still no comparison
        zai_only = model_selection.render_grid(
            providers=frozenset({"anthropic", "zai"}))
        assert "flash-tier vendor lanes" not in zai_only
        every = frozenset(p for row in model_selection.load_grid().rows
                          for p in row.providers)
        full = model_selection.render_grid(providers=every)
        assert "sits below the flash-tier vendor lanes" in full
        # v0.2.112: no 5.6-vs-vendor comparison exists yet (day-one coverage),
        # so the retired "Sonnet 5.5 also trails GLM-5.3 and DeepSeek" sentence
        # must not survive in any grid.
        for md in (claude_only, zai_only, full):
            assert "also trails" not in md

    def test_only_the_newest_model_of_each_line_is_kept(self):
        """v0.2.112 (owner 2026-12-22): the 5.6 rows REPLACE the Opus 5.5 /
        Sonnet 5.5 rows; Haiku 5.5 and Fable 5.2 are still the newest of
        their lines and stay."""
        grid = model_selection.load_grid()
        models = [row.model for row in grid.rows]
        claude = [m for m in models if m in CLAUDE_ROWS]
        assert claude == list(CLAUDE_ROWS)
        assert {"Opus 5.6", "Sonnet 5.6", "Haiku 5.5", "Fable 5.2"} <= set(models)
        for retired in ("Opus 5.5", "Sonnet 5.5"):
            assert retired not in models
        # ... and neither is still offered as a row in ANY rendered grid.
        for providers in (frozenset({"anthropic"}),
                          frozenset({"anthropic", "zai", "qwen", "kimi"})):
            md = model_selection.render_grid(providers=providers)
            assert "| Opus 5.5 (" not in md and "| Sonnet 5.5 (" not in md

    def test_all_of_must_be_a_boolean(self, tmp_path):
        src = model_selection.GRID_PATH.read_text(encoding="utf-8")
        bad = src.replace("\nall_of = true\n", '\nall_of = "yes"\n', 1)
        assert bad != src
        path = tmp_path / "grid.toml"
        path.write_text(bad, encoding="utf-8")
        with pytest.raises(model_selection.GridError):
            model_selection.load_grid(path)

    def test_reach_via_names_shipped_agents_or_model_values(self):
        """Every gateway reach-via names agents that actually SHIP in
        templates/agents/module-gateway/ (pinned by listing the directory) —
        or, for a gateway row no shipped agent pins (GLM-5.3 since v0.2.110),
        gateway ids the router validates: the row's ``reach_via`` and every
        per-provider spelling beside it — and every Claude row names a
        `model:` value, not an agent."""
        import tomllib

        data = tomllib.loads(model_selection.GRID_PATH.read_text(encoding="utf-8"))
        shipped = {p.stem for p in
                   (Path(__file__).resolve().parent.parent
                    / "templates" / "agents" / "module-gateway").glob("*.md")}
        for row in data["row"]:
            if "anthropic" in row["providers"]:
                assert row["reach_via"].startswith("model: "), row
                continue
            if row["reach_via"].startswith("claude-gw/"):
                from model_router.routing import validate_model_id
                assert " / " not in row["reach_via"], row
                by_provider = row.get("reach_via_by_provider", {})
                stray = sorted(set(by_provider) - set(row["providers"]))
                assert not stray, (row["id"], stray)
                for spelling in (row["reach_via"], *by_provider.values()):
                    ok, reason, _ = validate_model_id(spelling)
                    assert ok, (spelling, reason)
                continue
            for agent in row["reach_via"].split(" / "):
                assert agent.strip() in shipped, (
                    f"reach-via names unshipped agent {agent!r}"
                )

    def test_glm_5_4_cells_are_all_measured(self):
        """v0.2.111 (owner 2026-12-15): GLM-5.4 is re-scored from own lanes,
        so the row's comment and note promise measured cells. Vision was the
        last assumed one until a benchmark covered it (v0.2.114). Neither
        text still claims the cells are GLM-5.3's carried over."""
        grid = model_selection.load_grid()
        row = next(r for r in grid.rows if r.id == "glm-5.4")
        assumed = [c for c, v in zip(grid.columns, row.scores) if v.endswith("*")]
        assert assumed == [], assumed
        note = next(n.text for n in grid.notes if n.models == ("glm-5.4",)
                    or list(n.models) == ["glm-5.4"])
        assert "carried over" not in note
        source = (Path(__file__).resolve().parent.parent / "vco_lib"
                  / "model_selection.toml").read_text(encoding="utf-8")
        assert "EVERY cell is GLM-5.3's" not in source


#: The two gateway spellings of GLM-5.3 — one per vendor that serves it.
GLM_ZAI = "claude-gw/glm-5.3[1m]"
GLM_QWEN = "claude-gw/qwen/glm-5.3[1m]"
_CELL = re.compile(r"`([^`]+)`")


def _rendered_name(row) -> str:
    return f"{row.model} †" if row.dagger else row.model


def _reach_via_cell(markdown: str, model: str) -> tuple[str, ...]:
    """The code spans of one row's reach-via cell (the first table cell)."""
    line = next(ln for ln in markdown.splitlines()
                if ln.startswith(f"| {model} ("))
    return tuple(_CELL.findall(line.split(" | ", 1)[0]))


class TestReachViaPerProvider:
    """v0.2.110 fix round (M-2): a row more than one vendor serves must name
    the spelling EACH reachable vendor routes. GLM-5.3 is served by z.ai and
    by the QwenCloud Token Plan, and the two spellings are not
    interchangeable: ``claude-gw/glm-5.3[1m]`` routes to z.ai, so on a machine
    with only a QwenCloud key it failed with a missing-key error."""

    @pytest.mark.parametrize("providers, expected", [
        (frozenset({"anthropic", "zai"}), (GLM_ZAI,)),
        (frozenset({"anthropic", "qwen"}), (GLM_QWEN,)),
        (frozenset({"anthropic", "zai", "qwen"}), (GLM_ZAI, GLM_QWEN)),
    ], ids=["zai-only", "qwen-only", "both-keys"])
    def test_the_glm_row_names_only_spellings_this_machine_can_route(
            self, providers, expected):
        from model_router.routing import Route, route

        md = model_selection.render_grid(providers=providers)
        assert _reach_via_cell(md, "GLM-5.3") == expected
        # ... and every spelling it names routes to a REACHABLE vendor.
        for spelling in _reach_via_cell(md, "GLM-5.3"):
            decision = route(spelling)
            assert isinstance(decision, Route) and decision.vendor is not None, (
                spelling, decision)
            assert decision.vendor.vendor_id in providers, (spelling, decision)

    def test_rows_without_per_provider_spellings_render_as_before(self):
        """One spelling per row, in the row's own ``reach_via`` — for every
        machine."""
        grid = model_selection.load_grid()
        plain = [row for row in grid.rows if not row.reach_via_by_provider]
        assert plain, "no row without per-provider spellings left to check"
        for providers in (frozenset({"anthropic", "zai", "qwen", "kimi"}),
                          frozenset({"anthropic", "qwen"})):
            md = model_selection.render_grid(providers=providers)
            for row in plain:
                if not set(row.providers) & providers:
                    continue
                assert _reach_via_cell(md, _rendered_name(row)) == (row.reach_via,), (
                    row.id, providers)

    def test_a_per_provider_spelling_may_only_name_a_serving_provider(
            self, tmp_path):
        """``reach_via_by_provider`` keys are providers the row serves: a key
        for a provider outside ``providers`` could never render, and would
        hide that the row's spelling for a REAL provider was never written."""
        src = model_selection.GRID_PATH.read_text(encoding="utf-8")
        bad = src.replace('reach_via_by_provider = { qwen = "claude-gw/qwen/glm-5.3[1m]" }',
                          'reach_via_by_provider = { kimi = "claude-gw/qwen/glm-5.3[1m]" }', 1)
        assert bad != src
        path = tmp_path / "grid.toml"
        path.write_text(bad, encoding="utf-8")
        with pytest.raises(model_selection.GridError) as excinfo:
            model_selection.load_grid(path)
        assert "'kimi'" in str(excinfo.value)

    def test_an_empty_per_provider_spelling_is_refused(self, tmp_path):
        src = model_selection.GRID_PATH.read_text(encoding="utf-8")
        bad = src.replace('reach_via_by_provider = { qwen = "claude-gw/qwen/glm-5.3[1m]" }',
                          'reach_via_by_provider = { qwen = "" }', 1)
        path = tmp_path / "grid.toml"
        path.write_text(bad, encoding="utf-8")
        with pytest.raises(model_selection.GridError):
            model_selection.load_grid(path)


class TestRegistry:
    def test_registry_exposes_the_key(self, tmp_path, monkeypatch):
        assert "MODEL_SELECTION_GRID" in materialize.REGISTRY
        key = materialize.REGISTRY["MODEL_SELECTION_GRID"]
        assert key.resolver is not None
        sentinel = "| sentinel grid |"
        monkeypatch.setattr(model_selection, "render_grid", lambda **_kw: sentinel)
        ctx = materialize.MaterializeContext(Path(tmp_path))
        assert key.resolver(ctx) == sentinel

    def test_rendered_grid_is_plain_markdown_safe_for_templates(self):
        """No placeholder token may hide inside the value: the materializer
        substitutes it into markdown bodies verbatim."""
        md = model_selection.render_grid(providers=frozenset({"anthropic"}))
        assert not materialize.PLACEHOLDER_RE.findall(md)
        assert md.startswith("Delegate to subagents")


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__, "-q"]))
