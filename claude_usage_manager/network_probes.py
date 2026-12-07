"""Bounded public probes for the Windows diagnostics collector."""
from __future__ import annotations

import ipaddress
import json
import os
from pathlib import Path
import secrets
import socket
import struct
import subprocess
from time import perf_counter
from urllib.parse import quote

from .network_local import local_configuration
from .process_utils import run_hidden


_HTTP = r"""
$ErrorActionPreference='Stop'
$ProgressPreference='SilentlyContinue'
$request=[Net.HttpWebRequest]::Create($env:AILM_PROBE_URL)
$request.Method=$env:AILM_PROBE_METHOD
$request.Timeout=5000
$request.ReadWriteTimeout=2500
$request.AllowAutoRedirect=$false
$request.UseDefaultCredentials=$false
$request.PreAuthenticate=$false
$request.UserAgent='AI-Limits-Monitor/3.1.4 network-diagnostics'
$request.KeepAlive=$false
if ($request.Proxy) { $request.Proxy.Credentials=$null }
$response=$null
$watch=[Diagnostics.Stopwatch]::StartNew()
try {
  try { $response=$request.GetResponse() }
  catch [Net.WebException] {
    if ($_.Exception.Response) { $response=$_.Exception.Response }
    else { @{error=[string]$_.Exception.Status} | ConvertTo-Json -Compress; return }
  }
  $ms=[math]::Round($watch.Elapsed.TotalMilliseconds,1)
  $body=''
  if ($env:AILM_PROBE_METHOD -eq 'GET' -and [int]$response.StatusCode -eq 200) {
    $stream=$response.GetResponseStream()
    $reader=[IO.StreamReader]::new($stream)
    try {
      $buffer=[char[]]::new(32768)
      $count=$reader.ReadBlock($buffer,0,$buffer.Length)
      if ($count -lt $buffer.Length) { $body=[string]::new($buffer,0,$count) }
    } finally { $reader.Dispose() }
  }
  @{code=[int]$response.StatusCode; ms=$ms; body=$body} | ConvertTo-Json -Compress
} finally {
  if ($response) { $response.Dispose() }
}
"""

_DNS = r"""
$ErrorActionPreference='Stop'
$ProgressPreference='SilentlyContinue'
$watch=[Diagnostics.Stopwatch]::StartNew()
try {
  $records=@(Resolve-DnsName -Name $env:AILM_PROBE_DOMAIN -Type $env:AILM_PROBE_RECORD -DnsOnly -NoHostsFile -QuickTimeout)
  $ms=[math]::Round($watch.Elapsed.TotalMilliseconds,1)
  @{ms=$ms; records=@($records | ForEach-Object {
    if ($_.IPAddress) { $_.IPAddress }; if ($_.NameHost) { $_.NameHost }
  }); text=@($records | Where-Object { $_.Strings.Count -eq 2 -and $_.Strings[0] -eq 'ns' } |
    ForEach-Object { $_.Strings[1] })} | ConvertTo-Json -Compress
} catch {
  @{error=($_.FullyQualifiedErrorId -split ',')[0]} | ConvertTo-Json -Compress
}
"""

_RESOLVERS = r"""
$ErrorActionPreference='Stop'
$ProgressPreference='SilentlyContinue'
$connected=@(Get-NetIPInterface -ConnectionState Connected | Select-Object -ExpandProperty InterfaceIndex -Unique)
@{servers=@(Get-DnsClientServerAddress | Where-Object { $_.InterfaceIndex -in $connected } |
  ForEach-Object ServerAddresses | Sort-Object -Unique)} | ConvertTo-Json -Compress
"""

_ICMP = r"""
$ErrorActionPreference='Stop'
$sender=[Net.NetworkInformation.Ping]::new()
try {
  @{responses=@(1..3 | ForEach-Object {
    $r=$sender.Send($env:AILM_PROBE_ADDRESS,750)
    @{status=[string]$r.Status; ms=$r.RoundtripTime}
  })} | ConvertTo-Json -Compress
} finally { $sender.Dispose() }
"""

_HTTP_ERRORS = {
    "NameResolutionFailure": "dns", "ProxyNameResolutionFailure": "proxy_dns",
    "ConnectFailure": "tcp", "SecureChannelFailure": "tls", "TrustFailure": "tls",
    "Timeout": "timeout", "ConnectionClosed": "connection_closed",
}


def _windows(script, timeout, **values):
    env = dict(os.environ, **{"AILM_PROBE_" + key: value for key, value in values.items()})
    exe = Path(env.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    try:
        script = "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)\n" + script
        result = run_hidden([str(exe), "-NoProfile", "-NonInteractive", "-Command", script],
                            capture_output=True, timeout=timeout, env=env)
        if result.returncode == 0:
            data = json.loads(result.stdout)
            if isinstance(data, dict):
                return data
    except subprocess.TimeoutExpired:
        return {"error": "timeout"}
    except (OSError, ValueError):
        pass
    return {"error": "unavailable"}


def http(url, method="GET"):
    value = _windows(_HTTP, 9, URL=url, METHOD=method)
    if "code" not in value:
        error = value.get("error")
        return {"status": _HTTP_ERRORS.get(error, "timeout" if error == "timeout" else "unavailable")}
    code = value["code"]
    status = {401: "authorization", 403: "authorization", 407: "proxy_auth",
              429: "rate_limit"}.get(code, "ok" if 200 <= code < 400 else "http")
    try:
        data = json.loads(value.get("body", ""))
    except ValueError:
        data = None
    return {"status": status, "code": code, "ms": value["ms"],
            "data": data if isinstance(data, dict) else {}}


def dns(domain, record="A"):
    value = _windows(_DNS, 7, DOMAIN=domain, RECORD=record)
    if "records" in value:
        return {"status": "ok", "ms": value["ms"], "records": value["records"][:16],
                "observed": value.get("text", [])[:8]}
    error = value.get("error")
    status = {"DNS_ERROR_RCODE_NAME_ERROR": "nxdomain", "DNS_INFO_NO_RECORDS": "no_records",
              "timeout": "timeout", "unavailable": "unavailable"}.get(error, "dns")
    return {"status": status}


def ip_address(value, family=None, *, public=True):
    try:
        result = ipaddress.ip_address(value)
    except (TypeError, ValueError):
        return None
    if (family is None or result.version == family) and (
        not public or result.is_global and not result.is_multicast
    ):
        return str(result)
    return None


def external_ip(family):
    source = "https://api.ipify.org" if family == 4 else "https://api6.ipify.org"
    answer = http(source + "?format=json")
    address = ip_address(answer.pop("data", {}).get("ip"), family)
    if address is None and answer["status"] == "ok":
        answer["status"] = "invalid_response"
    return {**answer, "address": address, "scope": "process_http", "source": source}


def _clean_text(value):
    return "".join(character for character in value if character.isprintable())[:160] if isinstance(value, str) else None


def _ripe_data(response):
    value = response.get("data", {}).get("data")
    return value if isinstance(value, dict) else {}


def ownership(address):
    base = "https://stat.ripe.net/data/"
    network = http(base + "network-info/data.json?resource=" + quote(address, safe=""))
    numbers = _ripe_data(network).get("asns")
    asns = [str(n) for n in numbers if str(n).isascii() and str(n).isdigit()][:8] if isinstance(numbers, list) else []
    holder = None
    if asns:
        overview = http(base + "as-overview/data.json?resource=AS" + asns[0])
        holder = _clean_text(_ripe_data(overview).get("holder"))
    registered = http(base + "rir-geo/data.json?resource=" + quote(address, safe=""))
    locations = _ripe_data(registered).get("located_resources")
    locations = locations if isinstance(locations, list) else []
    countries = sorted({entry["location"] for entry in locations
                        if isinstance(entry, dict) and isinstance(entry.get("location"), str)
                        and len(entry["location"]) == 2 and entry["location"].isascii()
                        and entry["location"].isalpha()})
    ptr = dns(ipaddress.ip_address(address).reverse_pointer, "PTR")
    return {"status": network["status"], "address": address, "asns": asns, "operator": holder,
            "countries": countries, "ptr": [_clean_text(record) for record in ptr.get("records", ())],
            "ptr_status": ptr["status"], "country_basis": "RIR registration", "source": "RIPEstat / Windows DNS"}


def reputation(address):
    sources = {"bl.spamcop.net": "Адреса отправителей нежелательной почты"}
    status = "unsupported"
    results = []
    if ipaddress.ip_address(address).version == 4:
        for zone, purpose in sources.items():
            query = ".".join(reversed(address.split("."))) + "." + zone
            answer = dns(query)
            records = answer.get("records", [])
            if "127.0.0.2" in records:
                status = "listed"
            elif answer["status"] == "nxdomain":
                status = "no_match"
            elif answer["status"] == "ok":
                status = "invalid_response"
            else:
                status = answer["status"]
            results.append({"source": zone, "purpose": purpose, "status": status,
                            "match": "127.0.0.2" if status == "listed" else None})
    return {"status": status, "address": address, "lists": results}


def dns_health():
    resolvers = _windows(_RESOLVERS, 8)
    checks = {name: dns(name) for name in ("www.cloudflare.com", "www.microsoft.com")}
    source = "whoami.ds.akahelp.net"
    whoami = dns(source, "TXT")
    return {"status": "ok" if any(item["status"] == "ok" for item in checks.values()) else "dns",
            "configured": [address for entry in resolvers.get("servers", [])
                           if (address := ip_address(entry, public=False))],
            "configuration_status": resolvers.get("error", "ok"),
            "observed_resolver": [address for entry in whoami.get("observed", ())
                                  if (address := ip_address(entry))],
            "resolver_source": source, "resolver_status": whoami["status"],
            "browser_resolver": None, "checks": checks}


STUN_HOST = "stun.cloudflare.com"
STUN_PORT = 3478
_COOKIE = 0x2112A442


def stun_response(response, transaction):
    if len(response) < 20:
        return None
    kind, length, cookie, identity = struct.unpack_from("!HHI12s", response)
    if (kind, cookie, identity) != (0x0101, _COOKIE, transaction) or length != len(response) - 20 or length % 4:
        return None
    cursor = 20
    mask = struct.pack("!I", _COOKIE) + transaction
    while cursor + 4 <= len(response):
        attr, size = struct.unpack_from("!HH", response, cursor)
        cursor += 4
        value = response[cursor:cursor + size]
        cursor += (size + 3) & ~3
        if cursor > len(response):
            return None
        if attr == 0x0020 and size in (8, 20) and value[0] == 0:
            family = value[1]
            if (family, size) in {(1, 8), (2, 20)}:
                packed = bytes(a ^ b for a, b in zip(value[4:], mask))
                return ip_address(packed)
    return None


def _permits_direct_probe():
    settings = local_configuration()
    proxies = settings["proxy_environment_present"]
    return (settings["wininet_proxy_enabled"] is False and settings["pac_value_present"] is False
            and not any(proxies.get(key) for key in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY")))


def direct_quality():
    if not _permits_direct_probe():
        return {"status": "proxy_policy", "source": "www.cloudflare.com"}
    resolved = dns("www.cloudflare.com")
    address = next((candidate for answer in resolved.get("records", ())
                    if (candidate := ip_address(answer, 4))), None)
    if address is None:
        return {"status": "dns", "source": "www.cloudflare.com"}
    start = perf_counter()
    try:
        with socket.create_connection((address, 443), timeout=3):
            tcp = {"status": "ok", "ms": round((perf_counter() - start) * 1000, 1)}
    except TimeoutError:
        tcp = {"status": "timeout"}
    except OSError:
        tcp = {"status": "tcp"}
    echo = _windows(_ICMP, 6, ADDRESS=address)
    responses = echo.get("responses", [])
    received = sum(result["status"] == "Success" for result in responses)
    return {"status": tcp["status"], "source": "www.cloudflare.com", "tcp": tcp,
            "icmp": {"sent": len(responses), "received": received, "status": echo.get("error", "ok")}}


def stun():
    if not _permits_direct_probe():
        return {"status": "proxy_policy", "source": STUN_HOST}
    try:
        resolved = dns(STUN_HOST)
        address = next((candidate for answer in resolved.get("records", ())
                        if (candidate := ip_address(answer, 4))), None)
        if address is None:
            return {"status": "dns", "source": STUN_HOST, "detail": resolved["status"]}
        transaction = secrets.token_bytes(12)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
            client.settimeout(3)
            client.connect((address, STUN_PORT))
            start = perf_counter()
            client.send(struct.pack("!HHI12s", 1, 0, _COOKIE, transaction))
            observed = stun_response(client.recv(2048), transaction)
            ms = round((perf_counter() - start) * 1000, 1)
        return {"status": "ok" if observed else "invalid_response", "address": observed,
                "ms": ms, "source": STUN_HOST, "scope": "process_udp"}
    except TimeoutError:
        return {"status": "udp_timeout", "source": STUN_HOST}
    except OSError:
        return {"status": "udp_error", "source": STUN_HOST}
