-- 20261217000000_telemetry_rate_limit.sql
--
-- Per-machine telemetry upload rate limit. One fixed one-hour window allows
-- 120 batches per machine_hash (the uploader sends at most 100 events per
-- batch, normally after a Claude reply). The edge function calls only the
-- SECURITY DEFINER function below with its service-role key.
--
-- The INSERT ... ON CONFLICT ... RETURNING is the counter's only mutation:
-- concurrent requests cannot both pass from the same pre-increment count.
-- Each call also prunes buckets more than two hours old, including buckets of
-- machines that no longer upload. Everything is idempotent and service-only.

create table if not exists public.telemetry_rate_limit_buckets (
  machine_hash   text not null,
  window_start   timestamptz not null,
  request_count  integer not null default 0 check (request_count >= 0),
  primary key (machine_hash, window_start)
);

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
  v_window_start constant timestamptz := date_trunc('hour', now());
  v_machine_hash text;
  v_count integer;
begin
  if p_machine_hashes is null or cardinality(p_machine_hashes) = 0 then
    raise exception 'at least one machine_hash is required';
  end if;

  delete from public.telemetry_rate_limit_buckets
   where window_start < v_window_start - interval '2 hours';

  -- The edge function de-duplicates the array. A multi-machine batch consumes
  -- one slot for each represented machine, and is refused if any is over its
  -- limit; its normal single-machine case executes this loop once.
  foreach v_machine_hash in array p_machine_hashes loop
    if v_machine_hash !~ '^[0-9a-f]{64}$' then
      raise exception 'malformed machine_hash';
    end if;

    insert into public.telemetry_rate_limit_buckets as buckets
      (machine_hash, window_start, request_count)
    values (v_machine_hash, v_window_start, 1)
    on conflict (machine_hash, window_start)
    do update set request_count = buckets.request_count + 1
    returning request_count into v_count;

    batch_count := greatest(coalesce(batch_count, 0), v_count);
    if v_count > c_batch_limit then
      allowed := false;
    end if;
  end loop;

  allowed := coalesce(allowed, true);
  batch_limit := c_batch_limit;
  retry_after_seconds := case
    when allowed then 0
    else greatest(
      1,
      ceil(extract(epoch from (v_window_start + interval '1 hour' - v_now)))::integer
    )
  end;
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
