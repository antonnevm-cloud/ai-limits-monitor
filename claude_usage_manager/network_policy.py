"""Read-only network policy evidence. No proxy address or script is retained."""
from __future__ import annotations

import ctypes as ct
from ctypes import wintypes
from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import sys

from .process_utils import run_hidden


_ADVANCED = r"""
$ErrorActionPreference='Stop'
$browser=@{}
foreach($name in 'edge','chrome') {
  $vendor=if($name -eq 'edge'){'Microsoft\Edge'}else{'Google\Chrome'}
  $explicit=$false
  $uncertain=$false
  foreach($hive in 'HKLM:','HKCU:') {
    $path=Join-Path $hive "Software\Policies\$vendor"
    if(!(Test-Path -LiteralPath $path)){continue}
    $values=Get-ItemProperty -LiteralPath $path
    foreach($key in 'WebRtcIPHandling','WebRtcLocalhostIpHandling') {
      if($values.$key -eq 'disable_non_proxied_udp'){$explicit=$true}
    }
    if($values.ProxyMode -in 'fixed_servers','pac_script','auto_detect' -or
       $values.ProxySettings -or $values.WebRtcIPHandlingUrl -or
       (Test-Path -LiteralPath (Join-Path $path 'WebRtcIPHandlingUrl'))){$uncertain=$true}
  }
  $browser[$name]=if($explicit){'policy_restricted'}elseif($uncertain){'policy_unknown'}else{'browser_default'}
}
@{browser=$browser} | ConvertTo-Json -Compress -Depth 4
"""


def windows_json(script, timeout, **values):
    env = dict(os.environ, **{"AILM_PROBE_" + key: value for key, value in values.items()})
    exe = Path(env.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    try:
        command = "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)\n" + script
        result = run_hidden([str(exe), "-NoProfile", "-NonInteractive", "-Command", command],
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


class _IEProxy(ct.Structure):
    _fields_ = [("auto", wintypes.BOOL), ("pac", ct.c_void_p), ("proxy", ct.c_void_p), ("bypass", ct.c_void_p)]


class _DefaultProxy(ct.Structure):
    _fields_ = [("access", wintypes.DWORD), ("proxy", ct.c_void_p), ("bypass", ct.c_void_p)]


def _native_proxy():
    if sys.platform != "win32":
        return None, None
    winhttp = ct.WinDLL("winhttp", use_last_error=True)
    free = ct.WinDLL("kernel32").GlobalFree
    free.argtypes = [ct.c_void_p]
    free.restype = ct.c_void_p
    current = _IEProxy()
    machine = _DefaultProxy()
    current_proxy = None
    machine_proxy = None
    try:
        get_ie = winhttp.WinHttpGetIEProxyConfigForCurrentUser
        get_ie.argtypes = [ct.POINTER(_IEProxy)]
        get_ie.restype = wintypes.BOOL
        if get_ie(ct.byref(current)):
            current_proxy = {"auto": bool(current.auto), "pac": bool(current.pac), "proxy": bool(current.proxy)}
        get_default = winhttp.WinHttpGetDefaultProxyConfiguration
        get_default.argtypes = [ct.POINTER(_DefaultProxy)]
        get_default.restype = wintypes.BOOL
        if get_default(ct.byref(machine)):
            machine_proxy = machine.access == 3 or bool(machine.proxy)
    finally:
        for value in (current.pac, current.proxy, current.bypass, machine.proxy, machine.bypass):
            if value:
                free(value)
    return current_proxy, machine_proxy


def environment_proxy(env=None):
    env = os.environ if env is None else env
    keys = {key.upper() for key, value in env.items() if value}
    return {"https": bool(keys & {"HTTPS_PROXY", "ALL_PROXY"}),
            "http": bool(keys & {"HTTP_PROXY", "ALL_PROXY"}), "exceptions": "NO_PROXY" in keys}


def _advanced_proxy():
    exe = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/netsh.exe"
    try:
        completed = run_hidden([str(exe), "winhttp", "show", "advproxy"], capture_output=True, timeout=4)
        body = completed.stdout.decode("ascii", errors="replace")
        start = body.find("{")
        if completed.returncode != 0 or start < 0:
            return None
        data, _ = json.JSONDecoder().raw_decode(body[start:])
        if type(data.get("AutoDetect")) is not bool:
            return None
        return {"auto": data["AutoDetect"],
                "proxy": bool(data.get("ProxyIsEnabled") or data.get("Proxy")),
                "pac": bool(data.get("AutoConfigIsEnabled") or data.get("AutoconfigUrl"))}
    except (OSError, ValueError, subprocess.SubprocessError, AttributeError):
        return None


@dataclass(frozen=True)
class Policy:
    status: str
    reason: str


def direct_policy(*, browser=None, runner=windows_json, native=_native_proxy, advanced_reader=_advanced_proxy, env=None):
    """PAC and WPAD select web routes, so their result cannot authorize raw sockets."""
    try:
        wininet, winhttp_default = native()
        advanced = advanced_reader()
        details = runner(_ADVANCED, 5) if browser else {}
    except (OSError, ValueError, AttributeError):
        return Policy("policy_unknown", "policy_read")
    browser_rule = (details.get("browser") or {}).get(browser) if browser else None
    if browser_rule == "policy_restricted":
        return Policy("policy_restricted", "browser_udp")
    environment = environment_proxy(env)
    if environment["https"] or environment["http"]:
        return Policy("policy_unknown", "environment_proxy")
    if wininet is None or winhttp_default is None or advanced is None:
        return Policy("policy_unknown", "policy_read")
    if wininet["pac"] or advanced["pac"]:
        return Policy("policy_unknown", "pac_raw_route")
    if wininet["proxy"] or winhttp_default or advanced["proxy"]:
        return Policy("policy_unknown", "configured_proxy")
    if wininet["auto"] or advanced["auto"]:
        return Policy("policy_unknown", "proxy_autodetection")
    if browser and browser_rule != "browser_default":
        return Policy("policy_unknown", "browser_policy")
    return Policy("ok", "direct_system_route")
