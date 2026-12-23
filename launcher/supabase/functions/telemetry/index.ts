// telemetry — receive batched telemetry events from the launcher /
// orchestrator clients and persist them to the `telemetry_events` table.
//
// Called by VCThelpers/telemetry/uploader.py::upload_pending() after each
// Claude reply, when the user opted in: the Stop hook
// .claude/hooks/session-stop-telemetry-upload.sh/.ps1 runs the one-shot
// `python -m VCThelpers.telemetry` detached. Deployed in production; the
// uploader's DEFAULT_URL points here.
//
// Wire contract (VCThelpers/telemetry/uploader.py::_wire_event):
//
//   POST /functions/v1/telemetry
//   Content-Type: application/json
//   User-Agent: vibecoded-telemetry/1.0
//   { "events": [
//       {
//         "event_type": "rl_retrieval" | "rl_citations" | ...,
//         "created_at": "<iso-8601>",   // when the event was queued
//         // ↓ TelemetryEvent envelope, attached at enqueue
//         //   (VCThelpers/telemetry/collector.py::enqueue_event)
//         "timestamp": "<iso-8601>",
//         "machine_hash": "<hex>",   // HMAC-SHA256(per-install salt, hardware address)
//         "orchestrator_version": "...",
//         "os_name": "Linux" | "Darwin" | "Windows",
//         "os_version": "...",
//         "python_version": "...",
//         "payload": { ... event-specific }
//       }, ...
//     ] }
//   `user_id_sha256` (Phase 2C) is accepted but no client sends it yet; the
//   column defaults to "".
//
// Response (200):
//   { "ok": true, "accepted": N, "rejected": M }
//   Invalid events (see isValidEvent) are dropped and counted in `rejected`;
//   the uploader logs a warning when M > 0. The uploader marks a batch sent
//   only when N + M equals its size; any other 2xx keeps the batch queued.
//
// Response (400):
//   { "ok": false, "error": "invalid_json_body" | "events_required" | ... }
//   The uploader halves a refused batch until the refused event is found and
//   removes it ("batch_too_large" is only halved).
//
// Response (429):
//   { "ok": false, "error": "rate_limited", "retry_after_seconds": S,
//     "limit": 120 }
//   Retry-After: S. One machine may upload 120 batches per fixed one-hour
//   window. The uploader waits for a short Retry-After; a longer one ends its
//   current run and leaves the batch queued for a later Stop hook.
//
// Response (413):
//   { "ok": false, "error": "body_too_large", "limit_bytes": MAX_BODY_BYTES }
//   The uploader packs batches under its own MAX_BATCH_BYTES (4 MiB), which
//   must stay below MAX_BODY_BYTES (tests/test_telemetry_upload_e2e.py).
//
// Response (500):
//   { "ok": false, "error": "service_misconfigured" | "db_insert_failed" |
//     "rate_limit_failed" }
//   The uploader retries a 500, except db_insert_failed with a `pg_4xx`
//   detail (the database refused the rows), which it halves like a 400.
//
// Anti-abuse posture:
//   - verify_jwt = false (clients have no JWT). No per-client key either: any
//     caller may POST; only the body is validated (allowlist, machine_hash,
//     size and count caps below)
//   - Body size cap: 5MB (reasonable for batches up to BATCH_SIZE=100 events)
//   - What a payload may carry is decided by the client where it is built
//     (docs/TELEMETRY.md lists it): never query or answer text, nothing from
//     a code search, only allow-listed extras; knowledge-graph titles, the
//     project name, session / task ids, embeddings, scores and unsalted
//     answer-chunk hashes ARE in rl_* payloads. This function does not
//     inspect payloads.
//   - machine_hash is a keyed hash (HMAC-SHA256 with a per-install random
//     salt the client never sends): stable per install, not reversible by
//     enumerating hardware addresses, not joinable to licence activations
//   - user_id_sha256 is opaque (cannot reverse without license-key DB)
//   - Rate limit: 120 batches per machine_hash per fixed one-hour window,
//     enforced atomically by telemetry_consume_rate_limit (migration
//     20261217000000_telemetry_rate_limit.sql). Over the limit the function
//     returns 429 + Retry-After without inserting any events.

import { buildCorsHeaders, makeJsonResponse } from "../_shared/http.ts";

const CORS_HEADERS = buildCorsHeaders({ methods: "POST, OPTIONS" });
const jsonResponse = makeJsonResponse(CORS_HEADERS);

const MAX_BODY_BYTES = 5 * 1024 * 1024; // 5MB
const MAX_EVENTS_PER_BATCH = 200; // uploader BATCH_SIZE is 100; defense in depth

// event_type allowlist — paranoia. Every type a client can queue must be
// here or its events are dropped: the collector's collect_* helpers and the
// RL writer (claude_mcp_servers/rl_client/telemetry_writer.py). Pinned by
// tests/test_telemetry_upload_e2e.py, which reads this list.
const KNOWN_EVENT_TYPES = new Set([
  "session_start",
  "rl_retrieval",
  "rl_citations",
  "qlearning_routing",
  "instinct_event",
  "hardware",
]);

interface IncomingEvent {
  event_type?: string;
  created_at?: string;
  timestamp?: string;
  machine_hash?: string;
  orchestrator_version?: string;
  os_name?: string;
  os_version?: string;
  python_version?: string;
  user_id_sha256?: string;
  payload?: Record<string, unknown>;
  // The uploader sends exactly the fields above (uploader._wire_event); the
  // index signature only tolerates an older or foreign client's extra keys,
  // which are never stored.
  [k: string]: unknown;
}

interface IncomingBatch {
  events?: IncomingEvent[];
}

interface RateLimitDecision {
  allowed: boolean;
  retryAfterSeconds: number;
  batchLimit: number;
}

function parseRateLimitDecision(value: unknown): RateLimitDecision | null {
  const row = Array.isArray(value) ? value[0] : value;
  if (typeof row !== "object" || row === null) return null;
  const candidate = row as Record<string, unknown>;
  const allowed = candidate.allowed;
  const retryAfter = candidate.retry_after_seconds;
  const limit = candidate.batch_limit;
  if (
    typeof allowed !== "boolean" ||
    typeof retryAfter !== "number" || !Number.isInteger(retryAfter) ||
    retryAfter < 0 ||
    typeof limit !== "number" || !Number.isInteger(limit) || limit < 1
  ) {
    return null;
  }
  return { allowed, retryAfterSeconds: retryAfter, batchLimit: limit };
}

function isValidEvent(e: IncomingEvent): boolean {
  if (typeof e !== "object" || e === null) return false;
  if (typeof e.event_type !== "string" || e.event_type.length === 0) return false;
  if (!KNOWN_EVENT_TYPES.has(e.event_type)) return false;
  // Light shape checks — server-side schema enforcement happens at the
  // DB layer (column types). We just want to reject the obvious garbage
  // before paying the round-trip to PG.
  if (
    typeof e.machine_hash !== "string" || !/^[0-9a-f]{64}$/.test(e.machine_hash)
  ) return false;
  return true;
}

Deno.serve(async (req: Request) => {
  if (req.method === "OPTIONS") {
    return new Response("ok", { headers: CORS_HEADERS });
  }
  if (req.method !== "POST") {
    return jsonResponse({ ok: false, error: "method_not_allowed" }, 405);
  }

  // Body-size guard before parsing JSON (avoids OOM-via-huge-body attacks).
  const contentLength = parseInt(req.headers.get("content-length") ?? "0", 10);
  if (contentLength > MAX_BODY_BYTES) {
    return jsonResponse(
      { ok: false, error: "body_too_large", limit_bytes: MAX_BODY_BYTES },
      413,
    );
  }

  let batch: IncomingBatch;
  try {
    batch = await req.json();
  } catch (_) {
    return jsonResponse({ ok: false, error: "invalid_json_body" }, 400);
  }

  if (!Array.isArray(batch.events)) {
    return jsonResponse({ ok: false, error: "events_required" }, 400);
  }
  if (batch.events.length === 0) {
    return jsonResponse({ ok: true, accepted: 0 });
  }
  if (batch.events.length > MAX_EVENTS_PER_BATCH) {
    return jsonResponse(
      {
        ok: false,
        error: "batch_too_large",
        limit: MAX_EVENTS_PER_BATCH,
        got: batch.events.length,
      },
      400,
    );
  }

  // Drop invalid events silently — better than 400-ing the whole batch
  // because clients can't easily retry individual events. The uploader's
  // batch is opaque to it after enqueue; if we 400, all 100 events
  // would be marked failed and retried, including the valid ones.
  const validEvents = batch.events.filter(isValidEvent);

  if (validEvents.length === 0) {
    return jsonResponse({ ok: true, accepted: 0, rejected: batch.events.length });
  }

  // ─── Persist to PG ─────────────────────────────────────────────────────
  const supabaseUrl = Deno.env.get("SUPABASE_URL");
  const serviceRoleKey = Deno.env.get("SUPABASE_SERVICE_ROLE_KEY");
  if (!supabaseUrl || !serviceRoleKey) {
    return jsonResponse({ ok: false, error: "service_misconfigured" }, 500);
  }

  // Atomically consume one fixed-window slot for every machine represented in
  // this batch BEFORE inserting anything. The SQL function owns the limit and
  // window constants; an over-limit machine refuses the whole batch. A limiter
  // failure is retryable (500), never an unlimited bypass.
  const machineHashes = [...new Set(validEvents.map((e) => e.machine_hash!))];
  let limitResp: Response;
  try {
    limitResp = await fetch(
      `${supabaseUrl}/rest/v1/rpc/telemetry_consume_rate_limit`,
      {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          apikey: serviceRoleKey,
          Authorization: `Bearer ${serviceRoleKey}`,
        },
        body: JSON.stringify({ p_machine_hashes: machineHashes }),
        signal: AbortSignal.timeout(10_000),
      },
    );
  } catch (e) {
    console.error(
      `[telemetry] rate-limit fetch failed: ${String(e).slice(0, 300)}`,
    );
    return jsonResponse(
      { ok: false, error: "rate_limit_failed", detail: "upstream_unreachable" },
      500,
    );
  }

  if (!limitResp.ok) {
    const errBody = await limitResp.text().catch(() => "");
    console.error(
      `[telemetry] rate-limit RPC returned ${limitResp.status}: ${
        errBody.slice(0, 300)
      }`,
    );
    return jsonResponse(
      {
        ok: false,
        error: "rate_limit_failed",
        detail: `pg_${limitResp.status}`,
      },
      500,
    );
  }

  const limitDecision = parseRateLimitDecision(
    await limitResp.json().catch(() => null),
  );
  if (!limitDecision) {
    console.error("[telemetry] rate-limit RPC returned an invalid decision");
    return jsonResponse(
      { ok: false, error: "rate_limit_failed", detail: "invalid_response" },
      500,
    );
  }
  if (!limitDecision.allowed) {
    const retryAfter = Math.max(1, limitDecision.retryAfterSeconds);
    const response = jsonResponse(
      {
        ok: false,
        error: "rate_limited",
        retry_after_seconds: retryAfter,
        limit: limitDecision.batchLimit,
      },
      429,
    );
    response.headers.set("Retry-After", String(retryAfter));
    return response;
  }

  // Bulk-insert via PostgREST. The `telemetry_events` table is created
  // by the migration at supabase/migrations/20260516020000_telemetry_events.sql.
  // Each row: event_type, created_at (client TS), timestamp (client TS),
  // machine_hash, os_*, python_version, user_id_sha256, payload (jsonb).
  const rows = validEvents.map((e) => ({
    event_type: e.event_type,
    client_created_at: e.created_at ?? e.timestamp ?? new Date().toISOString(),
    client_timestamp: e.timestamp ?? null,
    machine_hash: e.machine_hash,
    orchestrator_version: e.orchestrator_version ?? "",
    os_name: e.os_name ?? "",
    os_version: e.os_version ?? "",
    python_version: e.python_version ?? "",
    user_id_sha256: e.user_id_sha256 ?? "", // Phase 2C
    payload: e.payload ?? {},
  }));

  let pgResp: Response;
  try {
    pgResp = await fetch(`${supabaseUrl}/rest/v1/telemetry_events`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        apikey: serviceRoleKey,
        Authorization: `Bearer ${serviceRoleKey}`,
        // Don't return the inserted rows — we just need the count.
        Prefer: "return=minimal",
      },
      body: JSON.stringify(rows),
      signal: AbortSignal.timeout(10_000),
    });
  } catch (e) {
    console.error(
      `[telemetry] PG insert fetch failed: ${String(e).slice(0, 300)}`,
    );
    return jsonResponse(
      { ok: false, error: "db_insert_failed", detail: "upstream_unreachable" },
      500,
    );
  }

  if (!pgResp.ok) {
    const errBody = await pgResp.text().catch(() => "");
    console.error(
      `[telemetry] PG insert returned ${pgResp.status}: ${errBody.slice(0, 300)}`,
    );
    return jsonResponse(
      {
        ok: false,
        error: "db_insert_failed",
        detail: `pg_${pgResp.status}`,
      },
      500,
    );
  }

  // Log success without the user_id_sha256 (still opaque but treated
  // as a sensitive field to avoid log-aggregator analytics on user
  // behavior). Just count + event-type breakdown.
  const typeBreakdown: Record<string, number> = {};
  for (const ev of validEvents) {
    typeBreakdown[ev.event_type!] = (typeBreakdown[ev.event_type!] ?? 0) + 1;
  }
  console.log(
    `[telemetry] OK accepted=${validEvents.length} ` +
      `rejected=${batch.events.length - validEvents.length} ` +
      `breakdown=${JSON.stringify(typeBreakdown)}`,
  );

  return jsonResponse({
    ok: true,
    accepted: validEvents.length,
    rejected: batch.events.length - validEvents.length,
  });
});
