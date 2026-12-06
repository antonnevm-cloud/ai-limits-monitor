"""Passive Windows IP Helper counters. No interface names or addresses are retained."""
from __future__ import annotations

import ctypes as ct
from functools import lru_cache
import hashlib
import sys

from .network_diagnostics import AF_INET, AF_INET6

DWORD = ct.c_uint32
ULONG64 = ct.c_uint64

# Windows SDK shared/tcpmib.h, MIB_TCPSTATS_LH.
class TcpStats(ct.Structure):
    _fields_ = [(name, DWORD) for name in (
        "dwRtoAlgorithm", "dwRtoMin", "dwRtoMax", "dwMaxConn", "dwActiveOpens",
        "dwPassiveOpens", "dwAttemptFails", "dwEstabResets", "dwCurrEstab",
        "dwInSegs", "dwOutSegs", "dwRetransSegs", "dwInErrs", "dwOutRsts", "dwNumConns",
    )]


class Guid(ct.Structure):
    _fields_ = [("Data1", DWORD), ("Data2", ct.c_uint16), ("Data3", ct.c_uint16),
                ("Data4", ct.c_ubyte * 8)]


# Windows SDK shared/netioapi.h and ifdef.h. WCHAR is two bytes on Windows.
class InterfaceRow(ct.Structure):
    _fields_ = [
        ("InterfaceLuid", ULONG64), ("InterfaceIndex", DWORD), ("InterfaceGuid", Guid),
        ("Alias", ct.c_uint16 * 257), ("Description", ct.c_uint16 * 257),
        ("PhysicalAddressLength", DWORD), ("PhysicalAddress", ct.c_ubyte * 32),
        ("PermanentPhysicalAddress", ct.c_ubyte * 32),
        *[(name, DWORD) for name in (
            "Mtu", "Type", "TunnelType", "MediaType", "PhysicalMediumType", "AccessType", "DirectionType",
        )],
        ("InterfaceAndOperStatusFlags", ct.c_ubyte),
        ("OperStatus", DWORD), ("AdminStatus", DWORD), ("MediaConnectState", DWORD),
        ("NetworkGuid", Guid), ("ConnectionType", DWORD),
        *[(name, ULONG64) for name in (
            "TransmitLinkSpeed", "ReceiveLinkSpeed",
            "InOctets", "InUcastPkts", "InNUcastPkts", "InDiscards", "InErrors", "InUnknownProtos",
            "InUcastOctets", "InMulticastOctets", "InBroadcastOctets",
            "OutOctets", "OutUcastPkts", "OutNUcastPkts", "OutDiscards", "OutErrors",
            "OutUcastOctets", "OutMulticastOctets", "OutBroadcastOctets", "OutQLen",
        )],
    ]


class InterfaceTable(ct.Structure):
    _fields_ = [("NumEntries", DWORD), ("Table", InterfaceRow * 1)]


@lru_cache(maxsize=1)
def _ip_helper():
    dll = ct.WinDLL("iphlpapi.dll", winmode=0x800)  # LOAD_LIBRARY_SEARCH_SYSTEM32
    dll.GetTcpStatisticsEx.argtypes = [ct.POINTER(TcpStats), DWORD]
    dll.GetTcpStatisticsEx.restype = DWORD
    dll.GetIfTable2.argtypes = [ct.POINTER(ct.POINTER(InterfaceTable))]
    dll.GetIfTable2.restype = DWORD
    dll.FreeMibTable.argtypes = [ct.c_void_p]
    dll.FreeMibTable.restype = None
    return dll


@lru_cache(maxsize=1)
def _ticks():
    fn = ct.WinDLL("kernel32.dll", winmode=0x800).GetTickCount64
    fn.argtypes = []
    fn.restype = ULONG64
    return fn


def system_tcp_counters(*, platform=None, reader=None) -> dict:
    platform = sys.platform if platform is None else platform
    result = {"ipv4": None, "ipv6": None}
    if platform != "win32":
        return result
    reader = _ip_helper().GetTcpStatisticsEx if reader is None else reader
    for family, address_family in (("ipv4", AF_INET), ("ipv6", AF_INET6)):
        stats = TcpStats()
        if reader(ct.pointer(stats), address_family) == 0:
            result[family] = {
                "sent_segments": stats.dwOutSegs, "retransmitted_segments": stats.dwRetransSegs,
                "connection_attempt_failures": stats.dwAttemptFails,
                "established_resets": stats.dwEstabResets,
                "active_opens": stats.dwActiveOpens, "passive_opens": stats.dwPassiveOpens,
            }
    return result


def _interface_record(row, key):
    identity = bytes(row.InterfaceGuid) + row.InterfaceLuid.to_bytes(8, "little")
    identity += row.InterfaceIndex.to_bytes(4, "little")
    interface_id = hashlib.blake2s(identity, key=key, digest_size=12).hexdigest()
    kind = {24: "loopback", 131: "tunnel", 23: "tunnel"}.get(row.Type)
    if kind is None:
        flags = row.InterfaceAndOperStatusFlags
        kind = "filter" if flags & 2 else "physical" if flags & 1 else "virtual"
    return interface_id, {
        "kind": kind, "status": row.OperStatus,
        "counters": {
            # Include traffic components separately so a reset cannot be masked by a sum.
            "rx_unicast": row.InUcastPkts, "rx_other": row.InNUcastPkts,
            "tx_unicast": row.OutUcastPkts, "tx_other": row.OutNUcastPkts,
            "rx_error": row.InErrors, "tx_error": row.OutErrors,
            "rx_drop": row.InDiscards, "tx_drop": row.OutDiscards,
        },
    }


def interface_snapshot(key: bytes, *, platform=None, helper=None) -> dict | None:
    platform = sys.platform if platform is None else platform
    if platform != "win32":
        return None
    helper = _ip_helper() if helper is None else helper
    table = ct.POINTER(InterfaceTable)()
    if helper.GetIfTable2(ct.byref(table)) != 0 or not table:
        return None
    try:
        count = table.contents.NumEntries
        if count > 4096:
            return None
        address = ct.addressof(table.contents) + InterfaceTable.Table.offset
        rows = (InterfaceRow * count).from_address(address)
        # Filter modules mirror other interfaces and are not independent links.
        result = {}
        for row in rows:
            if row.InterfaceAndOperStatusFlags & 2:
                continue
            opaque, data = _interface_record(row, key)
            alias = bytes(row.Alias).decode("utf-16-le", errors="replace").partition("\0")[0]
            result[row.InterfaceLuid] = (opaque, data, alias)
        return result
    finally:
        helper.FreeMibTable(table)


def interface_counters(key: bytes, *, platform=None, helper=None) -> dict | None:
    rows = interface_snapshot(key, platform=platform, helper=helper)
    if rows is None:
        return None
    return {opaque: data for opaque, data, _ in rows.values()}


def system_sample(key: bytes) -> dict:
    if sys.platform != "win32":
        return {"uptime_ms": None, "tcp": {}, "interfaces": None}
    try:
        tcp = system_tcp_counters()
    except OSError:
        tcp = {}
    try:
        interfaces = interface_counters(key)
    except OSError:
        interfaces = None
    return {"uptime_ms": int(_ticks()()), "tcp": tcp, "interfaces": interfaces}
