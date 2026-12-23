// SPDX-License-Identifier: AGPL-3.0-or-later

/** The one rendering of a caught error (or any message) as text. */
export function messageText(message: unknown): string {
  return typeof message === 'string'
    ? message
    : message instanceof Error
      ? message.message
      : String(message ?? 'unknown error');
}
