# Anvil for Antigravity

Native Antigravity plugin bundling Anvil's MCP server (`anvil-mcp`), 8 workflow skills, 5 subagents, rules (`rules/AGENTS.md`), and cross-platform lifecycle hooks (`hooks.json`).

## Prerequisites

Install the `anvil-state` CLI and MCP server on your `PATH` before enabling this plugin:

```bash
uv tool install anvil-state
```

Verify both `anvil --version` and `anvil-mcp` resolve on `PATH`.

## Install

```bash
agy plugin install ./packaging/antigravity
```

Or via Anvil's installer:

```bash
anvil install antigravity --write
```
