-- SPDX-License-Identifier: AGPL-3.0-or-later
-- Copyright (c) 2026 VibeCoded Tools
-- Migration 055 (v0.2.111 P7): the `ollama` service becomes `local_models`.
--
-- Rename service_endpoints.service and three app_state keys, and mark every
-- pre-existing endpoint container-backed. Mode, port, container_name and
-- data_mount stay unchanged: install.py's switch-over owns the managed
-- container rename, and adopted rows name foreign endpoints. A native backend
-- is valid only for a vco_managed local_models row.
-- `ollama.port_override` is NOT renamed: it is the name of old data, and the
-- importers that fold and delete it (service_endpoints.py / .rs,
-- service_reconcile.py) read it under that name.
--
-- SQLite cannot ALTER the CHECK on the primary key, so this follows migration
-- 034's self-transactional create-copy-drop-rename pattern. A crash after this
-- COMMIT but before the runner's version insert re-runs the rebuild safely:
-- no `ollama` key remains and every statement converges.
-- LAUNCHER_DB_TABLE_SET_VERSION bumps 54 -> 55 atomically with registration.

PRAGMA foreign_keys = OFF;

BEGIN;

CREATE TABLE service_endpoints_v2 (
  service           TEXT PRIMARY KEY CHECK (service IN ('weaviate','local_models','code_embed')),
  mode              TEXT NOT NULL CHECK (mode IN ('vco_managed','adopted_container','adopted_external')),
  backend           TEXT NOT NULL DEFAULT 'container' CHECK (backend IN ('container','native')),
  scheme            TEXT NOT NULL DEFAULT 'http' CHECK (scheme IN ('http','https')),
  host              TEXT NOT NULL DEFAULT 'localhost',
  port              INTEGER NOT NULL CHECK (port BETWEEN 1 AND 65535),
  grpc_port         INTEGER CHECK (grpc_port IS NULL OR grpc_port BETWEEN 1 AND 65535),
  container_name    TEXT,
  compose_project   TEXT,
  data_mount_json   TEXT,
  enabled           INTEGER NOT NULL DEFAULT 1,
  autostart         INTEGER NOT NULL DEFAULT 1,
  source            TEXT NOT NULL,
  confirmed_by_user INTEGER NOT NULL DEFAULT 0,
  verified_at       INTEGER,
  updated_at        INTEGER NOT NULL,
  CHECK (mode <> 'adopted_container' OR container_name IS NOT NULL),
  CHECK (mode <> 'vco_managed' OR host IN ('localhost','127.0.0.1')),
  CHECK (service <> 'weaviate' OR grpc_port IS NOT NULL),
  CHECK (service <> 'code_embed' OR mode = 'vco_managed'),
  CHECK (backend <> 'native' OR (service = 'local_models' AND mode = 'vco_managed'))
);

INSERT INTO service_endpoints_v2
  (service, mode, scheme, host, port, grpc_port, container_name, compose_project,
   data_mount_json, enabled, autostart, source, confirmed_by_user, verified_at, updated_at)
SELECT CASE WHEN service = 'ollama' THEN 'local_models' ELSE service END,
       mode, scheme, host, port, grpc_port, container_name, compose_project,
       data_mount_json, enabled, autostart, source, confirmed_by_user, verified_at, updated_at
FROM service_endpoints;

DROP TABLE service_endpoints;
ALTER TABLE service_endpoints_v2 RENAME TO service_endpoints;

-- A value already stored under the new key wins; the old row is removed.
UPDATE app_state SET key = 'local_models.idle_unload'
 WHERE key = 'ollama.idle_unload'
   AND NOT EXISTS (SELECT 1 FROM app_state WHERE key = 'local_models.idle_unload');
DELETE FROM app_state WHERE key = 'ollama.idle_unload';

UPDATE app_state SET key = 'kg_summary_local_model'
 WHERE key = 'kg_summary_ollama_model'
   AND NOT EXISTS (SELECT 1 FROM app_state WHERE key = 'kg_summary_local_model');
DELETE FROM app_state WHERE key = 'kg_summary_ollama_model';

UPDATE app_state SET key = 'code_embed_local_model'
 WHERE key = 'code_embed_ollama_model'
   AND NOT EXISTS (SELECT 1 FROM app_state WHERE key = 'code_embed_local_model');
DELETE FROM app_state WHERE key = 'code_embed_ollama_model';

COMMIT;

PRAGMA foreign_keys = ON;
PRAGMA foreign_key_check;
