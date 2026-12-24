// SPDX-License-Identifier: AGPL-3.0-or-later
//
// "Enough training events: turn RL scoring on?" The mounted shell ASKS the
// backend (`rl_auto_enable_available`); the offer used to be an event sent
// once at start-up, which raced the page. An answer, opening the settings or
// dismissing the toast, is saved in launcher.db (`rl_auto_enable_dismiss`); a
// toast that only timed out is no answer, so the next start asks again.
// Turning RL scoring on stays the user's own click in the settings.

import { rlAutoEnableToast } from '$lib/rl-scoring-default';
import type { ToastOptions } from '$lib/stores/toast';

export interface RlAutoEnableDeps {
  invoke: <T>(cmd: string, args?: Record<string, unknown>) => Promise<T>;
  info: (message: string, opts: ToastOptions) => void;
  goto: (path: string) => unknown;
}

export async function offerRlAutoEnable({ invoke, info, goto }: RlAutoEnableDeps): Promise<void> {
  try {
    const offer = await invoke<{ event_count: number; threshold: number } | null>(
      'rl_auto_enable_available',
    );
    if (!offer) return;
    const answered = () => {
      invoke<void>('rl_auto_enable_dismiss').catch((e) =>
        console.warn('[rl-auto-enable] the answer was not saved, so the next start asks again:', e),
      );
    };
    info(rlAutoEnableToast(offer.event_count, offer.threshold), {
      key: 'rl-auto-enable',
      action: {
        label: 'Open the setting',
        run: () => {
          answered();
          void goto('/preferences?section=module-defaults');
        },
      },
      onDismiss: answered,
    });
  } catch (e) {
    // Browser mode or a read that failed: nothing is offered this time.
    console.debug('[rl-auto-enable] not asked:', e);
  }
}
