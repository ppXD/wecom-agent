# DeepSeek Harness (`dsh`) Integration

Drop-in configuration for [`deepseek-ai/deepseek-harness`](https://github.com/deepseek-ai/deepseek-harness) (`@deepseek-ai/dsh-mcp-client` + `@deepseek-ai/dsh-skill-filesystem`).

## Quick Setup (Recommended)

```bash
wecom-agent setup --client deepseek_harness
```

This automatically:
1. Appends the `@deepseek-ai/dsh-mcp-client` plugin entry to `~/.dsh/profiles/web/cordis.patch.yml` (respecting `$DSH_HOME`).
2. Installs `SKILL.md` into `~/.dsh/skills/wecom-agent/SKILL.md`.

## Manual / Ad-Hoc Patch Usage

You can pass this patch file directly to any `dsh` profile without touching `~/.dsh`:

```bash
dsh --profile web --patch ./harnesses/deepseek-harness/profiles/web/cordis.patch.yml
```

Verify the composed plugin tree:

```bash
dsh --profile web --dump-config
```

Discovered MCP tools are exposed in DeepSeek Harness as `mcp__wecom_agent__<tool_name>` (e.g. `mcp__wecom_agent__wecom_list_sessions`, `mcp__wecom_agent__wecom_extract_media`, `mcp__wecom_agent__wecom_poll_events`).
