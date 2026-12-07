"""Use the public Spamhaus DROP feed locally with one download per family per day."""
from __future__ import annotations

from contextlib import closing
import ipaddress
import json
import sqlite3
import time


_DAY = 86400
_SOURCE = "https://www.spamhaus.org/drop/drop_v{}.json"


def _feed(body, family, now):
    networks = []
    meta = {}
    for line in body.splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        if not isinstance(item, dict):
            raise ValueError("invalid DROP record")
        if "cidr" in item:
            network = ipaddress.ip_network(item["cidr"])
            if network.version != family:
                raise ValueError("invalid DROP family")
            networks.append(network)
        else:
            meta = item
        if len(networks) > 25000:
            raise ValueError("DROP feed too large")
    stamp = meta.get("timestamp")
    credit = meta.get("copyright")
    if (not networks or type(stamp) not in (int, float) or not now - 3 * _DAY <= stamp <= now + 300
            or not isinstance(credit, str) or "Spamhaus" not in credit):
        raise ValueError("invalid or outdated DROP feed")
    return networks, int(stamp), credit[:160]


def check_drop(db, address, transport, *, now=None):
    now = int(time.time()) if now is None else now
    address = ipaddress.ip_address(address)
    source = _SOURCE.format(address.version)
    report = {"name": "Spamhaus DROP", "source": source, "families": [4, 6],
              "purpose": "Сетевые диапазоны, опубликованные в защитном списке маршрутизации",
              "match": None, "checked_at": now}
    try:
        with closing(sqlite3.connect(db, timeout=2)) as conn, conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS reputation_drop(
                         family INTEGER PRIMARY KEY, at INTEGER NOT NULL, status TEXT NOT NULL, body TEXT NOT NULL)""")
            row = conn.execute("SELECT at,status,body FROM reputation_drop WHERE family=?", (address.version,)).fetchone()
            download = row is None or now - row[0] >= _DAY
            if download:
                # Reserve the refresh before going to the network. A restart cannot repeat it.
                conn.execute("INSERT OR REPLACE INTO reputation_drop VALUES (?,?,?,?)",
                             (address.version, now, "unavailable", ""))
        if download:
            reply = transport(source, feed=True)
            status, body = reply["status"], reply.get("body", "")
            if status == "ok":
                try:
                    _feed(body, address.version, now)
                except (ValueError, TypeError):
                    status = "invalid_response"
            row = (now, status, body if status == "ok" else "")
            with closing(sqlite3.connect(db, timeout=2)) as conn, conn:
                conn.execute("UPDATE reputation_drop SET status=?,body=? WHERE family=? AND at=?",
                             (row[1], row[2], address.version, now))
        at, status, body = row
        report["source_at"] = at
        if status != "ok":
            return {**report, "status": status}
        networks, stamp, credit = _feed(body, address.version, now)
        match = next((str(network) for network in networks if address in network), None)
        return {**report, "status": "listed" if match else "no_match", "match": match,
                "dataset_at": stamp, "credit": credit}
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return {**report, "status": "unavailable"}
