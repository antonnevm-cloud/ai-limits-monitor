"""Passive route and interface lookups using the Windows IP Helper ABI."""
from __future__ import annotations

import ctypes as ct
from dataclasses import dataclass
from functools import lru_cache
import ipaddress
import sys

from .network_counters import DWORD, ULONG64, _ip_helper
from .network_diagnostics import AF_INET, AF_INET6

USHORT = ct.c_uint16
BYTE = ct.c_uint8


class Sockaddr4(ct.Structure):
    _fields_ = [("family", USHORT), ("port", USHORT), ("address", BYTE * 4), ("padding", BYTE * 8)]


class Sockaddr6(ct.Structure):
    _fields_ = [("family", USHORT), ("port", USHORT), ("flow", DWORD), ("address", BYTE * 16),
                ("scope", DWORD)]


class Sockaddr(ct.Union):
    _fields_ = [("ipv4", Sockaddr4), ("ipv6", Sockaddr6), ("family", USHORT)]

    def address(self):
        if self.family == AF_INET:
            return ipaddress.IPv4Address(bytes(self.ipv4.address))
        if self.family == AF_INET6:
            return ipaddress.IPv6Address(bytes(self.ipv6.address))
        return None


class Prefix(ct.Structure):
    _fields_ = [("Address", Sockaddr), ("Length", BYTE)]


class ForwardRow(ct.Structure):
    _fields_ = [
        ("InterfaceLuid", ULONG64), ("InterfaceIndex", DWORD), ("DestinationPrefix", Prefix),
        ("NextHop", Sockaddr), ("SitePrefixLength", BYTE), ("ValidLifetime", DWORD),
        ("PreferredLifetime", DWORD), ("Metric", DWORD), ("Protocol", DWORD),
        ("Loopback", BYTE), ("AutoconfigureAddress", BYTE), ("Publish", BYTE), ("Immortal", BYTE),
        ("Age", DWORD), ("Origin", DWORD),
    ]


class InterfaceIpRow(ct.Structure):
    _fields_ = [
        ("Family", USHORT), ("InterfaceLuid", ULONG64), ("InterfaceIndex", DWORD),
        ("MaxReassemblySize", DWORD), ("InterfaceIdentifier", ULONG64),
        ("MinRouterAdvertisementInterval", DWORD), ("MaxRouterAdvertisementInterval", DWORD),
        *[(name, BYTE) for name in (
            "AdvertisingEnabled", "ForwardingEnabled", "WeakHostSend", "WeakHostReceive",
            "UseAutomaticMetric", "UseNeighborUnreachabilityDetection",
            "ManagedAddressConfigurationSupported", "OtherStatefulConfigurationSupported", "AdvertiseDefaultRoute",
        )],
        *[(name, DWORD) for name in (
            "RouterDiscoveryBehavior", "DadTransmits", "BaseReachableTime", "RetransmitTime",
            "PathMtuDiscoveryTimeout", "LinkLocalAddressBehavior", "LinkLocalAddressTimeout",
        )],
        ("ZoneIndices", DWORD * 16), ("SitePrefixLength", DWORD), ("Metric", DWORD), ("NlMtu", DWORD),
        ("Connected", BYTE), ("SupportsWakeUpPatterns", BYTE), ("SupportsNeighborDiscovery", BYTE),
        ("SupportsRouterDiscovery", BYTE), ("ReachableTime", DWORD), ("TransmitOffload", BYTE),
        ("ReceiveOffload", BYTE), ("DisableDefaultRoutes", BYTE),
    ]


class UnicastRow(ct.Structure):
    _fields_ = [
        ("Address", Sockaddr), ("InterfaceLuid", ULONG64), ("InterfaceIndex", DWORD),
        ("PrefixOrigin", DWORD), ("SuffixOrigin", DWORD), ("ValidLifetime", DWORD),
        ("PreferredLifetime", DWORD), ("OnLinkPrefixLength", BYTE), ("SkipAsSource", BYTE),
        ("DadState", DWORD), ("ScopeId", DWORD), ("CreationTimeStamp", ct.c_int64),
    ]


class ForwardTable(ct.Structure):
    _fields_ = [("NumEntries", DWORD), ("Table", ForwardRow * 1)]


class InterfaceIpTable(ct.Structure):
    _fields_ = [("NumEntries", DWORD), ("Table", InterfaceIpRow * 1)]


class UnicastTable(ct.Structure):
    _fields_ = [("NumEntries", DWORD), ("Table", UnicastRow * 1)]


@dataclass(frozen=True)
class Route:
    network: ipaddress.IPv4Network | ipaddress.IPv6Network
    luid: int
    metric: int
    next_hop: bytes = b""


@lru_cache(maxsize=1)
def _native_functions():
    dll = _ip_helper()
    result = {}
    for name, table in (("GetIpForwardTable2", ForwardTable),
                        ("GetIpInterfaceTable", InterfaceIpTable), ("GetUnicastIpAddressTable", UnicastTable)):
        func = getattr(dll, name)
        func.argtypes = [USHORT, ct.POINTER(ct.POINTER(table))]
        func.restype = DWORD
        result[table] = func
    return result, dll.FreeMibTable


def _read(table, row, convert):
    functions, release = _native_functions()
    pointer = ct.POINTER(table)()
    code = functions[table](0, ct.byref(pointer))  # AF_UNSPEC
    if code or not pointer:
        raise OSError("IP Helper table unavailable")
    try:
        count = pointer.contents.NumEntries
        if count > 32768:
            raise ValueError("IP Helper table too large")
        address = ct.addressof(pointer.contents) + table.Table.offset
        return [convert(item) for item in (row * count).from_address(address)]
    finally:
        release(pointer)


def _route(row):
    prefix = row.DestinationPrefix.Address.address()
    if prefix is None or row.Loopback or not row.ValidLifetime:
        return None
    try:
        network = ipaddress.ip_network((prefix, row.DestinationPrefix.Length), strict=False)
    except ValueError:
        return None
    next_hop = row.NextHop.address()
    return network, row.InterfaceLuid, row.Metric, next_hop.packed if next_hop else b""


def address_key(address):
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        return address.ipv4_mapped
    return address


def _assigned(row):
    address = row.Address.address()
    # Preferred and deprecated addresses can still own an existing socket.
    return (address_key(address), row.InterfaceLuid) if address is not None and row.DadState in {3, 4} else None


def routing_snapshot():
    """Return local route candidates and address owners. No address is persisted."""
    if sys.platform != "win32":
        return None
    try:
        interfaces = _read(InterfaceIpTable, InterfaceIpRow, lambda r: (
            r.Family, r.InterfaceLuid, r.Connected, r.Metric, r.DisableDefaultRoutes
        ))
        metrics = {(4 if family == AF_INET else 6, luid): (metric, bool(disable))
                   for family, luid, connected, metric, disable in interfaces
                   if connected and family in {AF_INET, AF_INET6} and metric != 0xffffffff}
        routes = []
        for result in _read(ForwardTable, ForwardRow, _route):
            if result is None:
                continue
            net, luid, offset, gateway = result
            record = metrics.get((net.version, luid))
            if record and offset != 0xffffffff and (net.prefixlen or not record[1]):
                routes.append(Route(net, luid, offset + record[0], gateway))
    except (OSError, ValueError):
        return None
    addresses = {}
    try:
        for result in _read(UnicastTable, UnicastRow, _assigned):
            if result is not None:
                address, luid = result
                addresses.setdefault(address, set()).add(luid)
    except (OSError, ValueError):
        pass
    return routes, addresses
