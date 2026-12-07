import json
import struct
from datetime import datetime, timezone
from urllib.request import Request, urlopen

from claude_usage_manager import network_active as active
from claude_usage_manager import network_browser as browser
from claude_usage_manager import network_probes as probes


def enable(folder, *names):
    settings = active.read_settings(folder)
    settings.update(enabled=True, categories={name: True for name in names})
    active.save_settings(folder, settings)
    return active.read_settings(folder)


def test_active_checks_are_off_until_consent(tmp_path):
    assert not active.report(tmp_path)["settings"]["enabled"]
    (tmp_path / active.CONFIG_NAME).write_text('{"enabled":true, "categories":{"internet":true}}')
    assert not active.report(tmp_path)["settings"]["enabled"]
    settings = enable(tmp_path, "internet")
    assert settings["enabled"] and settings["categories"]["internet"]
    assert not settings["categories"]["services"]


def test_route_changes_separate_results_and_pulse(tmp_path):
    enable(tmp_path, "internet", "ipv4")
    first = active._open_route(tmp_path, "route-1", 50)
    active._append(tmp_path, first, "ipv4", 50, 140, 0, {"status": "ok", "address": "192.0.2.1"})
    active._append(tmp_path, first, "internet", 55, 115, 0, {"status": "ok", "confirmations": 1})
    now = datetime.fromtimestamp(60, timezone.utc)
    assert active.pulse_state(tmp_path, "route-1", now)["status"] == "ok"
    assert active.pulse_state(tmp_path, "route-2", now)["status"] == "pending"
    second = active._open_route(tmp_path, "route-2", 60)
    assert second != first
    assert active.report(tmp_path)["jobs"] == {}
    assert active.report(tmp_path, details=True)["address_history"]["ipv4"] == [{"at": 50, "address": "192.0.2.1"}]
    assert active._open_route(tmp_path, "route-1", 60) > second


def test_no_false_outage_when_one_independent_endpoint_answers(monkeypatch):
    def fake_http(url, method):
        assert method == "HEAD"
        return {"status": "dns"} if "microsoft" in url else {"status": "ok", "code": 200, "ms": 100}

    monkeypatch.setattr(probes, "http", fake_http)
    result = active._internet()
    assert (result["status"], result["ms"]) == ("ok", 100)


def test_manual_request_respects_failure_backoff_and_does_not_repeat(tmp_path, monkeypatch):
    settings = enable(tmp_path, "internet")
    worker = active.ActiveWorker(tmp_path)
    worker.set_route("route")
    epoch = active._open_route(tmp_path, "route", 100)
    monkeypatch.setattr(active.time, "monotonic", lambda: 160)
    monkeypatch.setattr(active.time, "time", lambda: 160)
    monkeypatch.setattr(active, "_internet", lambda: {"status": "all_failed"})
    assert worker._step(settings, epoch, "route", 160, 159) == (True, epoch)
    assert worker._step(settings, epoch, "route", 240, 239) == (False, epoch)
    latest = active.report(tmp_path)["jobs"]["internet"]
    assert latest["next_at"] == 280
    monkeypatch.setattr(active, "_internet", lambda: {"status": "ok"})
    monkeypatch.setattr(active.time, "time", lambda: 281)
    monkeypatch.setattr(active.time, "monotonic", lambda: 281)
    worker._step(settings, epoch, "route", 281, 280)
    monkeypatch.setattr(active.time, "monotonic", lambda: 326)
    assert worker._step(settings, epoch, "route", 326, 280) == (False, epoch)


def test_gets_only_public_ip_and_validates_stun_response():
    assert probes.ip_address("127.0.0.1") is None
    assert probes.ip_address("1.1.1.1", 6) is None
    cookie = 0x2112A442
    transaction = b"123456789012"
    address = 0x01010101 ^ cookie
    attribute = struct.pack("!HHBBHI", 0x20, 8, 0, 1, 0, address)
    response = struct.pack("!HHI12s", 0x0101, len(attribute), cookie, transaction) + attribute
    assert probes.stun_response(response, transaction) == "1.1.1.1"
    assert probes.stun_response(response[:-1], transaction) is None
    assert probes.stun_response(response, b"000000000000") is None


def test_local_browser_result_is_one_time_and_kept_outside_passive_history(tmp_path):
    enable(tmp_path)
    active._open_route(tmp_path, "route", 100)
    url, done = browser.start_browser_check(tmp_path)
    try:
        page = urlopen(url, timeout=3).read()
        assert b"RTCPeerConnection" in page
        origin = url.rsplit("/", 1)[0]
        payload = {"state": "ok", "ipv4": "1.1.1.1", "candidates": [
            {"type": "host", "address": "machine-id.local"},
            {"type": "host", "address": "192.0.2.1"},
        ]}
        request = Request(url, method="POST", data=json.dumps(payload).encode(),
                          headers={"Origin": origin, "Content-Type": "application/json"})
        with urlopen(request, timeout=3) as reply:
            assert reply.status == 204
        saved = active.report(tmp_path, details=True)["browser"]
        assert saved["scope"] == "browser"
        assert saved["candidates"][0] == {"type": "host", "visibility": "mdns"}
        assert not (tmp_path / "network-history.sqlite3").exists()
    finally:
        done.set()
