"""Native Grok Build weekly quota, using only synthetic local log fixtures."""
from __future__ import annotations

import datetime as dt
import json
import subprocess

import pytest

from claude_usage_manager import grok_provider as grok
from claude_usage_manager.grok_provider import fetch_grok_quota, parse_billing_event


def event(start, end, observed, percent=7.25, unified=True, period_type="USAGE_PERIOD_TYPE_WEEKLY"):
    return json.dumps({
        "ts": observed.isoformat(),
        "msg": "billing: fetched credits config",
        "ctx": {
            "subscriptionTier": "SuperGrok",
            "config": {
                "isUnifiedBillingUser": unified,
                "creditUsagePercent": percent,
                "currentPeriod": {"type": period_type, "start": start.isoformat(), "end": end.isoformat()},
            },
        },
    })


def test_native_weekly_source_and_reset(tmp_path):
    now = dt.datetime(2026, 11, 8, 13, 0, tzinfo=dt.timezone.utc)
    start = now - dt.timedelta(hours=4)
    end = start + dt.timedelta(days=7)
    log = tmp_path / "unified.jsonl"
    log.write_text(event(start, end, now - dt.timedelta(minutes=1)), encoding="utf-8")
    result = fetch_grok_quota(log, now=now)
    assert result.provider == "grok"
    assert result.source == "grok:local-billing-log"
    assert result.weekly == 7.25
    assert result.weekly_resets_at == end
    assert result.main_window_id == "grok:weekly"
    assert result.window("grok:weekly").window_minutes == 10080
    assert result.fallback_source == ""


def test_stale_snapshot_is_identified_not_live(tmp_path):
    now = dt.datetime(2026, 11, 8, 13, 0, tzinfo=dt.timezone.utc)
    start = now - dt.timedelta(days=1)
    log = tmp_path / "unified.jsonl"
    log.write_text(event(start, start + dt.timedelta(days=7), now - dt.timedelta(hours=1)), encoding="utf-8")
    result = fetch_grok_quota(log, now=now)
    assert not result.has_data()
    assert "устарел" in result.error


def test_expired_and_invalid_events_never_display_as_live(tmp_path):
    now = dt.datetime(2026, 11, 8, 13, 0, tzinfo=dt.timezone.utc)
    start = now - dt.timedelta(days=8)
    log = tmp_path / "unified.jsonl"
    log.write_text(
        event(start, start + dt.timedelta(days=7), now - dt.timedelta(days=2)) + "\n"
        + event(now, now + dt.timedelta(days=7), now, percent=101) + "\n"
        + event(now, now + dt.timedelta(days=7), now, unified=False),
        encoding="utf-8",
    )
    result = fetch_grok_quota(log, now=now)
    assert not result.has_data()
    assert result.error
    assert parse_billing_event("not JSON", now) is None


@pytest.fixture
def usage_command(monkeypatch, tmp_path):
    executable = tmp_path / "grok"
    monkeypatch.setattr(grok, "grok_cli", lambda: executable)
    monkeypatch.setattr(grok, "log_path", lambda: tmp_path / "unified.jsonl")
    grok.reset_cli_cache()

    def install(*replies):
        calls = []
        pending = iter(replies)

        def run(command, **kwargs):
            assert command == [str(executable), "usage", "--json"]
            assert kwargs["timeout"] > 0 and kwargs["capture_output"]
            calls.append(command)
            code, payload, stderr = next(pending)
            return subprocess.CompletedProcess(command, code, json.dumps(payload), stderr)

        monkeypatch.setattr(grok, "run_hidden", run)
        return calls

    yield install
    grok.reset_cli_cache()


def test_usage_command_reports_exhausted_quota_and_reloads_after_reset(usage_command, monkeypatch):
    reset = dt.datetime(2026, 12, 6, 12, 23, 41, tzinfo=dt.timezone.utc)
    calls = usage_command(
        (0, {"status": "ok", "period": "weekly", "usedPercent": 100, "resetsAt": reset.isoformat()}, ""),
        (0, {"status": "ok", "period": "weekly", "usedPercent": 0,
             "resetsAt": (reset + dt.timedelta(days=7)).isoformat()}, ""),
    )

    def forbidden():
        pytest.fail("Штатный ответ Grok не требует старого запроса")

    monkeypatch.setattr(grok, "read_billing_from_cli", forbidden)
    moment = reset - dt.timedelta(seconds=1)
    exhausted = fetch_grok_quota(now=moment)
    assert exhausted.weekly == 100 and exhausted.weekly_resets_at == reset
    assert exhausted.updated_at == moment
    assert fetch_grok_quota(now=moment).weekly == 100
    assert len(calls) == 1
    assert fetch_grok_quota(now=reset).weekly == 0
    assert len(calls) == 2


@pytest.mark.parametrize("code,payload,stderr,legacy", [
    (2, None, "error: unrecognized subcommand 'usage'\n", True),
    (1, None, "background service unavailable\n", False),
    (0, {"status": "ok", "period": "monthly", "usedPercent": 0}, "", False),
    (0, {"status": "unavailable", "period": "weekly", "usedPercent": 0}, "", False),
])
def test_usage_command_falls_back_to_old_request_only_when_unsupported(
        usage_command, monkeypatch, code, payload, stderr, legacy):
    calls = usage_command((code, payload, stderr))
    now = dt.datetime(2026, 12, 3, 19, 0, tzinfo=dt.timezone.utc)
    start = now - dt.timedelta(days=2)
    reset = start + dt.timedelta(days=7)
    legacy_calls = []

    def read_old_quota():
        legacy_calls.append(1)
        return {"config": json.loads(event(start, reset, now))["ctx"]["config"]}

    monkeypatch.setattr(grok, "read_billing_from_cli", read_old_quota)
    snapshot = fetch_grok_quota(now=now)
    assert len(calls) == 1
    assert bool(legacy_calls) is legacy
    assert snapshot.has_data() is legacy
    assert bool(snapshot.error) is not legacy
