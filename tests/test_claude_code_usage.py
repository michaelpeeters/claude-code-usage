"""Claude Code's own usage snapshot (~/.claude.json) as a rate-limit source."""

import importlib
import json
import os
import time
from datetime import datetime, timezone

import pytest


@pytest.fixture(params=["claude_usage", "claude_usage_cli"])
def mod(request, tmp_path, monkeypatch):
    m = importlib.import_module(request.param)
    monkeypatch.setattr(m, "CLAUDE_CONFIG", tmp_path / ".claude.json")
    monkeypatch.setattr(m, "RATE_LIMITS_CACHE", tmp_path / "rate-limits-cache.json")
    monkeypatch.setattr(m, "DESKTOP_USAGE_HISTORY", tmp_path / "plan-usage-history.json")
    return m


NOW = int(time.time())
RESET = NOW + 86400


def _snapshot(mod, fetched, pct=22, account="a", suffix="+00:00"):
    reset = datetime.fromtimestamp(RESET, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + suffix
    cfg = {
        "oauthAccount": {"accountUuid": "a"},
        "cachedUsageUtilization": {
            "fetchedAtMs": fetched * 1000,
            "accountUuid": account,
            "utilization": {
                "five_hour": {"utilization": 0, "resets_at": None},
                "seven_day": {"utilization": pct, "resets_at": reset},
                "seven_day_opus": None,
            },
        },
    }
    mod.CLAUDE_CONFIG.write_text(json.dumps(cfg), encoding="utf-8")


def _statusline(mod, written, pct=5):
    mod.RATE_LIMITS_CACHE.write_text(
        json.dumps({"seven_day": {"used_percentage": pct, "resets_at": RESET}, "extra_usage": {"x": 1}})
    )
    os.utime(mod.RATE_LIMITS_CACHE, (written, written))


@pytest.mark.parametrize("suffix", ["+00:00", "Z"])
def test_snapshot_alone(mod, suffix):
    _snapshot(mod, NOW, suffix=suffix)
    assert mod.load_combined_rate_limits() == {
        "five_hour": {"used_percentage": 0.0, "source": "claude-code"},
        "seven_day": {"used_percentage": 22.0, "source": "claude-code", "resets_at": RESET},
    }


def test_newer_snapshot_replaces_stale_statusline(mod):
    _statusline(mod, NOW - 2 * 86400)
    _snapshot(mod, NOW)
    rl = mod.load_combined_rate_limits()
    assert rl["seven_day"]["used_percentage"] == 22
    assert rl["extra_usage"] == {"x": 1}


def test_newer_statusline_wins(mod):
    _snapshot(mod, NOW - 600)
    _statusline(mod, NOW, pct=23)
    assert mod.load_combined_rate_limits()["seven_day"]["used_percentage"] == 23


def test_newer_desktop_sample_wins(mod):
    _snapshot(mod, NOW - 600)
    sample = {"t": (NOW - 60) * 1000, "u": {"sd": 24}}
    mod.DESKTOP_USAGE_HISTORY.write_text(json.dumps({"samples": [sample]}))
    entry = mod.load_combined_rate_limits()["seven_day"]
    assert entry == {"used_percentage": 24.0, "source": "desktop", "resets_at": RESET}


def test_other_account_ignored(mod):
    _snapshot(mod, NOW, account="b")
    assert mod.load_combined_rate_limits() == {}


@pytest.mark.parametrize("content", ["{broken", "[]", "{}", '{"cachedUsageUtilization": null}'])
def test_bad_config_ignored(mod, content):
    mod.CLAUDE_CONFIG.write_text(content)
    assert mod.load_combined_rate_limits() == {}
