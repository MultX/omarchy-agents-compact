# omarchy-agents-compact (`mtx.agents`)

A compact, theme-native [Omarchy](https://omarchy.org/) status bar widget for tracking active AI subscription limits without large charts or token tables.

## Supported providers

- **Antigravity (`agy`)**: queries Google Cloud Code `v1internal:fetchAvailableModels` (live Gemini quota + reset countdown) and `v1internal:retrieveUserQuotaSummary` (Claude/GPT 3P quotas + reset countdown) using the existing `agy` keyring/token sign-in.
- **Claude**: reads Omarchy's `claude.json` OAuth limits when available, and falls back to Claude Desktop's local `~/.config/Claude/plan-usage-history.json` (`5h` and `Weekly` utilization) plus the plan tier from `~/.claude.json`.
- **Codex & OpenCode**: reads `~/.local/state/omarchy/agents/usage/*.json`, including reset timestamps and Codex `resetCredits`.

## Install

```bash
git clone https://github.com/MultX/omarchy-agents-compact.git
cd omarchy-agents-compact
./install.sh
```

Then replace `"omarchy.agents"` with `"mtx.agents"` in `~/.config/omarchy/shell.json`. The shell reloads the plugin automatically.

## Controls

- **Left click** bar icon (`󰚩`): toggle popup
- **Middle click** bar icon / **`r`** key / refresh button (`󰑓`): refresh now
- **Esc**: close popup

## Privacy & safety

- Set `"showAccounts": true` in `~/.config/omarchy/agents-compact.json` to show local profile emails in the popup (`--panel` only). They will be visible when sharing your screen. Normal CLI output omits them.
- Optional `"magpieCommand": "claude2"` shows a separate gateway row with its configured model, not the personal subscription's limits.
- All dynamic strings are rendered with `Text.PlainText` and stripped of control/bidi characters.
