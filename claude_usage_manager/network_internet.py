"""Internet scope inferred from local routing and already-established agent sockets."""
from __future__ import annotations

from collections import defaultdict
import hashlib
import ipaddress
import sys

from .network_counters import _ticks, interface_snapshot
from .network_diagnostics import collect
from .network_routes import address_key, routing_snapshot

MODE = "internet"
# Full tunnels often replace a default with two /1 routes. The two large IPv4
# regions and the IPv6 global-unicast block keep internal destinations out.
REGIONS = tuple(ipaddress.ip_network(value) for value in ("0.0.0.0/1", "128.0.0.0/1", "2000::/3"))


def _best(candidates):
    if not candidates:
        return []
    rank = max((route.network.prefixlen, -route.metric) for route in candidates)
    return [route for route in candidates if (route.network.prefixlen, -route.metric) == rank]


def _single_interface(routes):
    return routes[0].luid if routes and len({route.luid for route in routes}) == 1 else None


def _broad_routes(region, routes):
    # Refine only when more-specific wide routes cover the whole region.
    # An isolated host or office route never becomes a background internet link.
    limit = 8 if region.version == 4 else 12
    narrower = {route.network for route in routes if route.network.version == region.version
                and region.prefixlen < route.network.prefixlen <= limit and route.network.subnet_of(region)}
    if narrower and list(ipaddress.collapse_addresses(narrower)) == [region]:
        for half in region.subnets():
            yield from _broad_routes(half, routes)
    else:
        yield _best([route for route in routes if region.version == route.network.version
                     and region.subnet_of(route.network)])


def _peer(row):
    try:
        remote = address_key(ipaddress.ip_address(row.remote))
        local = address_key(ipaddress.ip_address(row.local))
    except ValueError:
        return None, None
    return local, remote


def determine_scope(interfaces, routing, peers, families, key):
    """Return sanitized evidence and the interface IDs eligible for link evaluation."""
    inventory = interfaces or {}
    if routing is None or interfaces is None:
        return {"mode": MODE, "status": "unavailable", "reason": "routing_unavailable",
                "interfaces": [], "agents": {}, "signature": None}
    routes, addresses = routing
    usable = {luid for luid, (_, data, _) in inventory.items()
              if data["status"] == 1 and data["kind"] not in {"loopback", "filter"}}
    routes = [route for route in routes if route.luid in usable]
    selected = defaultdict(set)
    paths = set()
    ambiguous = set()
    broad = set()
    broad_paths = set()
    for region in REGIONS:
        groups = list(_broad_routes(region, routes))
        if groups and all(_single_interface(candidates) is not None for candidates in groups):
            broad.add(region)
        for candidates in groups:
            luid = _single_interface(candidates)
            if luid is not None:
                selected[luid].add("default_route" if candidates[0].network.prefixlen == 0 else "broad_route")
                broad_paths.update(candidates)
            elif candidates:
                ambiguous.update(route.luid for route in candidates)
    paths.update(broad_paths)

    observations = defaultdict(lambda: {"public": 0, "direct": 0, "local_or_proxy": 0, "unknown": 0,
                                        "interfaces": set()})
    route_cache = {}
    for agent, row in peers:
        record = observations[agent]
        local, peer = _peer(row)
        if local is None or peer is None or local.version != peer.version:
            record["unknown"] += 1
            continue
        if not peer.is_global or peer.is_multicast:
            record["local_or_proxy"] += 1
            continue
        record["public"] += 1
        if peer not in route_cache:
            route_cache[peer] = _best([route for route in routes if peer.version == route.network.version
                                       and peer in route.network])
        candidates = route_cache[peer]
        local_owners = addresses.get(local, set())
        matching = [route for route in candidates if route.luid in local_owners]
        luid = _single_interface(matching)
        if luid is None:
            record["unknown"] += 1
            continue
        record["direct"] += 1
        record["interfaces"].add(inventory[luid][0])
        selected[luid].add("agent_socket")
        paths.update(matching)

    rows = []
    for luid, (opaque, data, _) in inventory.items():
        reasons = selected.get(luid)
        if reasons:
            reason = "observed_internet_path"
        elif data["kind"] == "loopback":
            reason = "loopback"
        elif luid not in usable:
            reason = "inactive"
        elif luid in ambiguous:
            reason = "equal_route_metrics"
        elif any(route.luid == luid and route.network.prefixlen == 0 for route in routes):
            reason = "fallback_default"
        else:
            reason = "no_matching_internet_route"
        rows.append({"id": opaque, "kind": data["kind"], "status": data["status"],
                     "included": bool(reasons), "reason": reason, "evidence": sorted(reasons or ()),
                     "families": sorted({route.network.version for route in paths if route.luid == luid})})
    rows.sort(key=lambda row: (not row["included"], row["kind"], row["id"]))
    agent_data = {agent: {**counts, "interfaces": sorted(counts["interfaces"])}
                  for agent, counts in observations.items()}
    direct = sum(counts["direct"] for counts in agent_data.values())
    unresolved = any(counts["local_or_proxy"] or counts["unknown"] for counts in agent_data.values())
    broad_families = {region.version for region in broad}
    broad_missing = not broad or any(region not in broad and region.version in broad_families for region in REGIONS)
    signature = None
    if selected:
        digest = hashlib.blake2s(key=key, digest_size=12)
        broad_interfaces = {item.luid for item in broad_paths}
        signature_paths = broad_paths | {item for item in paths if item.luid not in broad_interfaces}
        for path in sorted(signature_paths, key=lambda route: (route.luid, route.network.version,
                           int(route.network.network_address), route.network.prefixlen, route.next_hop)):
            digest.update(path.luid.to_bytes(8, "little"))
            digest.update(path.network.network_address.packed)
            digest.update(bytes((path.network.version, path.network.prefixlen)))
            digest.update(path.next_hop)
        signature = digest.hexdigest()
    if not selected:
        status, reason = "unavailable", "no_observed_route"
    elif unresolved:
        status, reason = "partial", "agent_path_unresolved"
    elif ambiguous or broad_missing or len(families) < 2:
        status, reason = "partial", "route_coverage_limited"
    elif not direct:
        status, reason = "partial", "no_direct_agent_socket"
    else:
        status, reason = "known", "observed_internet_path"
    diagnostic_signature = None
    if broad_paths:
        digest = hashlib.blake2s(key=key, digest_size=12)
        route_interfaces = {route.luid for route in broad_paths}
        for path in sorted(broad_paths, key=lambda route: (route.luid, route.network.version,
                           int(route.network.network_address), route.network.prefixlen, route.next_hop)):
            digest.update(path.luid.to_bytes(8, "little"))
            digest.update(path.network.network_address.packed)
            digest.update(bytes((path.network.version, path.network.prefixlen)))
            digest.update(path.next_hop)
        # IPv6 privacy addresses rotate within the same network. Only use their prefix here.
        local_networks = {address.packed if address.version == 4 else address.packed[:8]
                          for address, owners in addresses.items()
                          if owners.intersection(route_interfaces) and not address.is_link_local}
        for network in sorted(local_networks):
            digest.update(bytes([len(network)]))
            digest.update(network)
        diagnostic_signature = digest.hexdigest()
    return {"mode": MODE, "status": status, "reason": reason, "interfaces": rows,
            "agents": agent_data, "signature": signature, "diagnostic_signature": diagnostic_signature}


def collect_internet(key):
    interfaces = interface_snapshot(key)
    routing = routing_snapshot()
    scope = None

    def observe(peers, families):
        nonlocal scope
        scope = determine_scope(interfaces, routing, peers, families, key)

    agent_sample = collect(observe_routes=observe)
    if scope is None:
        scope = determine_scope(interfaces, routing, (), (), key)
    included = {row["id"] for row in scope["interfaces"] if row["included"]}
    system = {
        "uptime_ms": int(_ticks()()) if sys.platform == "win32" else None,
        "tcp": {},
        "interfaces": {opaque: data for opaque, data, _ in (interfaces or {}).values() if opaque in included},
        "scope": scope,
    }
    return agent_sample, system
