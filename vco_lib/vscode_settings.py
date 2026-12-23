# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Point the VS Code Claude Code panel at the local model gateway — or back.

This module is a WRITER OF A USER-OWNED FILE OUTSIDE THE PROJECT. VS Code's
global ``settings.json`` belongs to the user, holds settings for every
extension they have installed, and is the file VS Code itself rewrites when
they click anything in the settings editor. Everything below is shaped by
that: the writer touches exactly two keys, refuses rather than guesses,
backs up before it changes anything, and reports what it left alone.

Why this file exists at all
---------------------------
The VS Code Claude Code extension does NOT read ``.claude/settings.json`` for
its login/routing decision. It reads VS Code's own GLOBAL ``settings.json``,
under ``claudeCode.environmentVariables``. So the "point the panel at the
gateway" action cannot go through the config channel that configures
everything else in VCO — it has to write this file. (Per-WORKSPACE
``.vscode/settings.json`` is NOT a way around this, and not merely an
untested one: ``claudeCode.environmentVariables`` is declared with VS Code
setting scope ``machine`` in the extension's ``package.json`` (verified
2026-09-04), so a per-workspace override cannot give one workspace a
native panel while others stay on the gateway.)

The two keys, and why the reset must remove BOTH
-------------------------------------------------
* ``claudeCode.environmentVariables`` — a string->string map injected into
  the extension's environment. The gateway routing lives here.
* ``claudeCode.disableLoginPrompt`` — suppresses the interactive login while
  env-auth is in force. Leaving this ``true`` after removing the environment
  block strands the user: env-auth is gone AND the login flow is suppressed,
  so the panel has no way back. :func:`reset_native` therefore removes both,
  and a test pins that it removes exactly those two.

What "point at gateway" writes — and what it must never write
--------------------------------------------------------------
Written: ``ANTHROPIC_BASE_URL``, ``ANTHROPIC_AUTH_TOKEN`` (the gateway's
loopback host token), ``ANTHROPIC_API_KEY=""``,
``CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY=1``; plus ``ANTHROPIC_MODEL``
ONLY when the caller passes an explicit FIRST-PARTY choice (next section).

NEVER written: ``ANTHROPIC_DEFAULT_{OPUS,SONNET,HAIKU,FABLE}_MODEL``,
``ANTHROPIC_SMALL_FAST_MODEL``, ``CLAUDE_CODE_SUBAGENT_MODEL``. Pointing a
tier slot at a vendor model is a hidden substitution: the user selects
"Sonnet" in the picker and something else answers. Model selection stays the
user's, made in the ``/model`` picker, visible. This is not a style
preference — it is the whole reason the gateway namespaces vendor ids as
``claude-gw/<id>`` instead of relabelling them.

That omission is SAFE here specifically because the gateway serves real
Claude models under their real names: a built-in ``claude-*`` id that is not
overridden reaches Anthropic through the gateway's claude route. Pointed
DIRECTLY at a third-party endpoint the same omission would be dangerous —
those endpoints answer ``claude-*`` names with their own small model, HTTP
200, no error (documented vendor behaviour, docs.z.ai). The gateway is what
makes leaving the slots unset the honest choice.

A vendor model is never the Default (USER RULING 2026-09-08)
------------------------------------------------------------
``ANTHROPIC_MODEL`` is not "the model I picked". It is an ENV PIN, and
"fallback" understates it: the documented resolution order is ``/model``
(this session) > ``--model`` > ``ANTHROPIC_MODEL`` > the ``model`` key in
``~/.claude/settings.json`` > ``ANTHROPIC_DEFAULT_MODEL``, so this key
OUTRANKS the choice ``/model`` saves and the NEXT launch returns to it
whatever the user saved (code.claude.com/docs, model configuration;
re-verified 2026-09-16). A Claude Code panel PROCESS RESTART therefore
resumes the session on it — the picker choice does not survive. On
2026-09-08 the Default held
``claude-gw/glm-5.3[1m]`` (written by the prototype
``claude-or-vscode-sync``, and pre-selected by 0.2.93's own "Also set the
picker's Default entry"), the panel restarted at 00:38Z, and 204 turns of a
release cycle ran on GLM while every surface still said Fable.

So: a vendor model may be PICKED — putting it in the picker is what the
gateway is FOR — and may never be the Default. :func:`is_first_party_model_id`
is the rule, and it is enforced at the two places a Default can be written:
:func:`point_at_gateway`'s explicit ``model=``, and the ``multimodel`` leg's
restore of a stashed ``ANTHROPIC_MODEL``. Both refuse the key, name the id
and the rule in ``refusal_reason``, and write everything else.

Two deliberate asymmetries:

* SLOT overrides (haiku / small-fast / subagent) are NOT touched by this
  rule. They are per-tier choices the user made explicitly, they do not
  govern what a restart falls back to, and this module has never written
  them anyway — a restored one goes back exactly as it was.
* An ``ANTHROPIC_MODEL`` already in the file is PRESERVED, not deleted.
  It is the user's key. :func:`panel_mode` reports it
  (``default_model_is_vendor``) so the GUI can say so out loud, and
  :func:`clear_default_model` removes it — that one key, on a click, with a
  backup. Silently deleting a value the user may have chosen on purpose
  would be the same class of surprise this rule exists to end. The ONE
  exception is the one-time migration below, which removes the pin VCO
  itself could have written, once, and says which value it took.

VCO does not pin the Default at all (USER RULING 2026-09-17)
--------------------------------------------------------------
"stop writing the pin, also because we have the multimodel/remotecontrol
switch that may conflict with it, model selection is the one made by the
user in Claude Code's GUI remembered across sessions." So:

* nothing here writes ``ANTHROPIC_MODEL`` unless a caller passes an explicit
  ``model=`` (``point --model <id>``, or the launcher's opt-in "Also set the
  picker's Default entry" checkbox, which is OFF by default). That is the
  opt-in pin for anyone who wants one, and it is still first-party-only;
* what governs otherwise is the ``model`` key in ``~/.claude/settings.json``
  — what ``/model`` saves, ``[1m]`` included when the 1M row is picked. VCO
  never writes THAT file: the choice is the user's, made in their picker, and
  remembered by their client. Removing the env pin is what lets it be
  obeyed, because the pin outranks it on every launch;
* a machine that ALREADY carries a pin is migrated once —
  :func:`migrate_default_pins`, which :mod:`vco_lib.machine_migrations` runs
  on every install/update (after the venv step) as the ``migrate-default-pin``
  CLI in the install's VENV, never in-process: this module imports
  ``model_router``, which install.py's own interpreter need not have. In
  v0.2.95 and v0.2.96 it was imported in-process and failed on exactly that
  import on every launcher update (logged, never shown), so no machine was
  migrated. A fix only new installs receive would be a fix delivered nowhere.
  :func:`migrate_default_pin` documents how "ours" is told from "theirs" and
  what the residual risk is;
* the mode switch is unaffected: it still stashes only what it DROPS and
  restores it verbatim, so neither leg can introduce a pin that was not
  there. A stashed ``ANTHROPIC_MODEL`` is by construction a gateway-only id
  (that is the only kind the ``remote-control`` leg takes out) and the
  restore refuses exactly those, so the ``multimodel`` leg cannot put one
  back either.

The ONE permitted touch on those values — the ``[1m]`` decoration (R41)
-----------------------------------------------------------------------
A literal model id that never passes through the gateway's ``/v1/models``
catalog (a tier-slot override, a subagent slot, ``ANTHROPIC_MODEL`` itself)
gets the client's conservative default context window, so a 1M-window model
read as far fuller than it was and a session auto-compacted on the next
turn (observed live, 2026-09-04). R41 relaxes the NEVER-write rule above by
exactly one operation, and the boundary is hard:

* PERMITTED — appending the client's context-window hint ``[1m]`` to the
  SAME model id, when the version-keyed table
  (``model_router.context_table``, exact full-id match, never a wildcard:
  ``glm-5.3`` is 1M while ``glm-5.1`` is 200K) marks it 1M-windowed. The
  gateway strips the suffix before routing, so the model that answers is
  unchanged. Every healed value is reported by name in the done message.
* FORBIDDEN — everything else, above all changing which model an id names
  (``glm-5.3-flash`` → ``glm-5.3[1m]`` would be a hidden substitution, not
  a decoration), and any change to a value the table does not vouch for.

:func:`decorate_1m` is that operation, and it is a silent no-op when the
table is unavailable or unreadable — this module runs at session startup
and must never be the reason a session fails to start.

The two-state mode switch — ``multimodel`` <-> ``remote-control``
------------------------------------------------------------------
Claude Code's Remote Control (phone / claude.ai control of this machine) is
ENDPOINT-GATED: from 2.1.196 the client refuses to start it whenever
``ANTHROPIC_BASE_URL`` is anything but api.anthropic.com, claude.ai login or
not. And because ``claudeCode.environmentVariables`` is machine-scoped there
is no per-workspace split. So the user gets exactly one of the two at a
time, and :func:`set_mode` is the switch:

* ``remote-control`` — remove the four routing keys and the login-prompt
  key (what :func:`reset_native` does) but KEEP the rest of the env block:
  the user's other keys, and every ``ANTHROPIC_MODEL`` / tier / subagent
  value that names a model the stock client can resolve (a real Claude id).
  Only values that CANNOT resolve natively — ``claude-gw/<id>`` names, or
  ids the context table attributes to a third-party vendor — are dropped,
  and they are STASHED (with the routing key NAMES; never the token or the
  api-key value, which are re-derived from the gateway's token file on the
  way back) in ``<vct_root>/model-gateway/vscode-mode-stash.json`` (0600).
* ``multimodel`` — :func:`point_at_gateway` with the stashed model and slot
  values put back, then the stash is cleared. A missing stash is a plain
  point.

Restoring a stashed slot value is the ONE case in which this module writes
a tier/subagent key, and it is not an exception to the NEVER-write rule so
much as its corollary: the value is the user's own, made in their file and
taken out of it by the other leg of the same switch. It is put back
verbatim (plus the ``[1m]`` decoration below), only into the file it was
taken from, and only for the ``ANTHROPIC_MODEL`` / slot keys — a stash
cannot inject a routing key or any other name into the env block.

Both legs are idempotent: re-applying the current mode changes nothing and
leaves the stash exactly as it was, so a second click cannot destroy the
choices the first one saved.

What ``remote-control`` guarantees: the stock client, in charge of everything
------------------------------------------------------------------------------
OWNER REQUIREMENT (2026-09-16): "when set to remotecontrol it just uses
Claude Code's native everything including tokens counting". Three properties
carry that, and ``tests/test_v0295_mode_switch_native_invariants.py`` pins
each of them behaviourally:

* No VCO routing survives the leg. Every :data:`ROUTING_KEYS` entry and
  :data:`LOGIN_PROMPT_KEY` is removed, so ``ANTHROPIC_BASE_URL`` is unset
  and the endpoint gate above is satisfied — Remote Control can start.
* No value the stock client cannot resolve survives it
  (:func:`is_gateway_only_model`), so the ``/model`` picker is the client's
  own list from api.anthropic.com and nothing in the file names a model
  only the gateway could answer.
* This module writes NO client-side context knob, in EITHER mode.
  ``CLAUDE_CODE_MAX_CONTEXT_TOKENS``, ``CLAUDE_CODE_DISABLE_1M_CONTEXT``
  and ``CLAUDE_CODE_AUTO_COMPACT_WINDOW`` are not written here, and the set
  of keys either leg can ADD to the env block is exactly
  ``ROUTING_KEYS | {MODEL_KEY} | SLOT_OVERRIDE_KEYS`` — so the client sizes
  its window from the model ID (``[1m]`` => 1M, per R41 above) and counts
  tokens itself from each response's ``usage``, which is what makes the
  accounting native rather than something VCO half-configures. A knob the
  USER put in the env block is their key and rides through both legs
  untouched, like every other key this module does not own.

What the leg deliberately does NOT remove is a FIRST-PARTY ``ANTHROPIC_MODEL``
(or first-party slot value): ``claude-opus-5[1m]`` resolves against
api.anthropic.com, so it is not gateway-only, and this leg stashes only what
it drops — dropping it would destroy a choice nothing had saved. It stays an
env pin with the precedence stated above, i.e. it still outranks ``/model``
on the next launch. Whether ``point`` should write that pin at all is the
owner's open question (plan v0.2.95 Q1); behaviour here is unchanged pending
it, and the test that pins today's answer says so by name.

Merge, never replace
--------------------
:func:`point_at_gateway` carries forward every key it does not itself write
and reports them in ``keys_preserved``. The field prototype rewrote the whole
block, so re-running it silently reset the user's ``ANTHROPIC_MODEL`` choice.
A tier/subagent override already present in the file is preserved too (it is
the user's key, not ours to delete) but reported separately in
``slot_overrides_preserved`` so the GUI can say so out loud; passing
``remove_slot_overrides=True`` is the explicit, user-initiated way to drop
them.

JSONC
-----
VS Code accepts comments and trailing commas in ``settings.json``, and
"helpfully" re-serialising a parsed form would silently delete the user's
comments. Since v0.2.97 every reader here parses JSONC and every writer
(point, the mode switch, ``clear-default``, ``reset``, the Default-pin
migration) reaches its new settings by editing the ORIGINAL text member by
member, verified by re-parsing — all through the one editor,
:mod:`vco_lib.jsonc_edit`, via :func:`_write_settings`. What is still
REFUSED, byte-for-byte untouched, with the exact key block the user should
paste returned in ``paste_block``: a file that is not valid JSONC at all, and
an edit the editor cannot verify (a duplicate key, a replaced value holding
comments).

Permissions
-----------
The value written into ``ANTHROPIC_AUTH_TOKEN`` is a credential (it
authorises proxying under the user's Claude login and paid vendor
subscription — bounded by the gateway binding loopback only, but a
credential). The file and every backup are restricted to the owner after
each write via :mod:`model_router.fileperms`, which is the ONE cross-OS
implementation of that operation with a loud-failure contract (``chmod 0600``
on POSIX, an inheritance-breaking ACL on Windows, an exception when neither
can be applied). If the restriction cannot be applied the write is ROLLED
BACK from the backup — a token must not be left in a file this module could
not lock down.

Known caveat, stated rather than hidden: VS Code's own settings editor may
rewrite ``settings.json`` with default permissions, undoing the restriction.
:func:`inspect_target` re-probes on every status refresh so the GUI can warn,
and the probe is a TRI-STATE — ``unknown`` when it cannot tell, never a
reassuring ``owner_only``.

Import direction
----------------
``vco_lib`` importing ``model_router`` inverts the usual layering (the root
distribution is installed first). It is deliberate: ``fileperms`` is the only
implementation in the tree that fails loudly instead of no-opping on Windows,
and adding a fourth answer to "restrict this file to its owner" is exactly
what the modularity rule forbids. ``install.py`` step 4/10 runs
``pip install -e claude_mcp_servers/`` on every install where that
directory's ``pyproject.toml`` exists — i.e. every clone — so the import
resolves IN THE INSTALL'S VENV on every healthy install, and nowhere else:
a base interpreter (``/usr/bin/python3``, which the launcher starts
install.py with before it relaunches into the venv) never has it. So a
caller that may be outside the venv runs this module as a child of the venv
interpreter (:mod:`vco_lib.machine_migrations` does); an ImportError INSIDE
the venv means a broken install, and that child reports it as a failure the
user sees. The register's item 24 (extract to ``vco_lib/fileperms.py``,
which would put the layering back) is a merge-lane item; this module follows
it with a one-line import change when it lands.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence
from urllib.parse import urlsplit

# `pyright: ignore` here and at the two `model_router.config` imports below is
# a TOOLING gap, not a runtime one: `pyrightconfig.json` analyses `vco_lib` +
# `weaviate_mcp`, and has no `extraPaths` entry putting
# `claude_mcp_servers/` on the analysis path — so `model_router` is invisible
# to the checker while resolving perfectly at runtime (`install.py` runs
# `pip install -e claude_mcp_servers/`, and `tests/test_vscode_settings.py`
# imports this module and exercises these symbols). The config's own comment
# names the per-line ignore + rationale as the sanctioned response. The real
# fix is register item 22 + 24 (add the package to pyrightconfig, then move
# `fileperms` to `vco_lib/`), both merge-lane items; when they land, delete
# these three ignores and this comment.
#
# v0.2.103: `install.py` and the `install-bundle` child it spawns run under the
# SYSTEM interpreter, which has no venv editable install — so the checkout's
# package is made importable first (one home: vco_lib.gateway_package).
from vco_lib import jsonc_edit
from vco_lib.atomic import atomic_copy_file, atomic_write_text
from vco_lib.gateway_package import ensure_importable as _ensure_gateway_importable
from vco_lib.jsonc_edit import sniff_indent, sniff_newline
from vco_lib.paths import user_home

_ensure_gateway_importable()
from model_router.fileperms import (  # noqa: E402  # pyright: ignore[reportMissingImports]
    OwnerOnlyState,
    PermissionHardeningError,
    owner_only_state,
    restrict_to_owner,
)

# ---------------------------------------------------------------------------
# The two keys this module is allowed to touch, and the env-block key names.
# ---------------------------------------------------------------------------

#: VS Code settings key holding the extension's injected environment.
ENV_BLOCK_KEY = "claudeCode.environmentVariables"

#: VS Code settings key suppressing the interactive login while env-auth runs.
LOGIN_PROMPT_KEY = "claudeCode.disableLoginPrompt"

#: The complete set of top-level settings keys this module may add, change or
#: remove. Anything else in the file is the user's and is copied verbatim.
MANAGED_SETTINGS_KEYS = (ENV_BLOCK_KEY, LOGIN_PROMPT_KEY)

#: Env-block keys "point at gateway" always writes.
ROUTING_KEYS = (
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_API_KEY",
    "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY",
)

#: Env-block key written ONLY when the user explicitly picks a model.
MODEL_KEY = "ANTHROPIC_MODEL"

#: Env-block keys this module must NEVER write. Each one silently re-points a
#: name the user selected at a different model; see the module docstring.
SLOT_OVERRIDE_KEYS = (
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_DEFAULT_FABLE_MODEL",
    "ANTHROPIC_SMALL_FAST_MODEL",
    "CLAUDE_CODE_SUBAGENT_MODEL",
)

#: The id the GUI pre-selects when the user chooses to set a default at all.
#: FIRST-PARTY, always — see :func:`is_first_party_model_id` for the rule and
#: the incident behind it. Pinned against the shipped context seed by
#: ``tests/test_vscode_settings.py``, and against the first-party rule by
#: ``tests/test_v0292_model_gateway_gui_contract.py``.
DEFAULT_GATEWAY_MODEL = "claude-opus-5-6"

#: Basenames under ``<vct_root>`` for the gateway's port file (written by the
#: daemon, DELETED on its clean exit) and for the launcher's record of the
#: port it last started one on (written by ``model_gateway_start``, never
#: deleted). Both duplicated from their owners on purpose, for the same
#: reason as the port below: this module must still resolve a gateway whose
#: package is uninstalled. Pinned against both owners by
#: ``tests/test_v0292_model_gateway_gui_contract.py``.
PORT_BASENAME = "model-gateway.port"
LAST_PORT_BASENAME = "model-gateway.last-port"

#: The gateway's documented port. Duplicated from ``model_router.config`` on
#: purpose: :func:`is_vco_gateway_base_url` must still recognise a panel
#: pointed at a gateway whose package has been uninstalled, and the pure
#: function takes its ports as an argument so callers choose the source.
DEFAULT_GATEWAY_PORT = 11436

#: Vendor-model namespace the gateway serves ids under. Duplicated from
#: ``model_router.vendors`` for the same reason as the port: the decoration
#: below must keep recognising gateway ids even when the package is gone.
GATEWAY_ID_PREFIX = "claude-gw/"

#: Prefix EVERY first-party (Anthropic-served) chat model id carries, and the
#: prefix the gateway routes to api.anthropic.com. Compared case-folded; see
#: :func:`is_first_party_model_id` for why this is a prefix and not a
#: substring.
FIRST_PARTY_ID_PREFIX = "claude-"

#: The client-side context-window hint :func:`decorate_1m` may append. The
#: gateway strips it before routing — it changes the window the client
#: ASSUMES, never the model that answers.
CONTEXT_1M_SUFFIX = "[1m]"

#: The gateway's port-pin env var. Duplicated from ``model_router.config``
#: for the same reason as the basenames above; pinned by the same test.
PORT_ENV = "VCT_MODEL_GATEWAY_PORT"

#: Env var carrying the host token to this process. Present so a caller that
#: already holds the token can pass it without it ever appearing in argv (or
#: in shell history, or in a ps listing). Absent is the normal case: the
#: token is then read from the gateway's own token file, which keeps it from
#: crossing a process boundary at all.
ENV_TOKEN = "VCT_GW_TMP_TOKEN"

#: Env var overriding target discovery: an ``os.pathsep``-separated list of
#: absolute ``settings.json`` paths. For portable installs, ``--user-data-dir``
#: setups and any VS Code variant this module does not know by name.
ENV_TARGET_OVERRIDE = "VCT_VSCODE_SETTINGS_FILES"

#: The two states of the switch, plus the two a probe can report but the
#: switch never writes.
MODE_MULTIMODEL = "multimodel"
MODE_REMOTE_CONTROL = "remote-control"
MODE_UNMANAGED = "unmanaged"
MODE_UNPARSEABLE = "unparseable"
MODES = (MODE_MULTIMODEL, MODE_REMOTE_CONTROL)

#: ``vendor`` value of a first-party (Claude) row in the chat-model context
#: table. Duplicated from ``model_router.vendors.ANTHROPIC_FAMILY.family_id``
#: for the same reason as the port and the namespace above; pinned by
#: ``tests/test_vscode_settings.py``. A row whose vendor is anything else
#: names a model only the gateway can serve.
FIRST_PARTY_VENDOR = "anthropic"

#: The gateway's ``/health`` ``service`` value. A loopback port that answers
#: with anything else is NOT the gateway, however plausible it looks — the
#: machine in the 2026-09-08 incident had a legacy scorer container on the
#: gateway's default port and a prototype gateway on another.
GATEWAY_SERVICE_NAME = "vct-model-gateway"

#: The host the native half of the dogfood proof talks to, and the API
#: version both halves send. Literals here rather than imports from
#: ``model_router``: this module runs on installs where the gateway package
#: is not importable, and the proof must not need it.
DOGFOOD_NATIVE_HOST = "api.anthropic.com"
DOGFOOD_ANTHROPIC_VERSION = "2023-06-01"

#: The model the proof names. ``count_tokens`` only measures a body, so the
#: id matters solely for being first-party and current.
DOGFOOD_MODEL = DEFAULT_GATEWAY_MODEL

#: :func:`probe_gateway`'s three answers, and its timeout. Tri-state on
#: purpose: "I could not tell" is not "stopped", and the Start action the
#: GUI offers on ``stopped`` would be wrong on ``unreachable``.
GATEWAY_RUNNING = "running"
GATEWAY_STOPPED = "stopped"
GATEWAY_UNREACHABLE = "unreachable"
GATEWAY_STATES = (GATEWAY_RUNNING, GATEWAY_STOPPED, GATEWAY_UNREACHABLE)
GATEWAY_PROBE_TIMEOUT = 1.0

#: Where the mode switch keeps the choices it takes out of the file.
#: ``<vct_root>/model-gateway/`` is the gateway's own state subdirectory
#: (``model_router.config._STATE_SUBDIR``), so everything about the gateway
#: lives in one place and an uninstall sweep finds it.
STASH_SUBDIR = "model-gateway"
STASH_BASENAME = "vscode-mode-stash.json"
_STASH_SCHEMA_VERSION = 1

#: Ledger recording that the one-time Default-pin migration has run on this
#: machine (Q1, owner ruling 2026-09-17 — see the module docstring). Its mere
#: EXISTENCE is the guard: a pin the user sets after it was written is theirs,
#: and is never removed again. Same directory as the stash, for the same
#: reason.
PIN_MIGRATION_BASENAME = "vscode-default-pin-migration.json"
_PIN_MIGRATION_SCHEMA_VERSION = 1

#: Routing keys whose VALUE is a credential (or its deliberate blank). Their
#: names are stashed; their values never are — the token is re-read from the
#: gateway's token file when the panel is pointed again.
_STASH_SECRET_KEYS = frozenset({"ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY"})

_BACKUP_STEM = ".bak-"


# ---------------------------------------------------------------------------
# Target discovery
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VSCodeVariant:
    """One VS Code-family application and its per-OS user-settings directory.

    ``linux_dir`` / ``macos_dir`` / ``windows_dir`` are the directory names
    the app uses under its platform's config root; they differ per app AND
    per platform (Cursor is ``Cursor`` everywhere, VS Code Insiders is
    ``Code - Insiders``), which is exactly why this is a table and not a
    format string.
    """

    app_id: str
    display_name: str
    linux_dir: str
    macos_dir: str
    windows_dir: str
    #: Flatpak application id, when the app ships one. Flatpak redirects the
    #: config root to ``~/.var/app/<id>/config``, so a Flatpak VS Code's
    #: settings are NOT under ``~/.config`` and would otherwise be invisible.
    flatpak_id: Optional[str] = None


VARIANTS: tuple[VSCodeVariant, ...] = (
    VSCodeVariant(
        app_id="code",
        display_name="VS Code",
        linux_dir="Code",
        macos_dir="Code",
        windows_dir="Code",
        flatpak_id="com.visualstudio.code",
    ),
    VSCodeVariant(
        app_id="code-insiders",
        display_name="VS Code Insiders",
        linux_dir="Code - Insiders",
        macos_dir="Code - Insiders",
        windows_dir="Code - Insiders",
        flatpak_id="com.visualstudio.code.insiders",
    ),
    VSCodeVariant(
        app_id="vscodium",
        display_name="VSCodium",
        linux_dir="VSCodium",
        macos_dir="VSCodium",
        windows_dir="VSCodium",
        flatpak_id="com.vscodium.codium",
    ),
    VSCodeVariant(
        app_id="cursor",
        display_name="Cursor",
        linux_dir="Cursor",
        macos_dir="Cursor",
        windows_dir="Cursor",
        flatpak_id=None,
    ),
)


@dataclass(frozen=True)
class Target:
    """One discovered ``settings.json``."""

    app_id: str
    display_name: str
    path: str
    #: ``"native"`` or ``"flatpak"`` (Linux only) or ``"override"`` for a path
    #: supplied through :data:`ENV_TARGET_OVERRIDE`.
    flavour: str

    def as_dict(self) -> dict:
        return asdict(self)


def _os_key(platform_key: Optional[str] = None) -> str:
    """``"linux"`` / ``"darwin"`` / ``"windows"``; explicit beats ``sys``.

    Taking the platform as an argument is what makes every path decision in
    this module unit-testable on all three OSes from one machine.
    """
    raw = (platform_key or sys.platform).lower()
    if raw.startswith("win"):
        return "windows"
    if raw.startswith("darwin") or raw == "macos":
        return "darwin"
    return "linux"


def candidate_paths(
    *,
    platform_key: Optional[str] = None,
    home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> list[Target]:
    """Every path a VS Code-family app COULD use on this OS. No existence check.

    Split from :func:`detect_targets` so the per-OS path shapes can be
    asserted for Windows and macOS from a Linux test run — "only verifiable
    on one OS" is not an acceptable acceptance criterion here.
    """
    env = os.environ if env is None else env
    root_home = Path(home) if home is not None else user_home()
    os_key = _os_key(platform_key)
    out: list[Target] = []

    for variant in VARIANTS:
        if os_key == "windows":
            appdata = (env.get("APPDATA") or "").strip()
            base = (
                Path(appdata)
                if appdata
                else root_home / "AppData" / "Roaming"
            )
            out.append(
                Target(
                    app_id=variant.app_id,
                    display_name=variant.display_name,
                    path=str(base / variant.windows_dir / "User" / "settings.json"),
                    flavour="native",
                )
            )
            continue
        if os_key == "darwin":
            base = root_home / "Library" / "Application Support"
            out.append(
                Target(
                    app_id=variant.app_id,
                    display_name=variant.display_name,
                    path=str(base / variant.macos_dir / "User" / "settings.json"),
                    flavour="native",
                )
            )
            continue
        # Linux (and any other POSIX): XDG_CONFIG_HOME, else ~/.config.
        xdg = (env.get("XDG_CONFIG_HOME") or "").strip()
        base = Path(xdg) if xdg else root_home / ".config"
        out.append(
            Target(
                app_id=variant.app_id,
                display_name=variant.display_name,
                path=str(base / variant.linux_dir / "User" / "settings.json"),
                flavour="native",
            )
        )
        if variant.flatpak_id:
            out.append(
                Target(
                    app_id=variant.app_id,
                    display_name=f"{variant.display_name} (Flatpak)",
                    path=str(
                        root_home
                        / ".var"
                        / "app"
                        / variant.flatpak_id
                        / "config"
                        / variant.linux_dir
                        / "User"
                        / "settings.json"
                    ),
                    flavour="flatpak",
                )
            )

    # Overrides come LAST so that when one names a file a known variant also
    # names, `detect_targets`' de-duplication keeps the variant's friendlier
    # label ("VS Code") instead of the generic one.
    override = (env.get(ENV_TARGET_OVERRIDE) or "").strip()
    if override:
        for raw in override.split(os.pathsep):
            piece = raw.strip()
            if piece:
                out.append(
                    Target(
                        app_id="override",
                        display_name="Configured settings file",
                        path=str(Path(piece)),
                        flavour="override",
                    )
                )
    return out


def detect_targets(
    *,
    platform_key: Optional[str] = None,
    home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> list[Target]:
    """Candidates whose ``settings.json`` EXISTS, de-duplicated by real path.

    Only existing files are offered. A path that does not exist is not
    evidence the app is installed, and creating ``settings.json`` for an app
    the user does not have would leave a stray file behind forever.

    De-duplication is by resolved path, so an override that names the same
    file as a detected variant is reported once (with the variant's name,
    which is the more useful label).
    """
    seen: set[str] = set()
    out: list[Target] = []
    for cand in candidate_paths(platform_key=platform_key, home=home, env=env):
        p = Path(cand.path)
        try:
            if not p.is_file():
                continue
            key = str(p.resolve())
        except OSError:
            continue
        if key in seen:
            continue
        seen.add(key)
        out.append(cand)
    # Named variants before overrides so the friendlier label wins in the GUI
    # when both point at the same file (the de-dup above already collapsed
    # them; this only orders the remainder).
    out.sort(key=lambda t: (t.flavour == "override", t.app_id))
    return out


# ---------------------------------------------------------------------------
# Reading / classification (pure where it can be)
# ---------------------------------------------------------------------------


class SettingsRefused(Exception):
    """The file could not be safely edited. Nothing was written.

    ``reason`` is a stable machine code; ``message`` is for the user.
    """

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


def describe_json_failure(text: str, error: str) -> str:
    """Why a settings file could not be read — in the user's terms.

    JSONC (comments, trailing commas) IS read, by :mod:`vco_lib.jsonc_edit`,
    so this is only reached for a file that is not valid JSONC either. The
    parser's own words are quoted; nothing is guessed.
    """
    return (
        "This settings.json is not valid JSON or JSONC, so VCO will not "
        f"rewrite it — an edit could destroy content. (Parser said: {error})"
    )


def _read_text(path: Path) -> str:
    """Read with newline translation DISABLED.

    ``Path.read_text`` applies universal newlines, so a CRLF file arrives as
    LF and :func:`sniff_newline` would never see the CRLF it exists to
    detect — the writer would then silently convert a Windows user's whole
    settings file to LF.
    """
    try:
        with path.open(encoding="utf-8", newline="") as handle:
            return handle.read()
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise SettingsRefused(
            "unreadable",
            f"cannot read {path}: {exc}",
        ) from exc
    except UnicodeDecodeError as exc:
        raise SettingsRefused(
            "not_utf8",
            f"{path} is not valid UTF-8, so VCO will not rewrite it ({exc}).",
        ) from exc


def _load_settings(path: Path) -> tuple[dict, str]:
    """Return ``(settings, original_text)``; raise :class:`SettingsRefused`.

    A missing file yields ``({}, "")`` ONLY when its parent ``User``
    directory exists — that directory is the evidence the app is installed.
    Creating the whole tree would fabricate a config for an editor the user
    may not have.
    """
    try:
        text = _read_text(path)
    except FileNotFoundError:
        if not path.parent.is_dir():
            raise SettingsRefused(
                "no_settings_dir",
                f"{path.parent} does not exist, so this editor does not look "
                "installed. Open the editor once (it creates the folder), or "
                "pick a different target.",
            ) from None
        return {}, ""
    if not text.strip():
        return {}, text
    try:
        parsed = json.loads(text)
    except ValueError:
        # VS Code's own format: comments and trailing commas. Read it; the
        # writer then edits the TEXT (`_write_settings`), never re-serialises.
        try:
            parsed = jsonc_edit.loads(text)
        except ValueError as exc:
            raise SettingsRefused(
                "not_strict_json", describe_json_failure(text, str(exc)),
            ) from exc
    if not isinstance(parsed, dict):
        raise SettingsRefused(
            "not_an_object",
            f"{path} does not contain a JSON object at the top level, which "
            "is not a shape VS Code settings can have. Refusing to rewrite it.",
        )
    return parsed, text


def _existing_env_block(settings: Mapping[str, Any], path: Path) -> dict:
    block = settings.get(ENV_BLOCK_KEY)
    if block is None:
        return {}
    if not isinstance(block, dict):
        raise SettingsRefused(
            "env_block_not_an_object",
            f"{path} has `{ENV_BLOCK_KEY}` set to something other than an "
            "object. VCO will not overwrite a value it does not understand — "
            "fix or remove that key by hand first.",
        )
    return dict(block)


def is_loopback_host(host: str) -> bool:
    """Pure: is ``host`` one of the loopback spellings? No name resolution.

    Deliberately does NOT resolve names: this function decides whether a URL
    in a config file is OUR gateway, and a DNS lookup would make that answer
    depend on the network at the moment of a status refresh. The rule is
    :func:`vco_lib.service_probe_http.is_loopback_host` (the one Python home,
    mirroring the Rust one), except that an EMPTY host is not a gateway URL.
    """
    from vco_lib.service_probe_http import is_loopback_host as _rule  # noqa: PLC0415

    return bool((host or "").strip().strip("[]")) and _rule(host)


def is_vco_gateway_base_url(
    url: Optional[str],
    *,
    ports: Optional[Sequence[int]] = None,
) -> bool:
    """Pure: does ``url`` name a VCO model gateway on this machine?

    True only for an ``http`` loopback URL on one of ``ports``. Used by the
    uninstall path, whose whole contract is "reset the panel we pointed at
    our gateway, and leave any other value the user set completely alone" —
    so a false positive here would clobber someone else's configuration.

    ``ports`` defaults to :func:`resolve_gateway_ports`, which is the one
    place that decides which port is ours (env pin, then the daemon's port
    file, then the launcher's last-port record, then the documented
    default). Review R3-6: this used to default to the documented port
    ALONE, which quietly restored the pre-R1-2 rule — "11436 is ours because
    it is the number we ship" — for any caller that omitted the argument,
    including the uninstall-time reset. A caller with a better answer still
    passes it; a caller with none now gets the same answer as everyone else
    instead of a weaker one.
    """
    if not url:
        return False
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return False
    if parts.scheme not in {"http", "https"}:
        return False
    if not is_loopback_host(parts.hostname or ""):
        return False
    # `is not None`, not truthiness: an explicit empty sequence is a caller
    # saying "no port on this machine is ours", and falling through to the
    # resolver would answer the opposite question.
    allowed = tuple(ports) if ports is not None else resolve_gateway_ports()
    try:
        port = parts.port
    except ValueError:
        return False
    if port is None:
        port = 443 if parts.scheme == "https" else 80
    return port in allowed


def _state_dir() -> Optional[Path]:
    """``<vct_root>``, or ``None`` when it cannot be resolved. Never raises."""
    try:
        from vco_lib.paths import vct_root_dir

        return vct_root_dir()
    except Exception:  # noqa: BLE001 — a probe answers, it never raises
        return None


def _read_port_file(path: Optional[Path]) -> Optional[int]:
    """A usable port from a one-line file, or ``None``. Never raises."""
    if path is None:
        return None
    try:
        raw = Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    try:
        port = int(raw)
    except ValueError:
        return None
    return port if 0 < port < 65536 else None


def port_file_path() -> Optional[Path]:
    """The daemon's port file. Path from ``model_router.config`` when it can
    be imported, else composed here (see :data:`PORT_BASENAME`)."""
    try:
        from model_router.config import (  # pyright: ignore[reportMissingImports]
            port_path,
        )

        return Path(port_path())
    except Exception:  # noqa: BLE001 — an absent gateway package is not an error here
        root = _state_dir()
        return None if root is None else root / PORT_BASENAME


def last_port_path() -> Optional[Path]:
    """Where the LAUNCHER records the port it last started a gateway on.

    Review R2-2: the daemon deletes its port file on a clean exit, so a
    gateway that had moved off the default port (because something else held
    it) left nothing behind — and the very next resolution answered with the
    shipped default, which on the reporter's machine is a legacy container.
    That mis-resolution is not cosmetic: the uninstall reset skips a panel it
    no longer recognises, and a Services "point" writes our host token into a
    base URL naming somebody else's service.

    This file is written by ``model_gateway_start`` and never deleted, so it
    is a memory of INTENT rather than of liveness — which is exactly what a
    stopped gateway needs to still be recognisable.
    """
    root = _state_dir()
    return None if root is None else root / LAST_PORT_BASENAME


def resolve_gateway_ports() -> tuple[int, ...]:
    """The port a VCO gateway is reachable on. ONE answer, not a set.

    In order: the ``VCT_MODEL_GATEWAY_PORT`` pin, the daemon's live port
    file, the launcher's last-chosen-port record, then the documented
    default. Each step is EVIDENCE; the default is the answer only when
    there is none.

    Review R1-2: this used to return the resolved port AND the default, and
    ``DEFAULT_GATEWAY_PORT`` being permanently "ours" is what let a panel
    pointed at 11436 — held on the reporter's machine by a legacy container
    — read as a healthy VCO gateway while the real one ran on 11437. A port
    is ours because something resolved it, never because it is the number we
    ship.

    The chain is spelled out here rather than delegated to
    ``model_router.config.resolve_port`` because the last-port step is the
    LAUNCHER's record, which that resolver knows nothing about; the two file
    LOCATIONS still come from the gateway package whenever it is importable
    (:func:`port_file_path`), so only the "read an int from a line" part is
    local.
    """
    pinned = _read_port_env()
    if pinned:
        return (pinned,)
    live = _read_port_file(port_file_path())
    if live:
        return (live,)
    last = _read_port_file(last_port_path())
    if last:
        return (last,)
    return (DEFAULT_GATEWAY_PORT,)


def _read_port_env(env: Optional[Mapping[str, str]] = None) -> Optional[int]:
    """``VCT_MODEL_GATEWAY_PORT``, when it names a usable port."""
    from vco_lib.env_values import env_int  # noqa: PLC0415

    return env_int(PORT_ENV, None, env=env, minimum=1, maximum=65535)


def panel_endpoint_port(base_url: Optional[str]) -> Optional[int]:
    """The LOOPBACK port this panel talks to, or ``None``.

    ``None`` covers both "no endpoint configured" and "a remote endpoint" —
    neither is a port this machine can probe, and answering with the
    resolved gateway port instead would describe a process the panel never
    reaches (review R1-2). It is the input to the ``endpoint`` field, which
    is a separate question from ``gateway`` (review R2-3): the panel's
    endpoint being dead does not mean the VCO gateway is stopped, and the
    GUI acts on those two differently — one is a warning, the other is a
    Start button.
    """
    if not base_url:
        return None
    try:
        parts = urlsplit(base_url.strip())
    except ValueError:
        return None
    if not is_loopback_host(parts.hostname or ""):
        return None
    try:
        return parts.port
    except ValueError:
        return None


#: Wall-clock budget for ONE dogfood HTTP call, and for the whole set. The
#: set runs in front of a user action (pointing the panel, or a start
#: reporting success), so it has to be over before that action would have
#: felt slow — and a hung upstream must not be able to hold it.
#:
#: The budget is checked BEFORE every leg, so the worst case is one full
#: call past the budget: ``DOGFOOD_TOTAL_BUDGET_S + DOGFOOD_CALL_TIMEOUT_S``.
#: Any caller that puts a deadline on this process (the launcher's
#: ``DOGFOOD_TIMEOUT`` in ``launcher/src-tauri/src/commands/model_gateway.rs``)
#: must allow at least that plus interpreter startup, or it kills a proof
#: that was about to answer.
DOGFOOD_CALL_TIMEOUT_S = 8.0
DOGFOOD_TOTAL_BUDGET_S = 20.0

#: The beta a native panel presents with an OAuth access token. Sent on the
#: native leg so the two calls differ ONLY in which endpoint answers them; a
#: comparison against a request Anthropic would refuse for a different reason
#: proves nothing.
DOGFOOD_OAUTH_BETA = "oauth-2025-04-20"

#: Bodies the proof sends, sized to the DEFECT rather than to a round
#: number: the incident threshold was aiohttp's 1 MiB default, so 1.5 MiB of
#: ASCII is already past every accidental limit the gateway had. The accented
#: body is the one an ``ensure_ascii`` re-encode inflates threefold — and it
#: is written with ``ensure_ascii=False`` (see :func:`_dogfood_body`), or it
#: would be plain ASCII on the wire and prove nothing about non-ASCII at all.
#: ``DOGFOOD_ACCENTED_BYTES`` counts CHARACTERS of ``è``; each is two UTF-8
#: bytes, so the accented body is ~2 MiB on the wire (the uplink-budget test
#: multiplies by two for exactly this reason).
#:
#: Kept SMALL on purpose. Every byte is uploaded four times (client ->
#: gateway -> Anthropic, and again natively), and each leg has to finish
#: inside :data:`DOGFOOD_CALL_TIMEOUT_S`; a 6 MiB body on a 10 Mbit uplink
#: does not, which would make a slow connection look like a broken gateway.
DOGFOOD_ASCII_BYTES = 1536 * 1024
DOGFOOD_ACCENTED_BYTES = 1024 * 1024

#: Budget for ONE paid-leg subprocess — the Claude Code CLI running a
#: one-prompt completion through the gateway (see :func:`_dogfood_cli_leg`).
#: A full client startup, a streamed completion and a JSON result need far
#: more headroom than one raw HTTP call, hence this and not
#: :data:`DOGFOOD_CALL_TIMEOUT_S`. It does NOT change what a caller of the
#: cost-free proof must allow: the launcher's ``DOGFOOD_TIMEOUT`` covers a
#: run that never passes ``--paid``, so only a caller that opts into the
#: paid legs must budget ``DOGFOOD_TOTAL_BUDGET_S`` plus one of these per
#: advertised model id.
DOGFOOD_CLIENT_TIMEOUT_S = 60.0

#: The prompt the paid leg sends. One word: the leg proves a streamed
#: completion can be driven and parsed through the gateway, and every token
#: beyond the minimum is money spent proving nothing additional.
DOGFOOD_CLI_PROMPT = "hi"


def _native_connection(timeout: float) -> Any:
    """The connection the NATIVE half of the proof uses.

    A function rather than an inline constructor so a test can serve the
    native leg from a loopback stub: the proof compares two ENDPOINTS, and a
    test that could only reach the real one would either not run or spend
    money. Everything else about the call — headers, body, parsing — stays
    shared, which is the part that must not diverge.
    """
    import http.client

    return http.client.HTTPSConnection(DOGFOOD_NATIVE_HOST, timeout=timeout)


def _dogfood_body(nbytes: int, char: str) -> bytes:
    """A minimal, valid ``count_tokens`` request of about ``nbytes``.

    ``ensure_ascii=False`` is the point of the accented variant: with
    Python's default every ``è`` leaves as ``\u00e8``, so the "1 MiB
    accented" body would be a 6 MB pure-ASCII one — six times the size it
    claims, and no test of non-ASCII handling whatsoever.
    """
    return json.dumps(
        {
            "model": DOGFOOD_MODEL,
            "messages": [{"role": "user", "content": char * nbytes}],
        },
        ensure_ascii=False,
    ).encode("utf-8")


def _post_json(
    conn: Any, path: str, body: bytes, headers: Mapping[str, str],
) -> "tuple[int, Optional[dict]]":
    """POST and read one JSON answer. ``(status, payload-or-None)``."""
    conn.request("POST", path, body=body, headers=dict(headers))
    resp = conn.getresponse()
    raw = resp.read()
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        payload = None
    return resp.status, payload if isinstance(payload, dict) else None


def dogfood_gateway(
    port: int,
    token: str,
    *,
    credentials_file: Optional[Path] = None,
    cost_free_only: bool = True,
    timeout: float = DOGFOOD_CALL_TIMEOUT_S,
) -> dict:
    """Prove the gateway answers like Anthropic BEFORE anything is pointed at it.

    Every gateway defect this release fixed was found by a user, in a live
    session, hours after the switch said "done" — a 413 on a long
    conversation, a stream cut at 601 s, a 500 the SDK retried ten times.
    None of them could have survived one real request compared against one
    native request, and that is all this is: the same body to both endpoints,
    and a refusal to point the panel at a gateway that answered differently.

    The cases, in order, each bounded by ``timeout``:

    1. ``/v1/messages/count_tokens`` with a 1.5 MiB ASCII body — and a 1 MiB
       accented one, actually accented on the wire — through the gateway AND
       natively. Equal status, equal ``input_tokens``. That is the whole
       class of "the gateway mangles or refuses a big body" in one
       comparison, at a size past the 1 MiB default that caused the incident
       and small enough that a modest uplink still finishes inside the
       budget. ``count_tokens`` costs nothing.
    2. ``/v1/models`` lists at least one first-party model, so the picker the
       user is about to open is not empty.
    3. Non-free, opt-in (``cost_free_only=False``): a one-prompt completion
       through the gateway driven by the Claude Code CLI itself (``claude
       -p hi --model <id> --output-format json`` with ``ANTHROPIC_BASE_URL``
       pointed at the gateway), once for the first-party Default id and once
       more for a vendor id when ``/v1/models`` advertises one. The CLI is
       the transport because raw HTTP cannot be: Anthropic honours a
       subscription OAuth token only when a first-party client presents it,
       and every raw ``/v1/messages`` request carrying one is answered
       ``429 rate_limit_error`` — direct or through the gateway, in every
       header shape tried — so the raw comparison this replaced could never
       pass for a subscription user, and its failure text blamed the proxy
       for an upstream refusal (found 2026-09-10). The CLI leg is still the
       only case that proves the STREAMING path end to end, and the only one
       that spends money — hence the flag, and hence the default. Without
       the CLI on PATH the leg is ``skipped`` (``dogfood:no_client``), never
       refused: the cost-free checks above still ran.
    4. ``/health`` reports a version not older than this package's, so a
       stale daemon left running from a previous install is not what the
       panel gets pointed at.

    Returns a result dict: ``ok``, ``status`` (``ok`` / ``refused`` /
    ``skipped``), ``reason`` (``dogfood:<case>`` or
    ``upstream_refused:<status>`` on a refusal; ``dogfood:no_client`` on the
    CLI-less skip), ``cases`` and ``elapsed_s``. ``skipped`` means the proof
    could not RUN — no Claude login to compare against, the native endpoint
    unreachable, or no CLI to drive the paid leg — which is deliberately not
    a refusal: a machine with no first-party login still has a working
    vendor gateway, and blocking it would be the gateway deciding something
    it cannot know.
    """
    import http.client
    import time as _time
    from tempfile import TemporaryDirectory

    started = _time.monotonic()
    cases: list[dict] = []
    result: dict[str, Any] = {
        "action": "dogfood_gateway",
        "ok": False,
        "status": "refused",
        "reason": None,
        "port": port,
        "cases": cases,
        "elapsed_s": 0.0,
    }

    def finish(status: str, reason: Optional[str], message: str) -> dict:
        result["status"] = status
        result["reason"] = reason
        result["ok"] = status == "ok"
        result["message"] = message
        result["elapsed_s"] = round(_time.monotonic() - started, 3)
        return result

    def record(name: str, ok: bool, detail: str) -> None:
        cases.append({"case": name, "ok": ok, "detail": detail})

    access_token = _dogfood_access_token(credentials_file)
    if not access_token:
        record("native_login", False, "no Claude access token to compare against")
        return finish(
            "skipped",
            None,
            "no Claude login on this machine, so there is nothing to compare "
            "the gateway against; pointing the panel is still allowed.",
        )

    gateway_headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "anthropic-version": DOGFOOD_ANTHROPIC_VERSION,
    }
    native_headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "anthropic-version": DOGFOOD_ANTHROPIC_VERSION,
        "anthropic-beta": DOGFOOD_OAUTH_BETA,
    }

    bodies = (
        ("ascii_body", _dogfood_body(DOGFOOD_ASCII_BYTES, "x")),
        ("accented_body", _dogfood_body(DOGFOOD_ACCENTED_BYTES, "\u00e8")),
    )
    for name, body in bodies:
        if _time.monotonic() - started > DOGFOOD_TOTAL_BUDGET_S:
            record(name, False, "budget spent before this case ran")
            return finish("skipped", None, "the dogfood budget ran out")
        gw_conn = nat_conn = None
        gw_error: Optional[OSError] = None
        gw_status, gw_payload = 0, None
        try:
            gw_conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
            gw_status, gw_payload = _post_json(
                gw_conn, "/v1/messages/count_tokens", body, gateway_headers,
            )
        except OSError as exc:
            # NOT a refusal yet. This leg carries the upload; on a slow
            # uplink the socket timeout fires on the network, not on the
            # gateway, and refusing here would make a slow connection read as
            # a broken daemon. Whether it is evidence depends entirely on the
            # native leg below: if THAT one succeeds within the same budget,
            # the network was fine and the gateway was not.
            gw_error = exc
        finally:
            if gw_conn is not None:
                gw_conn.close()
        try:
            nat_conn = _native_connection(timeout)
            nat_status, nat_payload = _post_json(
                nat_conn, "/v1/messages/count_tokens", body, native_headers,
            )
        except OSError as exc:
            # The COMPARISON is unavailable, not failed: an offline machine
            # must still be able to point at its gateway.
            record(name, False, f"native call failed: {exc}")
            return finish(
                "skipped", None, f"could not reach {DOGFOOD_NATIVE_HOST} ({exc})",
            )
        finally:
            if nat_conn is not None:
                nat_conn.close()

        if gw_error is not None:
            record(name, False, f"gateway call failed: {gw_error}")
            return finish(
                "refused",
                f"dogfood:{name}",
                f"the gateway did not answer a {len(body)}-byte count_tokens "
                f"call ({gw_error}) while api.anthropic.com answered the same "
                f"body with HTTP {nat_status}.",
            )

        gw_tokens = (gw_payload or {}).get("input_tokens")
        nat_tokens = (nat_payload or {}).get("input_tokens")
        if gw_status != nat_status or gw_tokens != nat_tokens:
            record(
                name,
                False,
                f"gateway {gw_status}/{gw_tokens} vs native {nat_status}/{nat_tokens}",
            )
            return finish(
                "refused",
                f"dogfood:{name}",
                f"the same {len(body)}-byte request answered "
                f"HTTP {gw_status} (input_tokens={gw_tokens}) through the "
                f"gateway and HTTP {nat_status} (input_tokens={nat_tokens}) "
                "natively. The panel was NOT pointed at it.",
            )
        record(name, True, f"HTTP {gw_status}, input_tokens={gw_tokens}")

    if _time.monotonic() - started > DOGFOOD_TOTAL_BUDGET_S:
        return finish("skipped", None, "the dogfood budget ran out")
    models_ok, models_detail = _dogfood_models(port, token, timeout)
    record("models", models_ok, models_detail)
    if not models_ok:
        return finish("refused", "dogfood:models", models_detail)

    if _time.monotonic() - started > DOGFOOD_TOTAL_BUDGET_S:
        return finish("skipped", None, "the dogfood budget ran out")
    version_ok, version_detail = _dogfood_version(port, timeout)
    record("version", version_ok is True, version_detail)
    if version_ok is None:  # freshness UNKNOWN is never "fresh" (W1R-12)
        return finish("skipped", None, version_detail)
    if not version_ok:
        return finish("refused", "dogfood:version", version_detail)

    if not cost_free_only and (
        _time.monotonic() - started <= DOGFOOD_TOTAL_BUDGET_S
    ):
        client = _dogfood_claude_cli()
        if client is None:
            record("stream", False, "the Claude Code CLI was not found on PATH")
            return finish(
                "skipped", "dogfood:no_client",
                "the paid leg needs the Claude Code CLI (`claude` on PATH) "
                "to drive a streamed completion as a first-party client; "
                "none was found, so that leg could not run. The cost-free "
                "checks above are unaffected.",
            )
        legs: list = [("stream", DOGFOOD_MODEL)]
        vendor_id = _dogfood_vendor_model_id(port, token, timeout)
        if vendor_id:
            legs.append(("stream_vendor", vendor_id))
        with TemporaryDirectory(prefix="dogfood-paid-") as paid_tmp:
            for case_name, model_id in legs:
                verdict, reason, detail = _dogfood_cli_leg(
                    client, port, token, model_id, Path(paid_tmp),
                )
                record(case_name, verdict == "ok", detail)
                if verdict != "ok":
                    return finish("refused", reason, detail)

    return finish(
        "ok", None, f"the gateway answered like Anthropic on {len(cases)} checks.",
    )


def _dogfood_access_token(credentials_file: Optional[Path]) -> Optional[str]:
    """The Claude access token, read (never logged, never returned upward).

    Read here rather than passed in, so no caller — and no log line, and no
    argv — ever handles it.
    """
    path = Path(credentials_file) if credentials_file else _default_credentials_path()
    try:
        section = json.loads(path.read_text(encoding="utf-8")).get("claudeAiOauth")
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(section, dict):
        return None
    token = section.get("accessToken")
    expires = section.get("expiresAt") or 0
    if not isinstance(token, str) or not token:
        return None
    try:
        if expires and int(expires) / 1000 <= __import__("time").time():
            return None
    except (TypeError, ValueError):
        return None
    return token


def _default_credentials_path() -> Path:
    """Where the Claude CLI keeps its credentials. MUST MATCH
    ``model_router.config.credentials_path`` — the gateway reads the same
    file, and a proof that read a different one would compare two logins."""
    from vco_lib.paths import claude_user_dir

    override = (os.environ.get("VCT_MODEL_GATEWAY_CREDENTIALS") or "").strip()
    return Path(override) if override else claude_user_dir() / ".credentials.json"


def _dogfood_models_entries(
    port: int, token: str, timeout: float,
) -> "tuple[Optional[list], str]":
    """The ``/v1/models`` entry list, or ``(None, why-not)``.

    A function of its own because two legs need the same list: the
    first-party check in :func:`_dogfood_models`, and the paid leg's choice
    of a vendor id in :func:`_dogfood_vendor_model_id`.
    """
    import http.client

    conn = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        conn.request(
            "GET", "/v1/models", headers={"Authorization": f"Bearer {token}"},
        )
        resp = conn.getresponse()
        payload = json.loads(resp.read().decode("utf-8", "replace"))
    except (OSError, ValueError) as exc:
        return None, f"/v1/models did not answer ({exc})"
    finally:
        if conn is not None:
            conn.close()
    entries = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        return None, "/v1/models did not return a data list"
    return entries, f"{len(entries)} models"


def _dogfood_models(port: int, token: str, timeout: float) -> "tuple[bool, str]":
    """At least one first-party entry, or the picker the user opens is empty."""
    entries, detail = _dogfood_models_entries(port, token, timeout)
    if entries is None:
        return False, detail
    first_party = [
        e for e in entries
        if isinstance(e, dict) and is_first_party_model_id(str(e.get("id", "")))
    ]
    if not first_party:
        return False, f"/v1/models listed {len(entries)} models, none first-party"
    return True, f"{len(first_party)} first-party of {len(entries)} models"


def _dogfood_vendor_model_id(
    port: int, token: str, timeout: float,
) -> Optional[str]:
    """The first advertised id only the gateway can serve, or ``None``.

    The paid leg runs both kinds of model — the first-party Default and one
    vendor id — because routing a vendor id exercises the gateway's own
    upstream selection, which a first-party id never touches. Nothing
    advertised simply means there is nothing of that kind to prove.
    """
    entries, _detail = _dogfood_models_entries(port, token, timeout)
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        model_id = str(entry.get("id", ""))
        if model_id and not is_first_party_model_id(model_id):
            return model_id
    return None


def _dogfood_version(port: int, timeout: float) -> "tuple[Optional[bool], str]":
    """The daemon answering must not be older than this package.

    Tri-state (v0.2.100 W1R-12): ``True`` fresh, ``False`` older (refuse),
    ``None`` freshness UNKNOWN — a side is absent or not ``X.Y.Z`` — which the
    caller reports as ``skipped``, never as a pass.

    A gateway left running from a previous install answers happily and
    without any of this release's fixes — the exact shape of the 2026-09-09
    incident, where the fix existed in the repo and nowhere on the machine.
    """
    import http.client

    conn = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        conn.request("GET", "/health")
        payload = json.loads(conn.getresponse().read().decode("utf-8", "replace"))
    except (OSError, ValueError) as exc:
        return False, f"/health did not answer ({exc})"
    finally:
        if conn is not None:
            conn.close()
    running = str(payload.get("version") or "")
    mine = _this_package_version()
    if not running or not mine:
        return None, f"version comparison unavailable (running={running or '?'})"
    running_key, mine_key = _version_tuple(running), _version_tuple(mine)
    if running_key is None or mine_key is None:
        # Freshness UNKNOWN — the same answer as an absent version above,
        # never "fresh" and never "stale": a string that is not X.Y.Z was
        # not read, so it cannot be ranked either way. Name it so the user
        # sees which side is malformed.
        bad = running if running_key is None else mine
        side = "running daemon" if running_key is None else "this install"
        return None, (
            f"version comparison unavailable: the {side} reports {bad!r}, "
            "which is not X.Y.Z"
        )
    if running_key < mine_key:
        return False, (
            f"the daemon answering is v{running}, older than this install "
            f"(v{mine}). Restart the gateway so the running code is the "
            "installed code."
        )
    return True, f"v{running}"


def _version_tuple(text: str) -> "Optional[tuple[int, int, int]]":
    """Comparable version key, or ``None`` when ``text`` is not ``X.Y.Z``.

    Delegates to the ONE parser, :func:`vco_lib.version_compare.parse_version`
    (strict three numeric parts, owner ruling v0.2.100). History: this used
    to FILTER digits out of each dotted chunk (``0.2.95rc1`` -> ``(0, 2,
    951)``, ranked above ``0.2.100``), then (v0.2.96) took each chunk's
    leading digit run (``0.2.95rc1`` == ``0.2.95``). Both ranked a string
    nobody should have produced; now it is not ranked at all, and the caller
    reports freshness as unknown.

    The ONE exception (v0.2.102 NB-07): a PEP 440 LOCAL suffix
    (``0.2.102+local``) is stripped before the parse and the RELEASE part is
    compared, so a suffixed dev build reads as equal-or-newer than its bare
    release instead of "unrankable". That is not a loosening of the strict
    parser — ``parse_version`` still refuses the suffixed string, and every
    other malformed shape (pre-releases, fourth numbers, junk) still answers
    ``None``; it is a rule about what a dev build IS, applied at this
    consumer because the gateway self-test is the one place a suffixed build
    is legitimate (``pip install -e`` after a local ``+local`` version bump).
    """
    from vco_lib.version_compare import VersionParseError, parse_version

    if isinstance(text, str):
        release, _sep, local = text.partition("+")
        # Only a NON-EMPTY local part earns the strip; a trailing bare "+"
        # (``0.2.102+``) is malformed and stays for the strict parser to
        # refuse, so no suffix-shaped string is silently repaired.
        if local.strip():
            text = release
    try:
        return parse_version(text)
    except VersionParseError:
        return None


def _this_package_version() -> str:
    """This install's version, from the same pyproject the release tags."""
    try:
        from importlib.metadata import version as _dist_version

        return _dist_version("vibecoded-orchestrator")
    except Exception:  # noqa: BLE001 — a missing dist must not fail the proof
        return ""


#: How an upstream refusal's HTTP status is recognised in CLI output: the
#: CLI's own rendering (``API Error: 429 {...}``), or a JSON ``"status"``
#: field in an SDK error payload. A bare number is deliberately NOT
#: matched — durations and token counts would masquerade as refusals.
_API_ERROR_STATUS_RES = (
    re.compile(r"api error[^0-9\n]{0,40}?([1-5]\d{2})", re.IGNORECASE),
    re.compile(r"['\"]status['\"]\s*:\s*([1-5]\d{2])"),
)


def _dogfood_claude_cli() -> Optional[str]:
    """The Claude Code CLI's path, or ``None``. PATH is the only channel.

    The paid leg needs a FIRST-PARTY client (see :func:`dogfood_gateway`
    case 3 for why nothing shorter can stand in), and the CLI is discovered
    the way any user invokes it — not through an install-relative path an
    install could pin to a stale copy.
    """
    import shutil

    return shutil.which("claude")


def _dogfood_cli_leg(
    client: str,
    port: int,
    token: str,
    model_id: str,
    workdir: Path,
) -> "tuple[str, Optional[str], str]":
    """One paid leg: a one-prompt completion through the Claude Code CLI.

    The CLI — not raw HTTP — is the transport because raw HTTP cannot work
    here: Anthropic honours a subscription OAuth token only when a
    first-party client presents it, and every raw ``/v1/messages`` request
    carrying one is answered ``429 rate_limit_error`` (2026-09-10, in every
    configuration tried), so the raw leg this replaced could never pass for
    a subscription user and its failure text blamed the gateway for an
    upstream refusal. The CLI, pointed at the gateway with the HOST token,
    is the client the panel itself will be.

    Returns ``(verdict, reason, detail)``: ``("ok", None, ...)`` when the
    CLI exited 0 with a parseable answer; ``("refused",
    "upstream_refused:<status>", ...)`` when the output carries an API
    error with an HTTP status — the gateway forwarded the upstream's
    refusal faithfully, and the detail says so rather than blaming the
    proxy; ``("refused", "dogfood:client", ...)`` for anything else
    (timeout, unparseable output), with the captured output tail.
    """
    import subprocess

    env = dict(os.environ)
    env["ANTHROPIC_BASE_URL"] = f"http://127.0.0.1:{port}"
    env["ANTHROPIC_AUTH_TOKEN"] = token
    # The host token is the credential this leg authenticates with; a stale
    # ANTHROPIC_API_KEY from the caller's shell would outrank it and send
    # the wrong credential to the gateway.
    env.pop("ANTHROPIC_API_KEY", None)
    try:
        proc = subprocess.run(
            [
                client, "-p", DOGFOOD_CLI_PROMPT,
                "--model", model_id, "--output-format", "json",
            ],
            env=env, cwd=str(workdir), capture_output=True,
            timeout=DOGFOOD_CLIENT_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return (
            "refused", "dogfood:client",
            f"the claude CLI leg for {model_id} did not answer within "
            f"{DOGFOOD_CLIENT_TIMEOUT_S:.0f}s",
        )
    stdout = proc.stdout.decode("utf-8", "replace").strip()
    stderr = proc.stderr.decode("utf-8", "replace").strip()
    if proc.returncode == 0 and _cli_json_answer(stdout) is not None:
        return (
            "ok", None,
            f"{model_id} answered a one-prompt completion through the "
            "gateway via the Claude Code CLI",
        )
    status = _api_error_status(stdout, stderr)
    if status is not None:
        return (
            "refused", f"upstream_refused:{status}",
            f"the one-prompt completion for {model_id} came back "
            f"HTTP {status}: the gateway forwarded the upstream's refusal "
            "faithfully, so this is the upstream's answer and not a gateway "
            "defect. Retry later, or check the account's limits.",
        )
    tail = (stderr or stdout)[-300:]
    return (
        "refused", "dogfood:client",
        f"the claude CLI leg for {model_id} did not produce a usable answer "
        f"(exit {proc.returncode}); output tail: {tail!r}",
    )


def _cli_json_answer(stdout: str) -> Optional[str]:
    """The answer inside a ``--output-format json`` result, or ``None``.

    ``claude -p --output-format json`` prints one JSON object whose
    ``result`` is the answer; ``is_error: true`` marks an error result,
    which is not an answer even on exit 0.
    """
    try:
        payload = json.loads(stdout)
    except ValueError:
        return None
    if not isinstance(payload, dict) or payload.get("is_error"):
        return None
    answer = payload.get("result")
    return answer if isinstance(answer, str) and answer.strip() else None


def _api_error_status(*outputs: str) -> Optional[int]:
    """The HTTP status of an API error in the given text, or ``None``."""
    for pattern in _API_ERROR_STATUS_RES:
        for output in outputs:
            m = pattern.search(output)
            if m:
                return int(m.group(1))
    return None


def probe_gateway(
    *,
    ports: Optional[Sequence[int]] = None,
    timeout: Optional[float] = None,
) -> str:
    """Is a VCO gateway answering on the resolved port? Tri-state, never lies.

    * ``running`` — ``/health`` answered 200 with OUR service name.
    * ``stopped`` — the connection was refused: nothing is listening.
    * ``unreachable`` — anything else: a timeout, an HTTP error, a body that
      is not our health payload (something else owns the port — on the
      machine this was written for, a legacy scorer container held 11436),
      or a name/socket error.

    The three are kept apart because the GUI acts differently on each: it
    offers to START the gateway on ``stopped`` (that is the fix), and must
    NOT on ``unreachable`` (starting a second daemon against an occupied
    port is how the incident's port collision happened).

    ``http.client`` rather than ``urllib.request`` on purpose: ``urlopen``
    applies the environment's proxy settings, and a machine with
    ``http_proxy`` set but no ``no_proxy`` entry for localhost would have its
    LOOPBACK health probe answered by a proxy. This connects to
    127.0.0.1 directly, which is the only thing this probe ever wants.

    Never raises. This runs behind a status refresh; a probe that throws
    would take the whole panel-mode read down with it.
    """
    import http.client

    resolved = tuple(ports) if ports else resolve_gateway_ports()
    if not resolved:
        return GATEWAY_UNREACHABLE
    conn = None
    try:
        conn = http.client.HTTPConnection(
            "127.0.0.1", resolved[0], timeout=timeout or GATEWAY_PROBE_TIMEOUT,
        )
        conn.request("GET", "/health")
        resp = conn.getresponse()
        if resp.status != 200:
            return GATEWAY_UNREACHABLE
        payload = json.loads(resp.read().decode("utf-8", "replace"))
    except ConnectionRefusedError:
        return GATEWAY_STOPPED
    except OSError as exc:
        # Some stacks wrap the refusal (e.g. socket.error chains). Anything
        # else — a timeout, a reset, a DNS-free socket error — is honestly
        # "could not tell", never "stopped".
        if isinstance(getattr(exc, "__cause__", None), ConnectionRefusedError):
            return GATEWAY_STOPPED
        return GATEWAY_UNREACHABLE
    except Exception:  # noqa: BLE001 — a probe answers, it never raises
        return GATEWAY_UNREACHABLE
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
    if isinstance(payload, dict) and payload.get("service") == GATEWAY_SERVICE_NAME:
        return GATEWAY_RUNNING
    # Something answered and it is not ours. Reporting that as "running"
    # would send the panel at a foreign service under our name.
    return GATEWAY_UNREACHABLE


def resolve_host_token(env: Optional[Mapping[str, str]] = None) -> str:
    """The gateway's host token: env override first, then the token file.

    The env override exists so a caller holding the token can hand it over
    without it appearing in argv. The FILE read is the default because it
    keeps the token from crossing a process boundary at all — the fewer
    places a credential is copied, the fewer places it can be logged.
    """
    env = os.environ if env is None else env
    direct = (env.get(ENV_TOKEN) or "").strip()
    if direct:
        return direct
    from model_router.config import (  # pyright: ignore[reportMissingImports]
        token_path,
    )

    path = token_path()
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise SettingsRefused(
            "no_host_token",
            f"the gateway's host token file ({path}) could not be read: {exc}. "
            "Start the model gateway once — it creates the token on first "
            "run — then try again.",
        ) from exc


def inspect_target(
    path: Path,
    *,
    ports: Optional[Sequence[int]] = None,
) -> dict:
    """Describe one settings file without changing a byte of it.

    Every field is honest about not knowing: an unparseable file reports
    ``parseable: false`` and leaves the routing fields ``None`` rather than
    guessing, and ``permissions`` is the tri-state from
    ``model_router.fileperms``.
    """
    path = Path(path)
    result: dict[str, Any] = {
        "path": str(path),
        "exists": path.is_file(),
        "parseable": None,
        "refusal_reason": None,
        "message": None,
        "points_at_vco_gateway": None,
        "base_url": None,
        "model": None,
        "discovery_enabled": None,
        "disable_login_prompt": None,
        "slot_overrides": [],
        "managed_keys_present": [],
        "permissions": "unknown",
    }
    if path.is_file():
        result["permissions"] = _probe_permissions(path)
    if not result["exists"]:
        result["parseable"] = None
        return result
    try:
        settings, _text = _load_settings(path)
    except SettingsRefused as exc:
        result["parseable"] = False
        result["refusal_reason"] = exc.reason
        result["message"] = exc.message
        return result
    result["parseable"] = True
    result["managed_keys_present"] = [
        k for k in MANAGED_SETTINGS_KEYS if k in settings
    ]
    result["disable_login_prompt"] = settings.get(LOGIN_PROMPT_KEY)
    block = settings.get(ENV_BLOCK_KEY)
    if not isinstance(block, dict):
        result["points_at_vco_gateway"] = False
        return result
    base_url = block.get("ANTHROPIC_BASE_URL")
    result["base_url"] = base_url if isinstance(base_url, str) else None
    model = block.get(MODEL_KEY)
    result["model"] = model if isinstance(model, str) else None
    result["discovery_enabled"] = str(
        block.get("CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY", "")
    ).strip() in {"1", "true", "True"}
    result["slot_overrides"] = [k for k in SLOT_OVERRIDE_KEYS if k in block]
    result["points_at_vco_gateway"] = is_vco_gateway_base_url(
        result["base_url"], ports=ports,
    )
    return result


def _probe_permissions(path: Path) -> OwnerOnlyState:
    try:
        return owner_only_state(path)
    except Exception:  # noqa: BLE001 — a probe that raises answers "unknown"
        return "unknown"


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def paste_block(
    *,
    base_url: str,
    token: str,
    model: Optional[str] = None,
    redact_token: bool = True,
) -> str:
    """The exact keys a user must paste when VCO refuses to write the file.

    This string is shipped code: it is pasted into a real settings file, so
    it must be valid JSON with the right key names, and it must not silently
    hand out the token. ``redact_token`` leaves a placeholder plus the path
    to read the real value from — an instruction the user can actually
    follow without the token travelling through a UI, a log or a clipboard.
    """
    env: dict[str, str] = {
        "ANTHROPIC_BASE_URL": base_url,
        "ANTHROPIC_AUTH_TOKEN": (
            "<paste the contents of the gateway token file>" if redact_token else token
        ),
        "ANTHROPIC_API_KEY": "",
        "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY": "1",
    }
    if model:
        env[MODEL_KEY] = model
    body = {ENV_BLOCK_KEY: env, LOGIN_PROMPT_KEY: True}
    return json.dumps(body, indent=4)[1:-1].strip("\n")


def _dump(
    settings: Mapping[str, Any],
    *,
    indent: str,
    trailing_newline: bool,
    newline: str = "\n",
) -> str:
    text = json.dumps(settings, indent=indent, ensure_ascii=False)
    if trailing_newline:
        text += "\n"
    if newline != "\n":
        text = text.replace("\n", newline)
    return text


def _backup_path(path: Path, now: Optional[float] = None) -> Path:
    """A backup name that never overwrites an earlier backup.

    Two writes inside the same second would otherwise collide and the first
    backup — the one holding the state the user actually wants back — would
    be the one destroyed.
    """
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
    base = path.with_name(path.name + _BACKUP_STEM + stamp)
    if not base.exists():
        return base
    for n in range(1, 1000):
        candidate = path.with_name(f"{base.name}-{n}")
        if not candidate.exists():
            return candidate
    raise SettingsRefused(
        "backup_name_exhausted",
        f"could not find a free backup name beside {path}; nothing was changed.",
    )


def _write_settings(
    path: Path,
    settings: Mapping[str, Any],
    *,
    original_text: str,
    existed: bool,
) -> tuple[Optional[str], OwnerOnlyState]:
    """Back up, write atomically, restrict to owner. Roll back if it cannot.

    Returns ``(backup_path_or_None, permissions_state)``.

    A JSONC original (comments / trailing commas) is never re-serialised: the
    new ``settings`` are reached by editing the ORIGINAL text, member by
    member (:func:`vco_lib.jsonc_edit.rewrite_preserving`), and verified by
    re-parsing. An edit that cannot be verified is refused BEFORE anything —
    backup included — is written.

    The rollback is the point of this function. Once the new bytes are on
    disk the token is on disk, so a permission failure after the write is
    not something to warn about and move on from — the file goes back to
    what it was (or is removed if we created it) and the caller gets a
    refusal.
    """
    jsonc_body: Optional[str] = None
    if original_text.strip() and not jsonc_edit.is_strict_json(original_text):
        try:
            jsonc_body = jsonc_edit.rewrite_preserving(original_text, settings)
        except jsonc_edit.JsoncEditRefused as exc:
            raise SettingsRefused(
                exc.reason,
                f"{path} has comments or trailing commas (JSONC), and VCO could "
                f"not make this change without risking other content "
                f"({exc.message}), so nothing was written.",
            ) from exc

    backup: Optional[Path] = None
    if existed:
        backup = _backup_path(path)
        atomic_copy_file(path, backup)
        try:
            # The backup can hold the OLD token; lock it down before the new
            # write, so there is never a window where a readable copy exists.
            restrict_to_owner(backup)
        except PermissionHardeningError as exc:
            try:
                backup.unlink()
            except OSError:
                pass
            raise SettingsRefused(
                "backup_not_lockable",
                f"the backup {backup} could not be restricted to your user "
                f"account ({exc}), and it may contain a credential. Nothing "
                "was changed.",
            ) from exc

    if jsonc_body is not None:
        body = jsonc_body
    else:
        indent = sniff_indent(original_text) if original_text else "    "
        body = _dump(
            settings,
            indent=indent,
            trailing_newline=(
                original_text.endswith(("\n", "\r")) if original_text.strip() else True
            ),
            newline=sniff_newline(original_text),
        )
    atomic_write_text(path, body)
    try:
        restrict_to_owner(path)
    except PermissionHardeningError as exc:
        # The new bytes (including the token) are on disk in a file we could
        # not lock down. Undo.
        if backup is not None:
            atomic_copy_file(backup, path)
        else:
            try:
                path.unlink()
            except OSError:
                pass
        raise SettingsRefused(
            "not_lockable",
            f"{path} could not be restricted to your user account ({exc}), so "
            "the gateway token was rolled back rather than left readable by "
            "other local users on this machine.",
        ) from exc
    return (str(backup) if backup else None), _probe_permissions(path)


# ---------------------------------------------------------------------------
# The [1m] decoration (R41) — see the module docstring for the boundary.
# ---------------------------------------------------------------------------

_CONTEXT_TABLE_LOADER: Any = None


def _context_table() -> Optional[Any]:
    """The chat-model context table, or ``None`` if it cannot be had.

    Never raises: this module runs at session startup and a broken table
    must disable the decoration, not the panel writer. A corrupt export
    file falls back to the shipped seed inside the loader (warning logged
    there), so corruption costs accuracy only in the pathological case
    where the SEED is broken too — and then the loader serves an empty
    table, which is the honest "no model is vouched for" answer.
    """
    global _CONTEXT_TABLE_LOADER
    try:
        if _CONTEXT_TABLE_LOADER is None:
            from model_router.config import export_path  # pyright: ignore[reportMissingImports]
            from model_router.context_table import (  # pyright: ignore[reportMissingImports]
                ContextTableLoader,
            )
            _CONTEXT_TABLE_LOADER = ContextTableLoader(export_path())
        return _CONTEXT_TABLE_LOADER.current()
    except Exception:  # noqa: BLE001 — see docstring; never break the write
        return None


def decorate_1m(value: Any, table: Optional[Any]) -> Any:
    """Append the ``[1m]`` context-window hint when the table vouches for it.

    The ONE write-adjacent operation R41 permits on model ids (see the
    module docstring): same model, right window. Exact-match against the
    table — ``glm-5.3`` in the table does not decorate ``glm-5.3-flash``,
    because a wrong ``window_1m`` inverts the bug into silent truncation.
    Idempotent, and never strips a suffix it cannot vouch for. ``table``
    may be any object with ``advertise_1m(model_id) -> bool`` (the real
    ``ContextTable`` does; tests pass a stub).
    """
    if table is None or not isinstance(value, str) or not value:
        return value
    base = value[: -len(CONTEXT_1M_SUFFIX)] if value.endswith(CONTEXT_1M_SUFFIX) else value
    prefix = ""
    if base.startswith(GATEWAY_ID_PREFIX):
        prefix = GATEWAY_ID_PREFIX
        base = base[len(GATEWAY_ID_PREFIX):]
    try:
        advertise = table.advertise_1m(base)
    except Exception:  # noqa: BLE001 — a broken table disables, never breaks
        return value
    if advertise:
        return prefix + base + CONTEXT_1M_SUFFIX
    return value


# ---------------------------------------------------------------------------
# GLM is never the Default (USER RULING 2026-09-08)
# ---------------------------------------------------------------------------


def is_first_party_model_id(model_id: Any) -> bool:
    """Pure: does this id name a model ANTHROPIC serves, under its own name?

    ``ANTHROPIC_MODEL`` is not "the model I picked" — it is an env pin that
    OUTRANKS the choice ``/model`` saves, on every launch (the full
    precedence is in the module docstring). A panel process that RESTARTS
    resumes the session on this value, silently discarding the picker
    choice; on 2026-09-08 that turned a Fable session into a GLM one at
    00:42Z and 204 turns ran on a vendor model before anyone noticed. So a
    vendor model may be PICKED (that is what the gateway's catalogue is for)
    and may never be the Default. First-party is the whole rule:

    * ``claude-opus-5`` / ``claude-fable-5-1`` -> True. Anthropic's own ids
      all begin ``claude-``; the gateway routes exactly that prefix to
      api.anthropic.com, and the stock client resolves it too, so the value
      is safe in either mode.
    * ``claude-gw/<anything>`` -> False even when the tail is a Claude id:
      the namespace means "only the gateway resolves this", so a panel that
      came back stock would fall back to a name nothing answers.
    * ``glm-5.3``, ``gpt-x``, anything else -> False.

    A PREFIX test, not a substring one, and case-folded BEFORE the namespace
    check — review R1-5: ``glm-5.3-claude`` would pass a substring test and
    is a vendor id, and ``Claude-GW/glm-5.3`` would slip past a
    case-sensitive namespace check into the very state this rule exists to
    prevent. The ``[1m]`` suffix is ignored for the decision, exactly as
    :func:`decorate_1m` and :func:`is_gateway_only_model` ignore it.
    """
    if not isinstance(model_id, str):
        return False
    base = model_id.strip().lower()
    if not base:
        return False
    if base.endswith(CONTEXT_1M_SUFFIX):
        base = base[: -len(CONTEXT_1M_SUFFIX)].strip()
    if base.startswith(GATEWAY_ID_PREFIX):
        return False
    return base.startswith(FIRST_PARTY_ID_PREFIX)


def _vendor_default_refusal(model_id: str, origin: str) -> str:
    """The sentence a refused Default write leaves behind. Names id + rule."""
    return (
        f"{model_id!r} was NOT written to {MODEL_KEY} ({origin}): a vendor "
        "model is never the panel's Default. The Default is what a restarted "
        "Claude Code panel falls back to, so a vendor id there answers "
        "sessions you believe are on Claude. Pick it in the /model picker "
        "instead — the gateway puts it there."
    )


def point_at_gateway(
    path: Path,
    *,
    base_url: str,
    token: str,
    model: Optional[str] = None,
    remove_slot_overrides: bool = False,
    restore_env: Optional[Mapping[str, str]] = None,
) -> dict:
    """Point the panel at the gateway, MERGING into the existing env block.

    Args:
        path: the VS Code global ``settings.json`` to edit.
        base_url: the gateway's base URL (``http://127.0.0.1:<port>``).
        token: the gateway's loopback host token.
        model: written to ``ANTHROPIC_MODEL`` only when non-empty AND
            first-party (:func:`is_first_party_model_id`); a vendor id is
            refused, named in ``refusal_reason``, and the rest of the write
            proceeds without the key. ``None`` leaves any existing value
            exactly as it was — re-running this action must never reset the
            user's model choice.
        remove_slot_overrides: drop tier/subagent overrides already present
            in the file. Default False: they are the user's keys. The GUI
            offers this as an explicit choice and names the keys it would
            remove.
        restore_env: the user's OWN ``ANTHROPIC_MODEL`` / slot values, as
            taken out of this file by the ``remote-control`` leg of the mode
            switch, to put back verbatim. Any other key is ignored — a stash
            cannot inject a routing key or an unknown name. An explicit
            ``model`` still wins over a restored ``ANTHROPIC_MODEL``. See the
            module docstring for why this is the corollary of the
            never-write rule, not an exception to it. The SLOT values come
            back whatever they name (they are the user's explicit per-tier
            choices); a restored ``ANTHROPIC_MODEL`` naming a vendor model
            does not — same rule, same ``refusal_reason``.

    Returns a result dict; ``status`` is ``written``, ``unchanged`` or
    ``refused``. On ``refused`` the file is byte-for-byte untouched.
    ``refusal_reason`` is set (and the key omitted) when a Default write was
    declined; it is orthogonal to ``status``, which still reports what the
    rest of the write did.
    """
    path = Path(path)
    result: dict[str, Any] = {
        "action": "point_at_gateway",
        "path": str(path),
        # What was actually WRITTEN into ANTHROPIC_BASE_URL. Reported so a
        # caller's done message can name the port it really pointed at rather
        # than the one it assumed — the reporting half of the same defect
        # R1-1 fixed in the argv (a re-resolved port silently naming another
        # process).
        "base_url": base_url,
        "ok": False,
        "status": "refused",
        "reason": None,
        "message": "",
        "backup_path": None,
        "keys_written": [],
        "keys_preserved": [],
        "keys_removed": [],
        "keys_restored": [],
        "slot_overrides_preserved": [],
        "values_healed": [],
        "refusal_reason": None,
        "vendor_default_preserved": None,
        "permissions": "unknown",
        "paste_block": None,
        "restart_required": True,
    }
    refusals: list[str] = []
    if model and not is_first_party_model_id(model):
        refusals.append(_vendor_default_refusal(model, "the choice passed in"))
        model = None
    existed = path.is_file()
    try:
        settings, original_text = _load_settings(path)
        block = _existing_env_block(settings, path)

        preserved = sorted(
            k for k in block if k not in ROUTING_KEYS and k != MODEL_KEY
        )
        removed: list[str] = []
        if remove_slot_overrides:
            for key in SLOT_OVERRIDE_KEYS:
                if key in block:
                    del block[key]
                    removed.append(key)
            preserved = [k for k in preserved if k not in removed]

        # The mode switch's stash, put back. Only the model key and the slot
        # keys can come through here; the stash is user state and this is
        # the guard that keeps it from ever writing a routing key. A value
        # the user has since set by hand on the same key is overwritten:
        # the stash IS their choice for this mode, made when they left it.
        restored: list[str] = []
        for key, value in (restore_env or {}).items():
            if key != MODEL_KEY and key not in SLOT_OVERRIDE_KEYS:
                continue
            if not isinstance(value, str) or not value.strip():
                continue
            if key == MODEL_KEY and not is_first_party_model_id(value):
                # The stash is the user's own choice, but this one key is the
                # restart fallback, and a vendor id there is the 2026-09-08
                # incident. The slot keys below are unaffected: they are
                # per-tier picks, not the Default.
                refusals.append(_vendor_default_refusal(value, "restored from the stash"))
                continue
            block[key] = value
            restored.append(key)
        restored.sort()
        preserved = [k for k in preserved if k not in restored]

        block["ANTHROPIC_BASE_URL"] = base_url
        block["ANTHROPIC_AUTH_TOKEN"] = token
        block["ANTHROPIC_API_KEY"] = ""
        block["CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY"] = "1"
        written: list[str] = list(ROUTING_KEYS)
        if model:
            block[MODEL_KEY] = model
            written.append(MODEL_KEY)
            restored = [k for k in restored if k != MODEL_KEY]
        elif MODEL_KEY in block and MODEL_KEY not in restored:
            preserved.append(MODEL_KEY)
            preserved.sort()

        # R41 decoration — the one permitted touch on model-id values we do
        # not own (see module docstring). Applies to the explicit choice AND
        # to every carried-forward value, so a stale plain id from the
        # pre-gateway prototype cannot keep its wrong context window (the
        # decoration is idempotent, so a fresh value the loop re-visits is
        # unchanged by the second pass). Keys in ROUTING_KEYS are ours and
        # are skipped — ANTHROPIC_AUTH_TOKEN is a credential, not a model id.
        table = _context_table()
        healed: list[str] = []
        for key in block:
            if key in ROUTING_KEYS:
                continue
            decorated = decorate_1m(block[key], table)
            if decorated != block[key]:
                block[key] = decorated
                healed.append(key)
        healed.sort()

        new_settings = dict(settings)
        new_settings[ENV_BLOCK_KEY] = block
        new_settings[LOGIN_PROMPT_KEY] = True

        result["keys_written"] = written
        result["keys_preserved"] = preserved
        result["keys_removed"] = removed
        result["keys_restored"] = restored
        result["values_healed"] = healed
        result["refusal_reason"] = " ".join(refusals) or None
        # Review R1-3: the ruling forbids WRITING a vendor Default, not
        # keeping the user's. But carrying one forward in silence is how the
        # migration click (prototype endpoint -> VCO gateway) left the
        # incident's own `claude-gw/glm-5.3[1m]` in place with a message that
        # said nothing about it. Kept, and SAID.
        kept_default = block.get(MODEL_KEY)
        if (
            MODEL_KEY in preserved
            and isinstance(kept_default, str)
            and not is_first_party_model_id(kept_default)
        ):
            result["vendor_default_preserved"] = kept_default
        result["slot_overrides_preserved"] = sorted(
            k for k in SLOT_OVERRIDE_KEYS if k in block
        )

        kept_note = (
            ""
            if not result["vendor_default_preserved"]
            else (
                f" Kept your Default {result['vendor_default_preserved']} — it is a "
                "vendor model, so a Claude Code restart resumes on it. Use "
                "\u201cClear default\u201d in the status bar to remove it."
            )
        )

        if existed and new_settings == settings:
            result.update(
                ok=True,
                status="unchanged",
                permissions=_probe_permissions(path),
                message=(
                    "Already pointed at this gateway; nothing to change. "
                    "Restart VS Code if the panel has not picked it up."
                    + ("" if not refusals else " " + " ".join(refusals))
                    + kept_note
                ),
            )
            return result

        backup, perms = _write_settings(
            path, new_settings, original_text=original_text, existed=existed,
        )
        result.update(
            ok=True,
            status="written",
            backup_path=backup,
            permissions=perms,
            message=(
                "Panel pointed at the model gateway. "
                "Restart VS Code (fully quit and reopen) for it to take effect."
                + (
                    " Same models, right context window: [1m] hint added to "
                    + ", ".join(healed)
                    + "."
                    if healed
                    else ""
                )
                + ("" if not refusals else " " + " ".join(refusals))
                + kept_note
            ),
        )
        return result
    except SettingsRefused as exc:
        result["reason"] = exc.reason
        result["message"] = exc.message
        result["refusal_reason"] = " ".join(refusals) or None
        # `model` is already None when it was refused, so the block the user
        # is told to paste by hand cannot carry the id VCO just declined.
        result["paste_block"] = paste_block(
            base_url=base_url, token=token, model=model,
        )
        return result


def clear_default_model(path: Path) -> dict:
    """Remove ``ANTHROPIC_MODEL`` and NOTHING else.

    The counterpart to the refusal in :func:`point_at_gateway`: VCO will not
    WRITE a vendor Default, and a file that already holds one (written by the
    prototype ``claude-or-vscode-sync``, or by a hand edit) is the user's to
    keep — so it is surfaced (``panel_mode``'s ``default_model_is_vendor``)
    with this one-key action beside it, never deleted behind their back.

    Routing keys, slot overrides, every other setting: untouched. An env
    block this empties is dropped, on the same reasoning as the
    ``remote-control`` leg — an empty husk is not a setting.
    """
    path = Path(path)
    result: dict[str, Any] = {
        "action": "clear_default_model",
        "path": str(path),
        "ok": False,
        "status": "refused",
        "reason": None,
        "message": "",
        "backup_path": None,
        "keys_removed": [],
        "cleared_value": None,
        "permissions": "unknown",
        "paste_block": None,
        "restart_required": True,
    }
    if not path.is_file():
        result.update(
            ok=True,
            status="unchanged",
            message=f"{path} does not exist; there is no Default to clear.",
        )
        return result
    try:
        settings, original_text = _load_settings(path)
        block = _existing_env_block(settings, path)
        if MODEL_KEY not in block:
            result.update(
                ok=True,
                status="unchanged",
                permissions=_probe_permissions(path),
                message=(
                    f"No {MODEL_KEY} is set; the panel already falls back to "
                    "whatever you pick in the /model picker."
                ),
            )
            return result
        cleared = block.pop(MODEL_KEY)
        new_settings = dict(settings)
        if block:
            new_settings[ENV_BLOCK_KEY] = block
        else:
            new_settings.pop(ENV_BLOCK_KEY, None)
        backup, perms = _write_settings(
            path, new_settings, original_text=original_text, existed=True,
        )
        result.update(
            ok=True,
            status="written",
            backup_path=backup,
            keys_removed=[MODEL_KEY],
            cleared_value=cleared if isinstance(cleared, str) else None,
            permissions=perms,
            message=(
                f"Default model cleared ({cleared}). The panel now uses the "
                "model you pick in /model, and a restart cannot silently put "
                "you back on that one. Restart VS Code to load the change."
            ),
        )
        return result
    except SettingsRefused as exc:
        result["reason"] = exc.reason
        result["message"] = (
            f"{exc.message} To clear it by hand, delete the `{MODEL_KEY}` "
            f"entry from `{ENV_BLOCK_KEY}`."
        )
        return result


# ---------------------------------------------------------------------------
# Q1 — the Default pin, removed ONCE (USER RULING 2026-09-17)
# ---------------------------------------------------------------------------


def pin_migration_ledger_path() -> Path:
    """Where the one-time Default-pin migration records that it ran."""
    from vco_lib.paths import vct_root_dir

    return vct_root_dir() / STASH_SUBDIR / PIN_MIGRATION_BASENAME


def migrate_default_pin(path: Path) -> dict:
    """Remove a PRE-RULING ``ANTHROPIC_MODEL`` from ONE settings file.

    The ruling (2026-09-17, verbatim): "stop writing the pin, also because we
    have the multimodel/remotecontrol switch that may conflict with it, model
    selection is the one made by the user in Claude Code's GUI remembered
    across sessions". The pin OUTRANKS that choice on every launch, so a
    machine that already carries one does not reach the ruled state by VCO
    merely declining to write new ones — the existing one has to go, once.

    **How "ours" is told from "theirs", and what the residual risk is.**
    VCO could only ever have written a FIRST-PARTY id here: both write sites
    refuse a vendor id (:func:`is_first_party_model_id`, the 2026-09-08
    ruling, enforced since v0.2.92 and pinned by tests). So:

    * a vendor / gateway-namespaced / unresolvable id is PROVABLY not ours —
      it came from the ``claude-or-vscode-sync`` prototype or from a hand
      edit — and is left exactly where it is, reported (:func:`panel_mode`'s
      ``default_model_is_vendor``) with :func:`clear_default_model` beside it
      as the user's one-click choice. Deleting it here would be the
      behind-their-back deletion this module has always refused;
    * a first-party id is one VCO could have written, and is removed — with
      the usual backup, and NAMED in the result so the caller can say which
      value went and how to put it back (``--model <id>``).

    The residual risk is stated rather than hidden: a user who hand-set a
    first-party pin BEFORE this ran loses it once. Three things bound it —
    it happens ONCE per machine (:func:`migrate_default_pins` holds the
    ledger), the previous file is in the backup beside it, and the exact
    value is reported — and the value's only effect is to override the choice
    the owner ruled must govern.

    Never writes when there is nothing to remove: a missing file, a missing
    key and an unparseable file all leave the bytes untouched.

    **JSONC** (v0.2.97). VS Code's own ``settings.json`` routinely carries
    comments and trailing commas, and a refused file was a file this
    migration never checked. Such a file is now read, and the pin removed by
    editing the TEXT — every comment kept — through the same
    :func:`clear_default_model` every writer here shares (see
    :func:`_write_settings`); an edit that does not verify is refused and
    nothing is written.
    """
    path = Path(path)
    result: dict[str, Any] = {
        "action": "migrate_default_pin",
        "path": str(path),
        "ok": True,
        "status": "absent",
        "reason": None,
        "value": None,
        "backup_path": None,
        "message": "",
    }
    if not path.is_file():
        result["message"] = f"{path} does not exist; nothing to migrate."
        return result
    try:
        settings, _original = _load_settings(path)
        block = _existing_env_block(settings, path)
    except SettingsRefused as exc:
        result.update(
            ok=False, status="refused", reason=exc.reason, message=exc.message,
        )
        return result

    pinned = block.get(MODEL_KEY)
    if not isinstance(pinned, str) or not pinned.strip():
        result["message"] = f"No {MODEL_KEY} in {path}; nothing to migrate."
        return result
    result["value"] = pinned
    if not is_first_party_model_id(pinned):
        result.update(
            status="kept",
            reason="not_first_party",
            message=(
                f"Kept {MODEL_KEY}={pinned} in {path}: VCO never writes a "
                "vendor id there, so this one is not VCO's to remove. It is "
                "still what a restarted panel resumes on: the launcher's "
                "“Clear default” (or `clear-default`) is how to drop it."
            ),
        )
        return result

    cleared = clear_default_model(path)
    if not cleared["ok"]:
        result.update(
            ok=False,
            status="refused",
            reason=cleared["reason"],
            message=cleared["message"],
        )
        return result
    result.update(
        status="removed",
        backup_path=cleared["backup_path"],
        message=(
            f"Removed {MODEL_KEY}={pinned} from {path}. The model you pick in "
            "Claude Code's /model picker now governs, and is remembered "
            "across sessions. To pin one again on purpose: "
            f"`python -m vco_lib.vscode_settings point --path {path} "
            f"--model {pinned}`."
        ),
    )
    return result


def _pin_ledger_rows(ledger_path: Path) -> list[dict]:
    """The ledger's per-target rows; ``[]`` when it cannot be read.

    An unreadable ledger still means "the migration ran" — its EXISTENCE is
    the guard — so the conservative answer is "nothing left to retry", never
    "run the whole migration again".
    """
    try:
        doc = json.loads(ledger_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = doc.get("targets") if isinstance(doc, dict) else None
    if not isinstance(rows, list):
        return []
    return [r for r in rows if isinstance(r, dict) and isinstance(r.get("path"), str)]


def migrate_default_pins(
    *,
    ledger: Optional[Path] = None,
    targets: Optional[Sequence[str]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> dict:
    """Run :func:`migrate_default_pin` over every detected panel — ONCE.

    ONCE PER MACHINE, not once per file and not on every run, and the ledger's
    existence is the whole guard. That is what makes this a migration rather
    than a policy: a pin the user sets AFTER the update is a deliberate
    post-ruling act and must survive forever, and a rule that re-ran would eat
    it every update. Per-machine rather than per-file also covers what a
    per-file record would miss — a machine with no VS Code at update time, and
    a hand-set pin in a panel installed afterwards.

    Idempotent and cheap on the hot path: an existing ledger short-circuits
    before any file is opened. A ledger that cannot be WRITTEN is reported and
    not raised — the removal already happened, and the worst consequence of
    losing the record is that a later update re-runs a no-op.

    The ONE exception to "an existing ledger opens nothing" (v0.2.97): a
    target the ledger records as ``refused`` was never CHECKED — its pin, if
    any, still outranks the user's choice — so every later run retries
    exactly those files, and only those, until one is read. Every other
    target stays done for good. The residual risk is the one
    :func:`migrate_default_pin` states, bounded the same way: a first-party
    pin in a file VCO could not read until now is removed once, with a backup.
    """
    ledger_path = Path(ledger) if ledger is not None else pin_migration_ledger_path()
    result: dict[str, Any] = {
        "action": "migrate_default_pins",
        "ok": True,
        "status": "already-migrated",
        "ledger_path": str(ledger_path),
        "ledger_written": False,
        "targets": [],
        "removed": [],
        "kept": [],
        "message": "",
    }
    prior_rows: list[dict] = []
    if ledger_path.is_file():
        prior_rows = _pin_ledger_rows(ledger_path)
        paths = [row["path"] for row in prior_rows if row.get("status") == "refused"]
        if not paths:
            result["message"] = (
                f"The Default-pin migration already ran (see {ledger_path}); a "
                f"{MODEL_KEY} set since then is yours and is left alone."
            )
            return result
    elif targets is None:
        paths = [t.path for t in detect_targets(env=env)]
    else:
        paths = [str(t) for t in targets]

    for target in paths:
        one = migrate_default_pin(Path(target))
        result["targets"].append(one)
        if one["status"] == "removed":
            result["removed"].append({"path": one["path"], "value": one["value"]})
        elif one["status"] == "kept":
            result["kept"].append({"path": one["path"], "value": one["value"]})

    fresh = {
        one["path"]: {
            "path": one["path"],
            "status": one["status"],
            "value": one["value"],
            "backup_path": one["backup_path"],
        }
        for one in result["targets"]
    }
    # A retry updates ITS rows in place; every other row is kept as recorded.
    rows = [fresh.pop(row["path"], row) for row in prior_rows] + list(fresh.values())
    doc = {
        "schema_version": _PIN_MIGRATION_SCHEMA_VERSION,
        "migrated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "targets": rows,
    }
    try:
        _write_owner_only_json(
            ledger_path,
            doc,
            label="Default-pin migration ledger",
            reason="pin_ledger_not_lockable",
        )
        result["ledger_written"] = True
    except (SettingsRefused, OSError) as exc:
        result["message"] = (
            f"The Default-pin migration ran but could not be recorded in "
            f"{ledger_path} ({exc}); it will re-run on the next update, which "
            "is a no-op once the pin is gone."
        )

    result["status"] = "migrated"
    removed = result["removed"]
    if removed and not result["message"]:
        result["message"] = "; ".join(
            f"removed {MODEL_KEY}={item['value']} from {item['path']}"
            for item in removed
        )
    elif not result["message"]:
        result["message"] = (
            f"No VCO-written {MODEL_KEY} to remove"
            f"{'' if paths else ' (no VS Code settings file found)'}."
        )
    return result


def reset_native(path: Path) -> dict:
    """Remove BOTH managed keys, restoring the stock Claude Code panel.

    Removing only ``claudeCode.environmentVariables`` would leave
    ``claudeCode.disableLoginPrompt: true`` behind, which suppresses the
    login flow while env-auth is already gone — a panel with no way back.
    That is why this removes exactly two keys, and why the test that pins
    it asserts on the removed SET, not on one of them.

    Every other key in the file, including any tier/subagent override the
    prototype or the user put in the env block, goes with the block: the
    block is ours to remove wholesale here, unlike in
    :func:`point_at_gateway` where the user is keeping the panel on the
    gateway and their keys must survive.
    """
    path = Path(path)
    result: dict[str, Any] = {
        "action": "reset_native",
        "path": str(path),
        "ok": False,
        "status": "refused",
        "reason": None,
        "message": "",
        "backup_path": None,
        "keys_removed": [],
        "permissions": "unknown",
        "paste_block": None,
        "restart_required": True,
    }
    if not path.is_file():
        result.update(
            ok=True,
            status="unchanged",
            message=f"{path} does not exist; nothing to reset.",
        )
        return result
    try:
        settings, original_text = _load_settings(path)
        present = [k for k in MANAGED_SETTINGS_KEYS if k in settings]
        if not present:
            result.update(
                ok=True,
                status="unchanged",
                permissions=_probe_permissions(path),
                message=(
                    "This settings file has no Claude Code routing keys; "
                    "the panel is already on stock behaviour."
                ),
            )
            return result
        new_settings = {k: v for k, v in settings.items() if k not in MANAGED_SETTINGS_KEYS}
        backup, perms = _write_settings(
            path, new_settings, original_text=original_text, existed=True,
        )
        result.update(
            ok=True,
            status="written",
            backup_path=backup,
            keys_removed=present,
            permissions=perms,
            message=(
                "Panel reset to stock Claude Code. Restart VS Code (fully "
                "quit and reopen); you may be asked to log in again."
            ),
        )
        return result
    except SettingsRefused as exc:
        result["reason"] = exc.reason
        result["message"] = (
            f"{exc.message} To reset by hand, delete these two keys: "
            f"`{ENV_BLOCK_KEY}` and `{LOGIN_PROMPT_KEY}`."
        )
        return result


def reset_native_if_vco_gateway(
    path: Path,
    *,
    ports: Optional[Sequence[int]] = None,
) -> dict:
    """Reset ONLY a panel pointed at a VCO gateway; leave anything else alone.

    This is the uninstall-time entry point. Uninstalling the orchestrator
    while VS Code still points at a gateway that is about to stop existing
    strands the panel — every request fails with a connection error and the
    user has no obvious way back. But a user who pointed their panel at
    somebody else's gateway, or at a vendor endpoint directly, made a
    decision VCO does not get to reverse. Hence the guard, and hence the
    ``left_alone`` status carrying the URL it declined to touch.
    """
    path = Path(path)
    probe = inspect_target(path, ports=ports)
    if not probe["exists"]:
        return {
            "action": "reset_native_if_vco_gateway",
            "path": str(path),
            "ok": True,
            "status": "unchanged",
            "message": "no settings file",
            "base_url": None,
        }
    if probe["parseable"] is False:
        return {
            "action": "reset_native_if_vco_gateway",
            "path": str(path),
            "ok": False,
            "status": "refused",
            "reason": probe["refusal_reason"],
            "message": (
                f"{probe['message']} To reset by hand, delete these two keys: "
                f"`{ENV_BLOCK_KEY}` and `{LOGIN_PROMPT_KEY}`."
            ),
            "base_url": None,
        }
    if not probe["points_at_vco_gateway"]:
        return {
            "action": "reset_native_if_vco_gateway",
            "path": str(path),
            "ok": True,
            "status": "left_alone",
            "message": (
                "ANTHROPIC_BASE_URL is not a VCO gateway on this machine; "
                "left exactly as it is."
            ),
            "base_url": probe["base_url"],
        }
    out = reset_native(path)
    out["action"] = "reset_native_if_vco_gateway"
    out["base_url"] = probe["base_url"]
    return out


# ---------------------------------------------------------------------------
# The mode switch — see "The two-state mode switch" in the module docstring.
# ---------------------------------------------------------------------------


def stash_path() -> Path:
    """Where the ``remote-control`` leg keeps the choices it takes out."""
    from vco_lib.paths import vct_root_dir

    return vct_root_dir() / STASH_SUBDIR / STASH_BASENAME


def is_gateway_only_model(value: Any, table: Optional[Any]) -> bool:
    """Pure: does ``value`` name a model only the gateway can resolve?

    True for a ``claude-gw/<id>`` name, and for a bare id the context table
    attributes to a vendor other than :data:`FIRST_PARTY_VENDOR`. Everything
    else — a real Claude id, an id the table does not know, a non-string —
    is False, because the stock client MAY resolve it and dropping it would
    be a guess. The ``[1m]`` suffix is ignored for the lookup, exactly as
    :func:`decorate_1m` ignores it. ``table`` may be any object with
    ``lookup(model_id) -> row-with-.vendor-or-None`` (the real
    ``ContextTable`` does; tests pass a stub) or ``None``.
    """
    if not isinstance(value, str):
        return False
    base = value.strip()
    if not base:
        return False
    if base.endswith(CONTEXT_1M_SUFFIX):
        base = base[: -len(CONTEXT_1M_SUFFIX)]
    if base.startswith(GATEWAY_ID_PREFIX):
        return True
    lookup = getattr(table, "lookup", None)
    if lookup is None:
        return False
    try:
        row = lookup(base)
    except Exception:  # noqa: BLE001 — a broken table classifies nothing
        return False
    vendor = getattr(row, "vendor", "") if row is not None else ""
    return bool(vendor) and vendor != FIRST_PARTY_VENDOR


def _read_stash(path: Path) -> tuple[Optional[dict], Optional[str]]:
    """``(document, problem)``. A missing stash is ``(None, None)``.

    A stash that exists but cannot be used is reported, not raised: the
    ``multimodel`` leg still points the panel (that is what the click asked
    for) and says the restore was skipped and why.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, f"stash {path} could not be read: {exc}"
    try:
        doc = json.loads(text)
    except ValueError as exc:
        return None, f"stash {path} is not valid JSON: {exc}"
    if not isinstance(doc, dict):
        return None, f"stash {path} is not a JSON object"
    if doc.get("schema_version") != _STASH_SCHEMA_VERSION:
        return None, (
            f"stash {path} has schema_version {doc.get('schema_version')!r}; "
            f"this VCO reads {_STASH_SCHEMA_VERSION}"
        )
    values = doc.get("values")
    if not isinstance(values, dict):
        return None, f"stash {path} has no 'values' object"
    return doc, None


def _write_owner_only_json(
    path: Path, doc: Mapping[str, Any], *, label: str, reason: str,
) -> None:
    """Write one of this module's own state files, restricted to the owner.

    Two callers (the mode stash and the pin-migration ledger) and one rule:
    everything this module writes is owner-only, and a file that could not be
    locked down is REMOVED rather than left behind — the same contract
    :func:`_write_settings` applies to the settings file itself.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(doc, indent=2) + "\n", mode=0o600)
    try:
        restrict_to_owner(path)
    except PermissionHardeningError as exc:
        try:
            path.unlink()
        except OSError:
            pass
        raise SettingsRefused(
            reason,
            f"the {label} {path} could not be restricted to your user "
            f"account ({exc}). Nothing was changed.",
        ) from exc


def _write_stash(path: Path, doc: Mapping[str, Any]) -> None:
    """Write the stash owner-only. Loud when it cannot be locked down.

    The stash never holds the token, so a permission failure here is not a
    credential exposure — but it IS a file that names the user's model
    choices, and the module's contract is "restricted to the owner" for
    everything it writes.
    """
    _write_owner_only_json(
        path, doc, label="mode stash", reason="stash_not_lockable",
    )


def _clear_stash(path: Path) -> bool:
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


def _same_file(a: Path, b: Path) -> bool:
    """Path equality that survives symlinks and ``~`` spellings; never raises."""
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return str(a) == str(b)


def is_prototype_endpoint(
    base_url: Optional[str],
    *,
    ports: Optional[Sequence[int]] = None,
) -> bool:
    """Pure: a loopback endpoint on this machine that is NOT a VCO gateway.

    The 2026-09-08 shape exactly: the panel pointed at ``127.0.0.1:8787``, a
    prototype gateway that predates the product one, while the VCO gateway
    had never been started. That reads as ``unmanaged`` — correct, VCO does
    not own it — but it is the ONE ``unmanaged`` case with an obvious
    migration (click Multimodel), so it is named rather than lumped in with
    "some endpoint the user chose".
    """
    if not base_url:
        return False
    if is_vco_gateway_base_url(base_url, ports=ports):
        return False
    try:
        parts = urlsplit(base_url.strip())
    except ValueError:
        return False
    return is_loopback_host(parts.hostname or "")


def panel_mode(
    path: Path,
    *,
    ports: Optional[Sequence[int]] = None,
    stash: Optional[Path] = None,
) -> dict:
    """Which state of the switch a settings file is in. Reads only.

    * ``multimodel`` — ``ANTHROPIC_BASE_URL`` is a VCO gateway on this
      machine.
    * ``remote-control`` — no ``ANTHROPIC_BASE_URL`` at all (stock client;
      a missing file counts, it IS stock).
    * ``unmanaged`` — a base URL that is not ours. The switch never touches
      this state; the user set it, and only the user unsets it.
    * ``unparseable`` — not valid JSON or JSONC, or unreadable; nothing is guessed.

    Three fields beyond the mode, each one a thing the GUI decided WRONGLY
    before it existed (2026-09-08 incident report):

    * ``gateway`` — :func:`probe_gateway` on the RESOLVED gateway port: is
      there a VCO gateway on this machine? The switch used to refuse the
      Multimodel leg with "start the gateway once" and leave the user to
      work out how; the GUI now starts it, and needs to know which of the
      three states it is in before offering that.
    * ``endpoint`` — the same probe against the port THIS PANEL talks to,
      or ``None`` when that is not a loopback port (no endpoint, or a
      remote one). Review R2-3: these are different questions, and reading
      one as the other produced a "gateway stopped" label with a Start
      button that then errored "already running" — the dead thing was the
      panel's prototype endpoint, not the gateway.
    * ``prototype_endpoint`` — see :func:`is_prototype_endpoint`.
    * ``default_model_is_vendor`` — the file's ``ANTHROPIC_MODEL`` names a
      model VCO would refuse to write there. Reported, never auto-removed:
      :func:`clear_default_model` is the user's one-click way out.
    """
    path = Path(path)
    stash = Path(stash) if stash is not None else stash_path()
    probe = inspect_target(path, ports=ports)
    resolved = tuple(ports) if ports else resolve_gateway_ports()
    gateway_port = resolved[0] if resolved else None
    endpoint_port = panel_endpoint_port(probe["base_url"])
    # One probe per distinct port: the two fields ask about the same process
    # whenever the panel already points at the resolved gateway, and this
    # runs on every status refresh.
    gateway_state = (
        probe_gateway(ports=(gateway_port,)) if gateway_port else GATEWAY_UNREACHABLE
    )
    out: dict[str, Any] = {
        "mode": MODE_REMOTE_CONTROL,
        "path": str(path),
        "detail": "",
        "base_url": probe["base_url"],
        "model": probe["model"],
        "slot_overrides": list(probe["slot_overrides"]),
        "stash_present": stash.is_file(),
        "stash_path": str(stash),
        "gateway": gateway_state,
        "endpoint": (
            None
            if endpoint_port is None
            else (
                gateway_state
                if endpoint_port == gateway_port
                else probe_gateway(ports=(endpoint_port,))
            )
        ),
        "prototype_endpoint": is_prototype_endpoint(probe["base_url"], ports=ports),
        "default_model_is_vendor": bool(
            probe["model"] and not is_first_party_model_id(probe["model"])
        ),
    }
    if not probe["exists"]:
        out["detail"] = "No settings file; the panel is on stock Claude Code."
        return out
    if probe["parseable"] is False:
        out["mode"] = MODE_UNPARSEABLE
        out["detail"] = probe["message"] or "settings.json could not be parsed."
        return out
    if probe["points_at_vco_gateway"]:
        out["mode"] = MODE_MULTIMODEL
        out["detail"] = (
            f"Panel points at the model gateway ({probe['base_url']}); "
            "GLM and Claude share one picker. Remote Control is unavailable."
        )
        return out
    if probe["base_url"] is None:
        out["detail"] = (
            "Stock Claude Code; Remote Control works. Gateway models are "
            "not in the panel."
        )
        if out["stash_present"]:
            out["detail"] += " Model choices from Multimodel mode are stashed."
        return out
    out["mode"] = MODE_UNMANAGED
    if out["prototype_endpoint"]:
        out["detail"] = (
            f"Panel points at a custom LOCAL endpoint ({probe['base_url']}) "
            "that is not the VCO gateway — a prototype gateway, most likely. "
            "Multimodel moves it to the VCO gateway."
        )
    else:
        out["detail"] = (
            f"Panel points at a custom endpoint ({probe['base_url']}); VCO "
            "leaves it alone."
        )
    return out


def _mode_result(action_mode: str, path: Path, stash: Path) -> dict[str, Any]:
    return {
        "action": "set_mode",
        "mode": action_mode,
        "path": str(path),
        "ok": False,
        "status": "refused",
        "reason": None,
        "message": "",
        "backup_path": None,
        "keys_written": [],
        "keys_preserved": [],
        "keys_removed": [],
        "keys_restored": [],
        "values_stashed": [],
        "slot_overrides_preserved": [],
        "values_healed": [],
        "refusal_reason": None,
        "vendor_default_preserved": None,
        "stash_path": str(stash),
        "stash_present": stash.is_file(),
        "permissions": "unknown",
        "paste_block": None,
        "restart_required": True,
    }


def set_mode_remote_control(path: Path, *, stash: Optional[Path] = None) -> dict:
    """The ``remote-control`` leg. See the module docstring for the rules.

    Order of operations is the safety argument: the stash is written FIRST,
    then the settings file. If the settings write is refused (and rolled
    back by :func:`_write_settings`), the previous stash bytes are put back
    — or the new file removed — so the stash and the settings file never
    disagree about what has been taken out.
    """
    path = Path(path)
    stash = Path(stash) if stash is not None else stash_path()
    result = _mode_result(MODE_REMOTE_CONTROL, path, stash)
    if not path.is_file():
        result.update(
            ok=True,
            status="unchanged",
            message=f"{path} does not exist; the panel is already on stock Claude Code.",
        )
        return result
    try:
        settings, original_text = _load_settings(path)
        block = _existing_env_block(settings, path)
        table = _context_table()

        removed_routing = [k for k in ROUTING_KEYS if k in block]
        routing_values = {
            k: block[k]
            for k in removed_routing
            if k not in _STASH_SECRET_KEYS and isinstance(block[k], str)
        }
        stashed_values: dict[str, str] = {}
        for key in (MODEL_KEY, *SLOT_OVERRIDE_KEYS):
            if key in block and is_gateway_only_model(block[key], table):
                stashed_values[key] = block[key]

        new_block = {
            k: v
            for k, v in block.items()
            if k not in removed_routing and k not in stashed_values
        }
        # R41 on the values that stay: a plain 1M Claude id in a slot reads
        # as 200K to the stock client too, and the fix is the client's own
        # suffix. Same model, right window — nothing else is touched.
        healed: list[str] = []
        for key in (MODEL_KEY, *SLOT_OVERRIDE_KEYS):
            if key in new_block:
                decorated = decorate_1m(new_block[key], table)
                if decorated != new_block[key]:
                    new_block[key] = decorated
                    healed.append(key)

        login_removed = LOGIN_PROMPT_KEY in settings
        new_settings = {k: v for k, v in settings.items() if k != LOGIN_PROMPT_KEY}
        if ENV_BLOCK_KEY in settings:
            if new_block or not block:
                # Either keys remain, or the block was empty before we got
                # here — keep the shape the user had.
                new_settings[ENV_BLOCK_KEY] = new_block
            else:
                # We emptied it; an empty husk is not a setting.
                del new_settings[ENV_BLOCK_KEY]

        keys_removed = removed_routing + ([LOGIN_PROMPT_KEY] if login_removed else [])
        result["keys_removed"] = keys_removed
        result["values_stashed"] = sorted(stashed_values)
        result["values_healed"] = healed
        result["slot_overrides_preserved"] = sorted(
            k for k in SLOT_OVERRIDE_KEYS if k in new_block
        )
        result["keys_preserved"] = sorted(new_block)

        if new_settings == settings:
            result.update(
                ok=True,
                status="unchanged",
                permissions=_probe_permissions(path),
                message=(
                    "Already on stock Claude Code; nothing to change. "
                    "Restart VS Code if the panel has not picked it up."
                ),
            )
            return result

        # Stash first (see docstring). Only when something is actually
        # being taken out: a run whose only change is the [1m] decoration
        # must not overwrite a stash an earlier run made.
        previous_stash: Optional[bytes] = None
        wrote_stash = False
        if removed_routing or stashed_values or login_removed:
            try:
                previous_stash = stash.read_bytes()
            except OSError:
                previous_stash = None
            # Review R1 finding 6: a second remote-control pass (already on
            # stock, but a slot names a gateway-only id typed by hand) must
            # ADD to the stash the first pass made for this same settings
            # file, never replace it — otherwise the first pass's model/slot
            # choices are gone before the multimodel leg can restore them.
            # Newer values win per key (the user's latest expressed choice).
            merged_values = dict(stashed_values)
            merged_routing = list(removed_routing)
            merged_login = login_removed
            prior_doc, _prior_err = _read_stash(stash)
            prior_path = prior_doc.get("settings_path") if prior_doc else None
            if (
                prior_doc is not None
                and isinstance(prior_path, str)
                and _same_file(Path(prior_path), path)
            ):
                prior_values = prior_doc.get("values")
                if isinstance(prior_values, dict):
                    merged_values = {**prior_values, **stashed_values}
                for k in prior_doc.get("routing_keys") or ():
                    if isinstance(k, str) and k not in merged_routing:
                        merged_routing.append(k)
                merged_login = merged_login or bool(prior_doc.get("login_prompt_removed"))
            _write_stash(
                stash,
                {
                    "schema_version": _STASH_SCHEMA_VERSION,
                    "stashed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "settings_path": str(path),
                    "routing_keys": merged_routing,
                    # Informational only (`mode --get` / support bundles): the
                    # multimodel leg takes its base URL from the caller, and
                    # the token is NEVER here (see _STASH_SECRET_KEYS).
                    "routing_values": routing_values,
                    "login_prompt_removed": merged_login,
                    "values": merged_values,
                },
            )
            wrote_stash = True
        try:
            backup, perms = _write_settings(
                path, new_settings, original_text=original_text, existed=True,
            )
        except SettingsRefused:
            if wrote_stash:
                if previous_stash is None:
                    _clear_stash(stash)
                else:
                    atomic_write_text(
                        stash, previous_stash.decode("utf-8", "replace"), mode=0o600,
                    )
            raise
        result["stash_present"] = stash.is_file()
        stashed_note = (
            " Gateway-only model choices stashed for Multimodel mode: "
            + ", ".join(sorted(stashed_values))
            + "."
            if stashed_values
            else ""
        )
        healed_note = (
            " Same models, right context window: [1m] hint added to "
            + ", ".join(healed)
            + "."
            if healed
            else ""
        )
        result.update(
            ok=True,
            status="written",
            backup_path=backup,
            permissions=perms,
            message=(
                "Panel set to stock Claude Code; Remote Control can start. "
                "Restart VS Code (fully quit and reopen); you may be asked to "
                "log in again." + stashed_note + healed_note
            ),
        )
        return result
    except SettingsRefused as exc:
        result["reason"] = exc.reason
        result["message"] = (
            f"{exc.message} To switch by hand, delete these two keys: "
            f"`{ENV_BLOCK_KEY}` and `{LOGIN_PROMPT_KEY}`."
        )
        return result


def set_mode_multimodel(
    path: Path,
    *,
    base_url: str,
    token: str,
    stash: Optional[Path] = None,
) -> dict:
    """The ``multimodel`` leg: point, with the stash put back, then clear it.

    The stash is honoured only when it was made for THIS settings file. Two
    editors (VS Code and Cursor, say) share one stash path, and restoring
    one editor's choices into the other's file would be a substitution the
    user never made; in that case this is a plain point and the stash is
    left for the file it belongs to.
    """
    path = Path(path)
    stash = Path(stash) if stash is not None else stash_path()
    doc, problem = _read_stash(stash)
    restore: dict[str, str] = {}
    skipped_reason: Optional[str] = problem
    if doc is not None:
        origin = Path(str(doc.get("settings_path") or ""))
        if origin.name and _same_file(origin, path):
            restore = {
                k: v for k, v in doc["values"].items() if isinstance(v, str)
            }
        else:
            skipped_reason = (
                f"stash was made for {origin} and this is {path}; left alone"
            )

    result = point_at_gateway(
        path, base_url=base_url, token=token, restore_env=restore,
    )
    result["action"] = "set_mode"
    result["mode"] = MODE_MULTIMODEL
    result["stash_path"] = str(stash)
    result["values_stashed"] = []
    result["stash_skipped_reason"] = skipped_reason
    if result["ok"] and doc is not None and not skipped_reason:
        _clear_stash(stash)
        if result["keys_restored"]:
            result["message"] += (
                " Restored from your last Multimodel session: "
                + ", ".join(result["keys_restored"])
                + "."
            )
    result["stash_present"] = stash.is_file()
    return result


def set_mode(
    path: Path,
    mode: str,
    *,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    stash: Optional[Path] = None,
) -> dict:
    """Dispatch on ``mode``; the CLI's and the launcher's single entry point.

    ``base_url`` and ``token`` are required for ``multimodel`` and ignored
    for ``remote-control``. An unknown mode is a caller bug and raises.
    """
    if mode == MODE_REMOTE_CONTROL:
        return set_mode_remote_control(path, stash=stash)
    if mode == MODE_MULTIMODEL:
        if not base_url or not token:
            raise ValueError("multimodel needs base_url and token")
        return set_mode_multimodel(
            path, base_url=base_url, token=token, stash=stash,
        )
    raise ValueError(f"unknown mode {mode!r}; expected one of {MODES}")


# ---------------------------------------------------------------------------
# CLI — the Rust launcher's entry point. stdout is a machine contract.
# ---------------------------------------------------------------------------


def _emit(payload: Any) -> None:
    """JSON to stdout, nothing else. Human notes go to stderr."""
    json.dump(payload, sys.stdout)
    sys.stdout.write("\n")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m vco_lib.vscode_settings",
        description=(
            "Read and edit VS Code's global settings.json for the Claude Code "
            "panel's gateway routing. Writes exactly two keys; refuses rather "
            "than rewriting a file it cannot parse."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("detect", help="list existing VS Code-family settings files")

    p_inspect = sub.add_parser("inspect", help="describe one settings file")
    p_inspect.add_argument("--path", required=True)

    p_dogfood = sub.add_parser(
        "dogfood",
        help=(
            "send one real request through the gateway AND to "
            "api.anthropic.com and compare the answers. Exits 0 when they "
            "match (or when the comparison could not run), 1 when they do "
            "not."
        ),
    )
    p_dogfood.add_argument("--port", type=int, default=None)
    p_dogfood.add_argument(
        "--paid",
        action="store_true",
        help=(
            "also run a one-prompt completion through the gateway with the "
            "Claude Code CLI (costs money; needs `claude` on PATH)"
        ),
    )

    p_point = sub.add_parser(
        "point",
        help=(
            "point the panel at the gateway. Exits NON-ZERO when a "
            "--model was declined, even though the routing keys were "
            "written — a caller that asked for a Default and got none must "
            "not read exit 0 as success. (`mode --set multimodel` differs "
            "deliberately: the switch itself succeeded, so it exits 0 and "
            "reports the declined Default in `refusal_reason`.)"
        ),
    )
    p_point.add_argument("--path", required=True)
    p_point.add_argument(
        "--skip-dogfood",
        action="store_true",
        help=(
            "do not compare the running gateway against api.anthropic.com "
            "before writing. The comparison is the only thing standing "
            "between a broken gateway and a panel pointed at it, so this is "
            "for offline machines and tests, not for speed."
        ),
    )
    p_point.add_argument(
        "--base-url",
        default=None,
        help="default: http://127.0.0.1:<resolved gateway port>",
    )
    p_point.add_argument(
        "--model",
        default=None,
        help=(
            "value for ANTHROPIC_MODEL. Must be a first-party (Claude) id — "
            "a vendor id is refused, because the Default is what a restarted "
            "panel falls back to. Omit to leave the user's current choice "
            "untouched (the default)."
        ),
    )
    p_point.add_argument(
        "--remove-slot-overrides",
        action="store_true",
        help=(
            "also delete tier/subagent overrides already in the file. VCO "
            "never writes them; this only removes ones already there."
        ),
    )

    p_clear = sub.add_parser(
        "clear-default",
        help="remove ANTHROPIC_MODEL (the restart fallback) and nothing else",
    )
    p_clear.add_argument("--path", required=True)

    sub.add_parser(
        "migrate-default-pin",
        help=(
            "ONCE per machine: remove the pre-2026-09-17 ANTHROPIC_MODEL pin "
            "from every detected panel, so the model you pick in Claude "
            "Code's GUI governs again. A vendor id is never touched (VCO did "
            "not write it); a pin set after this ran is yours and is left "
            "alone. Idempotent: a second run reports and changes nothing."
        ),
    )

    p_reset = sub.add_parser("reset", help="remove both managed keys")
    p_reset.add_argument("--path", required=True)

    p_reset_if = sub.add_parser(
        "reset-if-gateway",
        help="reset only when the panel points at a VCO gateway",
    )
    p_reset_if.add_argument("--path", required=True)

    p_mode = sub.add_parser(
        "mode",
        help=(
            "the Multimodel <-> Remote Control switch: --get or --set. "
            "--set exits 0 whenever the switch was applied, INCLUDING when a "
            "stashed vendor Default was declined (see `refusal_reason` in the "
            "payload); only a refusal that changed nothing exits non-zero. "
            "`point` is stricter — see its help."
        ),
    )
    p_mode.add_argument("--path", required=True)
    which = p_mode.add_mutually_exclusive_group(required=True)
    which.add_argument("--get", action="store_true", help="report the current mode")
    which.add_argument(
        "--set",
        choices=MODES,
        default=None,
        help="apply a mode (idempotent; VS Code must be restarted afterwards)",
    )
    p_mode.add_argument(
        "--base-url",
        default=None,
        help="multimodel only; default: http://127.0.0.1:<resolved gateway port>",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "detect":
        _emit({"targets": [t.as_dict() for t in detect_targets()]})
        return 0
    if args.command == "inspect":
        _emit(inspect_target(Path(args.path), ports=resolve_gateway_ports()))
        return 0
    if args.command == "clear-default":
        result = clear_default_model(Path(args.path))
        _emit(result)
        return 0 if result["ok"] else 1
    if args.command == "migrate-default-pin":
        result = migrate_default_pins()
        _emit(result)
        return 0 if result["ok"] else 1
    if args.command == "reset":
        result = reset_native(Path(args.path))
        _emit(result)
        return 0 if result["ok"] else 1
    if args.command == "reset-if-gateway":
        result = reset_native_if_vco_gateway(
            Path(args.path), ports=resolve_gateway_ports(),
        )
        _emit(result)
        return 0 if result["ok"] else 1
    if args.command == "mode":
        if args.get:
            _emit(panel_mode(Path(args.path), ports=resolve_gateway_ports()))
            return 0
        if args.set == MODE_REMOTE_CONTROL:
            result = set_mode(Path(args.path), MODE_REMOTE_CONTROL)
            _emit(result)
            return 0 if result["ok"] else 1
        ports = resolve_gateway_ports()
        base_url = args.base_url or f"http://127.0.0.1:{ports[0]}"
        try:
            token = resolve_host_token()
        except SettingsRefused as exc:
            _emit(
                {
                    "action": "set_mode",
                    "mode": MODE_MULTIMODEL,
                    "path": args.path,
                    "ok": False,
                    "status": "refused",
                    "reason": exc.reason,
                    "message": exc.message,
                }
            )
            return 1
        result = set_mode(
            Path(args.path), MODE_MULTIMODEL, base_url=base_url, token=token,
        )
        _emit(result)
        return 0 if result["ok"] else 1
    if args.command == "dogfood":
        ports = (args.port,) if args.port else resolve_gateway_ports()
        try:
            token = resolve_host_token()
        except SettingsRefused as exc:
            _emit(
                {
                    "action": "dogfood_gateway",
                    "ok": False,
                    "status": "refused",
                    "reason": exc.reason,
                    "message": exc.message,
                    # The GUI reads `cases`; a refusal envelope without it
                    # made the card's own renderer throw, inside a `$derived`.
                    "cases": [],
                }
            )
            return 1
        verdict = dogfood_gateway(
            ports[0], token, cost_free_only=not args.paid,
        )
        _emit(verdict)
        # `skipped` exits 0: the proof could not RUN (no login, no network),
        # which is not evidence against the gateway.
        return 1 if verdict["status"] == "refused" else 0

    # point
    ports = resolve_gateway_ports()
    base_url = args.base_url or f"http://127.0.0.1:{ports[0]}"
    try:
        token = resolve_host_token()
    except SettingsRefused as exc:
        _emit(
            {
                "action": "point_at_gateway",
                "path": args.path,
                "ok": False,
                "status": "refused",
                "reason": exc.reason,
                "message": exc.message,
            }
        )
        return 1
    # Prove it before pointing at it. Only when something IS answering:
    # pointing at a gateway that has not been started yet is a legitimate
    # action, and there is nothing to compare then.
    if not getattr(args, "skip_dogfood", False) and probe_gateway(
        ports=(ports[0],),
    ) == GATEWAY_RUNNING:
        verdict = dogfood_gateway(ports[0], token)
        if verdict["status"] == "refused":
            _emit(
                {
                    "action": "point_at_gateway",
                    "path": args.path,
                    "ok": False,
                    "status": "refused",
                    "reason": verdict["reason"],
                    "message": verdict["message"],
                    "dogfood": verdict,
                }
            )
            return 1

    result = point_at_gateway(
        Path(args.path),
        base_url=base_url,
        token=token,
        model=args.model or None,
        remove_slot_overrides=bool(args.remove_slot_overrides),
    )
    _emit(result)
    # A declined `--model` exits non-zero even though the routing keys were
    # written: a script that asked for a Default and got none must not read
    # exit 0 as "you have it". The reason travels in the payload.
    return 0 if (result["ok"] and not result.get("refusal_reason")) else 1


if __name__ == "__main__":  # pragma: no cover - process entry point
    raise SystemExit(main())


__all__ = [
    "CONTEXT_1M_SUFFIX",
    "DOGFOOD_ANTHROPIC_VERSION",
    "DOGFOOD_CALL_TIMEOUT_S",
    "DOGFOOD_NATIVE_HOST",
    "DOGFOOD_TOTAL_BUDGET_S",
    "DEFAULT_GATEWAY_MODEL",
    "DEFAULT_GATEWAY_PORT",
    "GATEWAY_PROBE_TIMEOUT",
    "GATEWAY_RUNNING",
    "GATEWAY_SERVICE_NAME",
    "GATEWAY_STATES",
    "GATEWAY_STOPPED",
    "GATEWAY_UNREACHABLE",
    "ENV_BLOCK_KEY",
    "ENV_TARGET_OVERRIDE",
    "ENV_TOKEN",
    "FIRST_PARTY_ID_PREFIX",
    "FIRST_PARTY_VENDOR",
    "GATEWAY_ID_PREFIX",
    "LAST_PORT_BASENAME",
    "LOGIN_PROMPT_KEY",
    "MANAGED_SETTINGS_KEYS",
    "MODEL_KEY",
    "MODES",
    "MODE_MULTIMODEL",
    "MODE_REMOTE_CONTROL",
    "MODE_UNMANAGED",
    "MODE_UNPARSEABLE",
    "PORT_BASENAME",
    "PIN_MIGRATION_BASENAME",
    "PORT_ENV",
    "ROUTING_KEYS",
    "SLOT_OVERRIDE_KEYS",
    "STASH_BASENAME",
    "STASH_SUBDIR",
    "SettingsRefused",
    "Target",
    "VARIANTS",
    "candidate_paths",
    "clear_default_model",
    "decorate_1m",
    "describe_json_failure",
    "detect_targets",
    "inspect_target",
    "is_first_party_model_id",
    "is_gateway_only_model",
    "is_loopback_host",
    "is_prototype_endpoint",
    "migrate_default_pin",
    "migrate_default_pins",
    "is_vco_gateway_base_url",
    "last_port_path",
    "main",
    "panel_endpoint_port",
    "panel_mode",
    "pin_migration_ledger_path",
    "port_file_path",
    "paste_block",
    "point_at_gateway",
    "dogfood_gateway",
    "probe_gateway",
    "reset_native",
    "reset_native_if_vco_gateway",
    "resolve_gateway_ports",
    "resolve_host_token",
    "set_mode",
    "set_mode_multimodel",
    "set_mode_remote_control",
    "sniff_indent",
    "sniff_newline",
    "stash_path",
]
