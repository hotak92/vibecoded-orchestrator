# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Hardware-aware embedding / summary backend selectors (v0.2.23 C10).

Three pure decision functions that map detected hardware (VRAM, RAM,
CPU cores) + capability flags (OpenAI key available, Claude CLI
present, user consent) onto a concrete backend choice, plus the shared
CPU-capability predicate they gate their CPU fallbacks on. These are the
canonical selectors invoked by ``install.py``'s ``_choose_embedding_config``
and by the KG-summary generator (``templates/scripts/generate-kg-summary.py``).

They MUST be pure — no side effects, no probes — so the tier-boundary
regression tests (``tests/test_hardware_auto_selection.py``) can sweep the
parameter space without needing to mock subprocess / psutil / nvidia-smi
calls.

Extracted from ``install.py`` in v0.2.68 (behaviour-preserving move) to
slim the 25k-line installer and make the recurring-bug-prone hardware-tier
selection logic reusable + independently testable. ``install.py``
re-exports these names so its in-module callers (and the existing tests
that import from ``install``) keep working unchanged.

This module is a pure leaf — it depends only on stdlib / typing and must
NOT import ``install`` (``install`` imports this module, not vice-versa).

Tier boundaries are INCLUSIVE on the lower bound (``vram >= 12`` means
"12 GB exactly qualifies for the 12+ GB tier"). The spec uses "12+",
"8+", "6+", "24+" phrasing → ">=" semantics are the natural reading.

Spec source: 2026-05-21 user spec (v0.2.23 C10). See
``knowledge/concepts/hardware-tiered-backend-selection.md`` for the
rationale on why each model lands on each tier.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

# Backend ID constants. These are the strings persisted into the
# launcher's `app_state` defaults + .env writes, so they must match what
# the rest of the codebase already understands (see EMBEDDING_CONFIGS
# entries in install.py — the IDs here are the union of `code_model` and
# `text_model` fields across the GPU / CPU / OpenAI / low_resource
# profiles).
_CODE_BACKEND_CODESAGE = "codesage-large-v2"
_CODE_BACKEND_QWEN3 = "qwen3-embedding:0.6b"
_CODE_BACKEND_JINA = "unclemusclez/jina-embeddings-v2-base-code:latest"
_CODE_BACKEND_OPENAI = "openai-text-embedding-3-small"

_KG_BACKEND_QWEN3 = "qwen3-embedding:0.6b"
_KG_BACKEND_ARCTIC = "snowflake-arctic-embed2:latest"
_KG_BACKEND_OPENAI = "openai-text-embedding-3-small"

_SUMMARY_BACKEND_CLI = "cli"           # claude CLI (Max subscription / API key)
_SUMMARY_BACKEND_QWEN35_9B = "qwen3.5:9b"
_SUMMARY_BACKEND_QWEN35_4B = "qwen3.5:4b"
_SUMMARY_BACKEND_GEMMA = "gemma4:e4b"
_SUMMARY_BACKEND_OPENAI = "openai"     # routes via API tier with consent gate

# ---------------------------------------------------------------------------
# Active-embedding PROFILE -> text MODEL ID.
#
# A different namespace from the backend IDs above. Two of the three values
# below are byte-identical to their `_KG_BACKEND_*` counterpart, and that is a
# CONSEQUENCE, not a structure to depend on: for an Ollama-served model the
# backend id simply IS the model tag. Where the two namespaces are genuinely
# distinct they diverge — OpenAI's backend id is the VCO-internal selector
# token ``openai-text-embedding-3-small``, its model id is
# ``text-embedding-3-small``, which is what the OpenAI API expects.
#
# So: do NOT collapse these into the `_KG_BACKEND_*` constants to remove the
# repeated literal. They answer different questions and are free to diverge
# the moment a backend stops being named after its model — which has already
# happened once, in the row directly below.
TEXT_MODEL_QWEN3 = "qwen3-embedding:0.6b"
TEXT_MODEL_ARCTIC = "snowflake-arctic-embed2:latest"
TEXT_MODEL_OPENAI = "text-embedding-3-small"


def model_id_for_active(active: str) -> str:
    """Map an active-embedding profile to its canonical text model id.

    ``arctic`` -> Arctic, ``openai`` -> OpenAI's model id, and everything
    else -> :data:`TEXT_MODEL_QWEN3`, the only text embedder guaranteed
    present on a fresh install.

    That last branch is a REAL path, not just a guard against nonsense:
    ``codesage`` is a valid profile with no text model of its own and lands
    here by design, and the profile can also arrive from the launcher's
    ``app_state`` where nothing validates it. Treat it as "the default",
    not as "unreachable".

    **Why this lives in this module** (v0.2.96 — a shipped regression):
    ``install.py`` runs on whatever interpreter launched it, and on a FRESH
    CLONE that is the system Python with no third-party packages at all. Its
    ``main()`` calls ``_reconcile_install_active_embedding`` (which calls this)
    BEFORE it calls ``_create_venv``, so every in-process import on that
    stretch must resolve against the standard library alone. This module is a
    pure stdlib leaf by construction (see the module docstring), which makes it
    the one home such a caller can safely reach.

    (The boundary is named by FUNCTION deliberately. install.py's own step
    numbers disagree with ``docs/INSTALL_ARCHITECTURE_v2.md`` — ``main()``
    comments call this "Step 3" and venv creation "Step 4", the architecture
    doc numbers them 2 and 3, and the logged step id for both is ``3/10``. The
    call order is unambiguous; the numbering is not.)

    The consolidation that shipped broken put this mapping's one home in
    ``vco_lib.embedding_service``, which imports ``requests`` at module
    scope for its provider stack. install.py's embedding reconcile
    then died with ``ModuleNotFoundError: requests`` on all five platforms in
    install-smoke, having replaced an inline mirror whose own docstring said
    it existed to keep install.py "self-contained" early in the bootstrap.
    That receipt was accurate and was read as obsolete.

    Once the venv exists the rule relaxes to SOFT-FAIL rather than stdlib-only: the
    process still runs under the system interpreter, so a later in-process
    third-party import must be wrapped with a working fallback (see
    ``install.py::_enrich_slot_change``, which catches the ImportError and
    re-embeds the expensive way).
    """
    normalised = (active or "").strip().lower()
    if normalised == "arctic":
        return TEXT_MODEL_ARCTIC
    if normalised == "openai":
        return TEXT_MODEL_OPENAI
    return TEXT_MODEL_QWEN3


def _cpu_meets(
    ram_gb: float,
    cores: int,
    *,
    min_ram: float,
    min_cores: int,
    strict_ram: bool = True,
) -> bool:
    """Shared CPU-capability predicate for the hardware-tier selectors.

    All three `select_*_backend` selectors gate their CPU (no-GPU /
    sub-tier-GPU) fallback on the same shape — "enough RAM AND enough
    cores to run the heavier local model" — but with DIFFERENT
    thresholds AND a different RAM-boundary semantic:

      - code + KG embedding: ``ram > 24 AND cores >= 8``  (strict RAM)
      - summary generation:  ``ram >= 12 AND cores >= 6`` (inclusive RAM)

    The strict-vs-inclusive RAM distinction is load-bearing, not
    cosmetic: the code/KG selectors deliberately use strict ``>`` on the
    24 GB boundary (v0.2.49 — a host with EXACTLY 24 GB shouldn't tier-up
    to qwen3, since qwen3-embedding on CPU-only Ollama is ~30s/embedding
    even at the boundary), whereas the summary selector uses inclusive
    ``>=`` on its 12 GB boundary (a 12 GB host CAN run gemma4:e4b for
    summary generation). So this helper PARAMETERISES the RAM comparison
    via ``strict_ram`` rather than hardcoding one or the other.

    The cores comparison is ALWAYS inclusive (``>=``) — both thresholds
    (8 for code/KG, 6 for summary) treat the exact count as qualifying.

    Args:
        ram_gb:     System RAM (GB). Coerced via ``float(... or 0.0)``
                    so a ``None`` probe-failure reads as 0 (fails the gate).
        cores:      Physical CPU cores. Coerced via ``int(... or 0)``.
        min_ram:    RAM threshold (GB).
        min_cores:  Core-count threshold (inclusive).
        strict_ram: When True (default), RAM uses strict ``>`` (code/KG
                    24 GB rule). When False, RAM uses inclusive ``>=``
                    (summary 12 GB rule).

    Returns:
        True iff the host clears BOTH the RAM and cores thresholds.
    """
    ram = float(ram_gb or 0.0)
    cpu_cores = int(cores or 0)
    ram_ok = ram > min_ram if strict_ram else ram >= min_ram
    return ram_ok and cpu_cores >= min_cores


def select_code_embedding_backend(
    gpu_vram_gb: float,
    ram_gb: float,
    cores: int,
    openai_key_available: bool,
    prefer_openai: bool = False,
) -> str:
    """Pick a code-embedding backend ID for the detected hardware.

    Spec (2026-05-21):
      GPU:
        - VRAM >= 12 GB → CodeSage-Large-v2
        - VRAM >=  6 GB → qwen3-embedding (1024-dim, generalist)
        - VRAM >   2 GB → Jina v2 base-code (768-dim, code-specialised)
        - else / no GPU → CPU path
      CPU (only reached when GPU path lands below "Jina via Ollama"):
        - RAM > 24 GB AND cores >= 8 → qwen3-embedding
          (strict-> on RAM since v0.2.49: a host with EXACTLY 24 GB
          shouldn't tier-up to qwen3 — qwen3-embedding on CPU-only
          Ollama is ~30s per embedding even at the boundary, confirmed
          on a contributor's 24 GB Windows box. Cores threshold stays >=8 but
          now counts PHYSICAL cores via `vco_lib.host_probe.probe_cpu_cores` — see its
          docstring for the SMT-counting fix.)
        - else → Jina
      OpenAI: optional override (caller passes prefer_openai=True), not
              auto-selected — it costs money per embedding.

    The ">" (strict) on the 2 GB GPU boundary is deliberate: a 2 GB card
    is below CodeSage's working set AND below Jina's comfortable RAM
    target, so it falls into the CPU bucket. >2 GB means "anything
    above 2 GB", e.g. a 4 GB card.

    Args:
        gpu_vram_gb: Detected VRAM (GB). 0.0 means "no usable GPU".
        ram_gb:      System RAM (GB).
        cores:       Logical CPU cores (psutil.cpu_count(logical=True)).
        openai_key_available: True if an OpenAI API key is configured
            (either via `--openai-key` or via the secrets system). Does
            NOT auto-pick OpenAI — only enables it as an explicit choice.
        prefer_openai: True when the caller (`--openai-key` flag, or
            the GUI's "use OpenAI for code embeddings" toggle) wants
            OpenAI even on capable hardware.

    Returns:
        One of the `_CODE_BACKEND_*` constants. Always returns
        something — there is no "None" path for code embeddings (every
        host can run Jina via Ollama as a floor).
    """
    if prefer_openai and openai_key_available:
        return _CODE_BACKEND_OPENAI

    vram = float(gpu_vram_gb or 0.0)

    if vram >= 12.0:
        return _CODE_BACKEND_CODESAGE
    if vram >= 6.0:
        return _CODE_BACKEND_QWEN3
    if vram > 2.0:
        return _CODE_BACKEND_JINA

    # CPU path: VRAM <= 2 GB OR no GPU at all.
    # v0.2.49: strict-> on RAM (was `>=`). Boundary hosts with exactly
    # 24 GB shouldn't tier-up to qwen3 — qwen3-embedding on CPU-only
    # Ollama is ~30s per embedding even at the boundary. cores
    # comparison stays `>=8` but now counts PHYSICAL cores (see
    # `vco_lib.host_probe.probe_cpu_cores` docstring for the v0.2.49 SMT-counting fix).
    if _cpu_meets(ram_gb, cores, min_ram=24.0, min_cores=8, strict_ram=True):
        return _CODE_BACKEND_QWEN3
    return _CODE_BACKEND_JINA


def select_code_model_for_host(
    gpu_vram_gb: float,
    ram_gb: float,
    cores: int,
    gpu_vendor: str = "",
    *,
    openai_key_available: bool = False,
    prefer_openai: bool = False,
) -> str:
    """The code model THIS host should run — the ladder PLUS the vendor
    correction, in ONE place (v0.2.103 F1).

    ``select_code_embedding_backend`` is the pure VRAM/RAM/cores ladder.
    Install has always applied one correction on top of it — CodeSage has no
    ROCm build, so an AMD card that reaches the >= 12 GB rung must run the
    Ollama-served qwen3 code model instead — but until v0.2.103 that rule
    lived inline in ``install.py::_choose_embedding_config`` only, and the
    runtime resolver (:mod:`vco_lib.code_embed_model`) never saw it. This
    wrapper is now the ONE selector every consumer (install's profile choice
    AND the resolver's no-record fallback) calls, so the two can never
    disagree about an AMD host.

    ``gpu_vendor="amd"`` implies a GPU was detected (a vendor is only ever
    attributed to a detected card), so no separate ``has_gpu`` flag is taken.
    """
    pick = select_code_embedding_backend(
        gpu_vram_gb=gpu_vram_gb,
        ram_gb=ram_gb,
        cores=cores,
        openai_key_available=openai_key_available,
        prefer_openai=prefer_openai,
    )
    if pick == _CODE_BACKEND_CODESAGE and (gpu_vendor or "").strip().lower() == "amd":
        # v0.2.54 (gpu-audit C-2): CodeSage has no ROCm build path — the
        # code-embed container image is CUDA-only. Ollama itself IS
        # ROCm-accelerated, so code embeddings still run on the GPU through
        # the backend that actually has a ROCm path.
        return _CODE_BACKEND_QWEN3
    return pick


def select_kg_embedding_backend(
    gpu_vram_gb: float,
    ram_gb: float,
    cores: int,
    openai_key_available: bool,
    prefer_openai: bool = False,
) -> str:
    """Pick a KG / text-embedding backend ID for the detected hardware.

    Spec (2026-05-21, revised 2026-06-07 v0.2.49):
      GPU:
        - VRAM >  8 GB → qwen3-embedding (1024-dim, our default).
          v0.2.49: strict-> on the 8 GB boundary. An 8 GB card runs
          qwen3-embedding but co-existing with other GPU workloads
          (code-embedder, summary inference) at exactly 8 GB crowds
          VRAM. >8 GB gives headroom.
        - VRAM <= 8 GB → snowflake-arctic-embed2 (1024-dim, smaller
          working set — still 1024-dim so the schema slot is identical)
        - VRAM <  4 GB OR unsupported → CPU path
      CPU:
        - RAM >  24 GB AND cores >= 8 → qwen3-embedding
          (v0.2.49: strict-> on RAM, was `>=`. Boundary hosts with
          exactly 24 GB shouldn't tier-up to qwen3 — qwen3-embedding
          on CPU-only Ollama is ~30s per embedding at the boundary,
          confirmed on a contributor's 24 GB Windows box. Cores threshold stays
          `>=8` but now counts PHYSICAL cores via `vco_lib.host_probe.probe_cpu_cores`
          — see its docstring for the SMT-counting fix.)
        - else → arctic2
      OpenAI: optional, not auto-selected.

    The 4 GB lower bound is implicit: any GPU with <4 GB VRAM is below
    qwen3-embedding's safe working set, so we drop to the CPU path
    (where arctic2 is the small-footprint default). Cards in the 4-8 GB
    band still benefit from GPU acceleration when running arctic2.

    Args:
        gpu_vram_gb: Detected VRAM (GB). 0.0 means "no usable GPU".
        ram_gb:      System RAM (GB).
        cores:       Physical CPU cores (v0.2.49 — was logical/SMT;
                     see `vco_lib.host_probe.probe_cpu_cores` docstring for the switch).
        openai_key_available: True if an OpenAI API key is configured.
        prefer_openai: True when the caller wants OpenAI explicitly.

    Returns:
        One of the `_KG_BACKEND_*` constants.
    """
    if prefer_openai and openai_key_available:
        return _KG_BACKEND_OPENAI

    vram = float(gpu_vram_gb or 0.0)

    if vram > 8.0:
        return _KG_BACKEND_QWEN3
    if vram >= 4.0:
        # Mid-range GPU: arctic2 runs comfortably without crowding the
        # GPU when other models also need to load (code embedder,
        # summary inference). Same 1024-dim slot as qwen3 → no schema
        # change needed.
        return _KG_BACKEND_ARCTIC

    # CPU path (or sub-4-GB GPU treated as CPU here).
    # Same strict-> RAM / >= cores predicate as the code selector
    # (v0.2.49). See `_cpu_meets` for the strict-vs-inclusive rationale.
    if _cpu_meets(ram_gb, cores, min_ram=24.0, min_cores=8, strict_ram=True):
        return _KG_BACKEND_QWEN3
    return _KG_BACKEND_ARCTIC


#: The local summary tiers — the ONE table: the selector below decides with
#: it and :func:`summary_model_tiers` describes it (the launcher's
#: Preferences hint renders that description), so the two cannot drift
#: (v0.2.102 W5-D).
#:
#: v0.2.103 (owner 2026-10-15): the GPU tiers are no longer fixed VRAM
#: thresholds. A GPU rung is chosen only when the card can satisfy the SAME
#: free-VRAM floor the runtime applies before loading the model
#: (:func:`summary_required_free_vram_mb`, read by
#: ``templates/scripts/summary_backends.py``) — so the table can never again
#: assign a model the runtime refuses to load. The field case: an 8 GB RTX
#: 4070 Laptop was assigned ``gemma4:e4b`` (~9 GB on disk as pulled then)
#: whose floor no 6-12 GB card meets, and install pulled it for nothing.
SUMMARY_CPU_MIN_RAM_GB = 12.0
SUMMARY_CPU_MIN_CORES = 6

#: GPU rungs, strongest first. ``qwen3.5:4b`` (Apache-2.0, ~3.2 GB) is the
#: small-card rung: it fits the floor on every 6-8 GB card, where
#: ``gemma4:e2b`` (~4.4 GB) fits only from ~7 GB up and scores lower on the
#: vendors' own cards. ``gemma4:e4b`` is not a GPU rung: its floor is no
#: lower than ``qwen3.5:9b``'s, so any card that fits it fits the stronger
#: model.
SUMMARY_GPU_TIER_MODELS: tuple = (_SUMMARY_BACKEND_QWEN35_9B, _SUMMARY_BACKEND_QWEN35_4B)
#: The no-GPU rung for a capable CPU (RAM >= SUMMARY_CPU_MIN_RAM_GB and
#: cores >= SUMMARY_CPU_MIN_CORES).
SUMMARY_CPU_TIER_MODEL = _SUMMARY_BACKEND_GEMMA

#: Nominal on-disk size (MiB) of each tier model as Ollama reported it in
#: ``/api/tags`` ``size`` (the Ollama-era record these sizes were taken from) — the sum of the model's blobs (weights + vision
#: projector + draft), which is exactly what the runtime floor is sized from.
#: Taken from the Ollama registry manifests of the tags install pulls
#: (2026-10-15) and, where a local copy existed, the larger of the two:
#: ``qwen3.5:9b`` 6 288 (local) / 6 247 (registry); ``qwen3.5:4b`` 3 170;
#: ``gemma4:e4b`` 9 163 (the copy pulled 2026-09-28; the tag was re-published
#: at 6 278 since — the larger, field-observed size is kept so no machine
#: holding the old copy is told it fits); ``qwen3.5:0.8b`` 1 260 (re-checked
#: 2026-10-16 against Ollama 0.40.5: the tag grew from the 988 first recorded;
#: the other three sizes were unchanged).
#: At runtime the floor uses the ACTUAL size of the copy Ollama holds.
SUMMARY_MODEL_SIZE_MB: dict = {
    _SUMMARY_BACKEND_QWEN35_9B: 6288,
    _SUMMARY_BACKEND_QWEN35_4B: 3170,
    _SUMMARY_BACKEND_GEMMA: 9163,
    "qwen3.5:0.8b": 1260,
}

#: Free-VRAM floor shape (v0.2.103 R2/H-4): the model's on-disk size plus a
#: KV-cache/activation margin — a fraction of the size (Q4 GGUF rule of
#: thumb: the KV cache for an 8k-token window lands at roughly a third of the
#: weights) with an absolute minimum so the floor never drops to "weights
#: alone" for the sub-1 GB floor model. Unknown size → the conservative
#: default, sized for the largest default tier.
SUMMARY_VRAM_MARGIN_FRACTION = 0.4
SUMMARY_VRAM_MARGIN_MIN_MB = 1024
SUMMARY_DEFAULT_MIN_FREE_VRAM_MB = 8192
#: VRAM an idle desktop already holds on the card the summary model would
#: load on: the tier table sees TOTAL VRAM, the runtime floor sees FREE VRAM.
#: Field reading 2026-10-15: an 8 GB RTX 4070 Laptop shows ~7.6 GB free at
#: idle, i.e. ~0.4-0.5 GB held.
SUMMARY_IDLE_VRAM_RESERVE_MB = 512


def summary_required_free_vram_mb(size_mb: "int | None") -> int:
    """The free-VRAM floor (MB) for a generation model whose on-disk size is
    *size_mb* — the ONE floor rule: the runtime guard
    (``summary_backends._ollama_local_deferred``) and the tier table
    (:func:`summary_model_fits_vram`) both call it.

    ``size_mb=None`` (size unknown) → :data:`SUMMARY_DEFAULT_MIN_FREE_VRAM_MB`
    — an unknown model must not lower the bar silently."""
    if size_mb is None:
        return SUMMARY_DEFAULT_MIN_FREE_VRAM_MB
    margin = max(SUMMARY_VRAM_MARGIN_MIN_MB, int(size_mb * SUMMARY_VRAM_MARGIN_FRACTION))
    return int(size_mb) + margin


def summary_min_vram_gb(model: str) -> float:
    """Total card VRAM (GB, 1 GB = 1024 MB like the hardware probe) at which
    *model* satisfies the floor with an idle desktop's reserve held."""
    need = summary_required_free_vram_mb(SUMMARY_MODEL_SIZE_MB.get(model))
    return (need + SUMMARY_IDLE_VRAM_RESERVE_MB) / 1024.0


def summary_model_fits_vram(model: str, gpu_vram_gb: float) -> bool:
    """True when a card with *gpu_vram_gb* total VRAM can satisfy the
    runtime free-VRAM floor for *model* (the question every GPU rung of the
    tier table asks)."""
    return float(gpu_vram_gb or 0.0) >= summary_min_vram_gb(model)


def select_summary_backend(
    gpu_vram_gb: float,
    ram_gb: float,
    cores: int,
    claude_cli_available: bool,
    openai_consent: bool,
    openai_key_available: bool = False,
) -> "str | None":
    """Pick a KG-summary generation backend, or None if no path is viable.

    Spec (2026-05-21; GPU rungs re-derived from the floor in v0.2.103):
      claude CLI present (AND authenticated) → ALWAYS use it (highest
        quality, costs come out of the user's Max subscription).
      GPU (any detected VRAM): the first of :data:`SUMMARY_GPU_TIER_MODELS`
        (``qwen3.5:9b`` then ``qwen3.5:4b``) whose free-VRAM floor the card
        can satisfy (:func:`summary_model_fits_vram`) — ~9.1 GB+ and
        ~4.9 GB+ total VRAM today; else the CPU path.
      CPU:
        - RAM >= 12 GB AND cores >= 6 → gemma4:e4b — only when no GPU was
          detected, or the GPU can satisfy gemma4:e4b's floor too (the
          runtime guard measures the card's free VRAM whenever one is
          present, so a model that fails the floor would never load)
        - else → no local model viable
      OpenAI: gated on `openai_consent` (default OFF — the user has
        to explicitly opt in via Preferences). When opted in AND a key
        is configured, returns "openai" so the caller can route to the
        cheapest summary-capable model.

    Returns None when:
      - no claude CLI, AND
      - no GPU rung fits and the CPU rung does not apply, AND
      - either no OpenAI consent OR no OpenAI key.

    The None case is NOT an error — install.py should record a
    `kg_summary_no_backend` deferral entry and continue. The KG
    summariser script silently no-ops on None, leaving raw KG content
    in place (search still works, just without LLM-polished
    descriptions / chunk summaries).

    Args:
        gpu_vram_gb: Detected VRAM (GB).
        ram_gb:      System RAM (GB).
        cores:       Logical CPU cores.
        claude_cli_available: True if `claude` is on PATH and
            authenticated (caller is responsible for verifying with a
            cheap smoke test; this selector takes the boolean at face
            value).
        openai_consent: True when the user has explicitly opted in
            (`app_state` key `kg_summary_openai_consent=true`).
        openai_key_available: True if an OpenAI key is configured in
            secrets. Combined with `openai_consent` to gate the OpenAI
            path.

    Returns:
        Backend ID string, or None when nothing viable is available.
        Possible strings: "cli", "qwen3.5:9b", "qwen3.5:4b", "gemma4:e4b",
        "openai".
    """
    # CLI always wins when available — best quality, no local resource
    # cost, paid out of the user's subscription.
    if claude_cli_available:
        return _SUMMARY_BACKEND_CLI

    vram = float(gpu_vram_gb or 0.0)

    # GPU tiers: the strongest model whose runtime floor the card meets.
    if vram > 0:
        for model in SUMMARY_GPU_TIER_MODELS:
            if summary_model_fits_vram(model, vram):
                return model

    # CPU tier (no GPU, or a GPU no GPU rung fits).
    # NOTE: inclusive (`>=`) RAM boundary here — a 12 GB host CAN run
    # gemma4:e4b — unlike the code/KG selectors' strict-> 24 GB rule.
    # `strict_ram=False` parameterises that distinction. See `_cpu_meets`.
    # With a GPU present the runtime floor still applies to the CPU rung's
    # model, so it is chosen only when it fits that floor as well.
    if _cpu_meets(ram_gb, cores, min_ram=SUMMARY_CPU_MIN_RAM_GB,
                  min_cores=SUMMARY_CPU_MIN_CORES, strict_ram=False) and (
            vram <= 0 or summary_model_fits_vram(SUMMARY_CPU_TIER_MODEL, vram)):
        return SUMMARY_CPU_TIER_MODEL

    # No local path viable. Last resort: OpenAI, only if the user
    # explicitly consented AND a key is available.
    if openai_consent and openai_key_available:
        return _SUMMARY_BACKEND_OPENAI

    return None


#: The always-fits local generation model: the floor of the summary tier
#: table below, pulled by install when no local tier fits (v0.2.100).
SUMMARY_FLOOR_MODEL = "qwen3.5:0.8b"


def summary_model_for_hardware(gpu_vram_gb: float, ram_gb: float, cores: int) -> str:
    """The ONE local text-generation model a host's hardware tier uses —
    the model install pulls AND the model the runtime summary ladder asks
    the local model server for (v0.2.102 W5-D: one table, both callers).

    Derived from :func:`select_summary_backend`'s LOCAL tiers (CLI and
    OpenAI are not local model server models, so they are taken as absent): the
    strongest GPU rung whose free-VRAM floor the card meets (``qwen3.5:9b``,
    ``qwen3.5:4b``), ``gemma4:e4b`` for a capable CPU, else
    :data:`SUMMARY_FLOOR_MODEL`."""
    pick = select_summary_backend(
        gpu_vram_gb=gpu_vram_gb, ram_gb=ram_gb, cores=cores,
        claude_cli_available=False, openai_consent=False, openai_key_available=False)
    if pick is not None and (pick in SUMMARY_GPU_TIER_MODELS or pick == SUMMARY_CPU_TIER_MODEL):
        return pick
    return SUMMARY_FLOOR_MODEL


def summary_model_tiers() -> list:
    """The local generation tiers as data, strongest first: ``[{"model",
    "when"}]`` — built from the SAME floor rule :func:`select_summary_backend`
    decides with, for surfaces that must name the tier models (the launcher's
    "No models on the local model server" hint). Pinned against
    :func:`summary_model_for_hardware` by test. The GPU figures are rounded
    UP to 0.1 GB, so a card the text admits always fits."""
    def gb(v: float) -> str:
        return f"{v:g} GB"

    def min_vram(model: str) -> str:
        return gb(math.ceil(summary_min_vram_gb(model) * 10) / 10)

    gpu = [{"model": m, "when": f"{min_vram(m)}+ VRAM"} for m in SUMMARY_GPU_TIER_MODELS]
    return gpu + [
        {"model": SUMMARY_CPU_TIER_MODEL,
         "when": (f"no GPU, and a CPU with {gb(SUMMARY_CPU_MIN_RAM_GB)}+ RAM "
                  f"and {SUMMARY_CPU_MIN_CORES}+ cores")},
        # The floor runs anywhere ON CPU, but on a GPU the runtime floor
        # still applies (R20 L5): a card below it defers summaries, so the
        # text says so instead of promising "any other machine" outright.
        {"model": SUMMARY_FLOOR_MODEL,
         "when": (f"any other machine (on a GPU it needs "
                  f"{min_vram(SUMMARY_FLOOR_MODEL)}+ VRAM)")},
    ]


# ─────────────────────────────────────────────────────────────────────
# v0.2.77 Part 3 (5c) — shared-memory embedding-concurrency budget
# ─────────────────────────────────────────────────────────────────────
#
# THE INCIDENT (live, 2026-07-10): a launcher "update all projects" over 6
# projects fanned out N analyzers + N kg-syncs at once against a single 16 GiB
# GPU. The code-embed service's FIXED semaphore (CODE_EMBED_MAX_CONCURRENT,
# default 4 — env-only, never hardware-derived) shed 503s under the burst, and
# 61+28 CodeFunction rows were written VECTORLESS (embed_revision=0) on two
# projects. The fix is to DERIVE the concurrency limits from the SAME hardware
# specs that pick the embedding models, so a small GPU gets a small budget.
#
# USER DESIGN RULING (verbatim semantics — implemented exactly here):
#   max_parallel = floor((system_memory / model_memory) * 0.8)
# derived in the same code that selects the embedding model from system specs.
# ADDENDUM: codegraph AND KG embedding workloads may run in parallel on
# DIFFERENT models sharing ONE memory device → ONE shared budget. Reserve
# every concurrently-active model's BASE footprint first, then allocate each
# pipeline's parallel slots from the REMAINING pool. NEVER compute independent
# per-pipeline maxima that only fit alone.
#
#   * model_memory = per-parallel-slot footprint on the GPU service (weights
#     amortized ONCE across concurrent requests + a per-request activation
#     increment) for the code-embed service; and the full loaded-instance
#     footprint per concurrently-loaded MODEL for Ollama (Ollama serializes
#     requests internally, so its "slot" IS one whole model load).
#   * system_memory = free VRAM on the GPU tier / free RAM on the CPU tiers,
#     measured by the SAME probe the ladder uses (caller passes it in — this
#     function stays pure, no probes).

# Ceiling on any single concurrency knob. A cosmically large free-memory
# reading (or a mocked huge value) must never mint an unbounded semaphore:
# past ~8 concurrent embed requests the single-GPU inference Lock in the
# code-embed service (throughput is 1 at the accelerator) makes extra queue
# depth pure latency, not throughput. Documented cap, tunable only in code.
_CONCURRENCY_CEILING = 8

# The 0.8 safety factor from the user formula: leave 20% memory headroom for
# fragmentation, framework overhead (torch/cuda context, HTTP buffers), and
# the OS. Named so the formula reads self-documenting at the call site.
_MEMORY_SAFETY_FACTOR = 0.8

# ── Model footprint table (SINGLE SOURCE — kept AS DATA in this module) ──
#
# Per the A>B>C rule (CLAUDE.md), this is the ONE authoritative footprint
# table; the Rust side consumes the RESULT via app_state (channel B: shared
# config), it does NOT mirror this table. Each entry is (base_gb, slot_gb):
#   base_gb — resident weight footprint of ONE loaded model instance.
#   slot_gb — incremental memory of one ADDITIONAL concurrent request against
#             an already-loaded model (activations + KV/pooling scratch). The
#             per-slot footprint is what the user formula divides `pool` by.
#
# Sources (rationale for each number):
#   * qwen3-embedding:0.6b   base ~1.2 GB  — gpu_policy.rs module docstring
#       VRAM table ("qwen3-embedding:0.6b ~1.2 GB"). 0.6B params. Small
#       activation → slot ~0.3 GB.
#   * codesage-large-v2      base ~2.6 GB  — gpu_policy.rs docstring
#       ("CodeSage-Large-v2 ~2.6 GB"). 1.3B params, longer code context →
#       larger activation → slot ~0.6 GB.
#   * snowflake-arctic-embed2 base ~1.1 GB — 568M params, 1024-dim (same
#       schema slot as qwen3, chosen on the 4–8 GB tier for its smaller
#       working set — see select_kg_embedding_backend). slot ~0.3 GB.
#   * jina-embeddings-v2-base-code base ~0.4 GB — 161M params, 768-dim, the
#       CPU / low-VRAM floor. slot ~0.15 GB.
#   * openai-text-embedding-3-small — remote API, ZERO local footprint; its
#       concurrency is bounded by the provider, not local memory. base/slot 0.
#
# Numbers are deliberately CONSERVATIVE (round up on base, up on slot): the
# cost of over-reserving is one fewer parallel slot; the cost of
# under-reserving is the 503-storm this whole feature prevents.
_MODEL_FOOTPRINT_GB: "dict[str, tuple[float, float]]" = {
    _CODE_BACKEND_CODESAGE: (2.6, 0.6),
    _CODE_BACKEND_QWEN3: (1.2, 0.3),      # == _KG_BACKEND_QWEN3 (same tag)
    _CODE_BACKEND_JINA: (0.4, 0.15),
    _KG_BACKEND_ARCTIC: (1.1, 0.3),
    _CODE_BACKEND_OPENAI: (0.0, 0.0),     # == _KG_BACKEND_OPENAI (remote)
}

# Fallback footprint for a backend ID not in the table (a future model added
# to the selectors but not yet sized here). Conservative: assume a mid-size
# local model so an unknown backend never mints an over-large budget.
_UNKNOWN_FOOTPRINT_GB: "tuple[float, float]" = (1.5, 0.4)


def _footprint_for(backend_id: str) -> "tuple[float, float]":
    """(base_gb, slot_gb) for a backend ID; conservative default when absent."""
    return _MODEL_FOOTPRINT_GB.get(backend_id or "", _UNKNOWN_FOOTPRINT_GB)


@dataclass(frozen=True)
class EmbeddingConcurrencyBudget:
    """Hardware-derived concurrency limits for the embedding pipelines.

    Produced by :func:`select_embedding_concurrency` from the SAME hardware
    specs the model selectors consume, so a small GPU gets a small budget and
    the update-all fan-out can never re-create the 503-storm that wrote
    vectorless rows (v0.2.77 5c incident).

    Fields:
        code_embed_max_concurrent: value for the code-embed service's
            ``CODE_EMBED_MAX_CONCURRENT`` env (in-flight requests before it
            sheds with 503). Floor 1, capped at ``_CONCURRENCY_CEILING``.
        update_all_max_parallel_projects: how many projects' embed-heavy
            background work (codegraph build + kg-sync) may run at once during
            a launcher "update all". The Rust admission semaphore reads this
            from app_state. Floor 1, capped at ``_CONCURRENCY_CEILING``.
        reserved_code_base_gb / reserved_kg_base_gb: the base footprints
            reserved for the concurrently-active code / KG models (the shared
            pool is what's left after both). Surfaced for observability /
            debugging the derived numbers.
        pool_gb: free memory remaining after reserving both base footprints
            (the pool the parallel slots are allocated from).
        system_memory_gb / device: the inputs the budget was derived from,
            echoed back for logging.
    """

    code_embed_max_concurrent: int
    update_all_max_parallel_projects: int
    reserved_code_base_gb: float
    reserved_kg_base_gb: float
    pool_gb: float
    system_memory_gb: float
    device: str = "cpu"
    notes: "tuple[str, ...]" = field(default_factory=tuple)


def _clamp_slots(raw: int) -> int:
    """Floor at 1, cap at the documented ceiling."""
    if raw < 1:
        return 1
    if raw > _CONCURRENCY_CEILING:
        return _CONCURRENCY_CEILING
    return raw


def _formula_slots(pool_gb: float, slot_gb: float) -> int:
    """The user ruling's core formula: floor((pool / slot) * 0.8).

    A non-positive / non-finite slot footprint (remote API model, or a bad
    table entry) means "no local memory constraint" → the caller decides the
    knob independently; here we return the ceiling so the clamp caps it.
    """
    if not math.isfinite(slot_gb) or slot_gb <= 0.0:
        return _CONCURRENCY_CEILING
    if not math.isfinite(pool_gb) or pool_gb <= 0.0:
        return 1
    return int(math.floor((pool_gb / slot_gb) * _MEMORY_SAFETY_FACTOR))


def select_embedding_concurrency(
    system_memory_gb: float,
    code_backend: str,
    kg_backend: str,
    *,
    device: str = "cpu",
    both_gpu_resident: bool = True,
) -> EmbeddingConcurrencyBudget:
    """Derive the shared-pool embedding-concurrency budget for this host.

    Pure function (no probes, no I/O) so the tier-boundary sweep tests can
    exercise the whole parameter space — same discipline as the model
    selectors above.

    Implements the USER DESIGN RULING exactly (see the module-level block):
    ONE shared memory pool. Reserve the base footprint of EVERY concurrently
    active model first (code model + KG model when both are GPU-resident),
    then allocate each pipeline's parallel slots from the remaining pool via
    ``floor((pool / slot_footprint) * 0.8)``. Floor 1, cap
    ``_CONCURRENCY_CEILING``.

    Args:
        system_memory_gb: FREE memory on the shared device — free VRAM on a
            GPU tier, free RAM on a CPU tier. Measured by the caller (the same
            probe the ladder uses); this function takes it as data.
        code_backend: the code-embedding backend ID (a ``_CODE_BACKEND_*``
            value from :func:`select_code_embedding_backend`).
        kg_backend: the KG/text-embedding backend ID (a ``_KG_BACKEND_*``
            value from :func:`select_kg_embedding_backend`).
        device: "cuda" | "rocm" | "metal" | "cpu" — echoed into the budget for
            logging; does not change the math (the shared-pool reservation is
            device-agnostic; the CALLER decides whether both models are
            co-resident on one device via ``both_gpu_resident``).
        both_gpu_resident: True (default) when the code + KG models occupy the
            SAME memory device simultaneously (the GPU-accelerated case, and
            the CPU case where both Ollama models load into one RAM pool) → BOTH
            base footprints are reserved from the shared pool. False when only
            one pipeline is memory-resident at a time (reserve only the larger
            base) — a caller override for exotic split-device setups; the
            default is the conservative shared-pool reservation the incident
            demands.

    Returns:
        An :class:`EmbeddingConcurrencyBudget`.
    """
    mem = float(system_memory_gb or 0.0)
    if not math.isfinite(mem) or mem < 0.0:
        mem = 0.0

    code_base, code_slot = _footprint_for(code_backend)
    kg_base, kg_slot = _footprint_for(kg_backend)

    notes: "list[str]" = []

    # ── Reserve base footprints from the ONE shared pool ────────────────
    # When both models are co-resident (the GPU incident case), reserve BOTH
    # bases. When the caller says only one is resident at a time, reserve the
    # larger base (the worst case for the pool).
    if both_gpu_resident:
        reserved_code = code_base
        reserved_kg = kg_base
    else:
        # Only one pipeline resident at a time: the pool must survive the
        # larger of the two bases. Attribute the reservation to whichever is
        # bigger; zero the other for the breakdown.
        if code_base >= kg_base:
            reserved_code, reserved_kg = code_base, 0.0
        else:
            reserved_code, reserved_kg = 0.0, kg_base
        notes.append("single-resident: reserved only the larger base")

    pool = mem - reserved_code - reserved_kg
    if pool < 0.0:
        # The device can't even hold the base weights of the active models
        # with headroom — force the minimum-viable single-slot budget and say
        # so. (The service still runs; it just can't parallelise.)
        notes.append(
            f"pool underflow: free {mem:.1f} GB < reserved "
            f"{reserved_code + reserved_kg:.1f} GB — clamped to 1 slot"
        )
        pool = 0.0

    # ── code-embed service in-flight cap ───────────────────────────────
    # The code-embed service serves the CODE model; its per-slot footprint is
    # code_slot. Requests share the amortized code weights (already reserved
    # as code_base) and each adds one code_slot of activation.
    code_embed_max_concurrent = _clamp_slots(_formula_slots(pool, code_slot))

    # ── update-all per-project cap ─────────────────────────────────────
    # Each project's update runs a codegraph analyze (code-embed service) AND
    # a kg-sync (Ollama text model). Both draw from the SAME shared pool, so a
    # project's worst-case marginal footprint while active is one code_slot +
    # one kg_slot. Deriving the project cap from that combined per-project
    # slot keeps N-projects-at-once within the pool the formula guarantees.
    per_project_slot = code_slot + kg_slot
    update_all_max_parallel_projects = _clamp_slots(
        _formula_slots(pool, per_project_slot)
    )

    return EmbeddingConcurrencyBudget(
        code_embed_max_concurrent=code_embed_max_concurrent,
        update_all_max_parallel_projects=update_all_max_parallel_projects,
        reserved_code_base_gb=round(reserved_code, 3),
        reserved_kg_base_gb=round(reserved_kg, 3),
        pool_gb=round(pool, 3),
        system_memory_gb=round(mem, 3),
        device=device or "cpu",
        notes=tuple(notes),
    )


def resolve_concurrency_for_config(
    code_backend: str,
    kg_backend: str,
    vram_gb: float,
    ram_gb: float,
    has_gpu: bool,
    gpu_vendor: str = "",
) -> EmbeddingConcurrencyBudget:
    """v0.2.77 5c task 2: pick the shared memory pool for the host, then derive
    the concurrency budget. Extracted from install.py's
    ``_augment_config_with_concurrency`` so the installer monolith stays flat.

    Device / free-memory selection mirrors the ladder: when the host has a
    usable GPU AND the chosen code model is GPU-resident (CodeSage on the
    code-embed service), the shared pool is VRAM; otherwise the Ollama models
    load into RAM, so the pool is RAM. Uses the detected TOTAL as
    ``system_memory`` — the same probe the ladder consumes (there is no
    free/used split at install time; detected-total is the conservative,
    deterministic value to derive a persisted default from — a user who wants a
    different value sets ``CODE_EMBED_MAX_CONCURRENT`` explicitly).

    Pure (no probes, no I/O). Callers pass detected hardware fields.
    """
    vram = float(vram_gb or 0.0)
    ram = float(ram_gb or 0.0)
    code_on_gpu = bool(has_gpu) and code_backend == _CODE_BACKEND_CODESAGE
    if code_on_gpu and vram > 0.0:
        system_memory = vram
        device = (gpu_vendor or "gpu").lower()
    else:
        system_memory = ram
        device = "cpu"
    return select_embedding_concurrency(
        system_memory_gb=system_memory,
        code_backend=code_backend,
        kg_backend=kg_backend,
        device=device,
        both_gpu_resident=True,
    )
