# <img src="packaging/claude-usage.png" width="32" align="center"> claude-code-usage

> **Unofficial tool — not made by, affiliated with, or endorsed by Anthropic.**  
> "Claude" and the Claude logo are trademarks of Anthropic, PBC.

A lightweight desktop widget that shows your [Claude Code](https://claude.ai/code) usage at a glance — no API key required.

| ![pro low](packaging/screenshot_pro_low.png) | ![max5x medium](packaging/screenshot_max5x_medium.png) | ![max20x high](packaging/screenshot_max20x_high.png) |
|:---:|:---:|:---:|
| Pro — light day | Max 5x — medium day | Max 20x — heavy day |

**What it shows:**
- **Live context window** per active session — see which conversations are nearing auto-compact before sending a large request
- Today's messages, tokens, and sessions
- Rolling 5-hour token window with implied ceiling and inferred plan (~Pro / ~Max 5x / ~Max 20x)
- Current-week bar chart and totals
- Per-model token breakdown (Sonnet / Opus / Fable / Haiku)
- **API-rate cost equivalent** — what this week's usage would bill as [extra-usage credits](https://support.claude.com/en/articles/12429409-extra-usage-for-paid-claude-plans) beyond your plan limits, estimated locally at standard API pricing (incl. cache reads/writes)
- **Extra-usage credit consumption** ($used / monthly cap) — shown automatically once your Claude Code version exposes `extra_usage` in the statusline payload
- Exact rate-limit % and reset times (installer prompts to set this up, see [Install](#install) — otherwise these are local token-count estimates)
- **Claude Desktop integration** — if the [Claude desktop app](https://claude.ai/download) is installed and running, its account-wide plan-usage samples (chat + Cowork + Code) are picked up automatically: exact 5h/7d % without a statusline hook, plus separate Opus / Sonnet / Cowork weekly limits and extra-usage %. Desktop's Code tab sessions are already counted in the token stats like any Claude Code session.
- **Limit-reset hint** — when Claude Code announces a promotional limit reset, shows its use-by date with a link to use it. It disappears once local data shows the reset was used (none left, or weekly usage dropped mid-week); ✕ hides it right away
- Collapsible sections — state persists across restarts

Everything is computed from local data — `~/.claude` (transcripts, stats cache, statusline cache), `~/.claude.json` (usage snapshot, limit-reset announcements and resets left) and, if present, Claude Desktop's `plan-usage-history.json` — the app itself never calls any API.

---

## Install

### Linux / macOS

```bash
curl -fsSL https://raw.githubusercontent.com/michaelpeeters/claude-code-usage/main/install.sh | bash
```

Re-run anytime to update. Use `./install.sh --uninstall` to remove.

If you don't already have a Claude Code `statusLine` configured, the installer asks whether to wire one up so the widget shows **exact** rate-limit % instead of the local token-count estimate (still 100% local: Claude Code pipes session JSON to a small bundled script over stdin, no network calls added). It never touches an existing custom `statusLine` — detected automatically, no prompt in that case.

To skip the prompt (e.g. scripted installs), pass `--with-statusline` or `--no-statusline` explicitly. Through the `curl | bash` one-liner, pass it after `bash -s --`:

```bash
curl -fsSL https://raw.githubusercontent.com/michaelpeeters/claude-code-usage/main/install.sh | bash -s -- --with-statusline

# from a local checkout:
./install.sh --with-statusline
./install.sh --source --with-statusline
```

### Manjaro / Arch (AUR)

```bash
yay -S claude-code-usage        # stable release
yay -S claude-code-usage-git    # latest git HEAD
```

### Windows

```powershell
powershell -ExecutionPolicy Bypass -c "iwr https://raw.githubusercontent.com/michaelpeeters/claude-code-usage/main/install.ps1 | iex"
```

---

## Platform support

| Platform | Status | Notes |
|---|---|---|
| Linux (X11) | ✅ Full | AppImage, system tray, always-on-top pin |
| Linux (Wayland) | ✅ Works | Tray works on KDE; pin button hidden (not supported by compositors) |
| macOS | ✅ Full | Native tray, `.app` bundle |
| Windows | ✅ Full | Native tray, `.exe` |

---

## Usage tips

**Sections** — click any header to expand or collapse (▾ / ▸). Your layout is saved across restarts; sections start collapsed on a fresh install.

**Live context** updates on every refresh (every 5 min, or click ↻). Sessions inactive for more than 30 minutes are not shown. A ⚠ compact soon warning appears when a context reaches ~80% — `/compact` that session before sending a large prompt.

**Auto-refresh** re-reads data every 5 minutes and catches up immediately after the system wakes from sleep. The "Updated" timestamp shows when the last scan ran; counts only change when Claude Code actually writes new data.

**In-app update** — when a new version is available, a banner appears at the bottom. Click it to download and restart automatically.

---

## CLI / text output

`claude_usage_cli.py` prints the same stats as the GUI — no PyQt6 required.
Useful for piping into AI tools (Claude Code, OpenCode, Hermes) or shell scripts.

```bash
python claude_usage_cli.py              # human + LLM-readable key=value text
python claude_usage_cli.py --json       # fully structured JSON
python claude_usage_cli.py --statusline # bridge mode, see below
```

**`--statusline`** — set as Claude Code's `statusLine` command (see [Install](#install)'s `--with-statusline`) to feed real `rate_limits` into the GUI/CLI instead of the token-count estimate. Reads Claude Code's per-turn JSON from stdin, writes `~/.claude/rate-limits-cache.json`, and prints a compact status line (`Sonnet · myproject · ctx 12% · $1.23 · 5h 57% · 7d 51%`). Cheap by design — it never scans `~/.claude/projects`, since Claude Code re-runs it on every turn.

**Sample output:**

```
CLAUDE USAGE  2026-06-27T16:24:07

LIVE CONTEXT
  project=claude-code-usage  model=Sonnet  pct=30  used=60K  limit=200K
  project=proxmox-maintenance  model=Sonnet  pct=28  used=56K  limit=200K

TODAY  date=2026-06-27
  messages=768  tokens=524K  tokens_raw=523894  sessions=3  api_cost_usd=112.4

WINDOW_5H
  pct=19  used=366K  used_raw=366339  limit=1.9M  plan=Pro  resets_at=20:00

WEEK_7D
  pct=15  used=2.3M  used_raw=2298565  limit=15.3M  resets_at=Thu 00:00
  messages=3418  sessions=21  api_cost_usd=489.1

MODELS_7D
  model=Sonnet  tokens=1.7M  tokens_raw=1732646
  model=Opus  tokens=491K  tokens_raw=491499
  model=Haiku  tokens=74K  tokens_raw=74420

DAILY
  date=2026-06-21  tokens=1.1M  tokens_raw=1109221  messages=1687  sessions=9
  date=2026-06-22  tokens=185K  tokens_raw=184704  messages=341  sessions=3
  ...
  date=2026-06-27  tokens=524K  tokens_raw=523894  messages=768  sessions=3  today=true
```

Every stat has a named `key=value` field so any tool can extract it by name.
Raw token counts (`tokens_raw`, `used_raw`) are included alongside human-formatted values.
`--json` produces the same data as a single object, ready for `jq` or direct parsing.
`api_cost_usd` estimates the day/week at standard API pricing — what [extra usage](https://support.claude.com/en/articles/12429409-extra-usage-for-paid-claude-plans) would bill past plan limits. When Claude Code exposes extra-usage credits in the statusline payload, an `EXTRA_USAGE` section (`enabled= used_usd= limit_usd= pct=`) is printed too.

---

## Development

See [DEVELOPMENT.md](DEVELOPMENT.md) for build instructions, tests, and architecture notes.

---

## License

[MIT](LICENSE)
