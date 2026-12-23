// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools

// Test support: the fallback rungs of the ONE model-ladder table,
// `vco_lib/kg_reviewer_config.toml` ([fallback] gateway_rungs), as
// [vendor id, model id] pairs. The KG commit reviewer and the summary ladder
// both read them in Python; the launcher only names them, so its tests parse
// the table instead of repeating it.

import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const here = dirname(fileURLToPath(import.meta.url));

export function reviewerRungs(): Array<[string, string]> {
  const toml = readFileSync(
    resolve(here, '../../../../vco_lib/kg_reviewer_config.toml'),
    'utf-8',
  );
  const block = /^gateway_rungs = \[\n([\s\S]*?)^\]/m.exec(toml);
  if (!block) throw new Error('gateway_rungs not found in kg_reviewer_config.toml');
  return [...block[1].matchAll(/\["([^"]+)",\s*"([^"]+)"\]/g)].map((m) => [m[1], m[2]]);
}
