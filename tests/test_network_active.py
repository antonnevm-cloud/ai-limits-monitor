import json
import ipaddress
import struct
from datetime import datetime, timezone
from urllib.request import Request, urlopen
from urllib.error import HTTPError

import pytest

from claude_usage_manager import network_active as active
from claude_usage_manager import network_browser as browser
from claude_usage_manager import network_policy as policy
from claude_usage_manager import network_probes as probes
from claude_usage_manager import network_reputation
from claude_usage_manager.network_routes import Route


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


def test_system_pac_cannot_authorize_direct_socket():
    current = {"proxy": False, "pac": True, "auto": False}
    advanced = {"proxy": False, "pac": True, "auto": False}
    result = policy.direct_policy(native=lambda: (current, False), advanced_reader=lambda: advanced, env={})
    assert result == policy.Policy("policy_unknown", "pac_raw_route")


def test_browser_policy_can_explicitly_restrict_udp():
    clear = {"proxy": False, "pac": False, "auto": False}
    result = policy.direct_policy(browser="edge", native=lambda: (clear, False), advanced_reader=lambda: clear,
                                  runner=lambda *_: {"browser": {"edge": "policy_restricted"}}, env={})
    assert result == policy.Policy("policy_restricted", "browser_udp")


def test_raw_probes_stop_before_dns_when_policy_is_unknown(monkeypatch):
    monkeypatch.setattr(probes, "direct_policy", lambda: policy.Policy("policy_unknown", "pac_raw_route"))
    monkeypatch.setattr(probes, "dns", lambda *_: (_ for _ in ()).throw(AssertionError("unexpected network probe")))
    assert probes.stun()["reason"] == "pac_raw_route"
    assert probes.direct_quality()["status"] == "policy_unknown"


def test_absent_ipv6_route_with_successful_aaaa(monkeypatch):
    monkeypatch.setattr(probes, "_ipv6_supported", lambda: True)
    monkeypatch.setattr(probes, "routing_snapshot", lambda: (
        [Route(ipaddress.ip_network("0.0.0.0/0"), 1, 25, b"")], {}
    ))
    monkeypatch.setattr(probes, "dns", lambda *args: {"status": "ok", "ms": 12, "records": ["2606:4700::1111"]})

    def fake_http(url, *, allow_direct):
        assert not allow_direct
        return {"status": "ipv6_direct_unavailable", "route": "windows_direct"}

    monkeypatch.setattr(probes, "http", fake_http)
    row = probes.external_ip(6)
    assert row["status"] == "ipv6_no_route"
    assert row["checks"]["api6.ipify.org"]["aaaa"] == "ok"


def test_reputation_sources_independent_and_require_control_answer(monkeypatch):
    def lookup(address):
        if address.endswith("spamcop.net"):
            return {"status": "timeout"}
        if address.startswith("2.0.0.127."):
            return {"status": "ok", "records": ["127.0.0.2"]}
        return {"status": "nxdomain"}

    monkeypatch.setattr(probes, "dns", lookup)
    row = probes.reputation("1.1.1.1", extra_sources=True)
    assert {item["name"]: item["status"] for item in row["lists"]} == {"SpamCop": "timeout", "DroneBL": "no_match"}
    assert row["status"] == "partial"
    calls = probes.reputation("2606:4700::1111", extra_sources=True)
    assert [item["status"] for item in calls["lists"]] == ["unsupported", "unsupported"]


def test_policy_skips_are_not_an_internet_outage(monkeypatch):
    monkeypatch.setattr(probes, "http", lambda *_: {"status": "policy_unknown"})
    assert active._internet()["status"] == "policy_unknown"
    assert all(item["requests"] == 0 for item in active._quality([active._internet()]).values())


def test_quality_percentile_and_confirmed_outage_recovery():
    target = active.TARGETS[0]
    samples = [{"targets": {target: {"status": "ok", "ms": value}}} for value in (10, 20, 30, 40, 100)]
    stats = active._quality(samples)[target]
    assert (stats["mean_ms"], stats["median_ms"], stats["p95_ms"]) == (40, 30, 100)
    rows = [{"at": 40, "status": "ok"}, {"at": 30, "status": "policy_unknown"},
            {"at": 20, "status": "all_failed", "confirmations": 2}, {"at": 10, "status": "all_failed"}]
    assert active._outages(rows) == [{"start": 10, "end": 40, "minimum_seconds": 10}]


def test_browser_dns_limits_partial_observation_and_discards_observers(monkeypatch):
    token = "Test_305"
    names = ("sample-one.t.dnsleak.dev", "sample-two.t.dnsleak.dev")
    monkeypatch.setattr(browser.time, "sleep", lambda _: None)

    def fetch(url):
        if url.endswith("/new"):
            return {"status": "ok", "data": {"testId": token, "hostnames": list(names)}}
        assert url.endswith(token)
        return {"status": "ok", "data": {"lookups": 1, "resolvers": [
            {"ip": "1.1.1.1", "role": "resolver", "operator": "Example"},
            {"ip": "8.8.8.8", "role": "observer"},
        ]}}

    identity, checked, status = browser._dns_start(fetch)
    result = browser._dns_result(fetch, identity, checked, status)
    assert result == {"status": "partial", "source": browser.DNS_SOURCE, "requested": 2, "observed": 1,
                      "resolvers": [{"address": "1.1.1.1", "operator": "Example"}], "doh": "not_observable"}


def test_browser_rejects_names_outside_service_and_keeps_external_unavailable(tmp_path):
    enable(tmp_path)
    active._open_route(tmp_path, "route", 100)
    url, done = browser.start_browser_check(
        tmp_path, transport=lambda _: {"status": "ok", "data": {"testId": "Test_305", "hostnames": ["other.example"]}},
        policy_reader=lambda **_: policy.Policy("policy_restricted", "browser_udp"),
    )
    origin = url.rsplit("/", 1)[0]
    headers = {"Origin": origin, "Content-Type": "application/json"}
    try:
        initial = Request(url + "/start", data=b'{"mode":"external"}', headers=headers)
        with urlopen(initial, timeout=3) as reply:
            assert json.load(reply) == {"names": [], "externalAllowed": False}
        result = Request(url, data=b'{"state":"ok","candidates":[{"type":"srflx","address":"1.1.1.1"}]}', headers=headers)
        with urlopen(result, timeout=3) as reply:
            assert reply.status == 204
        observed = active.report(tmp_path, details=True)["browser_modes"]["external"]
        assert observed["status"] == "policy_restricted"
        assert observed["candidates"] == []
        assert observed["dns"]["status"] == "invalid_response"
    finally:
        done.set()


def test_drop_feed_is_reused_per_family_and_never_treats_truncation_as_clear(tmp_path):
    db = tmp_path / "cache.sqlite3"
    now = 1765000000
    calls = []

    def transport(url, *, feed):
        assert feed
        calls.append(url)
        if "v6" in url:
            return {"status": "ok", "body": '{"cidr":"2001:db8::/32"}\n'}
        return {"status": "ok", "body": '\n'.join((
            '{"cidr":"192.0.2.0/24"}',
            json.dumps({"timestamp": now, "copyright": "The Spamhaus Project"}),
        ))}

    result = network_reputation.check_drop(db, "192.0.2.1", transport, now=now)
    assert result["status"] == "listed" and result["match"] == "192.0.2.0/24"
    assert network_reputation.check_drop(db, "198.51.100.1", transport, now=now + 5)["status"] == "no_match"
    assert network_reputation.check_drop(db, "2001:db8::1", transport, now=now + 5)["status"] == "invalid_response"
    assert len(calls) == 2


def test_legacy_opt_in_never_enables_new_external_sources(tmp_path):
    settings = enable(tmp_path, "reputation", "ipv6")
    assert settings["enabled"] and not settings["extra_sources"]
    active.save_settings(tmp_path, {**settings, "extra_sources": True})
    assert active.read_settings(tmp_path)["extra_sources"]


def test_dns_transport_asks_for_exact_json_accept(monkeypatch):
    monkeypatch.setattr(probes, "environment_proxy", lambda: {"https": False})

    def windows(script, timeout, **values):
        assert values["ACCEPT"] == "application/json"
        return {"code": 200, "body": '{"lookups":0}', "route": "windows_direct", "ms": 15}

    monkeypatch.setattr(probes, "_windows", windows)
    assert probes.http("https://dnsleak.dev/api/result/example")["data"] == {"lookups": 0}


def test_browser_result_from_previous_route_is_rejected(tmp_path):
    enable(tmp_path)
    active._open_route(tmp_path, "route-1", 100)
    url, done = browser.start_browser_check(tmp_path)
    origin = url.rsplit("/", 1)[0]
    headers = {"Origin": origin, "Content-Type": "application/json"}
    try:
        active._open_route(tmp_path, "route-2", 101)
        request = Request(url, data=b'{"state":"ok","candidates":[]}', headers=headers)
        with pytest.raises(HTTPError) as failure:
            urlopen(request, timeout=3)
        assert failure.value.code == 409
        assert active.report(tmp_path, details=True)["browser_modes"] == {}
    finally:
        done.set()
