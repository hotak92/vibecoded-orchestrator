# Roadmap — v0.2.110 (next full release)

**Status:** planning document, updated 2026-12-02. Nothing below is shipped until it appears in
[CHANGELOG.md](../CHANGELOG.md). Items move from here to the changelog when they land; an item dropped from the cycle is
removed from this file in the same change that drops it, with the reason in the commit message.

The last release is **v0.2.109** (2026-11-27). If you are working on VCO itself, work in a **separate clone** of this
repository on an up-to-date `main` — never in the copy your own VCO install runs from (an update rewrites that tree).

## In progress

- **Models.** The shipped Qwen implementer agents pin `qwen4-max-preview`, which the vendor retired on 2026-11-25: they
  move to `qwen4-max`, and the gateway refuses the preview id by name with a suggestion. `glm-5.4` (1M context, 128K
  output, image input) becomes a verified z.ai model with its own context row, and the GLM implementer / reviewer /
  planner agents move to it; the flash agents stay on `glm-5.3-flash` (z.ai has no 5.4 flash). The model-selection
  grid in the templates gets the matching rows.

## Planned fixes

### Install and update
- **macOS on Intel — best-effort support.** An x64 build leg on GitHub's Intel macOS runner, an architecture-aware
  binary pick in the start scripts (`uname -m`), platform markers for dependencies with no macOS x86_64 wheel, npm/pnpm
  picked by the lockfile that exists, documented Podman version, and an install test on a real Intel Mac.
- **Installer findings from a fresh macOS install:** the KG search tier hides every result when all scores fall under
  a fixed threshold (per-model thresholds, and say how many were hidden); the auto-start agent fails for an install
  inside `~/Documents` (macOS privacy) — warn before installing there; a third-party Homebrew tap is added without
  asking; the service registry is written before the hub is up, so the first run logs failures a second run fixes; a
  misleading "cargo or rustc not on PATH" when only the `cargo tauri` subcommand is missing; the Weaviate image mirror
  shows as "unverified" (pin by digest); the doctor flags the code-embedding service when it is not in the stack; the
  install rewrites a tracked `CLAUDE.md` and leaves an untracked local build folder.
- **Updating a zip install — RESOLVED (v0.2.110).** A release-zip install is no longer a dead end: `install.py`
  converts the extracted tree into a git checkout of the public upstream at the release tag (`.git`, `origin` +
  a main-only `vco_upstream` remote), after which the ordinary launcher git update path applies. A `git clone`
  install is a no-op, and an un-fetchable tag or a tree that is not the tag falls back to a local snapshot. The
  website may now describe zip installs as updatable through the launcher.
- **The launcher's embedded browser (WebView2) wrote ~184 GB in one day on one Windows machine.** Find what it writes
  (cache, profile churn, logs, IndexedDB), cap it, and make its profile folder follow `VCT_STATE_DIR`.

### Windows
- **"A hook didn't answer in time"**, up to four times in a row on a machine with little free memory. Measured: a cold
  PowerShell start is ~180 ms and several hooks take 0.5–1 s, against 2–3 s timeouts; and one shell command that
  matches several `if` rules of the same hook starts several PowerShells at once. Fix: longer timeouts (shipped
  timeouts are long by design), one process per hook per command, and a log line naming the hook that timed out.
- **Permission prompts in "bypass permissions" mode after installing VCO** (also seen on macOS). VCO ships no `ask`
  rules or hooks that answer "ask"; the suspects are Claude Code's own safeguards that still prompt in bypass mode, in
  particular PowerShell commands it "could not fully check" against the deny rules VCO adds. Needs the exact prompt
  texts to confirm.

### Secrets and keychain
- On Linux, the GNOME keyring daemon crashed during an update's restarts and came back **locked**, so every vendor key
  failed to resolve. The error message says "unlock the login keychain or open the launcher", but an open launcher does
  not unlock it. Make that true: when the keychain is locked, the launcher offers an **Unlock keychain** button that
  shows the system password prompt. Also find which VCO process dropped its keychain session mid-request, and let
  restarts finish keychain requests before stopping anything.

### Context injection quality
- Code hits from a secondary indexed folder (an old source mirror) outrank the project's own code and are triggered by
  shell words and flags (`sort`, `-n`): weight the project repo above extra folders and never query on shell builtins
  or flags. Name-only matches on generic helpers with long caller lists add noise.
- The most valuable injection is currently missed: a knowledge note or commit **from the same day** that contradicts
  what the AI is about to claim. Boost recent nodes.
- The "N code files edited this turn" reminder also lists files that were only read.

### Agents and lanes
- Gateway implementer lanes cannot work on code that lives in **nested repositories or submodules** when the project
  root itself has no commits: the worktree is made of the empty root, and a lane reservation refuses a repo that is
  not an enabled code folder. Fix: detect nested repos and submodules and offer to add them as code folders; ship a
  `glm-inplace` agent (like the existing Kimi and Qwen in-place agents); document the code-folder step.
- A subagent worktree was created **inside** another lane's worktree when the coordinator's working directory was in
  it, so the new branch started from that lane's unfinished work. Always base lane worktrees on the main checkout.
- An `Agent` call without `subagent_type` silently runs the general-purpose agent: add a guard or a clear doc line.
- The KG reviewer left files uncommitted; the KG duplicate scan reported PARTIAL twice.
- The wait-guard blocks `bash -n script.sh` (a syntax check that runs nothing) and `timeout N bash -c 'until …'`
  (bounded by the timeout). Block only commands that actually run an unbounded wait.
- Qwen implementer lanes sometimes cut a tool call at an XML-like token, or print the tool call as text and report
  "done" with nothing changed. Investigate whether the gateway can detect a tool call printed as text.

### Privacy and documentation
- **Telemetry retention: 30 days**, as the privacy policy promises — a scheduled job deletes older events; the
  migration comment that says "keep all events" is corrected, and the live schema is reconciled with the migrations.
- **An in-product privacy notice** saying which prompts leave the machine and go to which AI vendor (and in which
  country), depending on the models the user enables.
- The `soc2_compliance` permission name in the license validator must not read as a certification.
- README: the hook count contradicts itself (the truth: 51 hook scripts, each with a `.sh` and a `.ps1`, 46 registered
  in `settings.json`, the rest through the async dispatcher or unwired) and the "Tiers" section still describes a Pro
  tier — VCO is fully free. RL wording: the reranker is used only once it proves better than plain search.

## Open decisions (owner)

- **Lifting the `weaviate-client <4.25` cap** (4.25 refuses Weaviate older than 1.32): only once every supported update
  path moves Weaviate to the shipped version before anything uses the new client.
- **torch update** in the RL reranker image (Dependabot).
- A one-time `VACUUM` of a very large launcher database (needs about as much free disk as the file's size).
