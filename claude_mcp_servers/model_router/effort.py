# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Per-(vendor, model) effort translation — the data table and the one rewrite.

Claude Code carries its reasoning-effort selector in ONE of two places, and
which one depends on the build:

* current builds send ``output_config.effort`` (a string: ``low`` / ``medium``
  / ``high`` / ``xhigh`` / ``max``) alongside an adaptive ``thinking`` block;
* older builds send only ``thinking.budget_tokens`` (an integer).

The gateway used to forward BOTH untouched. That is correct for the
first-party route and for every vendor model whose accepted effort set is a
superset of what the client sends — but it is a hard failure on one measured
route (parity audit 2026-10-03, gap 1): ``claude-gw/qwen/glm-5.3`` at effort
``medium`` — the owner's DEFAULT subagent effort — returns

    HTTP 400  {"code":"InvalidParameter",
               "message":"'reasoning_effort' must be one of: 'low','high','max'"}

(live capture ``tests/fixtures/model_router/medium-qwen-glm.body``), relayed
verbatim, because QwenCloud's Anthropic endpoint accepts only ``low``/``high``/
``max`` for glm-5.3 and ERRORS on anything else. The same ``medium`` succeeds
on the z.ai route (``medium-zai-glm.body``) and on qwen3.8-max
(``medium-qwen-max.body``) — so the accepted set is a property of the
(vendor, model) PAIR, never of the model name alone. glm-5.3 is glm-5.3, but
z.ai answers ``medium`` and QwenCloud rejects it.

The rule this module implements, and the owner rules behind it
----------------------------------------------------------------
* **Only rewrite a value the vendor would REJECT.** An accepted value is left
  BYTE-IDENTICAL — the gateway is a proxy, and a cosmetic normalisation of a
  value the vendor already understands is a change to the client's request for
  no gain. ``translate`` therefore lists ONLY rejected values; everything else
  passes through untouched.
* **Never re-route to a different model.** Effort translation changes how hard
  the SAME model thinks, never which model answers.
* **A vendor-side COLLAPSE is not a rejection.** QwenCloud DOCUMENTS that it
  maps some values onto others itself (deepseek ``low``/``medium`` → ``high``;
  qwen3.8 ``high``/``max`` → ``xhigh``). The endpoint ACCEPTS those values and
  does the mapping, so the gateway must NOT rewrite them — doing so would
  second-guess the vendor and could land on a different tier than the vendor
  would have chosen. Collapses are recorded in :attr:`EffortPolicy.collapses`
  as DATA with a citation, never as a rewrite.
* **Data, not code.** Adding or correcting a route's effort behaviour is a row
  in :data:`EFFORT_POLICIES`, mirroring the vendor-registry discipline in
  :mod:`model_router.vendors`. The logic (:func:`translate_effort`) names no
  vendor and no model; it reads the table.

``thinking.budget_tokens`` (the older form) is deliberately NOT translated.
Every vendor measured either ignores it (z.ai: probe-identical at 512 and 8192
— ``zai-budget-{512,8192}.body``) or deprecates it in favour of
``output_config.effort`` (QwenCloud, DeepSeek). None REJECTS it, so there is
no failure to prevent and no honest integer→integer mapping to apply; the
gateway leaves it exactly as the client sent it. The OTHER per-row thinking
knob, ``thinking.clear_thinking`` (v0.2.102 A8), is a different mechanism
with a different home: a cited per-row SEED field read by
:meth:`model_router.context_table.ContextTable.clear_thinking` and applied in
``server.py`` (:func:`model_router.server._apply_clear_thinking`) — it shapes
the param, it does not translate a value.

Vendor-doc backing (re-checked 2026-10-03/04; the URL is cited per row):

* QwenCloud Anthropic Messages API, ``output_config.effort`` (verbatim):
  "The valid values and default values vary by model.
  - **glm-5.3**: Default ``max``. Valid: ``low``, ``high``, ``max``. Passing
    any other value returns an error.
  - **glm-5.2, deepseek-v4-pro, deepseek-v4-flash**: Default ``max``. Valid:
    ``high``, ``max``. ``low`` and ``medium`` are mapped to ``high``, and
    ``xhigh`` is mapped to ``max``.
  - **qwen3.8-max**: Default ``xhigh``. Valid: ``xhigh``, ``medium``, ``low``.
    ``max`` and ``high`` are mapped to ``xhigh``."
  https://docs.qwencloud.com/api-reference/chat/anthropic
* z.ai GLM-5.3: ``reasoning_effort`` low/high/max, default max.
  https://docs.z.ai/guides/llm/glm-5.3
  https://docs.z.ai/guides/capabilities/thinking
  (``medium`` is NOT in the documented set but was ACCEPTED live — HTTP 200 —
  so it is recorded as accepted and never rewritten.)
* Kimi Code (k3.1-pro, owner ruling 2026-11-10 — it replaces k3): low/high/
  max, default high; the vendor maps ``medium``→``high`` and ``xhigh``→``max``
  itself and 400s on values outside its documented list. K3.1 Pro is
  THINKING-ONLY: "K3.1 Pro 系列仅支持思考模式，关闭思考的请求会被拒绝"
  (models page, read 2026-11-10). Live 2026-11-10: ``thinking: {"type":
  "disabled"}`` -> HTTP 400 "K3.1 Pro does not support disabled thinking
  mode. ..."; no ``thinking`` param + ``output_config.effort`` ``low`` ->
  HTTP 200 with a thinking block. See :attr:`EffortPolicy.thinking_off_effort`.
  https://www.kimi.com/code/docs/kimi-code/models.html

Thinking OFF is the one other value a vendor can reject. A route that
refuses it carries :attr:`EffortPolicy.thinking_off_effort`, and
:func:`translate_effort` forwards such a request with thinking ON at that
(lowest) effort — the nearest value the model accepts — instead of relaying
a refusal the client cannot recover from (a user whose Claude Code has
thinking switched off would otherwise lose every turn on that model). The
same rule as for effort values: only a REJECTED shape is rewritten, and the
model that answers never changes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

#: The effort strings Claude Code can put in ``output_config.effort``. The
#: union across builds and routes; a value outside it is left untouched (the
#: gateway invents no translation for a value it has no evidence about).
EFFORT_VALUES: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")


@dataclass(frozen=True)
class EffortPolicy:
    """What one (vendor, model) route accepts, and what it rejects.

    Attributes:
        accepted: effort values the endpoint ACCEPTS. These are left
            byte-identical — see the module rule. Documentation plus the
            target set for :attr:`translate`; the rewrite itself keys only on
            ``translate``.
        translate: rejected value → the nearest accepted replacement. ONLY
            values with evidence of rejection belong here (a live 400 or an
            explicit "returns an error" in the vendor doc). Empty for a route
            that rejects nothing.
        collapses: VENDOR-SIDE mappings the endpoint performs itself (it
            accepts the key and answers at the value). Recorded as data with a
            citation; NEVER applied as a rewrite. A collapsed value is also an
            accepted value, so it appears in :attr:`accepted` too.
        doc_url: the vendor page the row was read from.
        note: the evidence — live capture names and the doc wording — so the
            next reader can re-check the row without re-probing.
        thinking_off_effort: set ONLY for a route with evidence that it
            REJECTS a request with thinking switched off (a live 400 or an
            explicit refusal in the vendor doc). Such a request — ``thinking:
            {"type": "disabled"}`` — is forwarded without the ``thinking``
            param and, when it names no effort of its own, with
            ``output_config.effort`` set to this value (the route's lowest
            accepted level: the nearest the model offers to "no thinking").
            ``None`` (every other route): thinking-off is forwarded as sent.
    """

    accepted: frozenset[str]
    translate: Mapping[str, str] = field(default_factory=dict)
    collapses: Mapping[str, str] = field(default_factory=dict)
    doc_url: str = ""
    note: str = ""
    thinking_off_effort: Optional[str] = None


#: The per-(vendor_id, model_id) effort table. ``model_id`` is the BARE id the
#: route forwards (``Route.forward_model``), never the namespaced client
#: spelling. A (vendor, model) pair with no row is left untouched — the
#: conservative default, and correct for the first-party route and for every
#: vendor model whose accepted set already covers what the client sends.
EFFORT_POLICIES: Mapping[tuple[str, str], EffortPolicy] = {
    # ── QwenCloud Anthropic endpoint ────────────────────────────────────
    # The ONE measured hard failure (gap 1): glm-5.3 via qwen rejects medium.
    ("qwen", "glm-5.3"): EffortPolicy(
        accepted=frozenset({"low", "high", "max"}),
        translate={"medium": "high", "xhigh": "max"},
        doc_url="https://docs.qwencloud.com/api-reference/chat/anthropic",
        note=(
            "QwenCloud doc: glm-5.3 valid effort = low/high/max (default max), "
            "'Passing any other value returns an error.' Live: medium -> HTTP "
            "400 \"'reasoning_effort' must be one of: 'low','high','max'\" "
            "(fixture medium-qwen-glm.body). medium->high and xhigh->max are "
            "the nearest accepted values; low/high/max pass through untouched."
        ),
    ),
    # deepseek-v4.1-flash-1214 — THE published DeepSeek flash since
    # 2026-12-19 — follows the QwenCloud deepseek family: valid high/max, and
    # the endpoint itself maps low/medium->high, xhigh->max. Those are VENDOR
    # collapses (accepted, mapped server-side), so NOTHING is rewritten.
    ("qwen", "deepseek-v4.1-flash-1214"): EffortPolicy(
        accepted=frozenset({"low", "medium", "high", "xhigh", "max"}),
        translate={},
        collapses={"low": "high", "medium": "high", "xhigh": "max"},
        doc_url="https://docs.qwencloud.com/api-reference/chat/anthropic",
        note=(
            "The accepted set and the collapses are INHERITED from 1017 (same "
            "QwenCloud deepseek family), not re-probed per effort for 1214. "
            "What was probed live (coordinator, through the running gateway, "
            "2026-12-19, one request at the default effort): the model is "
            "served and echoed as deepseek-v4.1-flash-1214, stop_reason "
            "end_turn, thinking + text blocks (fixture "
            "medium-qwen-deepseek-1214-2026-12-19.body)."
        ),
    ),
    # Legacy 1017 stays routable for rollback although it is hidden from the
    # picker; its live-probed effort policy therefore stays too.
    ("qwen", "deepseek-v4.1-flash-1017"): EffortPolicy(
        accepted=frozenset({"low", "medium", "high", "xhigh", "max"}),
        translate={},
        collapses={"low": "high", "medium": "high", "xhigh": "max"},
        doc_url="https://docs.qwencloud.com/api-reference/chat/anthropic",
        note=(
            "QwenCloud deepseek family: valid high/max (default max); low and "
            "medium are MAPPED TO high and xhigh TO max BY THE ENDPOINT, so "
            "all five values are accepted and the gateway rewrites none. "
            "Live 2026-11-10: medium -> 200, model echoed as "
            "deepseek-v4.1-flash-1017, thinking + text blocks (fixture "
            "medium-qwen-deepseek-1017.body)."
        ),
    ),
    # The undated id: curated-hidden since v0.2.106 but still routable by
    # name, so its row stays — same family, same collapses.
    ("qwen", "deepseek-v4.1-flash"): EffortPolicy(
        accepted=frozenset({"low", "medium", "high", "xhigh", "max"}),
        translate={},
        collapses={"low": "high", "medium": "high", "xhigh": "max"},
        doc_url="https://docs.qwencloud.com/api-reference/chat/anthropic",
        note=(
            "QwenCloud deepseek family: valid high/max (default max); low and "
            "medium are MAPPED TO high and xhigh TO max BY THE ENDPOINT, so "
            "all five values are accepted and the gateway rewrites none. "
            "Live: medium -> 200 (fixture medium-qwen-deepseek.body)."
        ),
    ),
    ("qwen", "qwen3.8-max"): EffortPolicy(
        accepted=frozenset({"low", "medium", "high", "xhigh", "max"}),
        translate={},
        collapses={"high": "xhigh", "max": "xhigh"},
        doc_url="https://docs.qwencloud.com/api-reference/chat/anthropic",
        note=(
            "QwenCloud doc: qwen3.8-max valid xhigh/medium/low (default "
            "xhigh); high and max are MAPPED TO xhigh BY THE ENDPOINT — a "
            "vendor collapse, not a rejection, so nothing is rewritten. "
            "Live: medium -> 200 (fixture medium-qwen-max.body)."
        ),
    ),
    ("qwen", "qwen3.8-flash"): EffortPolicy(
        accepted=frozenset({"low", "medium", "high", "xhigh", "max"}),
        translate={},
        collapses={"high": "xhigh", "max": "xhigh"},
        doc_url="https://docs.qwencloud.com/api-reference/chat/anthropic",
        note=(
            "Same Qwen3.8 family as qwen3.8-max (the doc names qwen3.8-max "
            "explicitly; the parity audit groups max/flash on one effort "
            "scale, xhigh default). translate is EMPTY, so even if flash's "
            "scale differed slightly the gateway would rewrite nothing — the "
            "safe direction."
        ),
    ),
    # ── z.ai GLM route ──────────────────────────────────────────────────
    # The doc says low/high/max, but medium was ACCEPTED live on both models,
    # so nothing is rewritten. xhigh on z.ai is UNVERIFIED (no capture): per
    # 'only rewrite a value the vendor would reject' it is left untouched
    # rather than guessed at — a wrong guess is its own failure.
    ("zai", "glm-5.3"): EffortPolicy(
        accepted=frozenset({"low", "medium", "high", "max"}),
        translate={},
        doc_url="https://docs.z.ai/guides/llm/glm-5.3",
        note=(
            "z.ai documents reasoning_effort low/high/max (default max), but "
            "medium was ACCEPTED live -> HTTP 200 (fixture "
            "medium-zai-glm.body), so nothing is rewritten. xhigh is "
            "UNVERIFIED on this route (no capture) and is deliberately left "
            "untranslated."
        ),
    ),
    ("zai", "glm-5.3-flash"): EffortPolicy(
        accepted=frozenset({"low", "medium", "high", "max"}),
        translate={},
        doc_url="https://docs.z.ai/guides/llm/glm-5.3",
        note=(
            "As glm-5.3 on z.ai: medium ACCEPTED live -> HTTP 200 (fixture "
            "medium-zai-flash.body). reasoning_effort is a GLM-5.2+ feature "
            "(z.ai thinking guide); nothing is rewritten."
        ),
    ),
    # ── Kimi Code route (K3.1 Pro; docs + live probe 2026-11-10) ─────────
    # OWNER RULING 2026-11-10: "Kimi K3.1 Pro REPLACES K3 in VCO" — only
    # k3.1-pro is offered (see the kimi vendor row), so only it carries a
    # row. The vendor's effort table for third-party tools ("思考程度映射与
    # 路由规则", models page read 2026-11-10) ACCEPTS every value Claude Code
    # sends and collapses two of them itself ("ultra / max / xhigh → max",
    # "high / medium → high", "low / minimum / light → low"; unset → the
    # model default, high). It REJECTS two things: unknown values ("其他未知
    # 取值 → HTTP 400") and thinking OFF ("off / none / disabled → K3.1 Pro
    # 系列：关闭思考的请求会被拒绝（HTTP 400）"). The off spellings are
    # translated to low (the nearest level the model has), and a
    # ``thinking: {"type": "disabled"}`` request goes out with thinking on at
    # low (``thinking_off_effort``). Live /v1/models (2026-11-10):
    # think_efforts low/high/max, default high.
    ("kimi", "k3.1-pro"): EffortPolicy(
        accepted=frozenset({"low", "medium", "high", "xhigh", "max"}),
        translate={"off": "low", "none": "low", "disabled": "low"},
        collapses={"medium": "high", "xhigh": "max"},
        doc_url="https://www.kimi.com/code/docs/kimi-code/models.html",
        thinking_off_effort="low",
        note=(
            "Kimi models page (read 2026-11-10), effort table: low/high/max "
            "are the model's levels (k3.1-pro default high); medium collapses "
            "to high and xhigh to max vendor-side; 'off / none / disabled' "
            "are refused with HTTP 400 for the K3.1 Pro series, which 'only "
            "supports thinking mode'. LIVE 2026-11-10 (POST /v1/messages, "
            "model k3.1-pro): thinking adaptive + effort medium -> 200 "
            "[thinking, text]; thinking {type: disabled} -> 400 "
            "invalid_request_error 'K3.1 Pro does not support disabled "
            "thinking mode. Please enable thinking and try again, or choose "
            "another model.'; no thinking param + effort low (the shape the "
            "gateway forwards instead) -> 200 [thinking, text]."
        ),
    ),
    # k3.2-flash (owner 2026-12-23): the same table and the same refusal.
    ("kimi", "k3.2-flash"): EffortPolicy(
        accepted=frozenset({"low", "medium", "high", "xhigh", "max"}),
        translate={"off": "low", "none": "low", "disabled": "low"},
        collapses={"medium": "high", "xhigh": "max"},
        doc_url="https://www.kimi.com/code/docs/en/kimi-code/models.html",
        thinking_off_effort="low",
        note=(
            "Kimi models page (read 2026-12-23): K3.2 Flash has low/high/max, "
            "default high; medium maps to high and xhigh to max vendor-side; "
            "'requests with thinking disabled are rejected (HTTP 400)'. LIVE "
            "2026-12-23 (POST /v1/messages, model k3.2-flash): thinking {type: "
            "disabled} -> 400 'K3.2 Flash does not support disabled thinking "
            "mode'; no thinking param + effort low -> 200 [thinking, text]."
        ),
    ),
}


def _thinking_is_off(payload: Mapping[str, Any]) -> bool:
    """True when the request switches thinking OFF (``type: disabled``)."""
    thinking = payload.get("thinking")
    return isinstance(thinking, dict) and thinking.get("type") == "disabled"


def effort_policy(vendor_id: str, model_id: str) -> Optional[EffortPolicy]:
    """The :class:`EffortPolicy` for a route, or ``None`` when it has none."""
    return EFFORT_POLICIES.get((vendor_id, model_id))


def translate_effort(
    payload: Any, vendor_id: str, model_id: str,
) -> tuple[Any, bool]:
    """Rewrite a REJECTED ``output_config.effort`` for one (vendor, model).

    Returns ``(payload, changed)``. ``changed`` is False — and ``payload`` is
    the SAME object, not a copy — whenever there is nothing to do: no policy
    for the route, no ``output_config.effort``, a non-string effort, or a
    value the vendor accepts (which stays byte-identical). The body is only
    re-serialised by the caller when ``changed`` is True.

    ``thinking.budget_tokens`` is never touched (see the module docstring):
    the vendors ignore or deprecate it, none rejects it, and there is no
    honest integer mapping to apply.

    Thinking OFF (``thinking: {"type": "disabled"}``) is rewritten only on a
    route whose policy sets :attr:`EffortPolicy.thinking_off_effort` (the
    route refuses it): the ``thinking`` param is dropped — the vendor's
    default is thinking on — and, when the request names no effort, the
    row's lowest level is set, so the request reaches the SAME model with as
    little thinking as it offers. An effort the request does name is kept
    (translated first if the route rejects it).

    Vendor-neutral: the (vendor, model) key selects the data; this function
    names neither.
    """
    if not isinstance(payload, dict):
        return payload, False
    policy = EFFORT_POLICIES.get((vendor_id, model_id))
    if policy is None:
        return payload, False
    new_payload: Optional[dict] = None
    output_config = payload.get("output_config")
    if isinstance(output_config, dict):
        effort = output_config.get("effort")
        replacement = (
            policy.translate.get(effort) if isinstance(effort, str) else None
        )
        if replacement is not None:
            new_config = dict(output_config)
            new_config["effort"] = replacement
            new_payload = dict(payload)
            new_payload["output_config"] = new_config
    if policy.thinking_off_effort is not None and _thinking_is_off(payload):
        if new_payload is None:
            new_payload = dict(payload)
        del new_payload["thinking"]
        config = new_payload.get("output_config")
        if not isinstance(config, dict):
            new_payload["output_config"] = {
                "effort": policy.thinking_off_effort,
            }
        elif not isinstance(config.get("effort"), str):
            new_config = dict(config)
            new_config["effort"] = policy.thinking_off_effort
            new_payload["output_config"] = new_config
    if new_payload is None:
        # Accepted (or a value with no evidence either way): byte-identical.
        return payload, False
    return new_payload, True


def requested_effort(payload: Any) -> Optional[str]:
    """The effort selector one payload carries, in the spelling it carries it.

    The OBSERVABILITY reader behind the access line's and the usage ledger's
    ``effort_requested`` / ``effort_forwarded`` fields (v0.2.102, register
    item 2026-10-10): Claude Code puts its selector in ONE of two places
    depending on the build (see the module docstring), and this answers
    whichever is present —

    * ``output_config.effort`` — returned verbatim (a string like ``medium``);
    * ``thinking.budget_tokens`` — the older spelling, returned as
      ``budget_tokens=<n>`` so the recorded field stays a string and the two
      spellings can never be confused with each other;
    * neither — ``None``, which the ledger stores as ``null``. Never a guess
      and never a default: an absent selector is an observation about the
      client build, not a hole to fill.

    The SAME reader serves both directions of the observation: called on the
    client's parsed body it is what was REQUESTED; called on the forwarded
    payload (after :func:`translate_effort` and the other shaping passes) it
    is what was FORWARDED — so the two can only ever disagree through a
    rewrite the gateway actually made, which is precisely what the pair
    exists to make visible.
    """
    if not isinstance(payload, dict):
        return None
    output_config = payload.get("output_config")
    if isinstance(output_config, dict):
        effort = output_config.get("effort")
        if isinstance(effort, str) and effort:
            return effort
    thinking = payload.get("thinking")
    if isinstance(thinking, dict):
        budget = thinking.get("budget_tokens")
        # bool is an int subclass; True is not a token budget.
        if isinstance(budget, int) and not isinstance(budget, bool):
            return f"budget_tokens={budget}"
    return None


__all__ = [
    "EFFORT_POLICIES",
    "EFFORT_VALUES",
    "EffortPolicy",
    "effort_policy",
    "requested_effort",
    "translate_effort",
]
