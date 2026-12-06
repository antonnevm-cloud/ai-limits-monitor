"""Opt-in, local-only Windows TCP snapshots. No traffic generation or interception.

Only exact, known executable names are attributed. TCP rows are observations,
not requests, outages, provider endpoints, or evidence of an internet exit IP.
Raw addresses, process IDs, paths, command lines and credentials are not stored.
"""
from __future__ import annotations

import argparse
import ctypes as ct
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
import ipaddress
import json
from pathlib import Path
import sqlite3
import sys
import time

AF_INET = 2
AF_INET6 = 23  # Windows address-family value.
DWord = ct.c_uint32
AGENTS = ("claude", "codex", "grok", "antigravity")
EXECUTABLES = {
    "claude.exe": "claude", "codex.exe": "codex",
    "grok.exe": "grok", "grok-build.exe": "grok",
    "agy.exe": "antigravity", "antigravity.exe": "antigravity",
}
STATES = {
    1: "closed", 2: "listen", 3: "syn_sent", 4: "syn_received",
    5: "established", 6: "fin_wait_1", 7: "fin_wait_2",
    8: "close_wait", 9: "closing", 10: "last_ack",
    11: "time_wait", 12: "delete_tcb",
}
APP_ID = 0x414C4E50  # ALNP; dedicated pilot database, never usage.db.
SCHEMA_VERSION = 1


class _Tcp4(ct.Structure):
    _fields_ = [(name, DWord) for name in
                ("state", "local_addr", "local_port", "remote_addr", "remote_port", "pid")]


class _Tcp6(ct.Structure):
    _fields_ = [
        ("local_addr", ct.c_ubyte * 16), ("local_scope", DWord), ("local_port", DWord),
        ("remote_addr", ct.c_ubyte * 16), ("remote_scope", DWord), ("remote_port", DWord),
        ("state", DWord), ("pid", DWord),
    ]


class _ProcessEntry(ct.Structure):
    _fields_ = [
        ("size", DWord), ("usage", DWord), ("pid", DWord),
        ("default_heap", ct.c_size_t), ("module_id", DWord), ("threads", DWord),
        ("parent_pid", DWord), ("base_priority", ct.c_int32), ("flags", DWord),
        ("exe", ct.c_wchar * 260),
    ]


@dataclass(frozen=True)
class TcpRow:
    pid: int
    state: int
    remote: bytes
    local: bytes = b""


def _require_windows():
    if sys.platform != "win32":
        raise OSError("Windows only")


def process_names() -> dict[int, str]:
    _require_windows()
    k32 = ct.WinDLL("kernel32", use_last_error=True)
    snapshot = k32.CreateToolhelp32Snapshot
    snapshot.argtypes = [DWord, DWord]
    snapshot.restype = ct.c_void_p
    first, nxt = k32.Process32FirstW, k32.Process32NextW
    for fn in (first, nxt):
        fn.argtypes = [ct.c_void_p, ct.POINTER(_ProcessEntry)]
        fn.restype = ct.c_int
    close = k32.CloseHandle
    close.argtypes = [ct.c_void_p]
    close.restype = ct.c_int
    handle = snapshot(2, 0)  # TH32CS_SNAPPROCESS
    if handle is None or handle == ct.c_void_p(-1).value:
        raise ct.WinError(ct.get_last_error())
    result = {}
    try:
        entry = _ProcessEntry()
        entry.size = ct.sizeof(entry)
        if not first(handle, ct.byref(entry)):
            raise ct.WinError(ct.get_last_error())
        while True:
            result[entry.pid] = entry.exe.casefold()
            if not nxt(handle, ct.byref(entry)):
                if ct.get_last_error() != 18:  # ERROR_NO_MORE_FILES
                    raise ct.WinError(ct.get_last_error())
                break
    finally:
        close(handle)
    return result


def _read_processes() -> dict[int, str]:
    return {pid: EXECUTABLES[name] for pid, name in process_names().items() if name in EXECUTABLES}


def _decode_table(raw: bytes, family: int) -> list[TcpRow]:
    if family not in (AF_INET, AF_INET6) or len(raw) < 4:
        raise ValueError("invalid table")
    row_type = _Tcp4 if family == AF_INET else _Tcp6
    width = ct.sizeof(row_type)
    count = int.from_bytes(raw[:4], "little")
    if 4 + count * width > len(raw):
        raise ValueError("truncated TCP table")
    result = []
    for i in range(count):
        row = row_type.from_buffer_copy(raw, 4 + i * width)
        remote = (row.remote_addr.to_bytes(4, "little") if family == AF_INET
                  else bytes(row.remote_addr))
        local = row.local_addr.to_bytes(4, "little") if family == AF_INET else bytes(row.local_addr)
        result.append(TcpRow(row.pid, row.state, remote, local))
    return result


def _read_tcp(family: int) -> list[TcpRow]:
    _require_windows()
    fn = ct.WinDLL("iphlpapi", use_last_error=True).GetExtendedTcpTable
    fn.argtypes = [ct.c_void_p, ct.POINTER(DWord), ct.c_int, DWord, ct.c_int, DWord]
    fn.restype = DWord
    size = DWord()
    code = fn(None, ct.byref(size), 0, family, 5, 0)  # TCP_TABLE_OWNER_PID_ALL
    if code not in (0, 122):
        raise ct.WinError(code)
    for _ in range(4):
        if not 4 <= size.value <= 64 * 1024 * 1024:
            raise ValueError("invalid TCP table size")
        buf = ct.create_string_buffer(size.value)
        code = fn(buf, ct.byref(size), 0, family, 5, 0)
        if code == 0:
            return _decode_table(buf.raw, family)
        if code != 122:  # ERROR_INSUFFICIENT_BUFFER, table grew
            raise ct.WinError(code)
    raise OSError("TCP table changed too quickly")


def _scope(row: TcpRow) -> str:
    if row.state == 2:
        return "no_remote"
    addr = ipaddress.ip_address(row.remote)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    if addr.is_unspecified:
        return "no_remote"
    return "loopback" if addr.is_loopback else "nonloopback"


def _summarize(rows: list[TcpRow], owners: dict[int, str]) -> dict:
    states = {a: Counter() for a in AGENTS}
    scopes = {a: Counter() for a in AGENTS}
    for row in rows:
        agent = owners.get(row.pid)
        if agent in states:
            states[agent][STATES.get(row.state, "unknown")] += 1
            scopes[agent][_scope(row)] += 1
    return {
        a: {
            "rows": sum(states[a].values()),
            "states": dict(states[a]),
            "remote_scope": {key: scopes[a][key] for key in
                             ("loopback", "nonloopback", "no_remote")},
        }
        for a in AGENTS
    }


def _error_code(exc: Exception) -> str:
    code = getattr(exc, "winerror", None)
    return f"winerror_{code}" if isinstance(code, int) else type(exc).__name__


def collect(process_reader=_read_processes, tcp_reader=_read_tcp, *, observe_routes=None) -> dict:
    started = time.perf_counter()
    stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    data = {"observed_at": stamp, "status": "unavailable", "errors": {},
            "agents": {a: {"processes": None, "ipv4": None, "ipv6": None} for a in AGENTS}}
    try:
        before = process_reader()
    except (OSError, ValueError) as exc:
        data["errors"]["processes"] = _error_code(exc)
        data["collection_ms"] = round((time.perf_counter() - started) * 1000, 2)
        return data
    tables = {}
    for key, family in (("ipv4", AF_INET), ("ipv6", AF_INET6)):
        try:
            tables[key] = tcp_reader(family)
        except (OSError, ValueError) as exc:
            data["errors"][key] = _error_code(exc)
    try:
        after = process_reader()
    except (OSError, ValueError) as exc:
        data["errors"]["processes"] = _error_code(exc)
        data["collection_ms"] = round((time.perf_counter() - started) * 1000, 2)
        return data
    # Discard target PIDs whose observed identity changed during the read.
    owners = {pid: agent for pid, agent in before.items() if after.get(pid) == agent}
    data["process_churn"] = len(set(before.items()) ^ set(after.items()))
    counts = Counter(owners.values())
    for a in AGENTS:
        data["agents"][a]["processes"] = counts[a]
    for key, rows in tables.items():
        results = _summarize(rows, owners)
        for a in AGENTS:
            data["agents"][a][key] = results[a]
    if observe_routes is not None:
        observe_routes(((owners[row.pid], row) for rows in tables.values() for row in rows
                        if row.pid in owners and row.state == 5), tables.keys())
    if tables:
        data["status"] = "partial" if data["errors"] or data["process_churn"] else "ok"
    data["collection_ms"] = round((time.perf_counter() - started) * 1000, 2)
    return data


def _verify_db(conn: sqlite3.Connection, *, create: bool) -> None:
    app_id = conn.execute("PRAGMA application_id").fetchone()[0]
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if app_id == APP_ID and version == SCHEMA_VERSION:
        return
    if not create or app_id != 0 or version != 0 or conn.execute(
        "SELECT 1 FROM sqlite_master LIMIT 1"
    ).fetchone():
        raise ValueError("not a network pilot database")
    conn.execute("CREATE TABLE samples (id INTEGER PRIMARY KEY, observed_at TEXT NOT NULL, "
                 "status TEXT NOT NULL, payload TEXT NOT NULL)")
    conn.execute(f"PRAGMA application_id = {APP_ID}")
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.commit()


def store(path: Path, sample: dict) -> None:
    # A separate explicit path is required. No access to the application's usage database.
    from contextlib import closing
    with closing(sqlite3.connect(path, timeout=3)) as conn:
        _verify_db(conn, create=True)
        with conn:
            conn.execute("INSERT INTO samples(observed_at, status, payload) VALUES (?, ?, ?)",
                         (sample["observed_at"], sample["status"], json.dumps(sample)))


def report(path: Path) -> dict:
    from contextlib import closing
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as conn:
        _verify_db(conn, create=False)
        counts = dict(conn.execute("SELECT status, count(*) FROM samples GROUP BY status"))
        first, last = conn.execute("SELECT min(observed_at), max(observed_at) FROM samples").fetchone()
        row = conn.execute("SELECT payload FROM samples ORDER BY id DESC LIMIT 1").fetchone()
        return {"samples": sum(counts.values()), "status_counts": counts,
                "first": first, "last": last, "latest": json.loads(row[0]) if row else None}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=1)
    parser.add_argument("--interval", type=float, default=5)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--report", action="store_true")
    args = parser.parse_args(argv)
    if args.report:
        if args.db is None:
            parser.error("--report requires --db")
        print(json.dumps(report(args.db), ensure_ascii=False))
        return 0
    if not 1 <= args.samples <= 120 or not 2 <= args.interval <= 60 or (
        args.samples - 1
    ) * args.interval > 300:
        parser.error("bounded pilot only: 1-120 samples, 2-60 s interval, max 300 s")
    samples = []
    for i in range(args.samples):
        if i:
            time.sleep(args.interval)
        sample = collect()
        if args.db is not None:
            store(args.db, sample)
        samples.append(sample)
    print(json.dumps({"samples": samples}, ensure_ascii=False))
    return 0 if all(s["status"] == "ok" for s in samples) else 2


if __name__ == "__main__":
    raise SystemExit(main())
