"""Explicit, local-only network configuration inspection on Windows.

This does not probe external services, resolve names, change configuration, or
try to determine the provider-visible route. It returns counts and flags only.
"""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys

from .network_diagnostics import collect
from .process_utils import run_hidden

# Only local cmdlets; no HTTP, DNS lookups, ping, route mutations or remote CIM.
_CONFIG_SCRIPT = r"""
$ProgressPreference='SilentlyContinue'
$ErrorActionPreference='Stop'
function Count-Local($action) { try { @(& $action).Count } catch { $null } }
$v4=Count-Local { Get-NetRoute -AddressFamily IPv4 -DestinationPrefix '0.0.0.0/0' -ErrorAction Stop }
$v6=Count-Local { Get-NetRoute -AddressFamily IPv6 -DestinationPrefix '::/0' -ErrorAction Stop }
$interfaces=Count-Local { Get-NetIPInterface -ErrorAction Stop | Where-Object ConnectionState -eq 'Connected' | Select-Object -ExpandProperty InterfaceIndex -Unique }
function ResolverCount($family) {
  try {
    $entries=@(Get-DnsClientServerAddress -AddressFamily $family -ErrorAction Stop)
    @($entries | ForEach-Object ServerAddresses | Where-Object { $_ } | Select-Object -Unique).Count
  } catch { $null }
}
$proxy=$null; $pac=$null
try {
  $key=Get-Item -LiteralPath 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings'
  $proxy=($key.GetValue('ProxyEnable',0) -eq 1)
  $pac=($key.GetValueNames() -contains 'AutoConfigURL')
} catch {}
$adapterCounters=$null
try {
  $stats=@(Get-NetAdapterStatistics -ErrorAction Stop)
  if ($stats.Count) {
    $adapterCounters=[ordered]@{
      interfaces=$stats.Count
      receive_errors=($stats | Measure-Object ReceivedPacketErrors -Sum).Sum
      send_errors=($stats | Measure-Object OutboundPacketErrors -Sum).Sum
      receive_discards=($stats | Measure-Object ReceivedDiscardedPackets -Sum).Sum
      send_discards=($stats | Measure-Object OutboundDiscardedPackets -Sum).Sum
    }
  }
} catch {}
[pscustomobject]@{ipv4_default_routes=$v4;ipv6_default_routes=$v6;connected_interfaces=$interfaces;
  ipv4_dns_servers=(ResolverCount IPv4);ipv6_dns_servers=(ResolverCount IPv6);
  wininet_proxy_enabled=$proxy;pac_value_present=$pac;adapter_counters=$adapterCounters} | ConvertTo-Json -Compress
"""
_COUNTS = ("ipv4_default_routes", "ipv6_default_routes", "connected_interfaces",
           "ipv4_dns_servers", "ipv6_dns_servers")
_FLAGS = ("wininet_proxy_enabled", "pac_value_present")
_ADAPTER_COUNTS = ("interfaces", "receive_errors", "send_errors", "receive_discards", "send_discards")


def system_tcp_counters(*, platform=None, reader=None) -> dict:
    platform = sys.platform if platform is None else platform
    if platform != "win32":
        return {"ipv4": None, "ipv6": None}
    if reader is None:
        reader = ctypes.WinDLL("iphlpapi.dll").GetTcpStatisticsEx
        reader.argtypes = [ctypes.POINTER(ctypes.c_uint32), ctypes.c_uint32]
        reader.restype = ctypes.c_uint32
    result = {}
    for family, address_family in (("ipv4", 2), ("ipv6", 23)):
        # MIB_TCPSTATS has 15 DWORD fields, including dwAttemptFails (6)
        # and dwRetransSegs (11). The counters are host-wide and may wrap.
        stats = (ctypes.c_uint32 * 15)()
        code = reader(stats, address_family)
        result[family] = None if code else {
            "connection_attempt_failures": stats[6], "retransmitted_segments": stats[11],
        }
    return result


def local_configuration(*, runner=run_hidden, env=None, platform=None) -> dict:
    env = os.environ if env is None else env
    platform = sys.platform if platform is None else platform
    result = {"status": "unavailable", **dict.fromkeys((*_COUNTS, *_FLAGS)),
              "proxy_environment_present": {
                  name: any(key.upper() == name and bool(value) for key, value in env.items())
                  for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")
              }}
    if platform != "win32":
        result["status"] = "unsupported"
        return result
    exe = Path(env.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    try:
        completed = runner([str(exe), "-NoProfile", "-NonInteractive", "-Command", _CONFIG_SCRIPT],
                           capture_output=True, timeout=10)
        if completed.returncode != 0:
            return result
        values = json.loads(completed.stdout)
        if not isinstance(values, dict):
            return result
        for key in _COUNTS:
            value = values.get(key)
            if type(value) is int and 0 <= value <= 1000000:
                result[key] = value
        for key in _FLAGS:
            value = values.get(key)
            if type(value) is bool:
                result[key] = value
        counters = values.get("adapter_counters")
        if isinstance(counters, dict):
            result["adapter_counters"] = {
                key: value if type(value) in (int, float) and value >= 0 else None
                for key in _ADAPTER_COUNTS for value in (counters.get(key),)
            }
    except (OSError, ValueError, subprocess.SubprocessError, TypeError):
        return result
    known = sum(result[key] is not None for key in (*_COUNTS, *_FLAGS))
    result["status"] = "ok" if known == len(_COUNTS) + len(_FLAGS) else "partial" if known else "unavailable"
    return result


def diagnostic_snapshot() -> dict:
    return {
        "configuration": local_configuration(),
        "tcp_snapshot": collect(),
        "system_tcp_counters": system_tcp_counters(),
        "interpretation": (
            "Счетчики TCP относятся ко всей системе, счетчики адаптеров показаны суммарно. "
            "Повторные передачи не измеряют процент потерь пакетов. "
            "Маршруты и признаки прокси не определяют внешний адрес агента."
        ),
    }
