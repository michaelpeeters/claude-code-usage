#!/usr/bin/env python3
"""Claude Code usage monitor — reads local ~/.claude data, no API needed."""

import json
import os
import re
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from PyQt6.QtCore import Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QColor, QDesktopServices, QFont, QGuiApplication, QIcon, QPainter, QPen, QPixmap
from PyQt6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

APP_VERSION = "dev"
_RELEASES_API = "https://api.github.com/repos/michaelpeeters/claude-code-usage/releases/latest"

CLAUDE_DIR = Path.home() / ".claude"
STATS_CACHE = CLAUDE_DIR / "stats-cache.json"
PROJECTS_DIR = CLAUDE_DIR / "projects"
RATE_LIMITS_CACHE = CLAUDE_DIR / "rate-limits-cache.json"
POS_CACHE = CLAUDE_DIR / "claude-usage-pos.json"
SETTINGS_CACHE = CLAUDE_DIR / "claude-usage-settings.json"
CLAUDE_CONFIG = Path.home() / ".claude.json"
LIMIT_RESET_URL = "https://clau.de/reset"

# Release file for this platform. Linux is published first and the others are added when
# their build finishes, so a release can exist before this platform's file does.
_ASSET_SUFFIX = {"darwin": "-macos.zip", "win32": ".exe"}.get(sys.platform, ".AppImage")

LIVE_WINDOW_MIN = 30  # minutes; sessions with mtime older than this are considered inactive
# Claude Code auto-compacts before the full context window is consumed (~90% observed).
COMPACT_WARN_PCT = 80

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


ACCENT = "#d97706"  # amber
BG = "#1a1a1a"
BG2 = "#242424"
FG = "#e5e5e5"
FG2 = "#a3a3a3"
BAR_COLOR = "#d97706"
BAR_TODAY = "#f59e0b"

# Estimated token threshold before Claude Code starts throttling.
# Based on observed heavy days; adjust if your personal limit differs.
THROTTLE_ESTIMATE = 750_000
WEEK_ESTIMATE = 3_750_000  # ~5 heavy days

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

# Standard API pricing in $/MTok (input, output) — the rate "extra usage" credits
# bill at once plan limits are exhausted. Cache rates: see estimate_cost.
# Prefix-matched, most-specific first.
# Source of truth: https://platform.claude.com/docs/en/about-claude/pricing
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


def _infer_plan(ceiling_5h: int) -> str:
    """Guess the Claude plan from the implied 5-hour token ceiling."""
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


def load_rate_limits() -> dict:
    """Load cached rate limits written by the statusline script. Returns {} if unavailable."""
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


def _rl_source(entry: dict) -> str:
    return "via Desktop" if entry.get("source") == "desktop" else "real data"


# ---------------------------------------------------------------------------
# Promotional limit resets — Claude Code caches its announcement texts in
# ~/.claude.json, e.g. "You have a limit reset to use by Dec 24". Matched on the
# wording because the keys are internal codenames. Undocumented: any surprise
# just means "no hint". Whether it was already used comes from the usage snapshot in
# the same file, see _limit_reset_used(); the dismiss button covers what that misses.
# ---------------------------------------------------------------------------

_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_LIMIT_RESET_RE = re.compile(r"\blimit reset to use by ([A-Z][a-z]{2})[a-z]*\.? (\d{1,2})\b")


def _iter_strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _iter_strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _iter_strings(v)


_RESET_MIN_DROP = 5  # weekly %-points; anything smaller could be rounding


def _limit_reset_used(cfg: dict) -> bool:
    """Whether the account's limit reset is already spent, as far as local data can tell.

    Claude Code's usage snapshot lists the resets left, but is only refreshed now and
    then. Weekly usage never falls within one weekly window, so a drop since the
    snapshot also means the reset was used.
    """
    try:
        snap = cfg["cachedUsageUtilization"]
        account = cfg.get("oauthAccount") or {}
        if account.get("accountUuid", snap.get("accountUuid")) != snap.get("accountUuid"):
            return False  # snapshot of another account
        resets = snap["utilization"]["cedar_ember"]
        if resets is None:
            return True  # null once there's nothing left to use; a missing key means unknown
        grants = resets["grants"]
        left = sum(g["resets_left"] for g in grants)
        if left != 1:
            return left < 1  # with several left, one drop doesn't mean they're all gone
        fetched = snap["fetchedAtMs"] / 1000
        weekly = snap["utilization"]["seven_day"]
        window_end = datetime.fromisoformat(weekly["resets_at"]).timestamp()
        threshold = weekly["utilization"] - _RESET_MIN_DROP
    except Exception:
        return False

    # Desktop's history is timestamped and kept for 30 days, so this keeps working
    # after the weekly window rolls over.
    try:
        org = account.get("organizationUuid")
        for sample in json.loads(DESKTOP_USAGE_HISTORY.read_text())["samples"]:
            if org and sample.get("org", org) != org:
                continue
            if fetched < sample["t"] / 1000 < window_end and sample["u"].get("sd", 100) < threshold:
                return True
    except Exception:
        pass

    try:
        rl = load_rate_limits()
        updated = datetime.fromisoformat(rl["updated_at"]).timestamp()
        live = rl["seven_day"]
        same_window = abs(live["resets_at"] - window_end) < 300
        return updated > fetched and same_window and live["used_percentage"] < threshold
    except Exception:
        return False


def load_limit_reset() -> dict:
    """Announced limit reset as {"id": "2026-12-24", "label": "Dec 24"}; {} if none, expired or used."""
    try:
        cfg = json.loads(CLAUDE_CONFIG.read_text(encoding="utf-8"))
        if _limit_reset_used(cfg):
            return {}
        now = datetime.now(timezone.utc)
        for key in ("cachedGrowthBookFeatures", "cachedFeatureFlags"):
            fetched_ms = cfg.get(f"{key}At")
            fetched = datetime.fromtimestamp(fetched_ms / 1000, timezone.utc) if fetched_ms else now
            for text in _iter_strings(cfg.get(key)):
                m = _LIMIT_RESET_RE.search(text)
                if not m or m[1].lower() not in _MONTHS:
                    continue
                month, day = _MONTHS.index(m[1].lower()) + 1, int(m[2])
                # The text has no year: a month far behind the fetch date means next year.
                year = fetched.year + (1 if month < fetched.month - 6 else 0)
                # Assume the date runs to midnight Pacific (UTC-8), i.e. 08:00 UTC the day after.
                deadline = datetime(year, month, day, 8, tzinfo=timezone.utc) + timedelta(days=1)
                if now < deadline:
                    return {"id": f"{year}-{month:02d}-{day:02d}", "label": f"{m[1]} {day}"}
    except Exception:
        pass
    return {}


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


def live_transcripts() -> frozenset[str]:
    """Transcripts modified within LIVE_WINDOW_MIN. Stat-only, so the watchdog can call it often."""
    cutoff = time.time() - LIVE_WINDOW_MIN * 60
    paths = set()
    try:
        for jsonl_file in PROJECTS_DIR.glob("*/*.jsonl"):
            try:
                if jsonl_file.stat().st_mtime >= cutoff:
                    paths.add(str(jsonl_file))
            except OSError:
                continue
    except OSError:
        pass
    return frozenset(paths)


def collect_live_contexts() -> list[dict]:
    """Return live context usage per active Claude session, most-full first."""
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
                results.append({"project": project, "model": model, "used": used, "limit": limit, "pct": pct})
            except Exception:
                continue
    except Exception:
        return []
    results.sort(key=lambda x: -x["pct"])
    return results[:6]


def collect_usage() -> dict:
    """Aggregate usage from stats-cache and live project JSONL files."""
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

    # Seed from stats-cache (fast, but may lag)
    cache_cutoff = ""
    if STATS_CACHE.exists():
        try:
            cache = json.loads(STATS_CACHE.read_text())
            cache_cutoff = cache.get("lastComputedDate", "")
            for day in cache.get("dailyActivity", []):
                d = day["date"]
                daily[d]["messages"] += day.get("messageCount", 0)
                daily[d]["tools"] += day.get("toolCallCount", 0)
                # sessions from cache are counts, not IDs — store as int sentinel
                daily[d]["sessions_count"] = daily[d].get("sessions_count", 0) + day.get("sessionCount", 0)
            for day in cache.get("dailyModelTokens", []):
                d = day["date"]
                for model, toks in day.get("tokensByModel", {}).items():
                    daily[d]["models"][MODEL_SHORT.get(model, model)] += toks
        except Exception:
            pass

    # Overlay with live JSONL data (covers dates after cache cutoff too)
    # Skip files that predate both the cache cutoff (no new stats) and the 7-day
    # cost window (no cost contribution) — mtime is the last write, so older
    # files can't contain entries we still need.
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

    # Resolve sessions to counts
    result = {}
    for d, v in daily.items():
        sc = len(v["sessions"]) if v["sessions"] else v.get("sessions_count", 0)
        # For days fully covered by stats-cache, input/output are 0; fall back to model totals.
        real_tokens = v["input"] + v["output"] or sum(v["models"].values())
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


def make_usage_icon(pct: float, size: int = 128) -> QIcon:
    """Tray icon: horizontal fill bar using full icon height."""
    if pct < 75:
        accent = QColor("#22c55e")
    elif pct < 90:
        accent = QColor(ACCENT)
    else:
        accent = QColor("#ef4444")

    draw_size = size * 2
    px = QPixmap(draw_size, draw_size)
    px.fill(Qt.GlobalColor.transparent)
    p = QPainter(px)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)

    h_mg = max(2, draw_size // 16)  # horizontal margin
    v_mg = max(6, draw_size // 5)  # vertical margin — centres + shrinks bar
    bar_x = h_mg
    bar_y = v_mg
    bar_w = draw_size - 2 * h_mg
    bar_h = draw_size - 2 * v_mg
    r = max(3, bar_h // 6)

    p.setPen(QPen(QColor("#555555"), max(1, draw_size // 48)))
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawRoundedRect(bar_x, bar_y, bar_w, bar_h, r, r)

    fill_w = max(0, int(bar_w * pct / 100))
    if fill_w:
        border = max(2, draw_size // 32)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(accent)
        p.setClipRect(bar_x + border, bar_y + border, bar_w - 2 * border, bar_h - 2 * border)
        p.drawRoundedRect(
            bar_x + border,
            bar_y + border,
            fill_w - border,
            bar_h - 2 * border,
            max(1, r - border),
            max(1, r - border),
        )
        p.setClipping(False)

    p.end()
    return QIcon(
        px.scaled(
            size,
            size,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
    )


class MiniBarChart(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.data: list[tuple[str, int, bool]] = []  # (label, value, is_today)
        self.setMinimumHeight(60)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set_data(self, data):
        self.data = data
        self.update()

    def paintEvent(self, event):
        if not self.data:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        max_val = max(v for _, v, _ in self.data) or 1
        bar_w = w / len(self.data)
        pad = 2
        for i, (label, val, is_today) in enumerate(self.data):
            bar_h = int((val / max_val) * (h - 18))
            x = int(i * bar_w + pad)
            bw = int(bar_w - pad * 2)
            y = h - 14 - bar_h
            color = QColor(BAR_TODAY if is_today else BAR_COLOR)
            if not is_today:
                color.setAlphaF(0.65)
            p.fillRect(x, y, bw, bar_h, color)
            p.setPen(QColor(FG2))
            p.setFont(QFont("monospace", 7))
            day_lbl = f"{int(label[8:])}/{int(label[5:7])}"
            p.drawText(x, h - 2, day_lbl)
        p.end()


class PaceBar(QWidget):
    """Horizontal progress bar for the 5-hour rolling token window."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._value = 0
        self._maximum = THROTTLE_ESTIMATE
        self.setFixedHeight(8)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set_value(self, value: int, maximum: int = THROTTLE_ESTIMATE):
        self._value = value
        self._maximum = maximum or THROTTLE_ESTIMATE
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        ratio = min(1.0, self._value / self._maximum)
        p.fillRect(0, 0, w, h, QColor(BG2))
        fill_w = int(w * ratio)
        if fill_w > 0:
            if ratio < 0.75:
                color = QColor("#22c55e")
            elif ratio < 0.90:
                color = QColor(ACCENT)
            else:
                color = QColor("#ef4444")
            p.fillRect(0, 0, fill_w, h, color)
        p.end()


class UsageWindow(QWidget):
    _update_available = pyqtSignal(str)
    _restart_app = pyqtSignal(str)  # emitted from install thread → main thread relaunches
    _update_failed = pyqtSignal(str)  # emitted from install thread on failure → main thread resets button
    _refresh_done = pyqtSignal(dict, int, dict)  # daily, win_tokens, rate_limits
    _refresh_failed = pyqtSignal(str)  # emitted from refresh thread → main thread shows error

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Claude™ Usage")
        self.setMinimumWidth(280)
        self.always_on_top = True
        self._apply_flags()
        self._build_ui()
        self._tray = None
        if QSystemTrayIcon.isSystemTrayAvailable():
            self._tray = QSystemTrayIcon(self)
            self._tray.setToolTip("Claude Usage · unofficial tool, not by Anthropic")
            self._tray.activated.connect(self._tray_clicked)
            self._tray.show()
        self._update_available.connect(self._show_update_banner)
        self._restart_app.connect(self._do_restart)
        self._update_failed.connect(self._on_update_failed)
        self._refresh_done.connect(self._apply_refresh)
        self._refresh_failed.connect(self._on_refresh_failed)
        self._refreshing = False
        self._refresh_started: float = 0.0  # wall-clock time the current refresh began
        self._last_refresh = 0.0  # wall-clock seconds (time.time()), so sleep counts
        self._next_reset_ts: float = 0.0  # earliest upcoming rate-limit reset
        self._live_contexts: list[dict] = []
        self._limit_reset: dict = {}  # announced limit reset, see load_limit_reset()
        # Live transcripts seen by the last refresh; the watchdog refreshes early when the
        # set changes (a session started or went idle) instead of waiting out 5 minutes.
        self._live_paths: frozenset[str] = frozenset()
        self.refresh()
        # Watchdog fires every 30s and triggers a refresh if >5 min of wall-clock time
        # have elapsed since the last completed refresh. Because time.time() advances
        # during system sleep while CLOCK_MONOTONIC (used by QTimer internally) does not,
        # the watchdog fires immediately after wake-from-sleep when the regular timer
        # would still be waiting out its pre-sleep remaining interval.
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._watchdog)
        self._timer.start(30_000)
        # Releases are infrequent, so re-checking hourly is enough to catch one without
        # hammering the GitHub API for the lifetime of a long-running session.
        self._update_check_timer = QTimer(self)
        self._update_check_timer.timeout.connect(self._spawn_update_check)
        self._update_check_timer.start(60 * 60_000)
        self._spawn_update_check()
        # Debounced so dragging the window doesn't hammer disk with a write per pixel.
        self._pos_save_timer = QTimer(self)
        self._pos_save_timer.setSingleShot(True)
        # A bound method, not a lambda: PyQt drops bound-method slots when the window is
        # destroyed, while a lambda can still fire on a freed widget (access violation on Windows).
        self._pos_save_timer.timeout.connect(self._save_position_now)

    def _save_position_now(self):
        _save_position(self.pos())

    def _spawn_update_check(self):
        threading.Thread(target=self._check_for_update, daemon=True).start()

    def _check_for_update(self):
        if APP_VERSION == "dev":
            return
        try:
            # PyInstaller bundles its own OpenSSL without a CA store; point at the system bundle.
            ctx = ssl.create_default_context()
            for ca in (
                "/etc/ssl/cert.pem",  # Arch/Manjaro
                "/etc/ssl/certs/ca-certificates.crt",  # Debian/Ubuntu
                "/etc/pki/tls/certs/ca-bundle.crt",  # RHEL/Fedora
                "/etc/ssl/ca-bundle.pem",  # openSUSE
            ):
                if Path(ca).exists():
                    ctx = ssl.create_default_context(cafile=ca)
                    break

            req = urllib.request.Request(_RELEASES_API, headers={"User-Agent": "claude-code-usage"})
            for attempt in range(2):
                try:
                    with urllib.request.urlopen(req, timeout=15, context=ctx) as resp:
                        data = json.loads(resp.read())
                    break
                except TimeoutError:
                    if attempt == 0:
                        continue
                    raise
            latest = data.get("tag_name", "")
            has_asset = any(a.get("name", "").endswith(_ASSET_SUFFIX) for a in data.get("assets", []))
            if latest and latest != APP_VERSION and has_asset:
                self._update_available.emit(latest)
        except Exception:
            pass

    def _show_update_banner(self, latest: str):
        self._update_btn.setText(f"↑ {latest} available — click to update")
        self._update_btn.setVisible(True)
        self._update_check_timer.stop()

    def _do_restart(self, appimage: str):
        """Called on the main thread after install completes — launch new binary then quit."""
        _save_position(self.pos())
        if appimage:
            subprocess.Popen([appimage])
        else:
            subprocess.Popen(["open", "-a", "Claude Usage"])
        QApplication.quit()

    def _on_update_failed(self, message: str):
        self._update_btn.setText(f"Update failed ({message}) — click to retry")
        self._update_btn.setEnabled(True)

    def _trigger_update(self):
        self._update_btn.setText("Downloading update…")
        self._update_btn.setEnabled(False)
        raw = "https://raw.githubusercontent.com/michaelpeeters/claude-code-usage/main"
        appimage = os.environ.get("APPIMAGE", "")

        def _install():
            # Strip AppImage-injected library paths so system curl/bash use system libs.
            clean_env = {k: v for k, v in os.environ.items() if k not in ("LD_LIBRARY_PATH", "LD_PRELOAD")}
            if sys.platform == "win32":
                subprocess.Popen(
                    ["powershell", "-ExecutionPolicy", "Bypass", "-Command", f"irm {raw}/install.ps1 | iex"],
                    creationflags=subprocess.CREATE_NEW_CONSOLE,
                )
                return
            # -o pipefail so a failed curl (e.g. GitHub rate-limiting raw.githubusercontent.com)
            # makes the whole pipeline fail instead of silently piping nothing into bash.
            # No --with-statusline here: this subprocess has no /dev/tty, so install.sh's
            # prompt would silently no-op anyway — _maybe_prompt_statusline() asks via a real
            # dialog once the updated app restarts instead (see main()).
            cmd = f"curl -fsSL {raw}/install.sh | bash"
            result = subprocess.run(
                ["bash", "-o", "pipefail", "-c", cmd],
                check=False,
                env=clean_env,
                capture_output=True,
                text=True,
            )
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "").strip().splitlines()
                self._update_failed.emit(detail[-1] if detail else f"exit {result.returncode}")
                return
            if sys.platform == "darwin" or appimage:
                # Emit signal so the main thread saves position, launches the new binary, and quits.
                self._restart_app.emit(appimage)

        threading.Thread(target=_install, daemon=False).start()

    def _watchdog(self):
        if not self.auto_btn.isChecked():
            return
        now = time.time()
        # Safety net: if a refresh has been in-flight for >60s, assume the thread hung and unlock.
        if self._refreshing and self._refresh_started and now - self._refresh_started > 60:
            self._refreshing = False
            self.updated_label.setText("Refresh timed out")
        # Poll every 60s for 15 min after the expected reset (real reset can lag by 5-10 min).
        # Outside that window, use the normal 5-min interval.
        reset_lag = now - self._next_reset_ts if self._next_reset_ts else -1
        interval = 60 if 0 <= reset_lag < 15 * 60 else 5 * 60
        if now - self._last_refresh >= interval:
            self.refresh()
        elif not self._refreshing and live_transcripts() != self._live_paths:
            self.refresh()

    def _toggle_auto(self):
        pass  # watchdog reads auto_btn state directly

    def _tray_clicked(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.setVisible(not self.isVisible())

    def _apply_flags(self):
        flags = (
            Qt.WindowType.Window | Qt.WindowType.WindowStaysOnTopHint
            if self.always_on_top
            else Qt.WindowType.Window
        )
        self.setWindowFlags(flags)

    def _section_header(self, title: str, key: str, container: QWidget) -> QPushButton:
        """Collapsible section header button; toggles container visibility and persists state."""
        collapsed = self._collapsed.get(key, False)
        btn = QPushButton(f"{'▸' if collapsed else '▾'} {title}")
        btn.setFlat(True)
        btn.setStyleSheet(
            f"QPushButton {{ background: transparent; border: none; padding: 0; text-align: left;"
            f" color: {FG2}; font-size: 10px; font-weight: bold; }}"
            f" QPushButton:hover {{ color: {FG}; }}"
        )
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        container.setVisible(not collapsed)

        def _toggle():
            new_val = not self._collapsed.get(key, False)
            self._collapsed[key] = new_val
            btn.setText(f"{'▸' if new_val else '▾'} {title}")
            container.setVisible(not new_val)
            self.adjustSize()
            self.update()
            s = _load_settings()
            s.setdefault("collapsed", {})[key] = new_val
            _save_settings(s)

        btn.clicked.connect(_toggle)
        return btn

    def _build_ui(self):
        _saved = _load_settings().get("collapsed", {})
        self._collapsed: dict[str, bool] = {
            "context": _saved.get("context", True),
            "usage": _saved.get("usage", True),
            "models": _saved.get("models", True),
        }
        self.setStyleSheet(f"""
            QWidget {{ background: {BG}; color: {FG};
                       font-family: 'Noto Sans', sans-serif; font-size: 12px; }}
            QLabel {{ background: transparent; }}
            QPushButton {{
                background: {BG2}; color: {FG2}; border: 1px solid #333;
                border-radius: 4px; padding: 3px 8px; font-size: 11px;
            }}
            QPushButton:hover {{ background: #333; color: {FG}; }}
            QPushButton:checked {{ background: {ACCENT}; color: #000; border-color: {ACCENT}; }}
        """)

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 8, 10, 10)
        root.setSpacing(6)

        # ── header ──────────────────────────────────────────────────────
        hdr = QHBoxLayout()
        title = QLabel("Claude Usage")
        title.setFont(QFont("sans", 11, QFont.Weight.Bold))
        title.setStyleSheet(f"color: {ACCENT};")
        hdr.addWidget(title)
        hdr.addStretch()

        self.pin_btn = QPushButton("📌 Pin")
        self.pin_btn.setCheckable(True)
        self.pin_btn.setChecked(True)
        self.pin_btn.clicked.connect(self._toggle_pin)
        # WindowStaysOnTopHint is ignored on Wayland; hide the button there
        if QGuiApplication.platformName() != "wayland":
            hdr.addWidget(self.pin_btn)

        self.auto_btn = QPushButton("↺ 5m")
        self.auto_btn.setCheckable(True)
        self.auto_btn.setChecked(True)
        self.auto_btn.setToolTip("Auto-refresh every 5 minutes")
        self.auto_btn.clicked.connect(self._toggle_auto)
        hdr.addWidget(self.auto_btn)

        refresh_btn = QPushButton("↻")
        refresh_btn.setFixedWidth(26)
        refresh_btn.clicked.connect(self.refresh)
        hdr.addWidget(refresh_btn)
        root.addLayout(hdr)

        sub = QHBoxLayout()
        sub.setContentsMargins(0, 0, 0, 0)
        disclaimer = QLabel("Unofficial · not by Anthropic")
        disclaimer.setStyleSheet("color: #555; font-size: 9px;")
        self._plan_lbl = QLabel("")
        self._plan_lbl.setStyleSheet("color: #555; font-size: 9px;")
        self._plan_lbl.setAlignment(Qt.AlignmentFlag.AlignRight)
        sub.addWidget(disclaimer)
        sub.addStretch()
        sub.addWidget(self._plan_lbl)
        root.addLayout(sub)

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet("color: #333;")
        root.addWidget(sep)

        # ── live context ─────────────────────────────────────────────────
        self._ctx_container = QWidget()
        self.context_box = QVBoxLayout(self._ctx_container)
        self.context_box.setSpacing(2)
        self.context_box.setContentsMargins(0, 0, 0, 0)
        self._ctx_hdr_btn = self._section_header("LIVE CONTEXT", "context", self._ctx_container)
        root.addWidget(self._ctx_hdr_btn)
        root.addWidget(self._ctx_container)

        # ── usage (today + 5h + week) ────────────────────────────────────
        self._usage_container = QWidget()
        usage_lay = QVBoxLayout(self._usage_container)
        usage_lay.setContentsMargins(0, 0, 0, 0)
        usage_lay.setSpacing(6)
        self._usage_hdr_btn = self._section_header("USAGE", "usage", self._usage_container)
        root.addWidget(self._usage_hdr_btn)
        root.addWidget(self._usage_container)

        self.today_label = QLabel("TODAY")
        self.today_label.setStyleSheet(
            f"color: {FG2}; font-size: 10px; font-weight: bold; letter-spacing: 1px;"
        )
        usage_lay.addWidget(self.today_label)

        grid = QHBoxLayout()
        self.today_msgs = self._stat_box("Messages", "—")
        self.today_tokens = self._stat_box("Tokens", "—")
        self.today_sessions = self._stat_box("Sessions", "—")
        grid.addWidget(self.today_msgs[0])
        grid.addWidget(self.today_tokens[0])
        grid.addWidget(self.today_sessions[0])
        usage_lay.addLayout(grid)

        # ── 5-hour window ────────────────────────────────────────────────
        win_hdr = QHBoxLayout()
        win_lbl = QLabel("5-HOUR WINDOW")
        win_lbl.setStyleSheet(f"color: {FG2}; font-size: 10px; font-weight: bold; letter-spacing: 1px;")
        win_hdr.addWidget(win_lbl)
        win_hdr.addStretch()
        self.win_pct_lbl = QLabel("—")
        self.win_pct_lbl.setStyleSheet(f"color: {FG2}; font-size: 10px; font-family: monospace;")
        win_hdr.addWidget(self.win_pct_lbl)
        usage_lay.addLayout(win_hdr)

        self.pace_bar = PaceBar()
        usage_lay.addWidget(self.pace_bar)

        self.win_detail_lbl = QLabel("—")
        self.win_detail_lbl.setStyleSheet(f"color: {FG2}; font-size: 10px;")
        self.win_detail_lbl.setAlignment(Qt.AlignmentFlag.AlignRight)
        usage_lay.addWidget(self.win_detail_lbl)

        # ── week ─────────────────────────────────────────────────────────
        week_hdr = QHBoxLayout()
        week_lbl = QLabel("CURRENT WEEK")
        week_lbl.setStyleSheet(f"color: {FG2}; font-size: 10px; font-weight: bold; letter-spacing: 1px;")
        week_hdr.addWidget(week_lbl)
        week_hdr.addStretch()
        self.week_pct_lbl = QLabel("—")
        self.week_pct_lbl.setStyleSheet(f"color: {FG2}; font-size: 10px; font-family: monospace;")
        week_hdr.addWidget(self.week_pct_lbl)
        usage_lay.addLayout(week_hdr)

        self.week_pace_bar = PaceBar()
        usage_lay.addWidget(self.week_pace_bar)

        self.week_detail_lbl = QLabel("—")
        self.week_detail_lbl.setStyleSheet(f"color: {FG2}; font-size: 10px;")
        self.week_detail_lbl.setAlignment(Qt.AlignmentFlag.AlignRight)
        usage_lay.addWidget(self.week_detail_lbl)

        self.week_split_lbl = QLabel("")
        self.week_split_lbl.setStyleSheet(f"color: {FG2}; font-size: 10px;")
        self.week_split_lbl.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.week_split_lbl.setToolTip("Separate 7-day limits (account-wide, recorded by Claude Desktop)")
        self.week_split_lbl.setVisible(False)
        usage_lay.addWidget(self.week_split_lbl)

        self.chart = MiniBarChart()
        usage_lay.addWidget(self.chart)

        grid2 = QHBoxLayout()
        self.week_msgs = self._stat_box("Messages", "—")
        self.week_tokens = self._stat_box("Tokens", "—")
        self.week_sessions = self._stat_box("Sessions", "—")
        grid2.addWidget(self.week_msgs[0])
        grid2.addWidget(self.week_tokens[0])
        grid2.addWidget(self.week_sessions[0])
        usage_lay.addLayout(grid2)

        self.week_cost_lbl = QLabel("")
        self.week_cost_lbl.setStyleSheet(f"color: {FG2}; font-size: 10px;")
        self.week_cost_lbl.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.week_cost_lbl.setToolTip(
            "Estimated from local transcripts at standard API pricing\n"
            "(incl. cache reads/writes) — roughly what this usage would\n"
            "bill as extra-usage credits beyond your plan limits."
        )
        self.week_cost_lbl.setVisible(False)
        usage_lay.addWidget(self.week_cost_lbl)

        self.extra_lbl = QLabel("")
        self.extra_lbl.setStyleSheet(f"color: {FG2}; font-size: 10px;")
        self.extra_lbl.setToolTip("Extra-usage credits reported by Claude Code or Claude Desktop")
        self.extra_lbl.setVisible(False)
        usage_lay.addWidget(self.extra_lbl)

        # ── model breakdown ──────────────────────────────────────────────
        self._models_container = QWidget()
        self.model_box = QVBoxLayout(self._models_container)
        self.model_box.setSpacing(1)
        self.model_box.setContentsMargins(0, 0, 0, 0)
        self._models_hdr_btn = self._section_header("MODELS (7d tokens)", "models", self._models_container)
        root.addWidget(self._models_hdr_btn)
        root.addWidget(self._models_container)

        # ── limit-reset hint ─────────────────────────────────────────────
        self._reset_row = QWidget()
        reset_lay = QHBoxLayout(self._reset_row)
        reset_lay.setContentsMargins(0, 0, 0, 0)
        self._reset_btn = QPushButton()
        self._reset_btn.setStyleSheet(
            f"QPushButton {{ background: transparent; border: none;"
            f" color: {ACCENT}; font-size: 10px; text-align: left; padding: 0; }}"
            f" QPushButton:hover {{ text-decoration: underline; }}"
        )
        self._reset_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._reset_btn.setToolTip(
            f"Announced by Claude Code. Click to open {LIMIT_RESET_URL}\n"
            "or run /limit-reset in Claude Code.\n"
            "Disappears once local data shows you used it; ✕ hides it now."
        )
        self._reset_btn.clicked.connect(self._open_limit_reset)
        self._reset_dismiss_btn = QPushButton("✕")
        self._reset_dismiss_btn.setFixedWidth(16)
        self._reset_dismiss_btn.setStyleSheet(
            "QPushButton { background: transparent; border: none;"
            " color: #555; font-size: 10px; padding: 0; }"
            f" QPushButton:hover {{ color: {FG}; }}"
        )
        self._reset_dismiss_btn.setToolTip("Already used it? Hide this hint")
        self._reset_dismiss_btn.clicked.connect(self._dismiss_limit_reset)
        reset_lay.addWidget(self._reset_btn)
        reset_lay.addStretch()
        reset_lay.addWidget(self._reset_dismiss_btn)
        self._reset_row.setVisible(False)
        root.addWidget(self._reset_row)

        # ── footer ───────────────────────────────────────────────────────
        self._update_btn = QPushButton()
        self._update_btn.setStyleSheet(
            "QPushButton { background: transparent; border: none;"
            " color: #22c55e; font-size: 10px; text-align: left; padding: 0; }"
            " QPushButton:hover { text-decoration: underline; }"
        )
        self._update_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._update_btn.clicked.connect(self._trigger_update)
        self._update_btn.setVisible(False)
        root.addWidget(self._update_btn)

        footer = QHBoxLayout()
        footer.setContentsMargins(0, 0, 0, 0)
        ver_lbl = QLabel(APP_VERSION if APP_VERSION != "dev" else "")
        ver_lbl.setStyleSheet("color: #555; font-size: 10px;")
        self.updated_label = QLabel()
        self.updated_label.setStyleSheet("color: #555; font-size: 10px;")
        self.updated_label.setAlignment(Qt.AlignmentFlag.AlignRight)
        footer.addWidget(ver_lbl)
        footer.addStretch()
        footer.addWidget(self.updated_label)
        root.addLayout(footer)

    def _stat_box(self, label: str, value: str):
        box = QWidget()
        box.setStyleSheet(f"background: {BG2}; border-radius: 6px;")
        lay = QVBoxLayout(box)
        lay.setContentsMargins(8, 6, 8, 6)
        lay.setSpacing(1)
        val_lbl = QLabel(value)
        val_lbl.setFont(QFont("monospace", 13, QFont.Weight.Bold))
        val_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl = QLabel(label)
        lbl.setStyleSheet(f"color: {FG2}; font-size: 10px;")
        lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(val_lbl)
        lay.addWidget(lbl)
        return box, val_lbl

    def _update_limit_reset(self):
        """Show the hint while a reset is announced and the user hasn't dismissed that one."""
        lr = self._limit_reset
        show = bool(lr) and _load_settings().get("dismissed_limit_reset") != lr["id"]
        if show:
            self._reset_btn.setText(f"⟳ Limit reset available · use by {lr['label']}")
        self._reset_row.setVisible(show)

    def _open_limit_reset(self):
        if sys.platform.startswith("linux"):
            # Strip AppImage-injected library paths so the system browser uses system libs.
            env = {k: v for k, v in os.environ.items() if k not in ("LD_LIBRARY_PATH", "LD_PRELOAD")}
            try:
                subprocess.Popen(["xdg-open", LIMIT_RESET_URL], env=env)
                return
            except OSError:
                pass
        QDesktopServices.openUrl(QUrl(LIMIT_RESET_URL))

    def _dismiss_limit_reset(self):
        s = _load_settings()
        s["dismissed_limit_reset"] = self._limit_reset.get("id")
        _save_settings(s)
        self._reset_row.setVisible(False)
        self.adjustSize()

    def _toggle_pin(self):
        self.always_on_top = self.pin_btn.isChecked()
        geo = self.geometry()
        self._apply_flags()
        self.show()
        self.setGeometry(geo)

    def refresh(self):
        if self._refreshing:
            return
        self._refreshing = True
        self._refresh_started = time.time()
        self.updated_label.setText("Refreshing…")

        def _worker():
            try:
                self._live_paths = live_transcripts()
                daily = collect_usage()
                win_tokens = collect_5h_window()
                rl = load_combined_rate_limits()
                self._live_contexts = collect_live_contexts()
                self._limit_reset = load_limit_reset()
                self._refresh_done.emit(daily, win_tokens, rl)
            except BaseException as e:
                # Widgets may only be touched from the GUI thread: hand the error over.
                self._refresh_failed.emit(f"Error: {e}")

        threading.Thread(target=_worker, daemon=True).start()

    def _apply_refresh(self, daily: dict, win_tokens: int, rl: dict):
        self._refreshing = False
        self._last_refresh = time.time()

        # Track earliest future reset so watchdog can fire immediately after it passes.
        now = time.time()
        resets = [
            ts for key in ("five_hour", "seven_day") if (ts := rl.get(key, {}).get("resets_at")) and ts > now
        ]
        self._next_reset_ts = min(resets) if resets else 0.0

        # 5-hour window — prefer real % from statusline cache, fall back to estimate
        fh = rl.get("five_hour", {})
        sd_for_tip = rl.get("seven_day", {})
        fh_reset_ts = fh.get("resets_at")
        fh_stale = fh_reset_ts is not None and fh_reset_ts <= now
        if fh and "used_percentage" in fh and not fh_stale:
            fh_pct = fh["used_percentage"]
            reset_ts = fh.get("resets_at")
            reset_str = (
                datetime.fromtimestamp(reset_ts).strftime("resets %H:%M") if reset_ts else _rl_source(fh)
            )
            # Derive the real ceiling from (tokens / pct) when we have both; otherwise fall back
            if fh_pct > 0 and win_tokens > 0:
                implied_limit = int(win_tokens / (fh_pct / 100))
                self.pace_bar.set_value(win_tokens, implied_limit)
                self.win_detail_lbl.setText(
                    f"{reset_str} · {fmt_tokens(win_tokens)} / {fmt_tokens(implied_limit)}"
                )
                self._plan_lbl.setText("~" + _infer_plan(implied_limit))
            else:
                self.pace_bar.set_value(int(fh_pct), 100)
                self.win_detail_lbl.setText(f"{reset_str} · {fmt_tokens(win_tokens)} in last 5h")
            self.win_pct_lbl.setText(f"{fh_pct:.0f}%")
            icon_pct = fh_pct
        else:
            ratio = min(1.0, win_tokens / THROTTLE_ESTIMATE)
            pct = int(ratio * 100)
            self.pace_bar.set_value(win_tokens, THROTTLE_ESTIMATE)
            self.win_pct_lbl.setText(f"{pct}%")
            self.win_detail_lbl.setText(f"{fmt_tokens(win_tokens)} / ~{fmt_tokens(THROTTLE_ESTIMATE)} est.")
            icon_pct = pct

        icon = make_usage_icon(icon_pct)
        self.setWindowIcon(icon)
        if self._tray:
            sd_pct = sd_for_tip.get("used_percentage", 0)
            self._tray.setIcon(icon)
            self._tray.setToolTip(f"Claude Usage\n5h: {icon_pct:.0f}%  ·  7d: {sd_pct:.0f}%")

        today = datetime.now().strftime("%Y-%m-%d")
        days_7 = [(datetime.now() - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(6, -1, -1)]

        # today stats
        td = daily.get(today, {})
        self.today_msgs[1].setText(str(td.get("messages", 0)))
        self.today_tokens[1].setText(fmt_tokens(td.get("tokens", 0)))
        self.today_sessions[1].setText(str(td.get("sessions", 0)))

        # week stats + chart data
        w_msgs = w_tokens = w_sessions = 0
        w_cost = 0.0
        chart_data = []
        week_models: dict[str, int] = defaultdict(int)
        for d in days_7:
            v = daily.get(d, {})
            w_msgs += v.get("messages", 0)
            w_tokens += v.get("tokens", 0)
            w_sessions += v.get("sessions", 0)
            w_cost += v.get("cost", 0.0)
            chart_data.append((d, v.get("tokens", 0), d == today))
            for model, toks in v.get("models", {}).items():
                week_models[model] += toks

        self.week_msgs[1].setText(str(w_msgs))
        self.week_tokens[1].setText(fmt_tokens(w_tokens))
        self.week_sessions[1].setText(str(w_sessions))
        sd = rl.get("seven_day", {})
        if sd and "used_percentage" in sd:
            sd_pct = sd["used_percentage"]
            reset_ts = sd.get("resets_at")
            reset_str = (
                datetime.fromtimestamp(reset_ts).strftime("resets %a %H:%M") if reset_ts else _rl_source(sd)
            )
            if sd_pct > 0 and w_tokens > 0:
                implied_week_limit = int(w_tokens / (sd_pct / 100))
                self.week_pace_bar.set_value(w_tokens, implied_week_limit)
                self.week_detail_lbl.setText(
                    f"{reset_str} · {fmt_tokens(w_tokens)} / {fmt_tokens(implied_week_limit)}"
                )
            else:
                self.week_pace_bar.set_value(int(sd_pct), 100)
                self.week_detail_lbl.setText(f"{reset_str} · {fmt_tokens(w_tokens)} this week")
            self.week_pct_lbl.setText(f"{sd_pct:.0f}%")
        else:
            w_pct = int(min(1.0, w_tokens / WEEK_ESTIMATE) * 100)
            self.week_pace_bar.set_value(w_tokens, WEEK_ESTIMATE)
            self.week_pct_lbl.setText(f"{w_pct}%")
            self.week_detail_lbl.setText(f"{fmt_tokens(w_tokens)} / ~{fmt_tokens(WEEK_ESTIMATE)} est.")
        self.chart.set_data(chart_data)

        # Per-model / Cowork weekly limits — only Claude Desktop records these.
        split = [
            f"{name} {rl[key]['used_percentage']:.0f}%"
            for key, name in (
                ("seven_day_opus", "Opus"),
                ("seven_day_sonnet", "Sonnet"),
                ("seven_day_cowork", "Cowork"),
            )
            if "used_percentage" in rl.get(key, {})
        ]
        self.week_split_lbl.setText(" · ".join(split))
        self.week_split_lbl.setVisible(bool(split))

        # API-rate cost equivalent (what extra usage would bill past plan limits)
        if w_cost > 0:
            t_cost = td.get("cost", 0.0)
            self.week_cost_lbl.setText(f"≈ {fmt_cost(w_cost)} at API rates · today {fmt_cost(t_cost)}")
            self.week_cost_lbl.setVisible(True)
        else:
            self.week_cost_lbl.setVisible(False)

        # Extra-usage credits — shown only when Claude Code exposes them in the
        # statusline rate_limits payload (passed through by statusline.sh).
        eu = rl.get("extra_usage")
        if isinstance(eu, dict) and eu:
            if eu.get("is_enabled"):
                used_c = eu.get("used_credits")
                lim_c = eu.get("monthly_limit")
                util = eu.get("utilization")
                if used_c is not None:
                    lim_str = f" / {fmt_cost(lim_c / 100)}" if lim_c else " / unlimited"
                    txt = f"Extra usage: {fmt_cost(used_c / 100)}{lim_str}"
                elif util is not None:
                    txt = f"Extra usage: {util:.0f}%"
                else:
                    txt = "Extra usage: on"
                if util is not None and lim_c:
                    txt += f" · {util:.0f}%"
                    color = "#ef4444" if util >= 90 else FG2
                    self.extra_lbl.setStyleSheet(f"color: {color}; font-size: 10px;")
            else:
                txt = "Extra usage: off"
            self.extra_lbl.setText(txt)
            self.extra_lbl.setVisible(True)
        else:
            self.extra_lbl.setVisible(False)

        self._update_limit_reset()

        # live context
        while self.context_box.count():
            item = self.context_box.takeAt(0)
            if item is not None:
                w = item.widget()
                if w is not None:
                    w.setParent(None)
        if self._live_contexts:
            for ctx in self._live_contexts:
                ctx_row = QWidget()
                ctx_lay = QVBoxLayout(ctx_row)
                ctx_lay.setContentsMargins(0, 1, 0, 1)
                ctx_lay.setSpacing(2)
                ctx_top = QHBoxLayout()
                proj_lbl = QLabel(f"{ctx['project']} · {ctx['model']}")
                proj_lbl.setStyleSheet(f"color: {FG};")
                pct_num = QLabel(f"{ctx['pct']:.0f}%")
                pct_num.setStyleSheet(f"color: {FG}; font-family: monospace;")
                pct_num.setAlignment(Qt.AlignmentFlag.AlignRight)
                ctx_top.addWidget(proj_lbl)
                ctx_top.addStretch()
                ctx_top.addWidget(pct_num)
                ctx_bar = PaceBar()
                ctx_bar.set_value(int(ctx["pct"]), 100)
                ctx_lay.addLayout(ctx_top)
                ctx_lay.addWidget(ctx_bar)
                if ctx["pct"] >= COMPACT_WARN_PCT:
                    warn = QLabel("⚠ compact soon")
                    warn.setStyleSheet("color: #ef4444; font-size: 9px;")
                    warn.setAlignment(Qt.AlignmentFlag.AlignRight)
                    ctx_lay.addWidget(warn)
                self.context_box.addWidget(ctx_row)
        else:
            no_sess = QLabel("no active sessions")
            no_sess.setStyleSheet("color: #555; font-size: 10px;")
            self.context_box.addWidget(no_sess)

        # model breakdown
        while self.model_box.count():
            item = self.model_box.takeAt(0)
            if item is not None:
                w = item.widget()
                if w is not None:
                    w.setParent(None)
        for model, toks in sorted(week_models.items(), key=lambda x: -x[1]):
            row_w = QWidget()
            row = QHBoxLayout(row_w)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(0)
            lbl = QLabel(model)
            lbl.setStyleSheet(f"color: {FG2};")
            val = QLabel(fmt_tokens(toks))
            val.setAlignment(Qt.AlignmentFlag.AlignRight)
            val.setStyleSheet(f"color: {FG}; font-family: monospace;")
            row.addWidget(lbl)
            row.addStretch()
            row.addWidget(val)
            self.model_box.addWidget(row_w)

        self.adjustSize()
        self.update()
        self.updated_label.setText(f"Updated {datetime.now().strftime('%H:%M:%S')}")

    def moveEvent(self, event):
        self._pos_save_timer.start(500)
        super().moveEvent(event)

    def _on_refresh_failed(self, msg: str):
        self._refreshing = False
        self.updated_label.setText(msg)

    def closeEvent(self, event):
        self._pos_save_timer.stop()
        _save_position(self.pos())
        super().closeEvent(event)


def _save_position(pos) -> None:
    try:
        POS_CACHE.write_text(json.dumps({"x": pos.x(), "y": pos.y()}))
    except Exception:
        pass


def _load_position():
    """Return (x, y) from cache if on-screen, else None."""
    try:
        data = json.loads(POS_CACHE.read_text())
        x, y = int(data["x"]), int(data["y"])
        screens = QGuiApplication.screens()
        if any(s.availableGeometry().contains(x + 10, y + 10) for s in screens):
            return x, y
    except Exception:
        pass
    return None


def _load_settings() -> dict:
    try:
        return json.loads(SETTINGS_CACHE.read_text())
    except Exception:
        return {}


def _save_settings(settings: dict) -> None:
    try:
        SETTINGS_CACHE.write_text(json.dumps(settings))
    except Exception:
        pass


def _own_statusline_command() -> str:
    """The command to invoke *this* running binary in --statusline mode."""
    appimage = os.environ.get("APPIMAGE")
    if appimage:
        return f'"{appimage}" --statusline'
    if getattr(sys, "frozen", False):
        # PyInstaller build (macOS .app, Windows .exe) — the binary itself.
        return f'"{sys.executable}" --statusline'
    # Running from source.
    return f'"{sys.executable}" "{os.path.abspath(__file__)}" --statusline'


def _maybe_prompt_statusline(win: "UsageWindow") -> None:
    """Asks once (never again after a Yes or a No) whether to wire up the
    statusLine bridge for exact rate-limit %, but only if nothing is
    configured yet — never touches an existing custom statusLine."""
    from claude_usage_cli import statusline_status, write_statusline

    settings = _load_settings()
    if settings.get("statusline_prompt_answered"):
        return
    if statusline_status() != "none":
        return
    reply = QMessageBox.question(
        None,
        "Claude Usage",
        "Set up exact rate-limit % via Claude Code's statusLine?\n\n"
        "Without it, rate-limit % is a local token-count estimate that can be "
        "off by a large margin. This wires up a small bridge script (100% "
        "local, no network calls added) — it won't touch any statusLine "
        "you've already configured yourself.",
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.Yes,
    )
    if reply == QMessageBox.StandardButton.Yes:
        write_statusline(_own_statusline_command())
        # Reflect the change immediately rather than waiting for the next
        # auto-refresh — still shows "estimated" until Claude Code actually
        # invokes the new statusLine on its next turn, but at least doesn't
        # look like nothing happened.
        win.refresh()
    settings["statusline_prompt_answered"] = True
    _save_settings(settings)


def main():
    if "--statusline" in sys.argv:
        # Bridge mode: no GUI needed, so skip QApplication (and any display
        # requirement) entirely — lets the shipped binary double as the
        # Claude Code statusLine command with no separate script/interpreter.
        from claude_usage_cli import run_statusline

        run_statusline()
        return
    app = QApplication(sys.argv)
    app.setApplicationName("Claude Usage")
    win = UsageWindow()
    pos = _load_position()
    if pos:
        win.move(*pos)
    win.show()
    _maybe_prompt_statusline(win)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
