# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""v0.2.110 P4 — the artifact registry is written AFTER the hub owns the DB.

Field report: ``install.py --update`` logged 16x ``register_artifact_version``
returning False on the first run; the second ``--update`` recorded them. Root
cause: the schema-correctness step (7d) ran BEFORE the vct-hub step (8), and
launcher.db — whose ``artifact_schema_versions`` table the registry writes into
— is created/migrated by the hub (``vct-hub --ensure-db`` / ``Db::open`` at
server start). Fix: 7d runs after the hub, and it asks the schema owner to
ensure the DB first.

Red pre-fix: ``_run_schema_migration_scripts`` never calls ``ensure_registry``.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def test_registry_schema_is_ensured_before_any_registry_write(monkeypatch):
    import install
    from vco_lib import artifact_version_registry as avr
    from vco_lib import codegraph_registry_reconcile as cgrr
    from vco_lib import launcher_db_reader
    from vco_lib import schema_migration_runner as smr
    from vco_lib import service_reconcile

    events: list[str] = []

    monkeypatch.setattr(install, "_weaviate_awaits_confirmation", lambda *a, **k: False)
    monkeypatch.setattr(install, "_run_additive_temporal_props_migration", lambda r: None)
    monkeypatch.setattr(install, "_translate_migration_report_to_deferrals", lambda *a, **k: None)
    monkeypatch.setattr(install, "_log_install_event", lambda *a, **k: None)
    monkeypatch.setattr(install, "_migrate_kg_named_vector_slots", lambda r: events.append("slots"))
    monkeypatch.setattr(install, "_emit_lowercase_codegraph_cleanup_deferrals",
                        lambda r: events.append("lowercase"))
    monkeypatch.setattr(install._weaviate_vector_index, "run_update_step",
                        lambda *a, **k: events.append("vector-index"))
    monkeypatch.setattr(install._project_init, "_launcher_db_path",
                        lambda: Path("/nonexistent/launcher.db"))
    monkeypatch.setattr(launcher_db_reader, "get_orchestrator_root_project_id", lambda: "proj")

    monkeypatch.setattr(smr, "resolve_codegraph_migration_inputs",
                        lambda env, **k: (None, dict(env), None))

    def _ensure_registry(*a, **k):
        events.append("ensure-db")
        return True, ""

    monkeypatch.setattr(service_reconcile, "ensure_registry", _ensure_registry)

    def _record_bundle(*a, **k):
        events.append("bundle")
        return {"ok": True}

    monkeypatch.setattr(avr, "record_bundle_materialization", _record_bundle)

    def _run_migrations(*a, **k):
        events.append("run-migrations")
        return SimpleNamespace(registered=[], up_to_date=[], applied=[],
                               refused=[], errors=[], pending_regenerate=[])

    monkeypatch.setattr(smr, "run_schema_migrations", _run_migrations)
    monkeypatch.setattr(cgrr, "reconcile_codegraph_registry",
                        lambda *a, **k: events.append("reconcile"))

    install._run_schema_migration_scripts(SimpleNamespace())

    assert "ensure-db" in events, events
    first_write = next(i for i, e in enumerate(events) if e in ("bundle", "run-migrations"))
    assert events.index("ensure-db") < first_write, events
    # and the registry writes still ran
    assert "bundle" in events and "run-migrations" in events, events