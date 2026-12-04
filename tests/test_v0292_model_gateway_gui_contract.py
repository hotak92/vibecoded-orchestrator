# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.92 WP-12 — cross-artefact contracts for the model gateway's GUI.

The GUI spans four languages, and three of the seams between them are
compile-time-invisible:

  * **Rust <-> Python** — `commands/model_gateway.rs` carries the gateway's
    port and state-file names as constants so a 5-second status poll does not
    spawn an interpreter. That is a deliberate class-C mirror under the
    repo's A>B>C rule, and a mirror without a parity test is just drift with
    a comment on it.
  * **TypeScript <-> Python** — the card's offered default model and the six
    slot keys it names in its warnings must be the same strings the writer
    uses, or the warning names a key the writer does not check.
  * **Template <-> renderer** — the model-routing section must be INVISIBLE
    on an install with no gateway. Not "short", not "hedged": absent.

Plus the R15 rule itself, asserted as a negative over the files that could
break it.
"""
from __future__ import annotations

import fnmatch
import json
import re
from pathlib import Path

import pytest

from tests.common.module_gateway import MODULE_GATEWAY_AGENT_FILES

REPO = Path(__file__).resolve().parent.parent
RUST = REPO / "launcher" / "src-tauri" / "src" / "commands" / "model_gateway.rs"
#: v0.2.95: the PORT half of the Rust mirror moved out of `model_gateway.rs`
#: into the crate the launcher AND the hub share, so the hub's supervisor and
#: `/services/status` stop holding their own answers (the latter hard-coded
#: 11436 and mis-reported every machine whose gateway had fallen back). The
#: Rust->Python pin below follows it: this is now the ONE Rust home for these
#: literals, and `model_gateway.rs` keeps only what only it uses.
RUST_PORTS = (
    REPO / "launcher" / "src-tauri" / "vct-launcher-core" / "src" / "services"
    / "model_gateway_port.rs"
)
PY = REPO / "vco_lib" / "vscode_settings.py"
TS = REPO / "launcher" / "src" / "lib" / "api" / "model_gateway.ts"
SVELTE = REPO / "launcher" / "src" / "routes" / "services" / "+page.svelte"
# The VS Code panel card moved out of the Services page into its own section
# component (GUI redesign 2026-12-04, left-menu layout).
SVELTE_VSCODE = REPO / "launcher" / "src" / "lib" / "services" / "GatewayVSCodeSection.svelte"
TEMPLATE = REPO / "templates" / "CLAUDE.md.template"
GATEWAY_CONFIG = REPO / "claude_mcp_servers" / "model_router" / "config.py"


def rust_const(name: str, path: Path = RUST) -> str:
    """The literal on the right of `const NAME: T = "...";` or `= 123;`.

    `path` defaults to the launcher command module; the port/service/basename
    constants live in `RUST_PORTS` since v0.2.95.
    """
    src = path.read_text(encoding="utf-8")
    m = re.search(rf"const {name}\s*:\s*[^=]+=\s*([^;]+);", src)
    assert m, f"{name} not found in {path.name}"
    return m.group(1).strip().strip('"')


def py_const(path: Path, name: str) -> str:
    src = path.read_text(encoding="utf-8")
    m = re.search(rf"^{name}\s*(?::[^=]+)?=\s*(.+)$", src, re.MULTILINE)
    assert m, f"{name} not found in {path.name}"
    return m.group(1).strip().strip('"')


# ---------------------------------------------------------------------------
# Rust <-> the gateway package
# ---------------------------------------------------------------------------


def test_rust_port_matches_the_gateway_default():
    assert rust_const("DEFAULT_GATEWAY_PORT", RUST_PORTS) == py_const(
        GATEWAY_CONFIG, "DEFAULT_PORT"
    )


@pytest.mark.parametrize(
    "rust_name,python_name,rust_path",
    [
        ("PID_BASENAME", "_PID_BASENAME", RUST),
        ("TOKEN_BASENAME", "_TOKEN_BASENAME", RUST),
        # v0.2.95: the two PORT files are shared with the hub, so they moved
        # to the shared crate. The pid and token files are the launcher's
        # alone and stayed.
        ("PORT_BASENAME", "_PORT_BASENAME", RUST_PORTS),
        ("LAST_PORT_BASENAME", "LAST_PORT_BASENAME", RUST_PORTS),
    ],
)
def test_rust_state_filenames_match_the_gateway_package(
    rust_name, python_name, rust_path
):
    assert rust_const(rust_name, rust_path) == py_const(GATEWAY_CONFIG, python_name)


def test_rust_port_env_name_is_the_one_the_gateway_reads():
    assert rust_const("PORT_ENV", RUST_PORTS) in GATEWAY_CONFIG.read_text(
        encoding="utf-8"
    )


def test_writer_default_port_matches_the_gateway_package():
    from vco_lib import vscode_settings as vs

    assert str(vs.DEFAULT_GATEWAY_PORT) == py_const(GATEWAY_CONFIG, "DEFAULT_PORT")


# ---------------------------------------------------------------------------
# TypeScript <-> Python
# ---------------------------------------------------------------------------


def test_frontend_default_model_matches_the_writer():
    from vco_lib import vscode_settings as vs

    ts = TS.read_text(encoding="utf-8")
    m = re.search(r"DEFAULT_GATEWAY_MODEL\s*=\s*'([^']+)'", ts)
    assert m, "DEFAULT_GATEWAY_MODEL not found in the frontend API module"
    assert m.group(1) == vs.DEFAULT_GATEWAY_MODEL


def test_frontend_first_party_rule_mirrors_the_writer():
    """(C)-tier parity pin for the GLM-never-default rule (USER RULING
    2026-09-08).

    The rule exists on both sides because the GUI validates the Default-model
    field on every keystroke — spawning Python per character to answer a
    three-substring question is not a trade worth making — and because the
    writer must refuse independently of any GUI. Two implementations means a
    parity test, and it pins the DATA the rule is made of: the namespace, the
    context suffix, and the two substrings. Drift makes the GUI accept what
    the writer then refuses (or worse, the reverse).
    """
    from vco_lib import vscode_settings as vs

    ts = TS.read_text(encoding="utf-8")
    for const, value in (
        ("GATEWAY_ID_PREFIX", vs.GATEWAY_ID_PREFIX),
        ("CONTEXT_1M_SUFFIX", vs.CONTEXT_1M_SUFFIX),
        ("FIRST_PARTY_ID_PREFIX", vs.FIRST_PARTY_ID_PREFIX),
        ("GATEWAY_SERVICE_NAME", vs.GATEWAY_SERVICE_NAME),
    ):
        m = re.search(rf"export const {const} = '([^']+)'", ts)
        assert m, f"{const} not found in the frontend API module"
        assert m.group(1) == value, f"{const} drifted from the writer"

    rule = re.search(
        r"export function isFirstPartyModelId\(.*?\n\}", ts, re.DOTALL
    )
    assert rule, "isFirstPartyModelId not found in the frontend API module"
    body = rule.group(0)
    for token in ("FIRST_PARTY_ID_PREFIX", "GATEWAY_ID_PREFIX", "CONTEXT_1M_SUFFIX"):
        assert token in body, f"the TS rule no longer consults {token}"
    # Review R1-5: a PREFIX test, case-folded BEFORE the namespace check.
    assert "startsWith(FIRST_PARTY_ID_PREFIX)" in body, (
        "the TS rule must test a prefix, not a substring — `glm-5.3-claude` "
        "passes `includes('claude')`"
    )
    assert "includes(" not in body, "a substring test is what R1-5 removed"
    assert body.index("toLowerCase()") < body.index("startsWith(GATEWAY_ID_PREFIX)"), (
        "case-fold BEFORE the namespace check, or `Claude-GW/glm-5.3` slips "
        "past it"
    )

    # And the two agree on the cases that matter, case by case.
    for model_id, expected in (
        ("claude-opus-5", True),
        ("claude-opus-5[1m]", True),
        ("Claude-Fable-5-1", True),
        ("claude-gw/claude-opus-5", False),
        ("claude-gw/glm-5.3", False),
        ("Claude-GW/glm-5.3", False),
        ("glm-5.3", False),
        ("glm-5.3-claude", False),
        ("", False),
    ):
        assert vs.is_first_party_model_id(model_id) is expected, model_id


def test_the_writer_refuses_a_vendor_default_at_both_write_paths(tmp_path):
    """The rule is enforced where a Default can be WRITTEN, not only where it
    is typed: a GUI is not a guard."""
    from vco_lib import vscode_settings as vs

    path = tmp_path / "User" / "settings.json"
    path.parent.mkdir(parents=True)
    path.write_text("{}\n", encoding="utf-8")

    explicit = vs.point_at_gateway(
        path, base_url="http://127.0.0.1:11436", token="synthetic", model="claude-gw/glm-5.3",
    )
    restored = vs.point_at_gateway(
        path,
        base_url="http://127.0.0.1:11436",
        token="synthetic",
        restore_env={vs.MODEL_KEY: "claude-gw/glm-5.3[1m]"},
    )
    for result in (explicit, restored):
        assert result["ok"], result
        assert result["refusal_reason"], "a refusal the user is never told about is the bug"
    block = json.loads(path.read_text(encoding="utf-8"))[vs.ENV_BLOCK_KEY]
    assert vs.MODEL_KEY not in block


def test_the_health_service_name_is_the_same_word_in_all_three_languages():
    """Review R1-7 leans on it: the GUI claims a start only when /health
    answered with THIS name, and the Rust starter decides "is this port mine?"
    the same way. Three copies of a literal, one gateway."""
    from vco_lib import vscode_settings as vs

    server = (
        REPO / "claude_mcp_servers" / "model_router" / "server.py"
    ).read_text(encoding="utf-8")
    # v0.2.95: the ONE Rust home for this word (shared by the launcher card and
    # the hub's supervisor, which compares it against `/health`'s answer).
    rust = RUST_PORTS.read_text(encoding="utf-8")
    ts = TS.read_text(encoding="utf-8")

    assert f'GATEWAY_SERVICE: &str = "{vs.GATEWAY_SERVICE_NAME}"' in rust
    assert f"GATEWAY_SERVICE_NAME = '{vs.GATEWAY_SERVICE_NAME}'" in ts

    # ── the gateway's own copy ────────────────────────────────────────────
    # CROSS-LANE (v0.2.94): the gateway declares the word once, as
    # `model_router.config.SERVICE_NAME`, and `server.py` emits
    # `"service": SERVICE_NAME` — so the quoted literal is no longer in
    # server.py. Both states are pinned so the test cannot go vacuous at the
    # merge, and the match is LINE-ANCHORED on the declaration: server.py
    # still spells the name in a help string
    # (`vct-model-gateway --print-token-path`), so a bare substring test
    # would stay green while /health answered with something else.
    gw_config = GATEWAY_CONFIG.read_text(encoding="utf-8")
    if re.search(r"^SERVICE_NAME\s*(?::[^=]+)?=", gw_config, re.MULTILINE):
        assert py_const(GATEWAY_CONFIG, "SERVICE_NAME") == vs.GATEWAY_SERVICE_NAME, (
            "model_router.config.SERVICE_NAME and the writer's "
            "GATEWAY_SERVICE_NAME are different words; the GUI would never "
            "recognise the gateway it just started"
        )
        assert '"service": SERVICE_NAME' in server, (
            "config.py declares SERVICE_NAME but /health does not emit it — "
            "the constant and the answered word have drifted apart"
        )
    else:
        assert f'"service": "{vs.GATEWAY_SERVICE_NAME}"' in server, (
            "the health payload no longer carries the word every reader "
            "identifies this daemon by"
        )


def test_the_port_file_names_match_their_owners_on_both_sides():
    """Review R2-2. Three processes resolve the gateway's port from the same
    two files; a basename that drifts silently splits them."""
    from vco_lib import vscode_settings as vs

    assert vs.PORT_BASENAME == py_const(GATEWAY_CONFIG, "_PORT_BASENAME").strip('"')
    # The gateway spells its env name inline rather than as a constant, so
    # this pins the literal it actually reads (since v0.2.102 W6-R5FIX
    # through the one env-int reader, vco_lib.env_values.env_int).
    assert (
        f'env_int("{vs.PORT_ENV}"'
        in GATEWAY_CONFIG.read_text(encoding="utf-8")
    ), "the writer would honour a pin the gateway does not read"

    # v0.2.95: one Rust home for both basenames — the launcher WRITES the
    # last-port record and the hub's supervisor READS it, so a per-crate copy
    # was a record one of them could stop finding.
    rust = RUST_PORTS.read_text(encoding="utf-8")
    assert f'PORT_BASENAME: &str = "{vs.PORT_BASENAME}"' in rust
    assert f'LAST_PORT_BASENAME: &str = "{vs.LAST_PORT_BASENAME}"' in rust, (
        "the launcher writes the last-port record and the writer reads it; "
        "two names means the record is never found"
    )
    # The fallback range stayed in the launcher command module: only the
    # start path consults it, and the hub never starts a gateway on a
    # port of its own choosing.
    rust = RUST.read_text(encoding="utf-8")

    # ── the collision fallback range, on both sides ───────────────────────
    # CROSS-LANE CONTRACT (v0.2.94): the launcher moves a start off an
    # occupied port through 11460..11468, and the gateway lane is teaching
    # `model_router` to do the same on EADDRINUSE. Two ranges would mean the
    # daemon binding a port the launcher never looks at.
    #
    # It sits at 11460 because a fallback must never hand the gateway a port
    # another VCO service OWNS, and a bindable-right-now probe cannot see
    # that hazard — the collision surfaces later, when the reserved service
    # starts and cannot bind its own address. Claimed: 11435 ollama, 11436
    # the gateway's own default, 11438 RL container-internal, 11439 legacy
    # RL, 11440 code-embed, 11442 ORCHESTRATOR_ROOT_RL_PORT, 11443
    # GLOBAL_RL_PORT, 11450 module-manifest example, 11500..11900 the
    # per-project RL window.
    assert "FALLBACK_PORT_RANGE: std::ops::RangeInclusive<u16> = 11460..=11468" in rust, (
        "the launcher's fallback range moved; the gateway mirrors these digits"
    )

    gw_src = GATEWAY_CONFIG.read_text(encoding="utf-8")
    if "FALLBACK_PORT_RANGE" in gw_src:
        assert "range(11460, 11469)" in gw_src or "11460, 11469" in gw_src, (
            "model_router.config.FALLBACK_PORT_RANGE must be 11460..11468 "
            "inclusive — the same nine ports the launcher tries"
        )
    else:
        # The gateway lane has not landed its half yet. This branch is a
        # NARROW guard, not a proof: it catches the two shapes that would
        # make the comparison above silently stop happening — a divergent
        # range spelled without the constant, and a bind-retry loop landing
        # in `__main__.py` (where lane A's fallback lives) with no constant
        # in `config.py` to compare against.
        assert "11460" not in gw_src, (
            "model_router names port 11460 without a FALLBACK_PORT_RANGE "
            "constant — the two sides' ranges can no longer be compared by "
            "name; re-point this test at whatever it declares"
        )
        gw_main = (
            REPO / "claude_mcp_servers" / "model_router" / "__main__.py"
        ).read_text(encoding="utf-8")
        assert "EADDRINUSE" not in gw_main, (
            "the gateway grew a bind-retry path while config.py declares no "
            "FALLBACK_PORT_RANGE — the launcher's 11460..=11468 is then "
            "unpinned against whatever ports that loop actually tries"
        )


def test_the_export_carries_the_tombstones_key_the_gateway_reads():
    """CROSS-LANE CONTRACT (v0.2.94): the gateway's seed fallback must not
    advertise a `[1m]` companion for a row this machine deleted, and the only
    way it learns about a deletion is this key. Named here so a rename on
    either side is a red test rather than a silently ignored list."""
    builder = (
        REPO
        / "launcher"
        / "src-tauri"
        / "vct-launcher-core"
        / "src"
        / "db"
        / "chat_model_context.rs"
    ).read_text(encoding="utf-8")
    assert '"tombstones".into()' in builder, "the export builder no longer emits it"
    assert "pub fn export_document(" in builder
    exporter = (
        REPO / "launcher" / "src-tauri" / "src" / "commands" / "chat_model_context.rs"
    ).read_text(encoding="utf-8")
    assert "list_chat_model_context_tombstones()" in exporter, (
        "the file export must SOURCE the list, not emit an empty one"
    )


def test_frontend_slot_key_list_matches_the_writer():
    from vco_lib import vscode_settings as vs

    ts = TS.read_text(encoding="utf-8")
    block = re.search(r"SLOT_OVERRIDE_KEYS = \[(.*?)\]", ts, re.DOTALL)
    assert block, "SLOT_OVERRIDE_KEYS not found in the frontend API module"
    ts_keys = set(re.findall(r"'([A-Z_]+)'", block.group(1)))
    assert ts_keys == set(vs.SLOT_OVERRIDE_KEYS), (
        "the card warns about a different key set than the writer checks; "
        "one of them would then miss a slot override silently"
    )


def test_the_gate_is_default_OFF_on_BOTH_sides():
    """The default-active gate must stay default-OFF, or the GUI lies.

    The template renderer resolves active modules in Python
    (`_DEFAULT_ACTIVE_MODULES`). Its former Rust mirror — the
    `is_project_module_active` command with its
    `ORCHESTRATOR_BUNDLED_DEFAULT_ACTIVE_MODULES` backfill — was REMOVED in
    v0.2.102 (owner decision 2026-10-08: zero callers after the Diagrams
    tab went), so nothing on the Rust side can seed a default-active row
    any more. If `model_gateway` were added to the Python list (or the
    Rust backfill command were resurrected), a checkbox could show ON over
    a CLAUDE.md with no routing section — and the whole "an install with
    no gateway reads nothing about GLM" guarantee would depend on which
    side you asked.
    """
    from vco_lib.project_init import _DEFAULT_ACTIVE_MODULES

    assert "model_gateway" not in _DEFAULT_ACTIVE_MODULES

    rust = (
        REPO / "launcher" / "src-tauri" / "src" / "commands" / "module_enabled.rs"
    ).read_text(encoding="utf-8")
    # The declaration, not the name: historical comments in the file may
    # mention the removed const, but a live `const ... : &[&str]` is a
    # resurrection.
    assert not re.search(
        r"ORCHESTRATOR_BUNDLED_DEFAULT_ACTIVE_MODULES\s*:\s*&\[&str\]", rust
    ), (
        "the Rust default-active backfill was removed with "
        "`is_project_module_active` in v0.2.102; a resurrection needs this "
        "test re-pointed at the new list"
    )
    assert "pub async fn is_project_module_active" not in rust, (
        "the `is_project_module_active` Tauri command was removed in "
        "v0.2.102 (zero callers); wire a consumer first if it returns"
    )


def test_frontend_module_name_matches_the_template_gate():
    ts = TS.read_text(encoding="utf-8")
    m = re.search(r"ROUTING_GUIDANCE_MODULE\s*=\s*'([a-z_]+)'", ts)
    assert m, "ROUTING_GUIDANCE_MODULE not found"
    gate = m.group(1)
    assert f"{{{{#if_module_active {gate}}}}}" in TEMPLATE.read_text(encoding="utf-8"), (
        "the GUI toggle writes a project_modules row for a module name the "
        "template does not gate on — the toggle would do nothing visible"
    )


# ---------------------------------------------------------------------------
# R15 — asserted as a negative over every file that could break it
# ---------------------------------------------------------------------------


SLOT_KEYS = (
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_DEFAULT_FABLE_MODEL",
    "ANTHROPIC_SMALL_FAST_MODEL",
    "CLAUDE_CODE_SUBAGENT_MODEL",
)


def test_no_wp12_file_ever_assigns_a_tier_or_subagent_slot():
    """Naming a slot key is fine (warnings, removal lists). ASSIGNING is not.

    The pattern searched for is the key immediately followed by an
    assignment — `block["KEY"] = ...`, `KEY: value`, `KEY=value` — which is
    what writing one into the env block would look like in any of these
    languages.
    """
    offenders: list[str] = []
    for path in (PY, RUST, TS, SVELTE, SVELTE_VSCODE, TEMPLATE):
        text = path.read_text(encoding="utf-8")
        for key in SLOT_KEYS:
            for m in re.finditer(
                rf'(\["{key}"\]\s*=|\'{key}\'\s*:|"{key}"\s*:|\b{key}\s*=)', text
            ):
                line = text[: m.start()].count("\n") + 1
                offenders.append(f"{path.name}:{line}: {m.group(0)}")
    assert not offenders, (
        "WP-12 must never write a tier or subagent slot — the name a model is "
        f"dispatched under has to be the model that answers. Found: {offenders}"
    )


def test_default_model_offered_by_the_gui_is_first_party():
    """USER RULING 2026-09-08: a vendor model is never the Default.

    It was `claude-gw/glm-5.3` here until the panel-restart incident, and
    that pre-selection is how the value reached a real settings.json. The
    Default is the restart fallback, so it names a model that answers under
    its own name at api.anthropic.com — the picker is where vendor models
    belong.
    """
    from vco_lib import vscode_settings as vs

    assert vs.is_first_party_model_id(vs.DEFAULT_GATEWAY_MODEL)
    for banned in ("glm", "flash", vs.GATEWAY_ID_PREFIX):
        assert banned not in vs.DEFAULT_GATEWAY_MODEL.lower()


def test_template_never_makes_flash_a_default():
    """Flash ships documented and gated — never a DEFAULT.

    The per-task flash guardrails live in the rendered model-selection grid
    ({{MODEL_SELECTION_GRID}}), the single home for per-task routing: the
    template keeps the placeholder (plus the GLM routing rule and the window
    capacity table that name flash), and rendering the grid with the z.ai
    provider reachable must carry the guardrails themselves. What is
    forbidden is flash being a DEFAULT anywhere.
    """
    from vco_lib import model_selection

    text = TEMPLATE.read_text(encoding="utf-8")
    assert "glm-5.3-flash" in text, "flash is documented, with guardrails"
    assert "{{MODEL_SELECTION_GRID}}" in text, (
        "the per-task guardrails now ship in the model-selection grid; the "
        "placeholder must be present in the gateway block"
    )
    assert "not the flash variant" in text

    # Render the grid with the z.ai provider reachable — the injectable
    # `providers` set bypasses the key probe exactly as in
    # tests/test_model_selection_grid.py. The flash row (and so the flash note)
    # renders only when z.ai is reachable.
    grid = model_selection.render_grid(providers=frozenset({"anthropic", "zai"}))
    for guardrail in (
        "behind a verifier",
        "retries help it, more effort does not",
        "shared-component extractions",
        "unsupervised writes to a green test suite",
    ):
        assert guardrail in grid, (
            f"flash guardrail {guardrail!r} is missing from the rendered "
            "model-selection grid"
        )


def test_the_fabricated_swebench_figure_is_not_propagated():
    """A widely-circulating "Flash = 92% SWE-bench Verified" number is not on
    the leaderboard it cites. It may appear ONLY in the sentence telling
    readers not to propagate it."""
    text = TEMPLATE.read_text(encoding="utf-8")
    for match in re.finditer(r"92%[^\n]*SWE-bench", text):
        line_start = text.rfind("\n", 0, match.start()) + 1
        line = text[line_start : text.find("\n", match.start())]
        assert "Do not propagate" in line, (
            f"the fabricated figure appears outside its warning: {line!r}"
        )


# ---------------------------------------------------------------------------
# The template gate
# ---------------------------------------------------------------------------


def render(active: set[str]) -> str:
    from vco_lib.project_init import render_conditional_blocks

    return render_conditional_blocks(
        TEMPLATE.read_text(encoding="utf-8"), active_modules=active
    )


def test_no_gateway_means_no_word_about_vendor_models():
    """LEAVE-ALONE: an install with no gateway reads nothing about GLM."""
    out = render({"some_module"}).lower()
    for token in ("glm", "claude-gw", "model routing", "artificial analysis"):
        assert token not in out, (
            f"{token!r} reached a project with no gateway configured; the "
            "section must be absent, not merely hedged"
        )


def test_gateway_active_renders_the_routing_section():
    out = render({"some_module", "model_gateway"})
    assert "## Model routing" in out
    assert "CLAUDE_CODE_SUBAGENT_MODEL" in out, (
        "the no-slot-remap rule has to name the keys it forbids"
    )
    assert "{{#if_module" not in out and "{{/if_module" not in out
    # v0.2.103 (plan item 12): the vendor-lane prose is provider-conditional
    # — with no vendor key the gateway section carries the shared rules and
    # the grid placeholder, but no lane and no GLM routing rule. (The window
    # mechanics paragraph keeps its glm/qwen spellings: they are the shipped
    # seed table's rows cited as id-spelling EXAMPLES, applicable to every
    # vendor's `[1m]` suffix, not model-selection guidance.)
    assert "- **The z.ai lane**" not in out
    assert "When you route to GLM" not in out


def test_gateway_with_a_vendor_key_renders_that_vendor_s_lane():
    """The provider-conditional prose follows the keys the user holds
    (owner ruling 2026-10-14: guidance names only callable models)."""
    out = render({"some_module", "model_gateway", "provider_zai",
                  "provider_glm"})
    assert "claude-gw/glm-5.3" in out
    assert "- **The z.ai lane**" in out
    assert "When you route to GLM" in out
    assert "The qwen-vendor lane" not in out
    assert "The kimi-vendor lane" not in out
    assert "{{#if_module" not in out and "{{/if_module" not in out


def test_the_section_is_the_only_difference_it_makes():
    """A project without the module renders EXACTLY what it rendered before.

    Adding lines to this template widens the diff against every existing
    project's `CLAUDE.md.reference.md` sidecar, which is what drives the
    `template_review_pending` deferral. Gating the whole section means
    projects that do not opt in see no churn at all.
    """
    off = render(set())
    assert "Model routing" not in off
    # v0.2.102: the diagrams conditional section was removed with the
    # diagrams integrations, so `model_gateway` is the ONLY conditional
    # block left — a render with the (historical) `diagrams` id is
    # byte-identical to an empty module set.
    assert render({"some_module"}) == off


def test_the_conditional_blocks_are_not_nested():
    """The renderer raises on nesting; a malformed template would break EVERY
    project's install, not just gateway users."""
    from vco_lib.project_init import render_conditional_blocks

    for mods in (set(), {"some_module"}, {"model_gateway"}, {"some_module", "model_gateway"}):
        render_conditional_blocks(
            TEMPLATE.read_text(encoding="utf-8"), active_modules=mods
        )


# ---------------------------------------------------------------------------
# v0.2.96 WP-10 — the gated agent definitions (templates/agents/module-gateway/)
# ---------------------------------------------------------------------------

GATED_AGENTS_DIR = REPO / "templates" / "agents" / "module-gateway"
FREE_AGENTS_DIR = REPO / "templates" / "agents" / "free"


def _frontmatter_model(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    m = re.search(r"^model:\s*(\S+)\s*$", text, re.MULTILINE)
    assert m, f"no `model:` frontmatter line in {path.name}"
    return m.group(1)


def test_shipped_gateway_agents_pin_to_the_router_namespace():
    """The gated set's frontmatter model ids are `GATEWAY_NAMESPACE` + a
    bare id the router actually catalogs — derived in THIS test from
    vendors.py + the context-window seed, never hardcoded, so a renamed
    namespace or model turns this red instead of shipping a dead id.

    The spawn-broken case is self-surfacing ONLY if the id is real: an id
    the router never cataloged fails at spawn with nothing to compare
    against. That is why the pin reads the registry, not the template.
    """
    from model_router.routing import advertised_id
    from model_router.vendors import GATEWAY_NAMESPACE, VENDORS

    seed = json.loads(
        (
            REPO / "claude_mcp_servers" / "model_router"
            / "chat_model_context.seed.json"
        ).read_text(encoding="utf-8")
    )["models"]

    # (vendor row, bare model id) per delivered definition. Everything the
    # id must satisfy is then read OFF the registry — the namespace, the
    # context-window row, and whether the row actually publishes it — so a
    # renamed namespace, a dropped catalog entry, or an id that only ever
    # existed in this test turns red instead of shipping a dead id.
    lanes = {
        "glm-implementer.md": ("zai", "glm-5.3"),
        "glm-implementer-high.md": ("zai", "glm-5.3"),
        "glm-reviewer.md": ("zai", "glm-5.3"),
        "glm-planner.md": ("zai", "glm-5.3"),
        "glm-flash-researcher.md": ("zai", "glm-5.3-flash"),
        "deepseek-implementer.md": ("qwen", "deepseek-v4.1-flash-1017"),
        "qwen-implementer.md": ("qwen", "qwen4-max-preview"),
        "qwen-implementer-high.md": ("qwen", "qwen4-max-preview"),
        "deepseek-researcher.md": ("qwen", "deepseek-v4.1-flash-1017"),
        "qwen-flash-sweeper.md": ("qwen", "qwen3.8-flash"),
        "kimi-implementer.md": ("kimi", "k3.1-pro"),
        "kimi-reviewer.md": ("kimi", "k3.1-pro"),
    }

    # The z.ai rows ride the shared namespace every panel rule keys on; the
    # qwen row extends it, which is why the ids are derived per row rather
    # than assembled from one constant.
    assert VENDORS["zai"].namespace == GATEWAY_NAMESPACE

    for vendor_id, bare in lanes.values():
        vendor = VENDORS[vendor_id]
        assert bare in seed, f"{vendor_id}/{bare} has no context-window row"
        # `verified_ids` is the stricter of the two: a row that sets it is
        # saying every OTHER id it lists answers as a different model, so
        # only those ids are ever offered.
        offered = vendor.verified_ids or vendor.static_ids
        assert bare in offered, (
            f"{bare} is not in {vendor_id}'s offered set ({offered}) — "
            "the picker would never offer the model this lane names"
        )

    # The expected id is the PUBLISHED id, computed by the router's own
    # `advertised_id` from the same seed flag the catalog reads — not the bare
    # id plus a suffix spelled here. Two things depend on it and only one is
    # cosmetic:
    #
    #   * the picker offers exactly this string, so a definition naming
    #     anything else is a lane the user cannot select;
    #   * the client sizes its context window from the ID (measured
    #     2026-09-28: `claude-gw/glm-5.3` -> 200000, `…[1m]` -> 1000000, and
    #     the same pair for `claude-gw/qwen/qwen3.8-max`), so a bare id
    #     starves the lane of 800K of window and auto-compacts it near 169K
    #     while the picker advertises 1M.
    #
    # Deriving it here means a seed row whose `window_1m` flips turns this red
    # until the definition follows.
    expected = {
        name: advertised_id(
            VENDORS[vendor_id], bare, one_m=bool(seed[bare]["window_1m"]),
        )
        for name, (vendor_id, bare) in lanes.items()
    }
    # The shared tuple IS the delivered set, and the engine enumerates the
    # directory with a glob — pin the two together, so a file dropped into
    # module-gateway/ without a pin here (or a stale tuple entry) is red
    # instead of silently uncovered.
    assert sorted(MODULE_GATEWAY_AGENT_FILES) == sorted(
        p.name for p in GATED_AGENTS_DIR.glob("*.md")
    ), "tests/common/module_gateway.py drifted from the shipped directory"
    assert sorted(expected) == sorted(MODULE_GATEWAY_AGENT_FILES)
    for name, want in expected.items():
        got = _frontmatter_model(GATED_AGENTS_DIR / name)
        assert got == want, (
            f"{name} frontmatter says {got!r}, the router "
            f"catalog says {want!r}"
        )


def test_the_gated_dir_is_outside_the_free_bucket():
    """Placement verdict (survey §6): the gated set NEVER sits in `free/` —
    that bucket ships unconditionally and would put `claude-gw/*` ids on
    stock installs. Guarded from both sides: every gated definition exists
    in module-gateway/ and no free/ file names a gateway id."""
    for name in MODULE_GATEWAY_AGENT_FILES:
        assert (GATED_AGENTS_DIR / name).is_file(), (
            f"{name} must exist in templates/agents/module-gateway/"
        )
        assert not (FREE_AGENTS_DIR / name).exists()
    for free_file in FREE_AGENTS_DIR.glob("*.md"):
        text = free_file.read_text(encoding="utf-8")
        assert "claude-gw/" not in text, (
            f"{free_file.name} is in the UNCONDITIONAL free bucket but "
            "names a claude-gw/ id — stock installs would receive it"
        )


def test_the_definition_name_guidance_renders_inside_the_gate_only():
    """The spawn-by-definition-name sentence ships with the routing section:
    present when model_gateway is active, absent otherwise (the existing
    no-vendor-words test catches the leak half; this pins the presence
    half, so the guidance cannot be dropped from the gated render either).

    v0.2.103 (plan item 12): the @names live in the provider-conditional
    lane bullets — the presence half now renders with the provider features
    on, exactly the set a machine whose keys all resolve produces."""
    at_names = [f"@{n.removesuffix('.md')}" for n in MODULE_GATEWAY_AGENT_FILES]
    on = render({"some_module", "model_gateway", "provider_zai",
                 "provider_qwen", "provider_kimi", "provider_glm"})
    for at_name in at_names:
        assert at_name in on
    assert "cannot carry `claude-gw/*` ids" in on
    off = render({"some_module"})
    for at_name in at_names:
        assert at_name not in off
    # And with the gateway on but no vendor key, no @name renders either.
    gateway_only = render({"some_module", "model_gateway"})
    for at_name in at_names:
        assert at_name not in gateway_only


# ---------------------------------------------------------------------------
# Delivery (R17 check 1): how the template actually reaches a user
# ---------------------------------------------------------------------------


def test_claude_md_template_is_not_a_bundle_glob_file():
    """VERIFIED, not assumed: `bundle_globs` does not match this template.

    It ships through `_PROJECT_LEVEL_TEMPLATES` instead, which has different
    already-damaged semantics (a `.reference.md` sidecar plus
    `template_review_pending`, NOT `bundle_user_modified_preserved` and NOT
    an overwrite). Asserting the negative keeps a future reader from
    answering the delivery question with the wrong mechanism.
    """
    from vco_lib.bundle_globs import hook_globs, script_patterns

    name = "CLAUDE.md.template"
    for pattern in (*hook_globs(), *script_patterns()):
        assert not fnmatch.fnmatch(name, pattern), (
            f"{name} unexpectedly matches bundle glob {pattern!r}"
        )


def test_claude_md_template_is_enumerated_as_a_project_level_template():
    from vco_lib.project_init import _PROJECT_LEVEL_TEMPLATES

    names = [entry[0] for entry in _PROJECT_LEVEL_TEMPLATES]
    assert "CLAUDE.md.template" in names


def test_render_claude_md_is_the_path_the_gui_toggle_uses(tmp_path):
    """The module toggle's re-render is what actually lands the section.

    If this function stopped merging the managed region the GUI toggle would
    become a row in a table with no visible effect. (v0.2.100 WP-18 retarget:
    the old check read the docstring, which moved with the body to
    ``vco_lib.project_templates``; the claim is now proven by BEHAVIOUR — the
    managed body is replaced and user content outside the markers survives.
    ``install-bundle --update`` re-renders the same region since v0.2.100.)
    """
    from vco_lib.project_init import MANAGED_REGION_CLOSE, render_claude_md

    orch = tmp_path / "orch"
    (orch / "templates").mkdir(parents=True)
    (orch / "templates" / "CLAUDE.md.template").write_text(
        "# {{PROJECT_NAME}}\nNEW BODY\n", encoding="utf-8")
    project = tmp_path / "proj"
    project.mkdir()
    render_claude_md(project, orchestrator_root=orch, project_name="proj")
    live = project / "CLAUDE.md"
    live.write_text(live.read_text(encoding="utf-8").replace("NEW BODY", "OLD BODY")
                    + "\nuser tail\n", encoding="utf-8")
    render_claude_md(project, orchestrator_root=orch, project_name="proj")
    text = live.read_text(encoding="utf-8")
    assert "NEW BODY" in text and "OLD BODY" not in text
    assert text.split(MANAGED_REGION_CLOSE, 1)[1].strip() == "user tail"


# ---------------------------------------------------------------------------
# The Rust card contract the frontend types mirror
# ---------------------------------------------------------------------------


def test_status_payload_fields_match_the_typescript_interface():
    rust = RUST.read_text(encoding="utf-8")
    block = re.search(
        r"pub struct ModelGatewayStatus \{(.*?)\n\}", rust, re.DOTALL
    )
    assert block, "ModelGatewayStatus not found"
    rust_fields = set(re.findall(r"^\s*pub (\w+):", block.group(1), re.MULTILINE))

    ts = (REPO / "launcher" / "src" / "lib" / "types" / "model-gateway.ts").read_text(
        encoding="utf-8"
    )
    ts_block = re.search(r"interface ModelGatewayStatus \{(.*?)\n\}", ts, re.DOTALL)
    assert ts_block, "ModelGatewayStatus interface not found"
    ts_fields = set(re.findall(r"^\s*(\w+)[?]?:", ts_block.group(1), re.MULTILINE))

    assert rust_fields == ts_fields, (
        "the status payload and its TypeScript mirror disagree; a field the "
        "card reads but Rust never sends renders as undefined with no error"
    )


def test_health_payload_documents_exactly_what_the_gateway_emits():
    """The card's health struct must not claim fields the gateway never sends.

    The gateway's own docstring is the contract (`health_handler`), and it is
    pinned on its side by `test_health_reports_exactly_the_documented_fields`.
    """
    server = (
        REPO / "claude_mcp_servers" / "model_router" / "server.py"
    ).read_text(encoding="utf-8")
    rust = RUST.read_text(encoding="utf-8")
    block = re.search(r"pub struct GatewayHealth \{(.*?)\n\}", rust, re.DOTALL)
    assert block
    for field in re.findall(r"^\s*pub (\w+):", block.group(1), re.MULTILINE):
        assert f'"{field}"' in server, (
            f"the status card declares a health field `{field}` the gateway "
            "never emits"
        )


def test_seed_and_default_model_agree():
    seed = json.loads(
        (
            REPO / "claude_mcp_servers" / "model_router" / "chat_model_context.seed.json"
        ).read_text(encoding="utf-8")
    )
    from vco_lib import vscode_settings as vs

    row = seed["models"].get(vs.DEFAULT_GATEWAY_MODEL)
    assert row, f"{vs.DEFAULT_GATEWAY_MODEL} is not a row in the shipped seed"
    assert row["vendor"] == vs.FIRST_PARTY_VENDOR


def test_the_two_vscode_keys_are_the_names_the_extension_reads():
    """The whole contract with VS Code is two strings.

    If either changes, the extension stops seeing VCO's routing and nothing
    errors — the panel quietly keeps whatever it had. So they are asserted
    literally, in the writer AND in the copy the card shows the user, rather
    than being treated as internal names anyone may rename.
    """
    from vco_lib import vscode_settings as vs

    assert vs.ENV_BLOCK_KEY == "claudeCode.environmentVariables"
    assert vs.LOGIN_PROMPT_KEY == "claudeCode.disableLoginPrompt"
    assert set(vs.MANAGED_SETTINGS_KEYS) == {vs.ENV_BLOCK_KEY, vs.LOGIN_PROMPT_KEY}, (
        "reset_native removes MANAGED_SETTINGS_KEYS; if that set ever drifts "
        "from these two, the reset either strands the panel (login prompt "
        "left suppressed) or deletes something that is not ours"
    )
    svelte = SVELTE_VSCODE.read_text(encoding="utf-8")
    for key in (vs.ENV_BLOCK_KEY, vs.LOGIN_PROMPT_KEY):
        assert key in svelte, (
            f"the card tells the user it writes exactly two keys; {key} is "
            "not among the ones it names"
        )
