from datetime import datetime, timedelta, timezone
import os

from claude_usage_manager import network_incidents as incidents, network_system as system
from claude_usage_manager.network_pulse import evaluate

NOW = datetime(2026, 12, 6, 13, 28, 45, 600000, tzinfo=timezone.utc)


def points(*, retrans=84, resets=223, fails=315):
    rows = []
    for index in range(20):
        counts = {
            "sent_segments": 152259 // 10 + (1 if index % 10 < 9 else 0),
            "retransmitted_segments": retrans // 10 + (1 if index % 10 < retrans % 10 else 0),
            "connection_attempt_failures": fails // 10 + (1 if index % 10 < fails % 10 else 0),
            "established_resets": resets // 10 + (1 if index % 10 < resets % 10 else 0),
            "active_opens": 325 + (1 if index % 10 < 2 else 0),
            "passive_opens": 57 + (1 if index % 10 < 9 else 0),
        }
        when = NOW - timedelta(seconds=30 * (19 - index))
        rows.append({"observed_at": when.isoformat(), "seconds": 30.0766, "changes": [],
                     "sources": {"ipv4": {"kind": "tcp", "counts": counts}}})
    return rows


def evidence(rows=None, *, reference=None):
    rows = points() if rows is None else rows
    latest = {"observed_at": NOW.isoformat(), "interfaces": {}, "tcp": {"ipv4": {"reported": True}}}
    return system.system_health(rows, latest, references={"ipv4": reference or []})


def test_real_control_window_counter_activity_is_not_a_confirmed_fault():
    actual = evidence()
    assert actual["level"] == "gray"
    assert actual["confidence"] == "counter_only"
    assert actual["evidence"]["established_resets"] == 223
    assert actual["evidence"]["connection_attempt_failures"] == 315
    assert actual["evidence"]["transmitted_segments"] == 152343
    assert actual["evidence"]["retransmission_ratio"] < 0.00056
    state = evaluate({"status": "collecting", "latest": {"status": "ok"}, "system": actual}, now=NOW)
    assert state.origin == "system" and state.agent is None and state.level == "gray"
    assert {finding["reason"] for finding in state.findings} == {"connection_resets", "connection_failures"}


def test_baseline_uses_similar_volume_and_resists_outliers():
    normal = [{
        "bucket": (NOW-timedelta(minutes=(40-index)*20)).isoformat(), "segments": 150_000,
        "seconds": 300, "established_resets": 200 if index < 38 else 20_000,
        "connection_attempt_failures": 300,
    } for index in range(40)]
    profile = system.counter_profile(normal, 152259, "established_resets")
    assert profile["ready"] and profile["median"] < 2 and profile["upper"] < 3
    assert not system.counter_profile(normal, 1_000_000, "established_resets")["ready"]
    assert evidence(reference=normal)["level"] == "gray"  # independent interface coverage is absent
    spike = evidence(points(resets=650), reference=normal)
    assert spike["level"] == "yellow" and spike["reason"] == "connection_resets"
    assert spike["confidence"] == "baseline_deviation"


def test_separate_problems_and_coverage_share_one_diagnostic_state():
    sys_status = evidence(points(retrans=10_000))
    def item(agent, category, minute):
        return {"agent": agent, "category": category,
                "observed_at": (NOW-timedelta(minutes=minute)).isoformat()}
    agent_events = [item("codex", "timeout", i) for i in range(4)]
    data = {"latest": {"observed_at": NOW.isoformat(), "status": "ok"},
            "status": "collecting", "incidents": [*agent_events, item("grok", "http_429", 1)],
            "incident_scan": {"until": NOW.isoformat(), "coverage": [{"status": "partial"}]},
            "system": sys_status}
    state = evaluate(data, now=NOW)
    assert state.level == "red" and state.origin == "system"
    assert state.collector_status == "collecting" and state.coverage[0]["status"] == "partial"
    assert {"transport", "quota", "retransmissions"} <= {x["reason"] for x in state.findings}
    only_agent = evaluate({**data, "system": {}}, now=NOW)
    assert (only_agent.level, only_agent.agent, only_agent.category) == ("yellow", "codex", "timeout")
    assert evaluate({**data, "incidents": []}, now=NOW).level == "red"


def test_cli_source_and_inactive_coverage(tmp_path):
    old = {"source": "antigravity_main", "status": "stale", "last": NOW.isoformat()}
    assert incidents._augment_coverage(old, False)["status"] == "inactive"
    assert incidents._augment_coverage(old, True)["status"] == "stale"
    assert incidents._augment_coverage({"source": "codex", "status": "available"})["status"] == "no_events"
    logs = tmp_path / "log"
    logs.mkdir()
    log = logs / "cli-test.log"
    stamp = NOW - timedelta(seconds=10)
    prefix = stamp.strftime("E%m%d %H:%M:%S") + ".001111 12 "
    log.write_text(prefix+"transport.go:42] connection reset by peer\n"
                   +prefix+"conversation.go:42] connection reset by peer\n", encoding="utf-8")
    os.utime(log, (NOW.timestamp(), NOW.timestamp()))
    status, records = incidents.antigravity_cli_source(tmp_path, NOW-timedelta(minutes=5), NOW)
    assert status["status"] == "partial" and status["matched"] == 1
    assert len(records) == 1 and records[0]["category"] == "connection_reset"
    assert "path" not in status and "message" not in records[0]
