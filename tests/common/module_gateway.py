# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The delivered module-gateway agent file set — the ONE home (v0.2.96).

`templates/agents/module-gateway/` ships only to projects whose
`model_gateway` module row says active; the engine enumerates it with a
glob (`vco_lib/project_init.py`, `sorted(gateway_agents_src.glob("*.md"))`),
so adding or removing a definition needs zero engine change. The TESTS,
however, name the set explicitly (delivery legs copy it into a fake
orchestrator; contract pins assert on each file), and two files grew
hardcoded copies of the tuple in the WP-10 wave. When the set moved from
the pair to the four-role set (owner ruling 2026-09-21: glm-reviewer is
THE review lane, glm-flash-reviewer retired, flash keeps
research/investigation), and again when the qwen-vendor lanes were added
(owner ruling 2026-09-28), every copy would have needed the same edit —
this module is why they don't.

One constant, imported by every test that names the gated set:
`test_install_bundle.py` (ModuleGatewayAgentDeliveryTests),
`test_install_bundle_standalone.py` (launcher-less non-delivery),
`test_v0292_model_gateway_gui_contract.py` (namespace pin, bucket pin,
guidance-render pin). The pin test also asserts the tuple equals the
directory's actual `*.md` listing, so the tuple cannot silently cover
less than the glob ships.
"""

from __future__ import annotations

#: The gated definitions this version ships, in catalog order
#: (strong tier first, flash last). Byte-identical delivery contract:
#: these files carry hardcoded `claude-gw/*` frontmatter ids and land
#: with no placeholder expansion.
#:
#: The z.ai block is the review/planning lane; the qwen-vendor block
#: (owner ruling 2026-09-28) is execution and research, and deliberately
#: carries NO reviewer or planner definition: those roles stay on GLM and
#: on the Anthropic tiers. `qwen3.6-flash` gets no definition at all.
#:
#: v0.2.101: two qwen lanes were folded away — `qwen-flash-researcher`
#: into `deepseek-researcher` (its cheap-bulk-research brief) and
#: `qwen-flash-implementer` into `qwen-flash-sweeper` (its
#: mechanical-edits brief). The set is now eight; the retired files are
#: removed on the next bundle update (an edited copy after a backup).
#:
#: v0.2.102: the kimi-vendor block (Kimi K3 then; K3.1 Pro, `claude-gw/kimi/k3.1-pro[1m]`,
#: since the owner ruling of 2026-11-10) adds an implementer and a reviewer.
#: v0.2.110 (owner 2026-12-06): every vendor lane runs at ``medium`` only —
#: the ``-high`` implementer siblings were retired, leaving ten definitions.
#: v0.2.114 (owner 2026-12-30): ``kimi-flash-researcher`` on Kimi K3.2 Flash makes eleven.
#: Every gated definition also passes the per-vendor
#: key leg (`module_gated_delivery.select_gateway_agents`); the suite's
#: conftest answers "every key resolves" unless a test says otherwise.
MODULE_GATEWAY_AGENT_FILES: tuple[str, ...] = (
    "glm-implementer.md",
    "glm-reviewer.md",
    "glm-planner.md",
    "glm-flash-researcher.md",
    "deepseek-implementer.md",
    "qwen-implementer.md",
    "deepseek-researcher.md",
    "qwen-flash-sweeper.md",
    "kimi-implementer.md",
    "kimi-reviewer.md",
    "kimi-flash-researcher.md",
)
