# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The Python home of ``<vct_root_dir>/retrieval-tuning.toml``.

Preferences → Retrieval tuning in the launcher saves the four KG score
tiers of ``knowledge/concepts/score-driven-retrieval-tiers.md`` here, one
set per embedding family:

* ``kg_tier_min`` / ``kg_tier_single_chunk`` / ``kg_tier_three_chunks`` /
  ``kg_tier_full`` — the default family (qwen3, OpenAI);
* the same four names ending in ``_arctic`` — the arctic model. A file
  written before v0.2.114 has no ``_arctic`` keys: they read as the arctic
  defaults.

Two readers use this module:

* :mod:`vco_lib.config_projection` projects the stored values into every
  project's env as :data:`ENV_KEYS` (``KG_TIER_*`` / ``KG_TIER_*_ARCTIC``),
  which is how they reach search: ``weaviate_mcp/kg_query_core.py`` reads
  those env vars and ``resolve_tier_thresholds`` picks the set of the
  active embedding profile;
* :mod:`vco_lib.project_config` (the hub ``/config`` client) takes its
  defaults from :data:`DEFAULTS`.

The retired ``code_graph_score_floor`` key (:data:`RETIRED_KEYS`) is
superseded by the code-graph post-rerank floor (Preferences → "Code graph
search floors", ``VCO_CODE_GRAPH_POST_RERANK_FLOOR``): it is no longer
saved, and a file that still carries it reads fine, the key is ignored. The
read surfaces of the declared external contract (the hub's ``/config``
answer, :class:`vco_lib.project_config.RetrievalTuning`, the getter
scripts) still carry it, always at :data:`LEGACY_CODE_GRAPH_SCORE_FLOOR`.

MIRROR: the schema, the defaults and the validation rule exist on the Rust
side too (``launcher/src-tauri/src/commands/retrieval_tuning.rs`` — the
GUI's writer and authoritative gate — and
``launcher/src-tauri/vct-hub/src/retrieval_tuning_io.rs``), in the panel
(``RetrievalTuningPanel.svelte``) and in the CLI scripts
(``templates/scripts/vct_retrieval_tuning_{get,set}.{sh,ps1}``, which run
under a bare ``python3`` with no ``vco_lib``). The defaults MUST match
``kg_query_core.py``'s ``_TIER_THRESHOLDS`` / ``_ARCTIC_TIER_THRESHOLDS``.
Drift is caught by ``tests/test_retrieval_tuning_projection.py`` and
``tests/test_retrieval_tuning_roundtrip.py``.
"""

from __future__ import annotations

import math
import tomllib
from pathlib import Path
from typing import Mapping, Optional

from vco_lib.paths import vct_root_dir

FILENAME = "retrieval-tuning.toml"

#: The two sets, each in tier order (strictly increasing).
DEFAULT_SET: tuple[str, ...] = (
    "kg_tier_min",
    "kg_tier_single_chunk",
    "kg_tier_three_chunks",
    "kg_tier_full",
)
ARCTIC_SET: tuple[str, ...] = tuple(f"{name}_arctic" for name in DEFAULT_SET)

#: Every stored field, in file order.
FIELDS: tuple[str, ...] = DEFAULT_SET + ARCTIC_SET

#: Calibrated defaults — MUST match kg_query_core.py and the Rust consts.
DEFAULTS: dict[str, float] = {
    "kg_tier_min": 0.42,
    "kg_tier_single_chunk": 0.55,
    "kg_tier_three_chunks": 0.65,
    "kg_tier_full": 0.75,
    "kg_tier_min_arctic": 0.30,
    "kg_tier_single_chunk_arctic": 0.45,
    "kg_tier_three_chunks_arctic": 0.56,
    "kg_tier_full_arctic": 0.68,
}

#: The env var each field is projected to — the names kg_query_core reads.
ENV_KEYS: dict[str, str] = {name: name.upper() for name in FIELDS}

#: Keys a pre-v0.2.114 file may hold that are ignored on read.
RETIRED_KEYS: frozenset[str] = frozenset({"code_graph_score_floor"})

#: The value the deprecated, inert ``code_graph_score_floor`` is always
#: answered with on the read surfaces (its pre-v0.2.114 default).
LEGACY_CODE_GRAPH_SCORE_FLOOR = 0.35


def tuning_path() -> Path:
    """``<vct_root_dir>/retrieval-tuning.toml`` (honours ``VCT_STATE_DIR``)."""
    return vct_root_dir() / FILENAME


def validate(values: Mapping[str, float]) -> Optional[str]:
    """The first problem with ``values`` (all of :data:`FIELDS`), else None.

    Same rule as the Rust ``RetrievalTuning::validate``: every value a
    finite number in [0, 1], and within each set
    ``min < single_chunk < three_chunks < full`` (strict).
    """
    for name in FIELDS:
        v = values[name]
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return f"{name} is not a number: {v!r}"
        if not math.isfinite(v):
            return f"{name} is not a finite number: {v}"
        if not 0.0 <= v <= 1.0:
            return f"{name} must be in [0.0, 1.0], got {v}"
    for tier_set in (DEFAULT_SET, ARCTIC_SET):
        for lo_name, hi_name in zip(tier_set, tier_set[1:]):
            if not values[lo_name] < values[hi_name]:
                return (
                    f"{lo_name} ({values[lo_name]}) must be strictly less "
                    f"than {hi_name} ({values[hi_name]})"
                )
    return None


def read_saved(path: Optional[Path] = None) -> Optional[dict[str, float]]:
    """The values saved in the file, or None when there are none to use.

    A field absent from the file takes its default (so a pre-v0.2.114
    file yields the arctic defaults); :data:`RETIRED_KEYS` and any other
    unknown key are ignored. Returns None — "nothing saved" — when the
    file is missing, unreadable, not TOML, or fails :func:`validate` (the
    Rust readers fall back to the defaults in those cases too; returning
    None lets the projection omit the keys instead of writing defaults).
    """
    target = path if path is not None else tuning_path()
    try:
        raw = target.read_bytes()
    except OSError:
        return None
    try:
        parsed = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None
    values = {name: parsed.get(name, DEFAULTS[name]) for name in FIELDS}
    if validate(values) is not None:
        return None
    return {name: float(v) for name, v in values.items()}


def projected_env(path: Optional[Path] = None) -> dict[str, str]:
    """The ``KG_TIER_*`` / ``KG_TIER_*_ARCTIC`` env for the saved values.

    Empty when nothing usable is saved (:func:`read_saved` returned None):
    the projection then omits every key and search uses the calibrated
    defaults compiled into ``kg_query_core.py``.
    """
    saved = read_saved(path)
    if saved is None:
        return {}
    return {ENV_KEYS[name]: repr(saved[name]) for name in FIELDS}
