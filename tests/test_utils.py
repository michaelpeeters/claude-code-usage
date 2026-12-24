"""Unit tests for pure utility functions in claude_usage."""

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

# Ensure project root is importable without a QApplication for pure-function tests.
# PyQt6 is imported at module level in claude_usage, so we need to satisfy it.
os.environ.setdefault("DISPLAY", ":99")  # headless-safe fallback

from claude_usage import collect_5h_window, collect_usage, fmt_tokens

# ---------------------------------------------------------------------------
# fmt_tokens
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "n, expected",
    [
        (0, "0"),
        (999, "999"),
        (1_000, "1K"),
        (42_500, "42K"),  # :.0f truncates, not rounds
        (999_999, "1000K"),
        (1_000_000, "1.0M"),
        (1_500_000, "1.5M"),
        (10_000_000, "10.0M"),
    ],
)
def test_fmt_tokens(n, expected):
    assert fmt_tokens(n) == expected


# ---------------------------------------------------------------------------
# collect_5h_window
# ---------------------------------------------------------------------------


def _write_jsonl(path: Path, entries: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        for e in entries:
            f.write(json.dumps(e) + "\n")


def _assistant_entry(ts: datetime, input_tokens: int, output_tokens: int, session_id: str = "s1") -> dict:
    return {
        "type": "assistant",
        "timestamp": ts.isoformat(),
        "sessionId": session_id,
        "message": {
            "model": "claude-sonnet-4-6",
            "usage": {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
            },
        },
    }


def test_collect_5h_window_counts_recent(tmp_path):
    now = datetime.now(timezone.utc)
    recent = now - timedelta(hours=2)
    old = now - timedelta(hours=6)

    jsonl = tmp_path / "proj" / "chat.jsonl"
    _write_jsonl(
        jsonl,
        [
            _assistant_entry(recent, 100, 50),  # within 5h -> counted
            _assistant_entry(old, 9999, 9999),  # outside 5h -> ignored
        ],
    )

    with patch("claude_usage.PROJECTS_DIR", tmp_path):
        total = collect_5h_window()

    assert total == 150


def test_collect_5h_window_empty(tmp_path):
    with patch("claude_usage.PROJECTS_DIR", tmp_path):
        assert collect_5h_window() == 0


def test_collect_5h_window_skips_non_assistant(tmp_path):
    now = datetime.now(timezone.utc)
    jsonl = tmp_path / "p" / "f.jsonl"
    _write_jsonl(
        jsonl,
        [
            {
                "type": "human",
                "timestamp": now.isoformat(),
                "message": {"usage": {"input_tokens": 500}},
            },
        ],
    )
    with patch("claude_usage.PROJECTS_DIR", tmp_path):
        assert collect_5h_window() == 0


# ---------------------------------------------------------------------------
# collect_usage
# ---------------------------------------------------------------------------


def test_collect_usage_today_live(tmp_path):
    """Live JSONL entries for today are aggregated correctly."""
    today = datetime.now(timezone.utc)
    jsonl = tmp_path / "proj" / "s.jsonl"
    _write_jsonl(
        jsonl,
        [
            _assistant_entry(today, 200, 100, session_id="sess-a"),
            _assistant_entry(today, 300, 150, session_id="sess-b"),
        ],
    )

    with (
        patch("claude_usage.PROJECTS_DIR", tmp_path),
        patch("claude_usage.STATS_CACHE", tmp_path / "nonexistent.json"),
    ):
        daily = collect_usage()

    date_str = today.strftime("%Y-%m-%d")
    assert date_str in daily
    d = daily[date_str]
    assert d["messages"] == 2
    assert d["tokens"] == 750  # (200+100) + (300+150)
    assert d["sessions"] == 2


def test_collect_usage_ignores_placeholder_models(tmp_path):
    """Entries with model='<thinking>' or similar are skipped for model tally."""
    today = datetime.now(timezone.utc)
    jsonl = tmp_path / "p" / "f.jsonl"
    entry = {
        "type": "assistant",
        "timestamp": today.isoformat(),
        "sessionId": "s",
        "message": {
            "model": "<thinking>",
            "usage": {"input_tokens": 10, "output_tokens": 5},
        },
    }
    jsonl.parent.mkdir(parents=True)
    jsonl.write_text(json.dumps(entry) + "\n")

    with (
        patch("claude_usage.PROJECTS_DIR", tmp_path),
        patch("claude_usage.STATS_CACHE", tmp_path / "nonexistent.json"),
    ):
        daily = collect_usage()

    date_str = today.strftime("%Y-%m-%d")
    assert daily[date_str]["models"] == {}


def test_collect_usage_cache_seeds_older_days(tmp_path):
    """Stats-cache data for days before cache_cutoff is seeded into results."""
    cache = {
        "lastComputedDate": "2026-06-14",
        "dailyActivity": [
            {
                "date": "2026-06-10",
                "messageCount": 50,
                "toolCallCount": 10,
                "sessionCount": 3,
            },
        ],
        "dailyModelTokens": [],
    }
    cache_file = tmp_path / "stats-cache.json"
    cache_file.write_text(json.dumps(cache))

    with (
        patch("claude_usage.PROJECTS_DIR", tmp_path),
        patch("claude_usage.STATS_CACHE", cache_file),
    ):
        daily = collect_usage()

    assert daily["2026-06-10"]["messages"] == 50
    assert daily["2026-06-10"]["sessions"] == 3  # cache count is resolved into "sessions"


def test_collect_5h_window_skips_stale_files(tmp_path):
    """Files not modified in the last 5 hours are skipped without being opened."""
    now = datetime.now(timezone.utc)
    recent = now - timedelta(hours=2)

    jsonl = tmp_path / "proj" / "chat.jsonl"
    _write_jsonl(jsonl, [_assistant_entry(recent, 100, 50)])

    # Back-date mtime to 6 hours ago so the mtime guard skips the file.
    stale_ts = (now - timedelta(hours=6)).timestamp()
    os.utime(jsonl, (stale_ts, stale_ts))

    with patch("claude_usage.PROJECTS_DIR", tmp_path):
        total = collect_5h_window()

    assert total == 0  # file skipped via mtime, no tokens counted


def test_collect_usage_skips_files_before_cache_cutoff(tmp_path):
    """JSONL files with mtime before the cache cutoff date are not read."""
    cache_cutoff = "2026-06-14"
    cache = {
        "lastComputedDate": cache_cutoff,
        "dailyActivity": [],
        "dailyModelTokens": [],
    }
    cache_file = tmp_path / "stats-cache.json"
    cache_file.write_text(json.dumps(cache))

    # A JSONL file for a date before the cutoff, with a matching old mtime.
    old_ts = datetime(2026, 6, 10, tzinfo=timezone.utc)
    jsonl = tmp_path / "proj" / "old.jsonl"
    _write_jsonl(jsonl, [_assistant_entry(old_ts, 500, 500)])
    stale_mtime = old_ts.timestamp()
    os.utime(jsonl, (stale_mtime, stale_mtime))

    with (
        patch("claude_usage.PROJECTS_DIR", tmp_path),
        patch("claude_usage.STATS_CACHE", cache_file),
    ):
        daily = collect_usage()

    # Old file skipped; no live overlay for that date.
    assert daily.get("2026-06-10", {}).get("messages", 0) == 0


# ---------------------------------------------------------------------------
# estimate_cost / cost aggregation
# ---------------------------------------------------------------------------

from claude_usage import estimate_cost, fmt_cost  # noqa: E402


def test_estimate_cost_sonnet_all_buckets():
    usage = {
        "input_tokens": 1_000_000,
        "output_tokens": 1_000_000,
        "cache_read_input_tokens": 1_000_000,
        "cache_creation_input_tokens": 1_000_000,
    }
    # sonnet 4.6 (generic "claude-sonnet" prefix): $3 in, $15 out, cache read 0.1×3, cache write 1.25×3
    expected = 3.0 + 15.0 + 0.3 + 3.75
    assert estimate_cost("claude-sonnet-4-6", usage) == pytest.approx(expected)
    # sonnet 5 has its own, cheaper rate: $2 in, $10 out, cache read 0.1×2, cache write 1.25×2
    expected_sonnet_5 = 2.0 + 10.0 + 0.2 + 2.5
    assert estimate_cost("claude-sonnet-5", usage) == pytest.approx(expected_sonnet_5)


def test_estimate_cost_unknown_model_is_zero():
    assert estimate_cost("gpt-oss", {"input_tokens": 1_000_000}) == 0.0


def test_estimate_cost_prefix_specificity():
    usage = {"input_tokens": 1_000_000}
    assert estimate_cost("claude-opus-4-8", usage) == pytest.approx(5.0)
    assert estimate_cost("claude-opus-4-1", usage) == pytest.approx(15.0)
    assert estimate_cost("claude-fable-5", usage) == pytest.approx(10.0)


def test_fmt_cost():
    assert fmt_cost(0.5) == "$0.50"
    assert fmt_cost(99.994) == "$99.99"
    assert fmt_cost(1234.0) == "$1,234"


def test_collect_usage_accumulates_week_cost(tmp_path):
    now = datetime.now(timezone.utc)
    jsonl = tmp_path / "proj" / "chat.jsonl"
    entry = _assistant_entry(now - timedelta(hours=1), 1_000_000, 0)
    old_entry = _assistant_entry(now - timedelta(days=10), 1_000_000, 0)
    _write_jsonl(jsonl, [entry, old_entry])

    with (
        patch("claude_usage.PROJECTS_DIR", tmp_path),
        patch("claude_usage.STATS_CACHE", tmp_path / "none.json"),
    ):
        daily = collect_usage()

    today = now.strftime("%Y-%m-%d")
    # sonnet 4.6 input at $3/MTok; the 10-day-old entry is outside the week window
    assert daily[today]["cost"] == pytest.approx(3.0)
    total_cost = sum(v.get("cost", 0.0) for v in daily.values())
    assert total_cost == pytest.approx(3.0)


# ---------------------------------------------------------------------------
# Claude Desktop plan-usage samples
# ---------------------------------------------------------------------------


def _write_history(path: Path, samples: list[dict]) -> None:
    path.write_text(json.dumps({"version": 2, "samples": samples}))


def test_load_desktop_usage_takes_newest_fresh_sample(tmp_path):
    import time

    from claude_usage import load_desktop_usage

    hist = tmp_path / "plan-usage-history.json"
    now_ms = time.time() * 1000
    _write_history(
        hist,
        [
            {"t": now_ms - 600_000, "org": "a", "u": {"fh": 5, "sd": 20}},
            {"t": now_ms - 60_000, "org": "a", "u": {"fh": 9, "sd": 21, "so": 4}},
        ],
    )
    with patch("claude_usage.DESKTOP_USAGE_HISTORY", hist):
        d = load_desktop_usage()
    assert d["fh"] == 9 and d["sd"] == 21 and d["so"] == 4


@pytest.mark.parametrize(
    "content",
    [None, "not json", '{"version": 2, "samples": []}', '{"version": 9}'],
)
def test_load_desktop_usage_missing_or_bad_file(tmp_path, content):
    from claude_usage import load_desktop_usage

    hist = tmp_path / "plan-usage-history.json"
    if content is not None:
        hist.write_text(content)
    with patch("claude_usage.DESKTOP_USAGE_HISTORY", hist):
        assert load_desktop_usage() == {}


def test_load_desktop_usage_ignores_stale_sample(tmp_path):
    import time

    from claude_usage import DESKTOP_MAX_AGE, load_desktop_usage

    hist = tmp_path / "plan-usage-history.json"
    _write_history(hist, [{"t": (time.time() - DESKTOP_MAX_AGE - 60) * 1000, "org": "a", "u": {"fh": 9}}])
    with patch("claude_usage.DESKTOP_USAGE_HISTORY", hist):
        assert load_desktop_usage() == {}


def test_merge_desktop_fills_missing_statusline():
    import time

    from claude_usage import merge_desktop_usage

    now = time.time()
    rl = merge_desktop_usage({}, {"t": now, "fh": 12.0, "sd": 30.0, "cw": 7.0, "xu": 40.0}, 0.0)
    assert rl["five_hour"] == {"used_percentage": 12.0, "source": "desktop"}
    assert rl["seven_day"]["used_percentage"] == 30.0
    assert rl["seven_day_cowork"]["used_percentage"] == 7.0
    assert rl["extra_usage"]["utilization"] == 40.0


def test_merge_desktop_newer_sample_keeps_running_reset():
    import time

    from claude_usage import merge_desktop_usage

    now = time.time()
    reset = now + 3600  # window started 4h ago
    rl = {"five_hour": {"used_percentage": 10, "resets_at": reset}}
    out = merge_desktop_usage(rl, {"t": now, "fh": 15.0}, now - 600)
    assert out["five_hour"] == {"used_percentage": 15.0, "source": "desktop", "resets_at": reset}


def test_merge_desktop_older_sample_loses_to_statusline():
    import time

    from claude_usage import merge_desktop_usage

    now = time.time()
    rl = {"five_hour": {"used_percentage": 10, "resets_at": now + 3600}}
    out = merge_desktop_usage(rl, {"t": now - 600, "fh": 99.0}, now)
    assert out["five_hour"]["used_percentage"] == 10


def test_merge_desktop_sample_after_reset_drops_reset_time():
    import time

    from claude_usage import merge_desktop_usage

    now = time.time()
    rl = {"five_hour": {"used_percentage": 80, "resets_at": now - 1200}}  # stale window
    out = merge_desktop_usage(rl, {"t": now - 60, "fh": 3.0}, now - 7200)
    assert out["five_hour"] == {"used_percentage": 3.0, "source": "desktop"}


def test_merge_desktop_sample_from_expired_window_ignored():
    import time

    from claude_usage import merge_desktop_usage

    now = time.time()
    rl = {"five_hour": {"used_percentage": 80, "resets_at": now - 600}}
    out = merge_desktop_usage(rl, {"t": now - 1200, "fh": 79.0}, now - 7200)
    assert out["five_hour"]["used_percentage"] == 80


def test_merge_desktop_does_not_override_statusline_extra_usage():
    import time

    from claude_usage import merge_desktop_usage

    eu = {"is_enabled": True, "used_credits": 500, "monthly_limit": 2000, "utilization": 25}
    out = merge_desktop_usage({"extra_usage": eu}, {"t": time.time(), "xu": 30.0}, 0.0)
    assert out["extra_usage"] == eu


@pytest.mark.parametrize("module", ["claude_usage", "claude_usage_cli"])
@pytest.mark.parametrize(
    "model,used,expected",
    [
        ("claude-opus-5-6", 237_376, 1_000_000),
        ("claude-sonnet-5-6", 0, 1_000_000),
        ("claude-opus-9", 0, 1_000_000),  # future model
        ("claude-opus-4-8", 0, 1_000_000),
        ("claude-opus-4-1", 0, 200_000),
        ("claude-haiku-4-5-20251001", 0, 200_000),
        ("claude-sonnet-4-6", 100_000, 200_000),
        ("claude-sonnet-4-6", 250_000, 1_000_000),  # 1M variant
        ("other", 0, 200_000),
    ],
)
def test_context_limit(module, model, used, expected):
    import importlib

    assert importlib.import_module(module).context_limit(model, used) == expected


@pytest.mark.parametrize("module", ["claude_usage", "claude_usage_cli"])
@pytest.mark.parametrize(
    "model,usage,expected",
    [
        ("claude-opus-5-6", {"cache_read_input_tokens": 1_000_000}, 0.20),
        ("claude-sonnet-5-6", {"cache_read_input_tokens": 1_000_000}, 0.10),
        ("claude-sonnet-5", {"cache_read_input_tokens": 1_000_000}, 0.20),
        ("claude-fable-5-2", {"cache_read_input_tokens": 1_000_000}, 0.20),
        ("claude-fable-5", {"cache_read_input_tokens": 1_000_000}, 1.00),
        ("claude-haiku-5-5", {"input_tokens": 100_000}, 0.01),
        ("claude-haiku-5-5", {"cache_read_input_tokens": 1_000_000}, 0.05),
        ("claude-haiku-4-5", {"input_tokens": 1_000_000}, 1.00),
        (
            "claude-opus-5-6",
            {
                "cache_creation_input_tokens": 1_000_000,
                "cache_creation": {"ephemeral_1h_input_tokens": 600_000},
            },
            0.6 * 8 + 0.4 * 5,
        ),
    ],
)
def test_estimate_cost_current_rates(module, model, usage, expected):
    import importlib

    assert importlib.import_module(module).estimate_cost(model, usage) == pytest.approx(expected)


@pytest.mark.parametrize("module", ["claude_usage", "claude_usage_cli"])
def test_collect_usage_counts_repeated_response_cost_once(module, tmp_path):
    import importlib

    now = datetime.now(timezone.utc)
    partial = _assistant_entry(now - timedelta(hours=1), 500_000, 0)
    final = _assistant_entry(now - timedelta(hours=1), 1_000_000, 0)
    partial["message"]["id"] = final["message"]["id"] = "msg_1"
    _write_jsonl(tmp_path / "proj" / "chat.jsonl", [partial, final, final])

    with (
        patch(f"{module}.PROJECTS_DIR", tmp_path),
        patch(f"{module}.STATS_CACHE", tmp_path / "none.json"),
    ):
        daily = importlib.import_module(module).collect_usage()

    assert sum(v.get("cost", 0.0) for v in daily.values()) == pytest.approx(3.0)


@pytest.mark.parametrize("module", ["claude_usage", "claude_usage_cli"])
def test_usage_merges_repeats_and_includes_subagents(module, tmp_path):
    import importlib

    mod = importlib.import_module(module)
    now = datetime.now(timezone.utc)
    main = _assistant_entry(now, 1000, 0)
    sub = _assistant_entry(now, 200, 0)
    nested = _assistant_entry(now, 30, 0)
    main["message"]["id"], sub["message"]["id"], nested["message"]["id"] = "m", "s", "n"
    for e in (main, sub, nested):
        e["sessionId"] = "sess"
    _write_jsonl(tmp_path / "proj" / "sess.jsonl", [main, main])
    _write_jsonl(tmp_path / "proj" / "sess" / "subagents" / "agent-1.jsonl", [sub, sub])
    _write_jsonl(tmp_path / "proj" / "sess" / "subagents" / "workflows" / "wf_1" / "agent-2.jsonl", [nested])

    with (
        patch(f"{module}.PROJECTS_DIR", tmp_path),
        patch(f"{module}.STATS_CACHE", tmp_path / "none.json"),
    ):
        daily = mod.collect_usage()
        window = mod.collect_5h_window()

    day = daily[now.strftime("%Y-%m-%d")]
    assert (day["messages"], day["sessions"], day["tokens"]) == (3, 1, 1230)
    assert window == 1230
