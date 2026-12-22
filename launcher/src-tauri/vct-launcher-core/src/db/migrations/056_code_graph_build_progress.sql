-- 056: code_graph_builds.progress_json — live progress of a DETACHED walk.
--
-- A detached code-graph walk (install resync, owed-work worker) registers its
-- driver pid on the row and, since this migration, relays "files n / N" to
-- the hub every few seconds (POST .../codegraph-builds/progress). The hub
-- stores the latest report here as one JSON object:
--   {"pid": <driver pid>, "seen": n, "total": N, "detail": "...",
--    "phase": "...", "at": <epoch ms>}
-- and also writes n into files_analyzed.
--
-- NULL = no report. The value is trusted ONLY while it describes the row it
-- sits on (status = running, same pid, at >= started_at): the reader checks
-- that, so no lifecycle write has to clear the column and a stale report can
-- never be shown for a later walk. Launcher-run builds never write it (their
-- progress travels on the analyzer pipe).
--
-- Plain additive ALTER TABLE: idempotent via the runner version check, not
-- self-transactional.

ALTER TABLE code_graph_builds ADD COLUMN progress_json TEXT;
