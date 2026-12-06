from datetime import datetime, timedelta, timezone
import json

from claude_usage_manager.network_diagnostics import collect
from claude_usage_manager.network_incidents import classify
from claude_usage_manager.network_pulse import evaluate
from claude_usage_manager.network_service import read_pulse, retain_incidents, store_retained, write_config

NOW = datetime(2026, 12, 6, 11, 0, tzinfo=timezone.utc)


def event(minutes, agent="codex", category="timeout"):
    return {
        "observed_at": (NOW - timedelta(minutes=minutes)).isoformat(timespec="milliseconds"),
        "agent": agent, "category": category, "source": "test", "severity": "warning",
    }


def evidence(events=(), coverage="available"):
    return {
        "status": "collecting", "latest": {"status": "ok"},
        "incident_scan": {"until": NOW.isoformat(), "coverage": [{"status": coverage}]},
        "incidents": events,
    }


def test_pulse_uses_only_distinct_confirmed_transport_events():
    assert evaluate(evidence(), now=NOW).level == "green"
    events = [event(i, category=category) for i in range(8)
              for category in ("http_401", "http_403", "http_429", "http_503", "http_504")]
    assert evaluate(evidence(events), now=NOW).level == "green"
    assert evaluate(evidence([event(1)] * 8), now=NOW).level == "gray"
    warning = evaluate(evidence([event(i) for i in range(3)]), now=NOW)
    assert (warning.level, warning.agent, warning.category, warning.events) == ("yellow", "codex", "timeout", 3)
    assert classify("HTTP 504 while upstream connection timed out") == "http_504"


def test_pulse_concentration_multi_agent_and_hysteresis():
    assert evaluate(evidence([event(i) for i in range(6)]), now=NOW).level == "red"
    events = [event(i, agent=agent) for i in range(3) for agent in ("codex", "grok")]
    serious = evaluate(evidence(events), now=NOW)
    assert serious.level == "red" and serious.agent is None
    cooling = evaluate(evidence([event(i) for i in (3, 4, 5, 6, 7, 17)]), now=NOW)
    assert (cooling.level, cooling.reason, cooling.minutes) == ("red", "cooldown", 20)
    assert evaluate(evidence([event(i) for i in (3, 4, 5, 6, 7, 22)]), now=NOW).level == "yellow"


def test_insufficient_coverage_and_staleness_never_look_healthy():
    assert evaluate(evidence(coverage="partial"), now=NOW).reason == "partial"
    assert evaluate(evidence(coverage="unavailable"), now=NOW).level == "gray"
    assert evaluate(evidence(coverage="not_configured"), now=NOW).reason == "coverage"
    for state in ("disabled", "waiting", "stale", "sample_unavailable", "read_error"):
        assert evaluate({**evidence(), "status": state}, now=NOW).level == "gray"


def test_pulse_reads_retained_history_without_reopening_provider_logs(tmp_path):
    assert read_pulse(tmp_path, now=NOW).reason == "disabled"
    write_config(tmp_path, True, interval_seconds=60)
    assert read_pulse(tmp_path, now=NOW).reason == "waiting"
    sample = collect(lambda: {}, lambda _family: [])
    sample["observed_at"] = NOW.isoformat(timespec="milliseconds")
    store_retained(tmp_path, sample, now=NOW)
    report = evidence()["incident_scan"]
    (tmp_path / "network-incidents-status.json").write_text(json.dumps(report), encoding="utf-8")
    assert read_pulse(tmp_path, now=NOW).reason == "system_coverage"
    retain_incidents(tmp_path, {"incidents": [event(i) for i in range(6)]})
    assert read_pulse(tmp_path, now=NOW).level == "red"
    assert read_pulse(tmp_path, now=NOW + timedelta(minutes=4)).level == "gray"
