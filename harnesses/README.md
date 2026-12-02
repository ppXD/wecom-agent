# Multi-Harness Integration Packages (14 AI Agents)

Every harness shares the same **48 generic IM actions** via `wecom-agent mcp` (proxying to the single-writer local `wecom-agent daemon` with automatic `0600` Bearer token authentication, or standalone mode via `--standalone`).

## One-Command Auto Setup (Recommended)

```bash
# Install into every detected AI harness on your machine:
wecom-agent setup --all-detected

# Or target specific harnesses:
wecom-agent setup --client cursor --client codex --client claude_code --client vscode_copilot

# Verify health, OS permissions & registration alignment:
wecom-agent doctor
```

## Included Drop-In Harness Packages

| Client ID | Harness | Package Folder | Native Config Format | Skill / Rules |
|---|---|---|---|---|
| `antigravity` | Antigravity | [`antigravity-plugin/`](antigravity-plugin/) | `mcp_config.json` (`mcpServers`) + `plugin.json` | `SKILL.md` |
| `claude_code` | Claude Code | [`claude-code-plugin/`](claude-code-plugin/) | `.mcp.json` (`mcpServers`) + `.claude-plugin/plugin.json` | `SKILL.md` |
| `claude_desktop` | Claude Desktop | [`claude-desktop/`](claude-desktop/) | `claude_desktop_config.json` (`mcpServers`) | — |
| `cursor` | Cursor | [`cursor-plugin/`](cursor-plugin/) | `.cursor/mcp.json` (`mcpServers`) | `.cursor/rules/wecom-agent.mdc` + `SKILL.md` |
| `codex` | Codex CLI | [`codex/`](codex/) | `config.toml` (`[mcp_servers.wecom-agent]`) | `SKILL.md` |
| `gemini_cli` | Gemini CLI | [`gemini-cli/`](gemini-cli/) | `settings.json` (`mcpServers`) | `SKILL.md` |
| `windsurf` | Windsurf | [`windsurf/`](windsurf/) | `mcp_config.json` (`mcpServers`) | `SKILL.md` |
| `cline_vscode` | Cline (VS Code) | [`cline-vscode/`](cline-vscode/) | `cline_mcp_settings.json` (`mcpServers`) | — |
| `opencode` | OpenCode | [`opencode/`](opencode/) | `opencode.json` (`mcp.wecom-agent`) | `SKILL.md` |
| `trae` | Trae | [`trae/`](trae/) | `mcp.json` (`mcpServers`) | — |
| `vscode_copilot` | VS Code / GitHub Copilot | [`vscode-copilot/`](vscode-copilot/) | `.vscode/mcp.json` (`servers`, `type: stdio`) | — |
| `roo_code` | Roo Code (VS Code) | [`roo-code/`](roo-code/) | `mcp_settings.json` (`mcpServers`) | — |
| `zed` | Zed Editor | [`zed/`](zed/) | `settings.json` (`context_servers`) | — |
| `deepseek_harness` | DeepSeek Harness (`dsh`) | [`deepseek-harness/`](deepseek-harness/) | `profiles/web/cordis.patch.yml` (`@deepseek-ai/dsh-mcp-client`) | `skills/wecom-agent/SKILL.md` |

## Scaffolding Custom Plugins

```bash
wecom-agent init-plugin --type <antigravity|claude_code|cursor|codex|gemini_cli|windsurf|opencode|vscode_copilot|zed|deepseek_harness|custom_bot|custom_adapter> --out ./my-wecom-plugin
```
