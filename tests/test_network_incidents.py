import datetime as dt
import json
import os
import sqlite3
from pathlib import Path

from claude_usage_manager import network_incidents as ni
from claude_usage_manager import network_diagnostics as nd

NOW = dt.datetime(2026, 12, 5, 18, 0, tzinfo=dt.timezone.utc)
SINCE = NOW - dt.timedelta(hours=1)


def test_text_source_explicit_signals_and_no_raw_content(tmp_path):
    path = tmp_path / "main.log"
    path.write_text(
        "2026-12-05T17:10:00Z [info] ECONNRESET ignore info\n"
        "2026-12-05T17:11:00Z [error] ECONNRESET token=SECRET_SENTINEL\n"
        "[2026-12-05T17:12:00Z] [warn] status code: 429 account PRIVATE_SENTINEL\n"
        "2026-12-05T16:00:00Z [error] ENOTFOUND outside window\n"
        "2026-12-05T17:15:00Z [error] random number 403\n"
        "2026-12-05T17:16:00Z [error] ECONNREFUSED incomplete",
        encoding="utf-8",
    )
    coverage, events = ni.text_source(path, "claude", "test", SINCE, NOW)
    assert coverage["status"] == "available"
    assert [e["category"] for e in events] == ["connection_reset", "http_429"]
    output = json.dumps([coverage, events])
    assert "SECRET_SENTINEL" not in output and "PRIVATE_SENTINEL" not in output
    assert "ECONNRESET" not in output


def test_stale_missing_and_truncated_are_not_success(tmp_path):
    path = tmp_path / "main.log"
    assert ni.text_source(path, "claude", "test", SINCE, NOW)[0]["status"] == "unavailable"
    path.write_text("2026-12-03T17:00:00Z [error] ECONNRESET\n")
    assert ni.text_source(path, "claude", "test", SINCE, NOW)[0]["status"] == "stale"
    path.write_text("x" * 200 + "\n2026-12-05T17:10:00Z [warn] ECONNRESET\n")
    coverage, events = ni.text_source(path, "claude", "test", SINCE, NOW, max_tail=80)
    assert coverage["status"] == "partial"
    assert len(events) == 1


def test_codex_source_only_known_targets_and_classified_columns(tmp_path):
    path = tmp_path / "logs.sqlite"
    with sqlite3.connect(path) as c:
        c.execute("CREATE TABLE logs(ts INTEGER,level TEXT,target TEXT,feedback_log_body TEXT)")
        t = int(NOW.timestamp()) - 60
        c.executemany("INSERT INTO logs VALUES (?,?,?,?)", [
            (t, "WARN", ni.CODEX_TARGETS[0], "websocket disconnected token=SECRET_SENTINEL"),
            (t, "ERROR", ni.CODEX_TARGETS[1], "status code: 503 PRIVATE_SENTINEL"),
            (t, "INFO", ni.CODEX_TARGETS[0], "ECONNRESET"),
            (t, "WARN", "codex_otel::auth_storage", "ECONNRESET"),
            (t, "WARN", ni.CODEX_TARGETS[0], "unknown error 429"),
            (t-7200, "ERROR", ni.CODEX_TARGETS[0], "ETIMEDOUT"),
        ])
    before = path.read_bytes()
    coverage, events = ni.codex_source(path, SINCE, NOW)
    assert coverage["status"] == "available"
    assert sorted(e["category"] for e in events) == ["disconnected", "http_503"]
    assert "SENTINEL" not in json.dumps([coverage, events])
    assert path.read_bytes() == before


def test_correlation_keeps_unknown_and_never_assigns_cause():
    when = NOW - dt.timedelta(minutes=5)
    event = ni._event("claude", "test", when, "error", "timeout")
    sample = {"observed_at": ni._iso(when-dt.timedelta(seconds=8)), "status": "partial",
              "agents": {"claude": {"processes": 2, "ipv4": {"states": {"established": 4}}, "ipv6": None}}}
    far = {**sample, "observed_at": ni._iso(when+dt.timedelta(minutes=10))}
    item = ni.correlate([event], [sample, far])[0]
    assert item["association"] == "temporal_only"
    assert item["network_observations"]["before"]["ipv4_established"] == 4
    assert item["network_observations"]["before"]["ipv6_established"] is None
    assert "after" not in item["network_observations"]
    assert ni.correlate([event], [far])[0]["association"] == "no_nearby_sample"


def test_report_reads_existing_pilot_without_modification(tmp_path):
    db = tmp_path / "pilot.sqlite3"
    sample = nd.collect(lambda: {}, lambda _: [])
    sample["observed_at"] = ni._iso(NOW-dt.timedelta(minutes=10))
    nd.store(db, sample)
    before = db.read_bytes()
    report = ni.incident_report(hours=1, db=db, now=NOW, home=tmp_path, local=tmp_path, roaming=tmp_path)
    assert report["network_samples"] == 1
    assert report["matched_events"] == 0
    assert all(c["status"] in {"unavailable", "not_configured"} for c in report["coverage"])
    assert db.read_bytes() == before

def test_grok_technical_only_and_never_context(tmp_path):
    path = tmp_path / "unified.jsonl"
    items = [
        {"ts":"2026-12-05T16:00:00Z","lvl":"info","src":"shell","msg":"startup"},
        {"ts":"2026-12-05T17:10:00Z","lvl":"warn","src":"shell","msg":"ECONNRESET","ctx":{"secret":"SECRET_SENTINEL"}},
        {"ts":"2026-12-05T17:11:00Z","lvl":"error","src":"grok-pager","msg":"unrelated error","ctx":{"message":"ECONNREFUSED"}},
        {"ts":"2026-12-05T17:12:00Z","lvl":"error","src":"unrecognized","msg":"ETIMEDOUT"},
        {"ts":"2026-12-05T17:13:00Z","lvl":"info","src":"shell","msg":"ETIMEDOUT"},
    ]
    path.write_text("\n".join(json.dumps(r) for r in items)+"\n",encoding="utf-8")
    status, events = ni.grok_source(path, SINCE, NOW)
    assert status["status"] == "available"
    assert len(events) == 1 and events[0]["category"] == "connection_reset"
    assert "SENTINEL" not in json.dumps([status,events])


def test_antigravity_selected_service_errors_and_custom_technical_log(tmp_path):
    profile = tmp_path / "custom-profile"
    logs = profile / "log"
    logs.mkdir(parents=True)
    cli = logs / "cli-test.log"
    custom = tmp_path / "explicit.log"
    stamp = (NOW - dt.timedelta(seconds=10)).strftime("W%m%d %H:%M:%S") + ".001111 12 "
    cli.write_text(stamp + "aicode_fallback.go:117] context deadline exceeded PRIVATE_ERROR\n"
                   + stamp + "conversation.go:22] status code: 429 PRIVATE_PROMPT\n", encoding="utf-8")
    custom.write_text(stamp + "http_client.go:2] HTTP 503 PRIVATE_ACCOUNT\n", encoding="utf-8")
    for path in (cli, custom):
        os.utime(path, (NOW.timestamp(), NOW.timestamp()))
    status, events = ni.antigravity_cli_source(profile, SINCE, NOW, extra_log=custom)
    assert (status["status"], status["connection"], status["matched"]) == ("partial", "available", 2)
    assert {event["category"] for event in events} == {"timeout", "http_503"}
    assert "PRIVATE" not in json.dumps([status, events])
