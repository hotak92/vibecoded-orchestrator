-- 20261217000000_telemetry_rate_limit.sql
--
-- Per-machine telemetry upload rate limit. One fixed one-hour window allows
-- 120 batches per machine_hash (the uploader sends at most 100 events per
-- batch, normally after a Claude reply). The edge function calls only the
-- SECURITY DEFINER function below with its service-role key.
--
-- The INSERT ... ON CONFLICT ... RETURNING is the counter's only increment:
-- concurrent requests cannot both pass from the same pre-increment count.
-- Sorted per-machine advisory locks make a multi-machine decision atomic:
-- every hash is checked before any is charged, and refused batches charge
-- nothing. Each call prunes at most 128 old buckets through its own index.
-- Everything is idempotent and service-only.

create table if not exists public.telemetry_rate_limit_buckets (
  machine_hash   text not null,
  window_start   timestamptz not null,
  request_count  integer not null default 0 check (request_count >= 0),
  primary key (machine_hash, window_start)
);

create index if not exists telemetry_rate_limit_buckets_window_start_idx
  on public.telemetry_rate_limit_buckets (window_start, machine_hash);

alter table public.telemetry_rate_limit_buckets enable row level security;

-- No direct table access, including for the service role: its only surface is
-- the locked-down function below, whose owner performs the counter mutation.
revoke all on table public.telemetry_rate_limit_buckets
  from public, anon, authenticated, service_role;

create or replace function public.telemetry_consume_rate_limit(
  p_machine_hashes text[]
)
returns table (
  allowed boolean,
  retry_after_seconds integer,
  batch_count integer,
  batch_limit integer
)
language plpgsql
security definer
set search_path = ''
as $$
declare
  c_batch_limit constant integer := 120;
  v_now constant timestamptz := now();
  v_window_start constant timestamptz :=
    date_trunc('hour', now() at time zone 'utc') at time zone 'utc';
  v_machine_hash text;
  v_count integer;
begin
  if p_machine_hashes is null or cardinality(p_machine_hashes) = 0 then
    raise exception 'at least one machine_hash is required';
  end if;

  -- Bound each call's prune work. The composite index serves both the range
  -- and the deterministic order; the primary key identifies rows to delete.
  delete from public.telemetry_rate_limit_buckets as buckets
   where (buckets.machine_hash, buckets.window_start) in (
     select machine_hash, window_start
       from public.telemetry_rate_limit_buckets
      where window_start < v_window_start - interval '2 hours'
      order by window_start, machine_hash
      limit 128
   );

  -- Sorted advisory locks serialize overlapping machine sets without an [A,B]
  -- versus [B,A] deadlock. They also cover a bucket that does not exist yet.
  for v_machine_hash in
    select distinct unnest(p_machine_hashes) as machine_hash order by machine_hash
  loop
    if v_machine_hash !~ '^[0-9a-f]{64}$' then
      raise exception 'malformed machine_hash';
    end if;
    perform pg_catalog.pg_advisory_xact_lock(
      pg_catalog.hashtextextended(v_machine_hash, 0)
    );
  end loop;

  -- Check EVERY represented machine before charging any. Refusal is therefore
  -- all-or-nothing: no machine loses a slot because another one is exhausted.
  allowed := true;
  batch_count := 0;
  for v_machine_hash in
    select distinct unnest(p_machine_hashes) as machine_hash order by machine_hash
  loop
    select coalesce((
      select request_count
        from public.telemetry_rate_limit_buckets
       where machine_hash = v_machine_hash
         and window_start = v_window_start
    ), 0) into v_count;
    batch_count := greatest(batch_count, v_count + 1);
    if v_count >= c_batch_limit then
      allowed := false;
    end if;
  end loop;

  batch_limit := c_batch_limit;
  retry_after_seconds := case
    when allowed then 0
    else greatest(
      1,
      ceil(extract(epoch from (v_window_start + interval '1 hour' - v_now)))::integer
    )
  end;
  if not allowed then
    return next;
    return;
  end if;

  -- All machines have capacity and their advisory locks are held: charge each
  -- distinct machine exactly once. RETURNING pins the atomic increment itself.
  for v_machine_hash in
    select distinct unnest(p_machine_hashes) as machine_hash order by machine_hash
  loop
    insert into public.telemetry_rate_limit_buckets as buckets
      (machine_hash, window_start, request_count)
    values (v_machine_hash, v_window_start, 1)
    on conflict (machine_hash, window_start)
    do update set request_count = buckets.request_count + 1
    returning request_count into v_count;
  end loop;

  return next;
end;
$$;

revoke all on function public.telemetry_consume_rate_limit(text[])
  from public, anon, authenticated;
grant execute on function public.telemetry_consume_rate_limit(text[])
  to service_role;

comment on table public.telemetry_rate_limit_buckets is
  'Atomic fixed-window telemetry upload counters. Service role has no direct '
  'table access; telemetry_consume_rate_limit is its only interface.';
