from datetime import datetime, timedelta, timezone
import json
import sqlite3
from urllib.request import urlopen

from claude_usage_manager import network_counters, network_diagnostics, network_service, network_system
from claude_usage_manager.local_api import LocalApiServer
from claude_usage_manager.network_pulse import evaluate

NOW = datetime(2026, 12, 6, 12, tzinfo=timezone.utc)


def snapshot(stamp, tick, *, sent, retrans=0, rx_error=0, rx_drop=0, interfaces=True, link=1):
    return {
        "observed_at": stamp.isoformat(timespec="milliseconds"), "uptime_ms": tick,
        "tcp": {"ipv4": {"sent_segments": sent, "retransmitted_segments": retrans,
                         "connection_attempt_failures": 0, "established_resets": 0,
                         "active_opens": sent // 6, "passive_opens": 0}, "ipv6": None},
        "interfaces": {"if1": {"kind": "physical", "status": link, "counters": {
            "rx_unicast": sent, "rx_other": 0, "tx_unicast": sent, "tx_other": 0,
            "rx_error": rx_error, "tx_error": 0, "rx_drop": rx_drop, "tx_drop": 0,
        }}} if interfaces else None,
    }


def series(*, sent=200, retrans=0, rx_error=0, rx_drop=0):
    points = [
        snapshot(NOW - timedelta(seconds=30 * (20 - i)), 500_000 + 30_000 * i,
                 sent=sent*i, retrans=retrans*i, rx_error=rx_error*i, rx_drop=rx_drop*i)
        for i in range(21)
    ]
    return points, [network_system.interval_deltas(a, b, 30) for a, b in zip(points, points[1:])]


def test_correct_denominators_and_no_traffic():
    points, deltas = series(sent=990, retrans=10, rx_error=5, rx_drop=5)
    current = network_system.window(deltas, NOW, 5)
    assert network_system.measurements(current["ipv4"])["retransmission_ratio"] == 0.01
    assert network_system.measurements(current["if1"])["rx_discard_ratio"] == 0.005
    points, deltas = series(sent=0)
    assert network_system.system_health(deltas, points[-1])["level"] == "gray"


def test_windows_require_stable_traffic_evidence_and_support_recovery():
    samples, deltas = series(sent=9000)
    assert network_system.system_health(deltas, samples[-1])["level"] == "green"
    samples, deltas = series(sent=5, retrans=1)
    assert network_system.system_health(deltas, samples[-1])["level"] == "gray"
    samples, deltas = series(sent=500, retrans=12)
    yellow = network_system.system_health(deltas, samples[-1])
    assert (yellow["level"], yellow["reason"]) == ("yellow", "retransmissions")
    samples, deltas = series(sent=500, retrans=40)
    red = network_system.system_health(deltas, samples[-1])
    assert (red["level"], red["source"]) == ("red", "ipv4")
    assert network_system.system_health(deltas[-10:], samples[-1])["level"] == "gray"
    clean, no_events = series()
    assert network_system.system_health(no_events, clean[-1], red)["recovering"]
    red["confirmed_at"] = (NOW - timedelta(minutes=6)).isoformat()
    assert network_system.system_health(no_events, clean[-1], red)["level"] == "green"
    samples, deltas = series(sent=500, rx_error=36)
    result = network_system.system_health(deltas, samples[-1])
    assert (result["level"], result["reason"], result["source"]) == ("red", "interface_rx", "if1")


def test_wrap_reset_reboot_and_interface_change():
    assert network_system.counter_delta(2**32-12, 9, 32, 30) == 21
    assert network_system.counter_delta(123, 9, 32, 30) is None
    assert network_system.counter_delta(2**64-3, 5, 64, 30) == 8
    a = snapshot(NOW-timedelta(seconds=30), 100_000, sent=10_000)
    b = snapshot(NOW, 130_000, sent=10_200)
    assert network_system.continuous(a, b, 30) == 30
    b["uptime_ms"] = 200
    assert network_system.continuous(a, b, 30) is None
    b["uptime_ms"] = 130_000
    b["observed_at"] = (NOW+timedelta(minutes=8)).isoformat()
    assert network_system.continuous(a, b, 30) is None
    removed = b["interfaces"].pop("if1")
    b["interfaces"]["if2"] = dict(removed, status=2)
    delta = network_system.interval_deltas(a, b, 30)
    assert set(delta["sources"]) == {"ipv4"}
    assert {(e["interface"], e["before"], e["after"]) for e in delta["changes"]} == {
        ("if1", 1, None), ("if2", None, 2),
    }


def test_system_alert_overrides_missing_agent_reports_and_stales():
    points, deltas = series(sent=500, retrans=40)
    system = network_system.system_health(deltas, points[-1])
    data = {"status": "sample_unavailable", "system": system, "incidents": []}
    pulse = evaluate(data, now=NOW)
    assert pulse.level == "red" and pulse.origin == "system" and pulse.agent is None
    assert evaluate(data, now=NOW+timedelta(minutes=3)).level == "gray"
    assert evaluate({**data, "status": "disabled"}, now=NOW).level == "gray"


def test_named_native_tcp_fields_and_not_supported():
    def fake(ptr, family):
        if family == network_diagnostics.AF_INET6:
            return 50
        ptr.contents.dwOutSegs = 4045
        ptr.contents.dwRetransSegs = 125
        ptr.contents.dwEstabResets = 12
        return 0
    output = network_counters.system_tcp_counters(platform="win32", reader=fake)
    assert output["ipv4"]["sent_segments"] == 4045
    assert output["ipv4"]["retransmitted_segments"] == 125
    assert output["ipv4"]["established_resets"] == 12
    assert output["ipv6"] is None
    assert network_counters.interface_counters(b"test", platform="darwin") is None


def test_additive_migration_reopen_health_and_local_history(tmp_path):
    s = network_service
    s.write_config(tmp_path, True)
    db = tmp_path / s.DB_NAME
    old = network_diagnostics.collect(lambda: {}, lambda _: [])
    old["observed_at"] = (NOW - timedelta(days=1)).isoformat(timespec="milliseconds")
    s.store_retained(tmp_path, old, now=NOW)
    legacy = s.history(tmp_path, hours=48, now=NOW)
    assert legacy["schema_version"] == 1 and legacy["samples"] == 1
    key = s.network_system_history.identity_key(db)
    assert s.network_system_history.identity_key(db) == key and len(key) == 32
    points, _ = series(sent=500, retrans=40)
    for data in points:
        old["observed_at"] = data["observed_at"]
        s.store_retained(tmp_path, old, now=NOW, system=data)
    reopened = s.history(tmp_path, hours=48, now=NOW)
    assert reopened["schema_version"] == 1 and reopened["samples"] == 22
    assert reopened["system"]["health"]["level"] == "red"
    assert reopened["system"]["alerts"][0]["reason"] == "retransmissions"
    assert len({a["level"] for a in reopened["system"]["alerts"]}) == len(reopened["system"]["alerts"])
    assert reopened["system"]["windows"]["5"]["current"]["ipv4"]["seconds"] == 300
    assert s.read_pulse(tmp_path, now=NOW).level == "gray"  # legacy TCP counters are reference only
    assert "uptime_ms" not in json.dumps(reopened["system"]) and "InterfaceGuid" not in json.dumps(reopened)
    server = LocalApiServer(lambda: {}, port=0, network=lambda: s.history(tmp_path, hours=48, now=NOW))
    server.start()
    try:
        with urlopen(server.base_url + "/v1/network", timeout=3) as response:
            payload = json.load(response)
    finally:
        server.stop()
    assert payload == reopened
    with sqlite3.connect(db) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
