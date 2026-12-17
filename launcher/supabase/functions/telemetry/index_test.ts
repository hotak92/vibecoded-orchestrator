// Behavioural tests for the telemetry request handler. No Supabase or network:
// capture Deno.serve's callback at module load and inject fetch responses.

import {
  assertEquals,
  assertStringIncludes,
} from "https://deno.land/std@0.224.0/assert/mod.ts";

type TelemetryHandler = (request: Request) => Response | Promise<Response>;

let telemetryHandler: TelemetryHandler | undefined;
const serveDescriptor = Object.getOwnPropertyDescriptor(Deno, "serve");
if (!serveDescriptor) throw new Error("Deno.serve descriptor unavailable");
Object.defineProperty(Deno, "serve", {
  configurable: true,
  writable: true,
  value: (handler: TelemetryHandler) => {
    telemetryHandler = handler;
    return null;
  },
});
try {
  await import("./index.ts");
} finally {
  Object.defineProperty(Deno, "serve", serveDescriptor);
}
if (!telemetryHandler) throw new Error("index.ts did not register Deno.serve");
const handle: TelemetryHandler = telemetryHandler;

Deno.env.set("SUPABASE_URL", "http://supabase.test");
Deno.env.set("SUPABASE_SERVICE_ROLE_KEY", "test-service-role");

const MACHINE = "a".repeat(64);
const OTHER_MACHINE = "b".repeat(64);

function request(events: unknown[]): Request {
  return new Request("http://function.test/telemetry", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ events }),
  });
}

function event(machineHash: unknown = MACHINE): Record<string, unknown> {
  return {
    event_type: "rl_retrieval",
    created_at: "2026-12-17T00:00:00Z",
    machine_hash: machineHash,
    payload: {},
  };
}

function decision(allowed: boolean, retryAfter = 0): Response {
  return new Response(
    JSON.stringify([{
      allowed,
      retry_after_seconds: retryAfter,
      batch_count: allowed ? 1 : 121,
      batch_limit: 120,
    }]),
    { status: 200, headers: { "Content-Type": "application/json" } },
  );
}

async function withFetch(
  fake: (
    input: Request | URL | string,
    init?: RequestInit,
  ) => Promise<Response>,
  run: () => Promise<void>,
): Promise<void> {
  const original = globalThis.fetch;
  globalThis.fetch = fake;
  try {
    await run();
  } finally {
    globalThis.fetch = original;
  }
}

Deno.test("over the per-machine limit returns 429 + Retry-After and inserts nothing", async () => {
  const calls: string[] = [];
  await withFetch(async (input) => {
    const url = String(input);
    calls.push(url);
    if (url.endsWith("/rest/v1/rpc/telemetry_consume_rate_limit")) {
      return decision(false, 1234);
    }
    throw new Error(`a rate-limited batch must not reach ${url}`);
  }, async () => {
    const response = await handle(request([event()]));
    assertEquals(response.status, 429);
    assertEquals(response.headers.get("Retry-After"), "1234");
    assertEquals(await response.json(), {
      ok: false,
      error: "rate_limited",
      retry_after_seconds: 1234,
      limit: 120,
    });
  });
  assertEquals(calls, [
    "http://supabase.test/rest/v1/rpc/telemetry_consume_rate_limit",
  ]);
});

Deno.test("an allowed batch consumes one atomic window slot per machine before insert", async () => {
  const calls: Array<{ url: string; body: unknown }> = [];
  await withFetch(async (input, init) => {
    const url = String(input);
    const body = JSON.parse(String(init?.body));
    calls.push({ url, body });
    if (url.endsWith("/rest/v1/rpc/telemetry_consume_rate_limit")) {
      return decision(true);
    }
    if (url.endsWith("/rest/v1/telemetry_events")) {
      return new Response(null, { status: 201 });
    }
    throw new Error(`unexpected URL ${url}`);
  }, async () => {
    const response = await handle(request([
      event(),
      event(),
      event(OTHER_MACHINE),
      event(OTHER_MACHINE),
    ]));
    assertEquals(response.status, 200);
    assertEquals(await response.json(), { ok: true, accepted: 4, rejected: 0 });
  });
  assertEquals(calls.length, 2);
  assertStringIncludes(calls[0].url, "/rpc/telemetry_consume_rate_limit");
  assertEquals(calls[0].body, { p_machine_hashes: [MACHINE, OTHER_MACHINE] });
  assertStringIncludes(calls[1].url, "/telemetry_events");
});

const limiterFailures: Array<{
  name: string;
  detail: string;
  respond: () => Response;
}> = [
  {
    name: "RPC error",
    detail: "pg_503",
    respond: () =>
      new Response('{"message":"synthetic outage"}', { status: 503 }),
  },
  {
    name: "malformed RPC result",
    detail: "invalid_response",
    respond: () => new Response('[{"allowed":"yes"}]', { status: 200 }),
  },
  {
    name: "network failure",
    detail: "upstream_unreachable",
    respond: () => {
      throw new Error("synthetic network failure");
    },
  },
];

for (const failure of limiterFailures) {
  Deno.test(`${failure.name} returns retryable 500 without inserting`, async () => {
    const calls: string[] = [];
    await withFetch(async (input) => {
      calls.push(String(input));
      return failure.respond();
    }, async () => {
      const response = await handle(request([event()]));
      assertEquals(response.status, 500);
      assertEquals(await response.json(), {
        ok: false,
        error: "rate_limit_failed",
        detail: failure.detail,
      });
    });
    assertEquals(calls, [
      "http://supabase.test/rest/v1/rpc/telemetry_consume_rate_limit",
    ]);
  });
}

Deno.test("missing or malformed machine hashes are rejected without consuming a slot", async () => {
  await withFetch(async () => {
    throw new Error("invalid events must not reach the database");
  }, async () => {
    const missing = event();
    delete missing.machine_hash;
    const response = await handle(request([
      missing,
      event("not-a-hex-hmac"),
      event("A".repeat(64)),
    ]));
    assertEquals(response.status, 200);
    assertEquals(await response.json(), { ok: true, accepted: 0, rejected: 3 });
  });
});
