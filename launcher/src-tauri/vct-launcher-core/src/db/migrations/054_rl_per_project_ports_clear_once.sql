-- SPDX-License-Identifier: AGPL-3.0-or-later
-- Copyright (c) 2026 VibeCoded Tools
-- Migration 054 (v0.2.111): remove the per-project RL reranker port rows a
-- global RL install left behind, once.
--
-- BACKGROUND
-- ----------
-- Until v0.2.48 the RL reranker ran one container PER PROJECT, and the
-- launcher allocated each project a host port in `module_ports`
-- (`module_id = 'vct-rl-reranker'`, 11442 for the orchestrator root, a
-- random 11500..11900 port otherwise). v0.2.49 made it ONE global container
-- (`module_installs` row with `project_id IS NULL`, host port
-- GLOBAL_RL_PORT). The boot migration `auto_migrate_per_project_to_global`
-- deleted the per-project install rows but not their `module_ports` rows, so
-- every migrated machine kept them (e.g. 11738 / 11810 / 11884). Nothing
-- reads them for a global install (the hub's /config, the finetune path and
-- the dashboard probe all answer GLOBAL_RL_PORT), but they make the database
-- claim ports no container uses. v0.2.111 also makes the boot migration
-- delete them as it migrates (module_service.rs), so this pass is for the
-- machines that migrated before.
--
-- WHAT IT DELETES
-- ---------------
-- Exactly the `module_ports` rows of `vct-rl-reranker` — written only by the
-- launcher's own RL port allocation (module_ports is a launcher-written
-- table) — and only when the GLOBAL install row of `vct-rl-reranker` exists
-- AND no per-project install row of it is left. A machine that still has
-- any per-project RL install row (on its own, or beside a global one the boot
-- migration has not finished folding in) keeps every row: those ports may be
-- the ones its containers listen on.
--
-- NOT TOUCHED: every other module's ports, every install row, every RL
-- event, model and setting.
--
-- ONCE: the runner records version 54 in `_schema_migrations`. Not
-- self-transactional: a plain DELETE riding the runner's outer transaction.
-- LAUNCHER_DB_TABLE_SET_VERSION bumps 53 -> 54 atomically with this
-- migration's Rust registration.

DELETE FROM module_ports
WHERE module_id = 'vct-rl-reranker'
  AND EXISTS (
      SELECT 1 FROM module_installs
      WHERE module_id = 'vct-rl-reranker' AND project_id IS NULL
  )
  AND NOT EXISTS (
      SELECT 1 FROM module_installs
      WHERE module_id = 'vct-rl-reranker' AND project_id IS NOT NULL
  );
