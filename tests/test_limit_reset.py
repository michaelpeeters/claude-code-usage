"""Tests for the promotional limit-reset hint."""

import json
import os
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

os.environ.setdefault("DISPLAY", ":99")

from PyQt6.QtWidgets import QApplication

import claude_usage
from claude_usage import UsageWindow, load_limit_reset


@pytest.fixture(scope="module")
def qapp():
    yield QApplication.instance() or QApplication([])


def _write(text: str, fetched: datetime | None = None, key: str = "cachedGrowthBookFeatures") -> None:
    cfg: dict = {key: {"some_codename": {"notes": [1, {"copy": text}]}}}
    if fetched:
        cfg[f"{key}At"] = fetched.timestamp() * 1000
    claude_usage.CLAUDE_CONFIG.write_text(json.dumps(cfg), encoding="utf-8")


def _day(delta: int) -> datetime:
    return datetime.now(timezone.utc) + timedelta(days=delta)


@pytest.mark.parametrize("key", ["cachedGrowthBookFeatures", "cachedFeatureFlags"])
@pytest.mark.parametrize("month_fmt", ["%b", "%B"])
def test_announced_reset(key, month_fmt):
    d = _day(3)
    _write(f"plus a limit reset to use by {d.strftime(month_fmt)} {d.day} at `clau.de/reset`.", _day(0), key)
    assert load_limit_reset() == {"id": d.strftime("%Y-%m-%d"), "label": f"{d.strftime('%b')} {d.day}"}


def test_expired_reset():
    d = _day(-3)
    _write(f"You have a limit reset to use by {d.strftime('%b')} {d.day}", _day(-5))
    assert load_limit_reset() == {}


def test_stale_cache_does_not_revive_old_reset():
    d = _day(3)
    _write(f"You have a limit reset to use by {d.strftime('%b')} {d.day}", _day(-365))
    assert load_limit_reset() == {}


@pytest.mark.parametrize(
    "text", ["Weekly reset used", "limit reset to use by Foo 12", "limit reset to use by Feb 31"]
)
def test_unusable_text(text):
    _write(text)
    assert load_limit_reset() == {}


def test_missing_or_broken_config():
    assert load_limit_reset() == {}
    claude_usage.CLAUDE_CONFIG.write_text("[]")
    assert load_limit_reset() == {}
    claude_usage.CLAUDE_CONFIG.write_text("{broken")
    assert load_limit_reset() == {}


@pytest.fixture
def snapshot(tmp_path):
    """Announced reset plus a usage snapshot; write(left=...) sets it up, with optional live data."""
    now = time.time()
    fetched, window_end = now - 3600, now + 86400
    desktop, statusline = tmp_path / "desktop.json", tmp_path / "rl.json"

    def write(
        left=1,
        sd=None,
        sd_at=now,
        sd_org="org",
        live=None,
        live_at=now,
        live_end=window_end,
        account="me",
        **extra,
    ):
        d = _day(3)
        grants = [] if left is None else [{"resets_left": left}]
        cfg = {
            "cachedFeatureFlags": {"x": f"You have a limit reset to use by {d.strftime('%b')} {d.day}"},
            "oauthAccount": {"accountUuid": account, "organizationUuid": "org"},
            "cachedUsageUtilization": {
                "fetchedAtMs": fetched * 1000,
                "accountUuid": "me",
                "utilization": {
                    "seven_day": {
                        "utilization": 99,
                        "resets_at": datetime.fromtimestamp(window_end, timezone.utc).isoformat(),
                    },
                    "cedar_ember": {"grants": grants},
                    **extra,
                },
            },
        }
        if extra.get("cedar_ember") == "missing":
            del cfg["cachedUsageUtilization"]["utilization"]["cedar_ember"]
        claude_usage.CLAUDE_CONFIG.write_text(json.dumps(cfg), encoding="utf-8")
        if sd is not None:
            desktop.write_text(json.dumps({"samples": [{"t": sd_at * 1000, "org": sd_org, "u": {"sd": sd}}]}))
        if live is not None:
            updated = datetime.fromtimestamp(live_at, timezone.utc).isoformat()
            seven_day = {"used_percentage": live, "resets_at": live_end}
            statusline.write_text(json.dumps({"updated_at": updated, "seven_day": seven_day}))

    with (
        patch("claude_usage.DESKTOP_USAGE_HISTORY", desktop),
        patch("claude_usage.RATE_LIMITS_CACHE", statusline),
    ):
        yield write


@pytest.mark.parametrize(
    "kwargs",
    [
        {"left": 0},
        {"left": None},
        {"cedar_ember": None},  # what Claude Code writes once no reset is left
        {"sd": 1},  # Desktop saw weekly usage drop
        {"live": 35},  # statusline did
    ],
)
def test_used_reset_is_hidden(snapshot, kwargs):
    snapshot(**kwargs)
    assert load_limit_reset() == {}


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"cedar_ember": "missing"},  # Claude Code version without this field
        {"sd": 99, "live": 98},  # no real drop
        {"left": 2, "sd": 1},  # another one left
        {"sd": 1, "sd_at": time.time() - 7200},  # older than the snapshot
        {"sd": 1, "sd_at": time.time() + 2 * 86400},  # next weekly window
        {"sd": 1, "sd_org": "other"},
        {"live": 35, "live_at": time.time() - 7200},
        {"live": 1, "live_end": time.time() + 8 * 86400},  # next weekly window
        {"left": 0, "account": "other"},  # snapshot of another account
    ],
)
def test_unused_reset_is_shown(snapshot, kwargs):
    snapshot(**kwargs)
    assert load_limit_reset() != {}


def test_hint_shown_and_dismissed_per_reset(qapp, tmp_path):
    with (
        patch("claude_usage.PROJECTS_DIR", tmp_path),
        patch("claude_usage.STATS_CACHE", tmp_path / "none.json"),
        patch("claude_usage.SETTINGS_CACHE", tmp_path / "settings.json"),
    ):
        win = UsageWindow()
        deadline = time.monotonic() + 3
        while win._refreshing and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.02)
        assert not win._refreshing
        assert win._reset_row.isHidden()

        win._limit_reset = {"id": "2026-12-24", "label": "Dec 24"}
        win._apply_refresh({}, 0, {})
        assert not win._reset_row.isHidden()
        assert "Dec 24" in win._reset_btn.text()

        win._reset_dismiss_btn.click()
        win._apply_refresh({}, 0, {})
        assert win._reset_row.isHidden()

        win._limit_reset = {"id": "2027-03-01", "label": "Mar 1"}
        win._apply_refresh({}, 0, {})
        assert not win._reset_row.isHidden()
        win.close()
