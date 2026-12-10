# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""The ``{{SECRETS_GUIDE}}`` renderer — how an agent uses VCO secrets.

ONE home for the secrets guidance that both CLAUDE.md documents carry: the
orchestrator root's own (``templates/ORCHESTRATOR-CLAUDE.md.template``) and
every user project's (``templates/CLAUDE.md.template``, re-rendered on each
bundle update). Neither template repeats the text: each names the
placeholder, ``vco_lib.materialize`` calls :func:`render_guide`, and a change
here reaches both. The registry is the partial mechanism the renderer already
has (``{{MODEL_SELECTION_GRID}}`` is rendered the same way).

Why a user project needs it (2026-12-07): a key added in the launcher GUI
lives in the OS keychain and is served by vct-hub, while the ``vct`` CLI
reads only the file store. An agent that reached for ``vct list`` saw an
empty answer and reported "secret not found" for a key the owner had added.

Every command and exit code below is shipped code and is pinned against that
code by ``tests/test_v02111_secrets_guide.py``:

* ``templates/scripts/vct_secrets_resolve.sh`` / ``.ps1`` — the arguments and
  the exit codes 1 / 3 / 6 / 7 (read from the scripts' own arms in the test);
* ``tools/vct-secrets/vct`` — ``list`` / ``exec`` read the file store only;
* ``vco_lib.agent_secrets`` — ``get`` / ``exec_with_secrets`` (hub first);
* ``templates/scripts/bash_security.py`` — blocks the env-scraping commands
  and must let the ones printed here through.
"""

from __future__ import annotations

HEADING = "## Secrets — read BEFORE any credential-bearing operation"

_TEMPLATE = """{heading}

Never scrape the environment for a token: `env | grep TOKEN`, `printenv MYPROJECT_API_TOKEN` and the like are blocked by the `pre-tool-use` hook. When a task needs a credential, assume the key already exists and resolve it by its **exact key name** — do not ask the user to paste a value, and never store a second copy.

Two stores, two readers:
- **Launcher keychain** — every key added in the launcher's Secrets panel (per project, or shared). It is served by vct-hub: resolve it with
  `{root}/templates/scripts/vct_secrets_resolve.sh <project-folder> <KEY>` (`.ps1` sibling on Windows), or from Python through
  `vco_lib.agent_secrets.get` / `exec_with_secrets` run with `{venv}` (hub first, then the file store and the project's own `.env`).
- **File store** (`~/.vct-secrets/`) — the only store the `vct` CLI (`{root}/tools/vct-secrets/vct`) reads. So `vct list --project <NAME>`
  not showing a launcher-added key is expected: it does not mean the key is missing.

Prefer injection over printing: `vct exec --project <NAME> --secret KEY=ENV_VAR -- cmd args` (file-store keys) or `exec_with_secrets([...], secrets={{"KEY": "ENV_VAR"}}, project="<project-folder>")` (both stores) puts the value only in the child's environment.

If the resolver exits non-zero: **1** = vct-hub is unreachable — the launcher is not running (or VCO was just updated): start or restart the launcher, then retry; **3** = the key is not active for this project or is paused — the owner's decision, changed in the launcher's Secrets panel, never by storing a copy; **6** = the OS keychain is locked or unreadable — ask the user to unlock it (on Linux, the launcher's **Unlock keychain** button; on macOS, Keychain Access), then retry; **7** = the secret store is busy — retry in a few seconds, the key may well exist. For any other miss, tell the user the exact key name you looked for instead of giving up silently.
"""


def render_guide(*, orchestrator_root: str, venv_python: str) -> str:
    """The markdown that fills ``{{SECRETS_GUIDE}}``.

    ``orchestrator_root`` and ``venv_python`` are this install's rendered
    values, substituted here because the materializer renders in ONE pass: a
    ``{{ORCHESTRATOR_ROOT}}`` left inside a resolver's output would survive
    into the document.
    """
    return _TEMPLATE.format(heading=HEADING, root=orchestrator_root, venv=venv_python)
