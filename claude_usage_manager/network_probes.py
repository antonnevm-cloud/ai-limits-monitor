"""Bounded public probes for the Windows diagnostics collector."""
from __future__ import annotations

import ipaddress
import json
import secrets
import socket
import struct
from time import perf_counter, time
from urllib.parse import quote

from . import APP_VERSION
from .network_policy import direct_policy, environment_proxy, windows_json as _windows
from .network_routes import routing_snapshot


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
$request.UserAgent="AI-Limits-Monitor/$env:AILM_PROBE_VERSION network-diagnostics"
$request.KeepAlive=$false
$request.Accept=$env:AILM_PROBE_ACCEPT
$route='windows_direct'
try {
  if ($request.Proxy) {
    $request.Proxy.Credentials=$null
    $destination=$request.Proxy.GetProxy($request.RequestUri)
    if ($destination -and $destination -ne $request.RequestUri) { $route='windows_proxy' }
  }
} catch { @{error='policy_unknown'; reason='windows_https_route'} | ConvertTo-Json -Compress; return }
if ($route -eq 'windows_direct' -and $env:AILM_PROBE_ALLOW_DIRECT -eq 'no') {
  @{error='ipv6_direct_unavailable'; route=$route} | ConvertTo-Json -Compress
  return
}
$response=$null
$watch=[Diagnostics.Stopwatch]::StartNew()
try {
  try { $response=$request.GetResponse() }
  catch [Net.WebException] {
    if ($_.Exception.Response) { $response=$_.Exception.Response }
    else { @{error=[string]$_.Exception.Status; route=$route} | ConvertTo-Json -Compress; return }
  }
  $ms=[math]::Round($watch.Elapsed.TotalMilliseconds,1)
  $body=''
  if ($env:AILM_PROBE_METHOD -eq 'GET' -and [int]$response.StatusCode -eq 200) {
    $stream=$response.GetResponseStream()
    $reader=[IO.StreamReader]::new($stream)
    try {
      $buffer=[char[]]::new([int]$env:AILM_PROBE_LIMIT)
      $count=$reader.ReadBlock($buffer,0,$buffer.Length)
      if ($count -lt $buffer.Length) { $body=[string]::new($buffer,0,$count) }
    } finally { $reader.Dispose() }
  }
  @{code=[int]$response.StatusCode; ms=$ms; body=$body; route=$route} | ConvertTo-Json -Compress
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


def http(url, method="GET", *, allow_direct=True, text_ip=False, feed=False):
    if environment_proxy()["https"]:
        return {"status": "policy_unknown", "reason": "environment_proxy"}
    accept = "text/plain" if text_ip else "application/json" if method == "GET" else "*/*"
    value = _windows(_HTTP, 9, URL=url, METHOD=method, VERSION=APP_VERSION,
                     ACCEPT=accept, ALLOW_DIRECT="yes" if allow_direct else "no",
                     LIMIT=str(1_048_576 if feed else 65_536))
    route = value.get("route", "unknown")
    if "code" not in value:
        error = value.get("error")
        status = error if error in {"timeout", "policy_unknown", "ipv6_direct_unavailable"} else _HTTP_ERRORS.get(error, "unavailable")
        return {"status": status, "route": route, "reason": value.get("reason")}
    code = value["code"]
    status = {401: "authorization", 403: "authorization", 407: "proxy_auth",
              429: "rate_limit"}.get(code, "ok" if 200 <= code < 400 else "http")
    if feed:
        return {"status": status, "code": code, "ms": value["ms"], "route": route, "body": value.get("body", "")}
    try:
        data = json.loads(value.get("body", ""))
    except ValueError:
        data = None
    if text_ip and not isinstance(data, dict):
        data = {"ip": value.get("body", "").strip()}
    return {"status": status, "code": code, "ms": value["ms"], "route": route,
            "data": data if isinstance(data, dict) else {}}


def dns(domain, record="A"):
    value = _windows(_DNS, 7, DOMAIN=domain, RECORD=record)
    if "records" in value:
        records = value["records"][:16]
        if record in {"A", "AAAA"}:
            family = 4 if record == "A" else 6
            records = [address for item in records if (address := ip_address(item, family, public=False))]
        status = "ok" if records or record == "TXT" else "no_records"
        return {"status": status, "ms": value["ms"], "records": records,
                "observed": value.get("text", [])[:8]}
    error = value.get("error")
    status = {"DNS_ERROR_RCODE_NAME_ERROR": "nxdomain", "DNS_INFO_NO_RECORDS": "no_records",
              "DNS_ERROR_RCODE_REFUSED": "rate_limit", "ERROR_TIMEOUT": "timeout",
              "DNS_ERROR_TIMEOUT": "timeout", "WSAETIMEDOUT": "timeout",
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


def _exit_ip(source, family, *, allow_direct=True):
    if source.endswith("ident.me"):
        answer = http(source, allow_direct=allow_direct, text_ip=True)
    else:
        answer = http(source + "?format=json", allow_direct=allow_direct)
    address = ip_address(answer.pop("data", {}).get("ip"), family)
    if address is None and answer["status"] == "ok":
        answer["status"] = "invalid_response"
    return {**answer, "address": address, "scope": "process_http", "source": source}


def _ipv6_route(answers, snapshot):
    if snapshot is None:
        return {"status": "ipv6_route_unknown", "addresses": None, "route": None}
    routes, addresses = snapshot
    available = {owner for address, owners in addresses.items()
                 if address.version == 6 and not address.is_link_local
                 and not address.is_loopback and not address.is_unspecified for owner in owners}
    count = sum(address.version == 6 and not address.is_link_local
                and not address.is_loopback and not address.is_unspecified for address in addresses)
    destinations = [ipaddress.ip_address(record) for record in answers if ip_address(record, 6)]
    matched = [route for route in routes if route.network.version == 6 and (
        any(destination in route.network for destination in destinations) or
        not destinations and not route.network.prefixlen
    )]
    routed = bool(matched)
    usable = any(route.luid in available for route in matched)
    status = ("ok" if usable else "ipv6_no_route" if not routed else
              "ipv6_no_address" if not count else "ipv6_no_route_address")
    return {"status": status, "addresses": count, "route": routed}


def _ipv6_supported():
    if not socket.has_ipv6:
        return False
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM):
            return True
    except OSError:
        return False


def external_ip(family, *, extra_sources=False):
    if family == 4:
        return _exit_ip("https://api.ipify.org", 4)
    sources = {"api6.ipify.org": "https://api6.ipify.org"}
    if extra_sources:
        sources["v6.ident.me"] = "https://v6.ident.me"
    support = _ipv6_supported()
    snapshot = routing_snapshot() if support else None
    checks = {}
    result = {}
    for domain, source in sources.items():
        answer = dns(domain, "AAAA")
        local = _ipv6_route(answer.get("records", ()), snapshot)
        if not support:
            local["status"] = "unsupported"
        probe = _exit_ip(source, 6, allow_direct=local["status"] == "ok")
        result = probe
        record_status = answer["status"] if answer.get("records") else (
            "no_records" if answer["status"] == "ok" else answer["status"]
        )
        checks[domain] = {"aaaa": record_status, "dns_ms": answer.get("ms"), "local": local,
                          "transport": probe["status"], "transport_route": probe.get("route"),
                          "ms": probe.get("ms")}
        if probe["address"]:
            break
    if not result["address"]:
        probe_status = result["status"]
        if probe_status == "ipv6_direct_unavailable":
            result["status"] = local["status"]
        elif record_status == "ok" and local["status"] in {"ipv6_no_route", "ipv6_no_address", "ipv6_no_route_address"}:
            result["status"] = local["status"]
    return {**result, "system_support": support, "checks": checks}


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


_DRONEBL_CODES = {2, 3, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 255}
REPUTATION_SOURCES = (
    ("SpamCop", "bl.spamcop.net", "Адреса отправителей нежелательной почты", frozenset({2})),
    ("DroneBL", "dnsbl.dronebl.org", "Источники автоматизированных злоупотреблений", frozenset(_DRONEBL_CODES)),
)


def reputation(address, *, extra_sources=False, drop=None):
    family = ipaddress.ip_address(address).version
    results = []
    for name, zone, purpose, codes in REPUTATION_SOURCES[:2 if extra_sources else 1]:
        match = None
        status = "unsupported"
        if family == 4:
            prefix = ".".join(reversed(address.split(".")))
            query = prefix + "." + zone
            answer = dns(query)
            match = next((f"127.0.0.{code}" for code in sorted(codes)
                          if f"127.0.0.{code}" in answer.get("records", ())), None)
            if match:
                status = "listed"
            elif answer["status"] == "nxdomain":
                control = dns("2.0.0.127." + zone)
                status = "no_match" if "127.0.0.2" in control.get("records", ()) else (
                    "unavailable" if control["status"] in {"ok", "nxdomain", "no_records"} else control["status"]
                )
            elif answer["status"] == "ok":
                status = "invalid_response"
            else:
                status = answer["status"]
        results.append({"name": name, "source": zone, "purpose": purpose, "status": status,
                        "families": [4], "match": match, "checked_at": int(time())})
    if drop is not None:
        results.append(drop)
    statuses = {row["status"] for row in results} - {"unsupported"} or {"unsupported"}
    status = ("listed" if "listed" in statuses else "no_match" if statuses == {"no_match"}
              else "unsupported" if statuses == {"unsupported"} else "partial")
    return {"status": status, "address": address, "lists": results}


def dns_health():
    resolvers = _windows(_RESOLVERS, 8)
    checks = {f"{name} · {record}": dns(name, record)
              for name in ("www.cloudflare.com", "www.microsoft.com") for record in ("A", "AAAA")}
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


def direct_quality():
    policy = direct_policy()
    if policy.status != "ok":
        return {"status": policy.status, "reason": policy.reason, "source": "www.cloudflare.com"}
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
            "icmp": {"sent": len(responses), "received": received,
                     "rtt_ms": [result["ms"] for result in responses if result["status"] == "Success"],
                     "status": echo.get("error", "ok")}}


def stun():
    policy = direct_policy()
    if policy.status != "ok":
        return {"status": policy.status, "reason": policy.reason, "source": STUN_HOST}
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
