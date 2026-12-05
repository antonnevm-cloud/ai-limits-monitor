import json
import subprocess
from types import SimpleNamespace

from claude_usage_manager import network_local as nl


def test_configuration_sanitizes_and_ignores_extra_fields():
    calls = []
    def runner(argv, **kw):
        calls.append((argv, kw))
        return SimpleNamespace(returncode=0, stdout=json.dumps({
            "ipv4_default_routes": 2, "ipv6_default_routes": None,
            "connected_interfaces": 3, "ipv4_dns_servers": 1, "ipv6_dns_servers": 0,
            "wininet_proxy_enabled": True, "pac_value_present": False,
            "proxy_url": "SECRET_SENTINEL",
        }).encode())
    value = nl.local_configuration(runner=runner, platform="win32",
                                   env={"HTTPS_PROXY": "PRIVATE_SENTINEL"})
    assert value["status"] == "partial"
    assert value["ipv4_default_routes"] == 2
    assert value["ipv6_default_routes"] is None
    assert value["proxy_environment_present"]["HTTPS_PROXY"] is True
    assert "SENTINEL" not in json.dumps(value)
    assert calls[0][1]["timeout"] == 10


def test_failed_local_query_does_not_report_zero():
    def runner(*a, **kw):
        raise subprocess.TimeoutExpired("SECRET_SENTINEL", 10)
    out = nl.local_configuration(runner=runner, env={}, platform="win32")
    assert out["status"] == "unavailable"
    assert out["connected_interfaces"] is None
    assert "SENTINEL" not in json.dumps(out)
