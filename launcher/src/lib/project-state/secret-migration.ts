// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (c) 2026 VibeCoded Tools

import { errorText } from '$lib/tauri-error-payload';

/**
 * What the "Migrate from .env" panel says when the command REJECTED: the real
 * error, then what works. There is no terminal command for this migration, so
 * none is named. Running it again is safe: only keys the hub confirmed are
 * replaced in .env, and a key already stored is stored again with the same
 * value.
 */
export function migrationFailureText(e: unknown): string {
  const cause = errorText(e).trim().replace(/\.+$/, '') || 'unknown error';
  return (
    `${cause}. Fix that, then click "Migrate from .env" again — ` +
    'or save the keys by hand with "Open secrets panel".'
  );
}
