#!/usr/bin/env python3
"""Claude Code usage stats — CLI/text output, no GUI needed."""

import json
import os
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

CLAUDE_DIR = Path.home() / ".claude"
STATS_CACHE = CLAUDE_DIR / "stats-cache.json"
PROJECTS_DIR = CLAUDE_DIR / "projects"
RATE_LIMITS_CACHE = CLAUDE_DIR / "rate-limits-cache.json"
CLAUDE_CONFIG = Path.home() / ".claude.json"

LIVE_WINDOW_MIN = 30
THROTTLE_ESTIMATE = 750_000
WEEK_ESTIMATE = 3_750_000

# Claude Code auto-compacts before the full context window is consumed.
# Observed: compaction fires around 90% of the model's stated limit.
COMPACT_WARN_PCT = 80
COMPACT_WARN_YELLOW_PCT = 65

_RED = "\033[31m"
_YELLOW = "\033[33m"
_RESET = "\033[0m"


def _color(pct: float) -> str:
    if pct >= COMPACT_WARN_PCT:
        return _RED
    if pct >= COMPACT_WARN_YELLOW_PCT:
        return _YELLOW
    return ""


# Context windows, prefix-matched, most-specific first. Only older models are listed:
# newer Claude models all have a 1M window, so new releases work without a change here.
MODEL_CONTEXT_LIMIT: dict[str, int] = {
    "claude-opus-4-7": 1_000_000,
    "claude-opus-4-8": 1_000_000,
    "claude-opus-4": 200_000,
    "claude-sonnet-4": 200_000,
    "claude-haiku-4": 200_000,
    "claude-3": 200_000,
    "claude-": 1_000_000,
}
_DEFAULT_CONTEXT_LIMIT = 200_000


def context_limit(model: str, used: int = 0) -> int:
    """Context window of a model; 1M if usage already exceeds the listed window."""
    limit = next((v for k, v in MODEL_CONTEXT_LIMIT.items() if model.startswith(k)), _DEFAULT_CONTEXT_LIMIT)
    return max(limit, 1_000_000) if used > limit else limit


MODEL_SHORT = {
    "claude-sonnet-4-6": "Sonnet",
    "claude-sonnet-5": "Sonnet",
    "claude-opus-4-7": "Opus",
    "claude-opus-4-8": "Opus",
    "claude-opus-5-5": "Opus",
    "claude-opus-5-6": "Opus",
    "claude-sonnet-5-6": "Sonnet",
    "claude-haiku-5-5": "Haiku",
    "claude-fable-5-2": "Fable",
    "claude-fable-5": "Fable",
    "claude-mythos-5": "Mythos",
    "claude-haiku-4-5-20251001": "Haiku",
    "claude-haiku-4-5": "Haiku",
}


def _infer_plan(ceiling_5h: int) -> str:
    if ceiling_5h >= 5_000_000:
        return "Max 20x"
    if ceiling_5h >= 1_500_000:
        return "Max 5x"
    return "Pro"


def fmt_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.0f}K"
    return str(n)


# Standard API pricing in $/MTok (input, output) — the rate "extra usage" credits
# bill at once plan limits are exhausted. Cache rates: see estimate_cost.
# Prefix-matched, most-specific first.
API_PRICING: dict[str, tuple[float, float]] = {
    "claude-fable-5-2": (8.0, 40.0),
    "claude-mythos-5-2": (8.0, 40.0),
    "claude-fable": (10.0, 50.0),
    "claude-mythos": (10.0, 50.0),
    "claude-opus-4-1": (15.0, 75.0),
    "claude-opus-4-2": (15.0, 75.0),
    "claude-opus-5-5": (4.0, 20.0),
    "claude-opus-5-6": (4.0, 20.0),
    "claude-opus": (5.0, 25.0),
    "claude-sonnet-5": (2.0, 10.0),
    "claude-sonnet": (3.0, 15.0),
    "claude-haiku-5-5": (0.1, 0.5),
    "claude-haiku": (1.0, 5.0),
}
# Haiku 5.5 costs more when the whole prompt (cache included) exceeds 100K tokens.
_HAIKU_5_5_LONG = (0.5, 2.5)
# Cache-read price as a fraction of the input price; every other model uses 0.1.
CACHE_READ_RATE: dict[str, float] = {
    "claude-fable-5-1": 0.025,
    "claude-fable-5-2": 0.025,
    "claude-mythos-5-1": 0.025,
    "claude-mythos-5-2": 0.025,
    "claude-opus-5-5": 0.05,
    "claude-opus-5-6": 0.05,
    "claude-sonnet-5-5": 0.05,
    "claude-sonnet-5-6": 0.05,
}


def estimate_cost(model: str, usage: dict) -> float:
    """USD cost of one API response at standard rates; 0.0 for unknown models."""
    for prefix, (pin, pout) in API_PRICING.items():
        if model.startswith(prefix):
            break
    else:
        return 0.0
    inp = usage.get("input_tokens", 0)
    read = usage.get("cache_read_input_tokens", 0)
    write = usage.get("cache_creation_input_tokens", 0)
    if model.startswith("claude-haiku-5-5") and inp + read + write > 100_000:
        pin, pout = _HAIKU_5_5_LONG
    read_rate = next((v for k, v in CACHE_READ_RATE.items() if model.startswith(k)), 0.1)
    # 1-hour cache writes cost 2× input, 5-minute ones 1.25×
    write_1h = (usage.get("cache_creation") or {}).get("ephemeral_1h_input_tokens", 0)
    weighted_in = inp + read * read_rate + write_1h * 2 + (write - write_1h) * 1.25
    return (weighted_in * pin + usage.get("output_tokens", 0) * pout) / 1_000_000


def fmt_cost(usd: float) -> str:
    return f"${usd:,.0f}" if usd >= 100 else f"${usd:.2f}"


def load_rate_limits() -> dict:
    if not RATE_LIMITS_CACHE.exists():
        return {}
    try:
        return json.loads(RATE_LIMITS_CACHE.read_text())
    except Exception:
        return {}


# ---------------------------------------------------------------------------
# Claude Desktop plan-usage samples — Desktop polls the server's plan-usage
# endpoint while it runs and appends utilization % to plan-usage-history.json
# (one sample per ≤4.5 min, 30-day retention). These are account-wide figures
# (chat + Cowork + Code), so they complement the statusline cache. Undocumented
# internal format: any surprise just means "no Desktop data".
# ---------------------------------------------------------------------------


def _desktop_config_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Claude"
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / "Claude"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "Claude"


DESKTOP_USAGE_HISTORY = _desktop_config_dir() / "plan-usage-history.json"
DESKTOP_MAX_AGE = 3600  # seconds; older samples are ignored (Desktop probably closed)
# Desktop's short keys → statusline-style rate_limits keys
_DESKTOP_KEYS = {
    "fh": "five_hour",
    "sd": "seven_day",
    "so": "seven_day_opus",
    "sn": "seven_day_sonnet",
    "cw": "seven_day_cowork",
}
_WINDOW_SECS = {"five_hour": 5 * 3600, "seven_day": 7 * 86400}


def load_desktop_usage() -> dict:
    """Newest Claude Desktop sample as {"t": epoch_s, "<short key>": pct, ...}; {} if none/stale."""
    try:
        samples = json.loads(DESKTOP_USAGE_HISTORY.read_text())["samples"]
        latest = max(samples, key=lambda s: s["t"])
        t = latest["t"] / 1000
        if time.time() - t > DESKTOP_MAX_AGE:
            return {}
        pcts = {k: float(v) for k, v in latest["u"].items() if isinstance(v, (int, float))}
        return {"t": t, **pcts} if pcts else {}
    except Exception:
        return {}


def merge_desktop_usage(rl: dict, desktop: dict, rl_mtime: float) -> dict:
    """Overlay a Desktop sample onto statusline rate limits (marked source="desktop").

    5h/7d: Desktop wins when its sample is newer than the statusline cache. Desktop
    doesn't record reset times, so the statusline's resets_at is kept only when the
    sample falls inside that same, still-running window. Per-model/Cowork weekly %
    and extra-usage % only exist in Desktop data and are added when missing.
    """
    if not desktop:
        return rl
    rl = dict(rl)
    t = desktop["t"]
    now = time.time()
    for short, key in _DESKTOP_KEYS.items():
        if short not in desktop:
            continue
        cur = rl.get(key) or {}
        entry = {"used_percentage": desktop[short], "source": "desktop"}
        if key in _WINDOW_SECS:
            if "used_percentage" in cur and rl_mtime >= t:
                continue  # statusline is fresher
            reset = cur.get("resets_at")
            if reset:
                if t < reset - _WINDOW_SECS[key]:
                    continue  # sample predates the window the statusline knows about
                if t < reset:
                    if reset <= now:
                        continue  # sample is from a window that has since reset
                    entry["resets_at"] = reset
        elif "used_percentage" in cur:
            continue
        rl[key] = entry
    if "xu" in desktop and not rl.get("extra_usage"):
        rl["extra_usage"] = {"is_enabled": True, "utilization": desktop["xu"], "source": "desktop"}
    return rl


def load_claude_code_usage() -> tuple[dict, float]:
    """Claude Code's own usage snapshot as (statusline-style rate limits, fetch time); ({}, 0.0) if none.

    Claude Code caches the account-wide usage in ~/.claude.json, also in sessions that
    never run the statusline (editor extensions, Agent SDK apps). Undocumented format:
    any surprise just means "no data".
    """
    try:
        cfg = json.loads(CLAUDE_CONFIG.read_text(encoding="utf-8"))
        snap = cfg["cachedUsageUtilization"]
        account = cfg.get("oauthAccount") or {}
        if account.get("accountUuid", snap.get("accountUuid")) != snap.get("accountUuid"):
            return {}, 0.0  # snapshot of another account
        rl: dict = {}
        for key in _DESKTOP_KEYS.values():
            limit = snap["utilization"].get(key)
            if not limit or limit.get("utilization") is None:
                continue
            rl[key] = {"used_percentage": float(limit["utilization"]), "source": "claude-code"}
            if limit.get("resets_at"):
                # Python 3.10's fromisoformat() doesn't accept a trailing "Z"
                reset = datetime.fromisoformat(limit["resets_at"].replace("Z", "+00:00"))
                rl[key]["resets_at"] = int(reset.timestamp())
        return (rl, snap["fetchedAtMs"] / 1000) if rl else ({}, 0.0)
    except Exception:
        return {}, 0.0


def load_combined_rate_limits() -> dict:
    """The newest of statusline cache and Claude Code snapshot, with the latest Desktop sample merged in."""
    rl = load_rate_limits()
    try:
        rl_time = RATE_LIMITS_CACHE.stat().st_mtime
    except OSError:
        rl_time = 0.0
    snapshot, fetched = load_claude_code_usage()
    if fetched > rl_time:
        rl, rl_time = {**rl, **snapshot}, fetched
    else:
        rl = {**snapshot, **rl}
    return merge_desktop_usage(rl, load_desktop_usage(), rl_time)


# ---------------------------------------------------------------------------
# statusLine bridge setup — shared between install.sh's terminal prompt and
# the GUI's own dialog (see claude_usage.py), so both agree on what counts
# as "already configured" and never clobber a statusLine that isn't ours.
# ---------------------------------------------------------------------------

CLAUDE_SETTINGS = CLAUDE_DIR / "settings.json"
_STATUSLINE_MARKERS = ("claude_usage_cli.py", "claude-usage.AppImage", "Claude Usage.app")


def is_ours_statusline(command: str) -> bool:
    return "--statusline" in command and any(m in command for m in _STATUSLINE_MARKERS)


def statusline_status() -> str:
    """'none' (unset), 'ours' (already our bridge), or 'foreign' (leave alone)."""
    try:
        settings = json.loads(CLAUDE_SETTINGS.read_text())
    except Exception:
        return "none"
    sl = settings.get("statusLine")
    if not isinstance(sl, dict) or not sl.get("command"):
        return "none"
    return "ours" if is_ours_statusline(sl["command"]) else "foreign"


def write_statusline(command: str) -> None:
    """Sets statusLine to `command`, backing up settings.json first. Caller must
    have already checked statusline_status() != 'foreign'."""
    import shutil

    try:
        settings = json.loads(CLAUDE_SETTINGS.read_text())
    except Exception:
        settings = {}
    if CLAUDE_SETTINGS.exists():
        shutil.copy2(CLAUDE_SETTINGS, CLAUDE_SETTINGS.with_name(CLAUDE_SETTINGS.name + ".bak"))
    settings["statusLine"] = {"type": "command", "command": command}
    CLAUDE_SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    tmp = CLAUDE_SETTINGS.with_name(CLAUDE_SETTINGS.name + ".tmp")
    tmp.write_text(json.dumps(settings, indent=2) + "\n")
    tmp.replace(CLAUDE_SETTINGS)


def collect_responses(since: float) -> list[tuple[datetime, str, str, dict]]:
    """(time, session id, model, usage) of every API response in transcripts modified after `since`.

    Includes subagent transcripts. One response is logged once per content block, repeating
    its usage, so entries are merged by message id, keeping the last usage.
    """
    responses: dict[str, tuple[datetime, str, str, dict]] = {}
    paths = [*PROJECTS_DIR.glob("*/*.jsonl"), *PROJECTS_DIR.glob("*/*/subagents/**/*.jsonl")]
    for jsonl_file in sorted(paths):
        try:
            if jsonl_file.stat().st_mtime < since:
                continue
            with open(jsonl_file) as f:
                for n, raw in enumerate(f):
                    if '"assistant"' not in raw:  # cheap pre-filter, parsing is slow
                        continue
                    obj = json.loads(raw)
                    if obj.get("type") != "assistant":
                        continue
                    msg = obj.get("message", {})
                    usage = msg.get("usage", {})
                    ts = obj.get("timestamp", "")
                    if not usage or not ts:
                        continue
                    key = msg.get("id") or f"{jsonl_file}:{n}"
                    if key in responses:
                        responses[key] = (*responses[key][:3], usage)
                    else:
                        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                        responses[key] = (dt, obj.get("sessionId", ""), msg.get("model", ""), usage)
        except Exception:
            continue
    return list(responses.values())


def collect_5h_window() -> int:
    """Sum real tokens (input+output) from the last 5 hours across all transcripts."""
    cutoff = datetime.now(timezone.utc) - timedelta(hours=5)
    return sum(
        usage.get("input_tokens", 0) + usage.get("output_tokens", 0)
        for dt, _, _, usage in collect_responses(cutoff.timestamp())
        if dt >= cutoff
    )


def collect_live_contexts() -> list[dict]:
    cutoff = time.time() - LIVE_WINDOW_MIN * 60
    results = []
    try:
        for jsonl_file in PROJECTS_DIR.glob("*/*.jsonl"):
            try:
                if jsonl_file.stat().st_mtime < cutoff:
                    continue
                with open(jsonl_file, "rb") as fh:
                    head = fh.read(4096).decode("utf-8", errors="replace")
                    fh.seek(0, 2)
                    file_size = fh.tell()
                    fh.seek(max(4096, file_size - 256 * 1024))
                    tail = fh.read().decode("utf-8", errors="replace")
                text = head + "\n" + tail
                last_usage_entry: dict | None = None
                cwd = ""
                for raw in text.splitlines():
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        obj = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if not cwd and obj.get("cwd"):
                        cwd = obj["cwd"]
                    if obj.get("type") != "assistant":
                        continue
                    if "input_tokens" in obj.get("message", {}).get("usage", {}):
                        last_usage_entry = obj
                if last_usage_entry is None:
                    continue
                usage = last_usage_entry["message"]["usage"]
                used = (
                    usage.get("input_tokens", 0)
                    + usage.get("cache_creation_input_tokens", 0)
                    + usage.get("cache_read_input_tokens", 0)
                    + usage.get("output_tokens", 0)
                )
                if not cwd and last_usage_entry.get("cwd"):
                    cwd = last_usage_entry["cwd"]
                raw_model = last_usage_entry.get("message", {}).get("model", "")
                if raw_model == "<synthetic>":
                    continue
                model = MODEL_SHORT.get(
                    raw_model, raw_model.split("-")[1].capitalize() if "-" in raw_model else raw_model
                )
                project = os.path.basename(cwd) if cwd else jsonl_file.parts[-2]
                limit = context_limit(raw_model, used)
                pct = used / limit * 100
                results.append(
                    {
                        "project": project,
                        "model": model,
                        "used": used,
                        "limit": limit,
                        "pct": pct,
                        "compact_soon": pct >= COMPACT_WARN_PCT,
                    }
                )
            except Exception:
                continue
    except Exception:
        return []
    results.sort(key=lambda x: -x["pct"])
    return results[:6]


def collect_usage() -> dict:
    daily: dict[str, dict] = defaultdict(
        lambda: {
            "messages": 0,
            "sessions": set(),
            "tools": 0,
            "input": 0,
            "output": 0,
            "cache_read": 0,
            "cache_create": 0,
            "cost": 0.0,
            "models": defaultdict(int),
        }
    )

    cache_cutoff = ""
    if STATS_CACHE.exists():
        try:
            cache = json.loads(STATS_CACHE.read_text())
            cache_cutoff = cache.get("lastComputedDate", "")
            for day in cache.get("dailyActivity", []):
                d = day["date"]
                daily[d]["messages"] += day.get("messageCount", 0)
                daily[d]["tools"] += day.get("toolCallCount", 0)
                daily[d]["sessions_count"] = daily[d].get("sessions_count", 0) + day.get("sessionCount", 0)
            for day in cache.get("dailyModelTokens", []):
                d = day["date"]
                for model, toks in day.get("tokensByModel", {}).items():
                    daily[d]["models"][MODEL_SHORT.get(model, model)] += toks
        except Exception:
            pass

    cutoff_mtime = datetime.strptime(cache_cutoff, "%Y-%m-%d").timestamp() if cache_cutoff else 0.0
    week_cutoff = datetime.now(timezone.utc) - timedelta(days=7)
    today_str = datetime.now().strftime("%Y-%m-%d")
    since = min(cutoff_mtime, week_cutoff.timestamp())
    seen_sessions: set[str] = set()
    for dt, sid, raw_model, usage in collect_responses(since):
        d = dt.strftime("%Y-%m-%d")
        # API-rate cost estimate for the whole 7-day window, even for
        # days the stats-cache already covers (it has no cache-token split).
        if dt >= week_cutoff and raw_model and not raw_model.startswith("<"):
            daily[d]["cost"] += estimate_cost(raw_model, usage)
        # Only overlay dates the cache didn't already cover fully,
        # OR always include today (cache may be stale intraday)
        if d <= cache_cutoff and d != today_str:
            continue
        daily[d]["messages"] += 1
        if sid and sid not in seen_sessions:
            seen_sessions.add(sid)
            daily[d]["sessions"].add(sid)
        inp = usage.get("input_tokens", 0)
        out = usage.get("output_tokens", 0)
        daily[d]["input"] += inp
        daily[d]["output"] += out
        daily[d]["cache_read"] += usage.get("cache_read_input_tokens", 0)
        daily[d]["cache_create"] += usage.get("cache_creation_input_tokens", 0)
        if not raw_model or raw_model.startswith("<"):
            continue
        model = MODEL_SHORT.get(
            raw_model, raw_model.split("-")[1].capitalize() if "-" in raw_model else raw_model
        )
        daily[d]["models"][model] += inp + out

    result = {}
    for d, v in daily.items():
        sc = len(v["sessions"]) if v["sessions"] else v.get("sessions_count", 0)
        real_tokens = v["input"] + v["output"]
        result[d] = {
            "messages": v["messages"],
            "sessions": sc,
            "tools": v["tools"],
            "tokens": real_tokens,
            "output": v["output"],
            "cache_read": v["cache_read"],
            "cost": v["cost"],
            "models": dict(v["models"]),
        }
    return result


def _bar(ratio: float, width: int = 20) -> str:
    filled = max(0, min(width, int(ratio * width)))
    return "█" * filled + "░" * (width - filled)


def _build_report(daily: dict, win_tokens: int, live_ctxs: list[dict], rl: dict) -> dict:
    """Assemble all stats into a plain dict (used by both text and JSON output)."""
    today = datetime.now().strftime("%Y-%m-%d")
    days_7 = [(datetime.now() - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(6, -1, -1)]

    td = daily.get(today, {})
    today_stats = {
        "date": today,
        "messages": td.get("messages", 0),
        "tokens": td.get("tokens", 0),
        "sessions": td.get("sessions", 0),
        "api_cost_usd": round(td.get("cost", 0.0), 2),
    }

    fh = rl.get("five_hour", {})
    if fh and "used_percentage" in fh:
        fh_pct = fh["used_percentage"]
        reset_ts = fh.get("resets_at")
        implied = int(win_tokens / (fh_pct / 100)) if fh_pct > 0 and win_tokens > 0 else None
        window_5h = {
            "pct": round(fh_pct, 1),
            "used": win_tokens,
            "limit": implied,
            "plan": _infer_plan(implied) if implied else None,
            "resets_at": datetime.fromtimestamp(reset_ts).strftime("%H:%M") if reset_ts else None,
            "estimated": False,
            "source": fh.get("source", "statusline"),
        }
    else:
        ratio = min(1.0, win_tokens / THROTTLE_ESTIMATE)
        window_5h = {
            "pct": round(ratio * 100, 1),
            "used": win_tokens,
            "limit": THROTTLE_ESTIMATE,
            "plan": None,
            "resets_at": None,
            "estimated": True,
            "source": None,
        }

    w_msgs = w_tokens = w_sessions = 0
    w_cost = 0.0
    week_models: dict[str, int] = defaultdict(int)
    daily_rows = []
    for d in days_7:
        v = daily.get(d, {})
        toks = v.get("tokens", 0)
        msgs = v.get("messages", 0)
        sess = v.get("sessions", 0)
        w_msgs += msgs
        w_tokens += toks
        w_sessions += sess
        w_cost += v.get("cost", 0.0)
        daily_rows.append(
            {"date": d, "tokens": toks, "messages": msgs, "sessions": sess, "today": d == today}
        )
        for model, t in v.get("models", {}).items():
            week_models[model] += t

    sd = rl.get("seven_day", {})
    if sd and "used_percentage" in sd:
        sd_pct = sd["used_percentage"]
        reset_ts = sd.get("resets_at")
        implied_w = int(w_tokens / (sd_pct / 100)) if sd_pct > 0 and w_tokens > 0 else None
        week_stats = {
            "pct": round(sd_pct, 1),
            "used": w_tokens,
            "limit": implied_w,
            "messages": w_msgs,
            "sessions": w_sessions,
            "resets_at": datetime.fromtimestamp(reset_ts).strftime("%a %H:%M") if reset_ts else None,
            "estimated": False,
            "source": sd.get("source", "statusline"),
        }
    else:
        ratio = min(1.0, w_tokens / WEEK_ESTIMATE)
        week_stats = {
            "pct": round(ratio * 100, 1),
            "used": w_tokens,
            "limit": WEEK_ESTIMATE,
            "messages": w_msgs,
            "sessions": w_sessions,
            "resets_at": None,
            "estimated": True,
            "source": None,
        }

    week_stats["api_cost_usd"] = round(w_cost, 2)
    # Separate weekly limits (per model / Cowork) — only Claude Desktop records these.
    week_stats["limits_pct"] = {
        name: round(rl[key]["used_percentage"], 1)
        for key, name in (
            ("seven_day_opus", "opus"),
            ("seven_day_sonnet", "sonnet"),
            ("seven_day_cowork", "cowork"),
        )
        if "used_percentage" in rl.get(key, {})
    }

    # Extra-usage credits (opt-in pay-per-use beyond plan limits, billed at API
    # rates). Present only when Claude Code exposes `extra_usage` in the
    # statusline rate_limits payload; statusline.sh passes it through untouched.
    extra_usage = None
    eu = rl.get("extra_usage")
    if isinstance(eu, dict) and eu:
        extra_usage = {
            "enabled": bool(eu.get("is_enabled")),
            "used_usd": round(eu["used_credits"] / 100, 2) if eu.get("used_credits") is not None else None,
            "limit_usd": round(eu["monthly_limit"] / 100, 2) if eu.get("monthly_limit") else None,
            "pct": round(eu["utilization"], 1) if eu.get("utilization") is not None else None,
            "source": eu.get("source", "statusline"),
        }

    return {
        "generated_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "extra_usage": extra_usage,
        "live_context": [
            {
                "project": c["project"],
                "model": c["model"],
                "pct": round(c["pct"], 1),
                "used": c["used"],
                "limit": c["limit"],
                "compact_soon": c["compact_soon"],
            }
            for c in live_ctxs
        ],
        "today": today_stats,
        "window_5h": window_5h,
        "week_7d": week_stats,
        "models_7d": {m: t for m, t in sorted(week_models.items(), key=lambda x: -x[1])},
        "daily": daily_rows,
    }


def _print_human(r: dict) -> None:
    print(f"Claude Usage  {r['generated_at']}")

    print()
    print("Live Context")
    if r["live_context"]:
        for c in r["live_context"]:
            bar = _bar(c["pct"] / 100)
            warn = "  ⚠ compact soon" if c["compact_soon"] else ""
            used_str = f"{fmt_tokens(c['used'])}/{fmt_tokens(c['limit'])}"
            col = _color(c["pct"])
            reset = _RESET if col else ""
            gauge = f"{col}[{bar}] {c['pct']:3.0f}%{reset}"
            print(f"  {c['project']} · {c['model']}  {gauge}  {used_str}{col}{warn}{reset}")
    else:
        print("  no active sessions")

    print()
    t = r["today"]
    print(f"Today  {t['date']}")
    print(f"  Messages  {t['messages']}")
    print(f"  Tokens    {fmt_tokens(t['tokens'])}")
    print(f"  Sessions  {t['sessions']}")
    if t.get("api_cost_usd"):
        print(f"  Cost      ≈ {fmt_cost(t['api_cost_usd'])} at API rates")

    print()
    w = r["window_5h"]
    est = " (estimated)" if w["estimated"] else ""
    bar = _bar(w["pct"] / 100)
    limit_str = fmt_tokens(w["limit"]) if w["limit"] else "?"
    extras = "  ·  ".join(
        filter(
            None,
            [
                f"plan ~{w['plan']}" if w["plan"] else None,
                f"resets {w['resets_at']}" if w["resets_at"] else None,
                "via Claude Desktop" if w.get("source") == "desktop" else None,
            ],
        )
    )
    print(f"5-Hour Window{est}")
    suffix = f"  ·  {extras}" if extras else ""
    col = _color(w["pct"])
    reset = _RESET if col else ""
    print(f"  {col}[{bar}] {w['pct']:3.0f}%{reset}   {fmt_tokens(w['used'])} / {limit_str}{suffix}")

    print()
    wk = r["week_7d"]
    est = " (estimated)" if wk["estimated"] else ""
    bar = _bar(wk["pct"] / 100)
    limit_str = fmt_tokens(wk["limit"]) if wk["limit"] else "?"
    reset_str = f"  ·  resets {wk['resets_at']}" if wk["resets_at"] else ""
    if wk.get("source") == "desktop":
        reset_str += "  ·  via Claude Desktop"
    print(f"Week (7 days){est}")
    print(f"  [{bar}] {wk['pct']:3.0f}%   {fmt_tokens(wk['used'])} / {limit_str}{reset_str}")
    if wk.get("limits_pct"):
        print("  " + "  ·  ".join(f"{k.capitalize()} {v:.0f}%" for k, v in wk["limits_pct"].items()))
    print(f"  Messages {wk['messages']}  ·  Sessions {wk['sessions']}")
    if wk.get("api_cost_usd"):
        print(f"  ≈ {fmt_cost(wk['api_cost_usd'])} at API rates (extra-usage billing equivalent)")

    eu = r.get("extra_usage")
    if eu:
        print()
        print("Extra Usage (usage credits)")
        if not eu["enabled"]:
            print("  off")
        elif eu["used_usd"] is not None:
            lim = fmt_cost(eu["limit_usd"]) if eu["limit_usd"] else "unlimited"
            pct = f"  ·  {eu['pct']:.0f}%" if eu["pct"] is not None else ""
            print(f"  {fmt_cost(eu['used_usd'])} / {lim} this month{pct}")
        elif eu["pct"] is not None:
            print(f"  {eu['pct']:.0f}% of monthly limit")
        else:
            print("  on")

    print()
    print("Models (7-day tokens)")
    if r["models_7d"]:
        max_toks = max(r["models_7d"].values())
        for model, toks in r["models_7d"].items():
            bar = _bar(toks / max_toks, width=16)
            print(f"  {model:<10}  [{bar}]  {fmt_tokens(toks):>6}")
    else:
        print("  no data")

    print()
    print("Daily (last 7 days)")
    max_toks = max((d["tokens"] for d in r["daily"]), default=1) or 1
    for d in r["daily"]:
        bar = _bar(d["tokens"] / max_toks, width=16)
        today_mark = "  ← today" if d["today"] else ""
        print(f"  {d['date']}  [{bar}]  {fmt_tokens(d['tokens']):>6}  {d['messages']:4d} msgs{today_mark}")


def _print_text(r: dict) -> None:
    def kv(*pairs) -> str:
        return "  " + "  ".join(f"{k}={v}" for k, v in pairs if v is not None)

    print(f"CLAUDE USAGE  {r['generated_at']}")

    print()
    print("LIVE CONTEXT")
    if r["live_context"]:
        for c in r["live_context"]:
            warn = "  compact_soon=true" if c["compact_soon"] else ""
            line = (
                f"  project={c['project']}  model={c['model']}  pct={c['pct']:.0f}"
                f"  used={fmt_tokens(c['used'])}  limit={fmt_tokens(c['limit'])}{warn}"
            )
            print(line)
    else:
        print("  none")

    print()
    t = r["today"]
    print(f"TODAY  date={t['date']}")
    print(
        kv(
            ("messages", t["messages"]),
            ("tokens", fmt_tokens(t["tokens"])),
            ("tokens_raw", t["tokens"]),
            ("sessions", t["sessions"]),
            ("api_cost_usd", t.get("api_cost_usd")),
        )
    )

    print()
    w = r["window_5h"]
    est = "  estimated=true" if w["estimated"] else ""
    print(f"WINDOW_5H{est}")
    print(
        kv(
            ("pct", f"{w['pct']:.0f}"),
            ("used", fmt_tokens(w["used"])),
            ("used_raw", w["used"]),
            ("limit", fmt_tokens(w["limit"]) if w["limit"] else None),
            ("plan", w["plan"]),
            ("resets_at", w["resets_at"]),
            ("source", w.get("source")),
        )
    )

    print()
    wk = r["week_7d"]
    est = "  estimated=true" if wk["estimated"] else ""
    print(f"WEEK_7D{est}")
    print(
        kv(
            ("pct", f"{wk['pct']:.0f}"),
            ("used", fmt_tokens(wk["used"])),
            ("used_raw", wk["used"]),
            ("limit", fmt_tokens(wk["limit"]) if wk["limit"] else None),
            ("resets_at", wk["resets_at"]),
            ("source", wk.get("source")),
        )
    )
    if wk.get("limits_pct"):
        print(kv(*((f"{k}_pct", f"{v:.0f}") for k, v in wk["limits_pct"].items())))
    print(
        kv(
            ("messages", wk["messages"]),
            ("sessions", wk["sessions"]),
            ("api_cost_usd", wk.get("api_cost_usd")),
        )
    )

    eu = r.get("extra_usage")
    if eu:
        print()
        print("EXTRA_USAGE")
        print(
            kv(
                ("enabled", str(eu["enabled"]).lower()),
                ("used_usd", eu["used_usd"]),
                ("limit_usd", eu["limit_usd"]),
                ("pct", eu["pct"]),
                ("source", eu.get("source")),
            )
        )

    print()
    print("MODELS_7D")
    for model, toks in r["models_7d"].items():
        print(f"  model={model}  tokens={fmt_tokens(toks)}  tokens_raw={toks}")

    print()
    print("DAILY")
    for d in r["daily"]:
        today_mark = "  today=true" if d["today"] else ""
        print(
            f"  date={d['date']}  tokens={fmt_tokens(d['tokens'])}  tokens_raw={d['tokens']}"
            f"  messages={d['messages']}  sessions={d['sessions']}{today_mark}"
        )


def run_statusline() -> None:
    """Bridge mode: read Claude Code's statusLine JSON from stdin, cache
    rate_limits for the widget, and print a compact status line. Must stay
    cheap — no JSONL scanning — since Claude Code re-runs this every turn.
    """
    import sys

    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except Exception:
        payload = {}

    rate_limits = payload.get("rate_limits")
    if isinstance(rate_limits, dict) and rate_limits:
        cache = dict(load_rate_limits())
        cache.update(rate_limits)
        try:
            tmp = RATE_LIMITS_CACHE.with_suffix(".tmp")
            tmp.write_text(json.dumps(cache))
            tmp.replace(RATE_LIMITS_CACHE)
        except Exception:
            pass

    model = payload.get("model", {}).get("display_name", "Claude")
    cwd = payload.get("workspace", {}).get("current_dir") or payload.get("cwd") or ""
    directory = os.path.basename(cwd.rstrip("/")) or cwd
    ctx = payload.get("context_window", {}).get("used_percentage")
    cost = payload.get("cost", {}).get("total_cost_usd") or 0

    parts = [model]
    if directory:
        parts.append(directory)
    if ctx is not None:
        col = _color(ctx)
        parts.append(f"{col}ctx {ctx:.0f}%{_RESET if col else ''}")
    parts.append(fmt_cost(cost))

    rl = rate_limits if isinstance(rate_limits, dict) else {}
    fh_pct = rl.get("five_hour", {}).get("used_percentage")
    sd_pct = rl.get("seven_day", {}).get("used_percentage")
    if fh_pct is not None:
        parts.append(f"5h {fh_pct:.0f}%")
    if sd_pct is not None:
        parts.append(f"7d {sd_pct:.0f}%")

    print("  ·  ".join(parts))


def main() -> None:
    import sys

    args = sys.argv[1:]
    if "--statusline" in args:
        run_statusline()
        return
    use_json = "--json" in args
    use_text = "--text" in args  # LLM-friendly key=value; default is human

    daily = collect_usage()
    win_tokens = collect_5h_window()
    live_ctxs = collect_live_contexts()
    rl = load_combined_rate_limits()

    report = _build_report(daily, win_tokens, live_ctxs, rl)

    if use_json:
        print(json.dumps(report, indent=2))
    elif use_text:
        _print_text(report)
    else:
        _print_human(report)


if __name__ == "__main__":
    main()
