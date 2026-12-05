import datetime as dt
import json
import sqlite3

from claude_usage_manager import network_diagnostics as nd
from claude_usage_manager import network_service as ns


def sample(stamp, *, count=2, unknown6=False):
    v = nd.collect(lambda: {1: "claude"}, lambda _: [])
    v["observed_at"] = stamp.isoformat(timespec="milliseconds")
    v["agents"]["claude"]["ipv4"]["states"] = {"established": count}
    if unknown6:
        v["status"] = "partial"
        v["agents"]["claude"]["ipv6"] = None
    return v


def test_opt_in_disabled_no_database(tmp_path):
    assert ns.read_config(tmp_path) == {"enabled": False, "interval_seconds": 30}
    worker = ns.NetworkCollector(tmp_path, sample_fn=lambda: (_ for _ in ()).throw(AssertionError()))
    worker.start()
    assert worker._thread is None
    assert ns.history(tmp_path)["status"] == "disabled"
    assert not (tmp_path / ns.DB_NAME).exists()


def test_config_rejects_invalid_and_keeps_interval(tmp_path):
    (tmp_path / ns.CONFIG_NAME).write_text(json.dumps({"enabled": "true", "interval_seconds": 18}))
    assert ns.read_config(tmp_path) == {"enabled": False, "interval_seconds": 18}
    ns.write_config(tmp_path, True)
    assert ns.read_config(tmp_path) == {"enabled": True, "interval_seconds": 18}
    ns.write_config(tmp_path, False)
    assert not ns.read_config(tmp_path)["enabled"]


def test_history_retention_and_unknown_aggregates(tmp_path):
    now = dt.datetime(2026, 12, 5, 18, 30, tzinfo=dt.timezone.utc)
    ns.write_config(tmp_path, True)
    ns.store_retained(tmp_path, sample(now-dt.timedelta(days=400)), now=now)
    ns.store_retained(tmp_path, sample(now-dt.timedelta(days=31)), now=now)
    ns.store_retained(tmp_path, sample(now-dt.timedelta(minutes=2), count=2), now=now)
    ns.store_retained(tmp_path, sample(now-dt.timedelta(minutes=1), count=6, unknown6=True), now=now)
    out = ns.history(tmp_path, now=now)
    assert out["samples"] == 2
    assert out["status"] == "collecting"
    v4 = next(row for row in out["hourly"] if row["agent"] == "claude" and row["family"] == "ipv4")
    v6 = next(row for row in out["hourly"] if row["agent"] == "claude" and row["family"] == "ipv6")
    assert (v4["samples"], v4["known"], v4["established_sum"], v4["established_min"], v4["established_max"]) == (2,2,8,2,6)
    assert (v6["samples"], v6["known"], v6["partial"], v6["established_sum"]) == (2,1,1,0)
    with sqlite3.connect(tmp_path / ns.DB_NAME) as c:
        assert c.execute("SELECT count(*) FROM samples").fetchone()[0] == 2
        assert c.execute("SELECT count(*) FROM network_hourly").fetchone()[0] == 16


def test_incident_retention_deduplicates_overlapping_scans(tmp_path):
    now = dt.datetime(2026, 12, 5, 18, 30, tzinfo=dt.timezone.utc)
    event = {"observed_at": now.isoformat(timespec="milliseconds"), "agent": "codex",
             "source": "codex_technical", "severity": "warn", "category": "timeout"}
    ns.store_retained(tmp_path, sample(now), now=now)
    ns.retain_incidents(tmp_path, {"incidents":[event,event]})
    ns.retain_incidents(tmp_path, {"incidents":[event]})
    rows = ns.history(tmp_path, now=now)["incidents"]
    assert len(rows) == 1 and rows[0]["occurrences"] == 2


def test_windows_single_writer(tmp_path):
    import sys
    import pytest
    if sys.platform != "win32":
        pytest.skip("Windows lock")
    with ns._writer_lock(tmp_path) as first:
        assert first
        with ns._writer_lock(tmp_path) as second:
            assert not second
    with ns._writer_lock(tmp_path) as later:
        assert later

def test_backend_network_endpoint_uses_existing_listener_and_defaults_off(tmp_path):
    import urllib.request
    from claude_usage_manager.backend import BackendService
    from claude_usage_manager.database import Database
    from claude_usage_manager.quota_monitor_model import cached_states
    from claude_usage_manager.utils import data_dir

    service = BackendService(port=0, db_factory=lambda: Database(tmp_path / "quota.db"),
                             refresh=cached_states)
    service.start()
    try:
        with urllib.request.urlopen(service.api.base_url + "/v1/network", timeout=3) as response:
            result = json.load(response)
        assert result["enabled"] is False
        assert result["status"] == "disabled"
        assert result["latest"] is None
        assert not (data_dir() / ns.DB_NAME).exists()
        assert service.network._thread is None
    finally:
        service.stop()


def test_worker_runs_only_when_opted_in_and_releases_lock(tmp_path):
    import sys
    import threading
    import pytest
    if sys.platform != "win32":
        pytest.skip("Windows collector")
    ns.write_config(tmp_path, True)
    called = threading.Event()
    def incident_fn(**kwargs):
        called.set()
        return {"since": "test", "until": "test", "coverage": [], "matched_events": 0,
                "details_truncated": False, "incidents": []}
    worker = ns.NetworkCollector(tmp_path,
        sample_fn=lambda: sample(dt.datetime.now(dt.timezone.utc)), incident_fn=incident_fn)
    worker.start()
    try:
        assert called.wait(5)
        assert ns.history(tmp_path)["samples"] == 1
    finally:
        worker.stop()
        ns.write_config(tmp_path, False)
    assert not worker._thread.is_alive()
    with ns._writer_lock(tmp_path) as acquired:
        assert acquired
