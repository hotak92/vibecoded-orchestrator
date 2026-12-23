# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The names of the RL training event types — one home (v0.2.111).

The telemetry writer posts a ``retrieval`` event (the query and the nodes it
was shown) and a ``citation`` event (which of them the answer used) per task;
the hub stores them in ``launcher.db`` ``rl_events.event_type`` and every
trainer pairs the two on ``task_id``. Until v0.2.111 the corpus-health checker
(``scripts/trainability_check.py``) paired retrievals with an ``answer`` event
that no writer has emitted since the v3 schema, so it reported a 0% pair rate
on any real corpus. Writer and readers now import the names from here.

The hub's own allow-list of accepted event types (``vct-hub``
``rl_events_api.rs``) is Rust; the outcome types it also accepts
(``pre_bash`` / ``bash_outcome`` / ``edit_outcome``) are not training input.

Stdlib-only: the reranker image copies this file (see its Dockerfile).
"""

from __future__ import annotations

#: The query + the candidate nodes shown for one task.
RETRIEVAL = "retrieval"
#: Which of those nodes the answer used (the training label).
CITATION = "citation"
#: The event types a trainer pairs per ``task_id``, in pairing order.
TRAINING_PAIR = (RETRIEVAL, CITATION)
