# VibeCoded Orchestrator

This file is auto-materialized by `install.py` from
`templates/ORCHESTRATOR-CLAUDE.md.template` at first-install + every
`--update` (--update regenerates the block between the AUTO markers and
preserves user edits outside them).

**First-time user**: run `bash first-install.sh` (Linux/macOS) or
`first-install.bat` (Windows). The installer will:

1. Render this file with values appropriate for your machine
2. Set up `.claude/` directory + hooks
3. Configure MCP servers
4. Start container services (Weaviate, the llama.cpp local model server)

Until you run first-install, this file just points you here.

For maintainers / contributors: edit the TEMPLATE
(`templates/ORCHESTRATOR-CLAUDE.md.template`), not this file.
