-- 20261206000000_telemetry_retention_30d.sql
--
-- Telemetry retention: delete public.telemetry_events rows older than 30 days,
-- on a daily schedule.
--
-- DECISION: owner 2026-12-04 ("ok 30 days", enforce). This aligns what we keep
-- server-side with the privacy policy published on the website: telemetry
-- events are retained for at most 30 days and then deleted automatically. The
-- previous intent (deferred in 20260516020000_telemetry_events.sql) was 180 days;
-- that is superseded by this file.
--
-- DEPLOY IS THE RELEASE TAG. The `supabase-deploy` job in
-- .github/workflows/release.yml runs `supabase db push --include-all` at the
-- tag, so tagging a release APPLIES this file to the Supabase project
-- (ovpdtijpdchzlxbojhsg) and the 30-day retention becomes live then. The owner
-- approved 30-day retention on 2026-12-04; this is not a separate manual step.
--
-- ONE PREREQUISITE (Dashboard, before the tag): `pg_cron` must be enabled on
-- the project — Dashboard -> Database -> Extensions -> pg_cron. The
-- `create extension if not exists pg_cron;` below installs it when the
-- migrating role may; if it cannot, the extension must be turned on from the
-- Dashboard first. Until pg_cron exists the schedule is not created, the
-- 30-day job is NOT live, and re-running the file (or the next tag) applies it.
--
-- IDEMPOTENT / DRIFT-TOLERANT. Two things drift on the deployed DB:
--
--   1. The live table carries a legacy `ingested_at timestamptz` column instead
--      of the canonical `server_received_at timestamptz` the edge function and
--      the 20260516 migration assume. Supabase records a migration as applied
--      by filename, so the V52-G rewrite of 20260516 (which adds
--      server_received_at via ADD COLUMN IF NOT EXISTS) never re-ran on the
--      live project — `server_received_at` can therefore still be absent when
--      this file runs. The DO block below reconciles that: it adds
--      `server_received_at` (NOT NULL DEFAULT now()) only when it is missing,
--      and backfills the true receive time from `ingested_at` when that legacy
--      column exists. The reverse case (canonical present, legacy absent) and
--      the already-aligned case (both present) are left untouched — an
--      existing `server_received_at` is authoritative and is never
--      overwritten. No row is dropped and no column is dropped. The table is
--      empty today, but every statement is safe against a populated table too.
--
--   2. `pg_cron` is available on Supabase but is not installed on this project
--      by default. `create extension if not exists pg_cron;` installs it when
--      the migrating role may do so. If that statement fails (role lacks
--      privilege, or the extension must be turned on from the Dashboard),
--      enable it at Dashboard -> Database -> Extensions -> pg_cron and re-run
--      this file: every statement below is safe to re-run. The 30-day job is
--      NOT live until the extension exists AND this file has been applied.

-- ─── 1. Reconcile the ingested_at / server_received_at drift ────────────
do $$
declare
  has_server_received_at boolean;
  has_ingested_at        boolean;
  ingested_at_type       text;
begin
  select exists (
    select 1 from information_schema.columns
    where table_schema = 'public'
      and table_name   = 'telemetry_events'
      and column_name  = 'server_received_at'
  ) into has_server_received_at;

  -- One lookup gives both the presence and the type of the legacy column.
  select coalesce(
           (select udt_name from information_schema.columns
             where table_schema = 'public'
               and table_name   = 'telemetry_events'
               and column_name  = 'ingested_at'),
           ''
         ) into ingested_at_type;

  has_ingested_at := ingested_at_type <> '';

  if not has_server_received_at then
    -- Drifted DB: add the canonical column. NOT NULL DEFAULT now() keeps the
    -- ADD COLUMN valid on a populated table.
    alter table public.telemetry_events
      add column server_received_at timestamptz not null default now();

    -- Backfill the true receive time from the legacy column. This runs ONLY
    -- when we just created server_received_at, so a pre-existing authoritative
    -- value is never overwritten. `where ingested_at is not null` skips legacy
    -- NULLs, which keep the now() default. The type guard avoids a cast error
    -- if the legacy column was not a timestamp.
    if has_ingested_at and ingested_at_type in ('timestamptz', 'timestamp') then
      execute
        'update public.telemetry_events
            set server_received_at = ingested_at
          where ingested_at is not null';
    end if;
  end if;

  -- Opposite case (server_received_at present, ingested_at absent) and the
  -- already-aligned case (both present): nothing to do. The legacy ingested_at
  -- column is left in place — dropping columns is destructive and out of scope
  -- for a retention migration.
end $$;

-- ─── 2. Install pg_cron (required for the scheduled delete) ─────────────
create extension if not exists pg_cron;

-- ─── 3. Schedule the daily 30-day retention job (idempotent) ────────────
do $$
declare
  jid bigint;
begin
  -- Remove any prior job with the same name so re-running this file cannot
  -- create duplicates. Look the id up by name first: cron.unschedule(jobid)
  -- is present in every pg_cron version, and a missing job is a no-op (jid
  -- stays NULL), so no "job does not exist" error is raised.
  select jobid into jid from cron.job where jobname = 'telemetry-retention-30d';
  if jid is not null then
    perform cron.unschedule(jid);
  end if;

  -- Daily at 03:00 (server/UTC time): delete events older than 30 days.
  perform cron.schedule(
    'telemetry-retention-30d',
    '0 3 * * *',
    $cron$ delete from public.telemetry_events
             where server_received_at < now() - interval '30 days' $cron$
  );
end $$;
