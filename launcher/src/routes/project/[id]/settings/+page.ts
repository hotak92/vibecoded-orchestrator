// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The project's Settings used to be a standalone page here. Since the GUI
// redesign (approved mockup 2026-12-04, pattern A) they are the "Settings"
// section of the project page, so this URL — still used by external links,
// docs and older launcher builds — redirects there. The target is
// `projectSettingsUrl` (unit-tested in `$lib/project-tabs.test.ts`).
import { redirect } from '@sveltejs/kit';
import type { PageLoad } from './$types';
import { projectSettingsUrl } from '$lib/project-tabs';

export const load: PageLoad = ({ params, url }) => {
  redirect(307, projectSettingsUrl(params.id, url.search));
};
