from datetime import datetime, timedelta, timezone
import ipaddress
import json
import sqlite3
import zlib

from claude_usage_manager import network_diagnostics as diag, network_service as service
from claude_usage_manager.network_internet import determine_scope
from claude_usage_manager.network_routes import Route
from claude_usage_manager.network_pulse import evaluate

NOW = datetime(2026, 12, 6, 15, tzinfo=timezone.utc)


def make_route(prefix, luid, metric=10):
    return Route(ipaddress.ip_network(prefix), luid, metric)


def addr(value):
    return ipaddress.ip_address(value)


def peer(agent, local, remote):
    return agent, diag.TcpRow(10, 5, addr(remote).packed, addr(local).packed)


def link_counters(sent, errors=0):
    return {"rx_unicast": sent, "rx_other": 0, "tx_unicast": sent, "tx_other": 0,
            "rx_error": 0, "tx_error": errors, "rx_drop": 0, "tx_drop": 0}


def inventory():
    return {i: (key, {"kind": kind, "status": state, "counters": link_counters(0)}, label)
            for i, key, kind, state, label in (
                (1, "uplink", "physical", 1, "Ethernet"),
                (2, "office", "tunnel", 1, "Client"),
                (3, "vm", "virtual", 1, "VM"),
                (4, "vpn", "virtual", 1, "VPN"),
                (5, "offline", "physical", 2, "Wi-Fi"),
                (6, "local", "loopback", 1, "Local"),
            )}


def pick(routes, peers=(), local=None, *, links=None):
    return determine_scope(inventory() if links is None else links,
                           (routes, local or {}), peers, ("ipv4", "ipv6"), b"fixture")


def included(scope):
    return {row["id"] for row in scope["interfaces"] if row["included"]}


def test_excludes_internal_tunnel_and_vm_and_accepts_real_external_agent_route():
    routes = [make_route("0.0.0.0/0", 1, 25), make_route("10.55.0.0/16", 2, 1),
              make_route("172.16.0.0/12", 3, 5), make_route("0.0.0.0/0", 5, 1)]
    local = {addr("192.168.10.3"): {1}, addr("10.55.0.8"): {2}}
    scope = pick(routes, [peer("codex", "192.168.10.3", "8.8.8.8"),
                          peer("grok", "10.55.0.8", "10.55.1.7")], local)
    assert included(scope) == {"uplink"}
    assert scope["status"] == "partial"
    assert scope["agents"]["codex"]["direct"] == 1
    assert scope["agents"]["grok"]["local_or_proxy"] == 1
    reasons = {row["id"]: row["reason"] for row in scope["interfaces"]}
    assert reasons["office"] == reasons["vm"] == "no_matching_internet_route"
    assert reasons["offline"] == "inactive" and reasons["local"] == "loopback"
    assert "8.8.8.8" not in json.dumps(scope) and "Ethernet" not in json.dumps(scope)


def test_full_vpn_can_be_virtual_and_wins_by_prefix_not_by_name():
    routes = [make_route("0.0.0.0/0", 1)]
    routes.extend(make_route(net, 4, 50) for net in
                  ("0.0.0.0/2", "64.0.0.0/2", "128.0.0.0/1"))
    scope = pick(routes, [peer("claude", "100.85.0.10", "9.9.9.9")],
                 {addr("100.85.0.10"): {4}})
    assert included(scope) == {"vpn"}
    assert scope["agents"]["claude"]["direct"] == 1 and scope["status"] == "known"


def test_specific_route_needs_matching_source_and_proxy_path_is_unknown():
    routes = [make_route("0.0.0.0/0", 1), make_route("8.8.8.8/32", 2)]
    local = {addr("192.168.1.2"): {1}, addr("10.1.1.2"): {2}}
    scope = pick(routes, [peer("claude", "127.0.0.1", "127.0.0.1"),
                          peer("codex", "192.168.1.2", "8.8.8.8")], local)
    assert included(scope) == {"uplink"} and scope["reason"] == "agent_path_unresolved"
    assert scope["agents"]["codex"]["unknown"] == 1
    scope = pick(routes, [peer("codex", "10.1.1.2", "8.8.8.8")], local)
    assert included(scope) == {"uplink", "office"}
    assert scope["agents"]["codex"]["interfaces"] == ["office"]


def test_ipv4_and_ipv6_can_use_different_interfaces_and_switches_change_signature():
    routes = [make_route("0.0.0.0/0", 1), make_route("::/0", 4)]
    scope = pick(routes)
    assert included(scope) == {"uplink", "vpn"}
    assert scope["status"] == "partial" and scope["reason"] == "no_direct_agent_socket"
    changed = pick([make_route("0.0.0.0/0", 4), make_route("::/0", 4)])
    assert included(changed) == {"vpn"} and changed["signature"] != scope["signature"]
    tie = pick([make_route("0.0.0.0/0", 1), make_route("0.0.0.0/0", 4)])
    assert not included(tie)
    assert tie["status"] == "unavailable"


def test_old_global_tcp_and_tunnel_alerts_cannot_set_internet_color():
    state = evaluate({"internet_only": True, "status": "collecting", "latest": {"status": "ok"},
                      "system": {"level": "red", "reason": "interface_tx", "observed_at": NOW.isoformat(),
                                 "source": "office"}}, now=NOW)
    assert state.level == "gray" and state.reason == "system_coverage"
    events = [{"agent": "codex", "category": "timeout",
               "observed_at": (NOW-timedelta(seconds=i)).isoformat()} for i in range(3)]
    state = evaluate({"internet_only": True, "status": "collecting", "latest": {"status": "ok"},
                      "incidents": events, "system": {}}, now=NOW)
    assert (state.level, state.origin, state.agent) == ("yellow", "agents", "codex")


def test_storage_skips_unrelated_interfaces_and_keeps_old_history(tmp_path):
    service.write_config(tmp_path, True, interval_seconds=60)
    base = diag.collect(lambda: {}, lambda _: [])
    for i in range(2):
        when = NOW - timedelta(minutes=16-i)
        base["observed_at"] = when.isoformat(timespec="milliseconds")
        service.store_retained(tmp_path, base, now=NOW, interval=60, system={
            "uptime_ms": (i+100)*60_000, "tcp": {},
            "interfaces": {"office": {"kind": "tunnel", "status": 1, "counters": link_counters(i*601, i*200)}},
        })
    scope = pick([make_route("0.0.0.0/0", 1)], [
        peer("codex", "192.168.1.2", "8.8.8.8"), peer("claude", "127.0.0.1", "127.0.0.1"),
    ], {addr("192.168.1.2"): {1}})
    for i in range(13):
        when = NOW - timedelta(minutes=12-i)
        base["observed_at"] = when.isoformat(timespec="milliseconds")
        service.store_retained(tmp_path, base, now=NOW, interval=60, system={
            "uptime_ms": (i+104)*60_000, "tcp": {},
            "interfaces": {
                "uplink": {"kind": "physical", "status": 1, "counters": link_counters(i*700)},
                "office": {"kind": "tunnel", "status": 1, "counters": link_counters(i*300, i*170)},
                "vm": {"kind": "virtual", "status": 1, "counters": link_counters(i*300, i*130)},
            },
            "scope": scope,
        })
    result = service.history(tmp_path, now=NOW, system_hours=1, archived_system=True)
    assert result["samples"] == 15
    pulse = service.read_pulse(tmp_path, now=NOW)
    assert (pulse.level, pulse.reason) == ("green", "link_clear")
    assert pulse.internet_scope["status"] == "partial"
    assert result["system"]["health"]["level"] == "green"
    assert {key for row in result["system"]["series"] for key in row["sources"]} == {"uplink"}
    assert {key for row in result["system"]["previous_area"] for key in row["sources"]} == {"office"}
    with sqlite3.connect(tmp_path / service.DB_NAME) as db:
        blob = db.execute("SELECT payload FROM system_baseline WHERE id=1").fetchone()[0]
        assert set(json.loads(zlib.decompress(blob))["interfaces"]) == {"uplink"}
        assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
