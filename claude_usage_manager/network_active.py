"""Local history and scheduling for explicitly enabled public network probes."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime
import json
import math
import os
import sqlite3
import statistics
import tempfile
import threading
import time

from . import network_probes as probes
from .network_reputation import check_drop


POLICY_VERSION = 1
CONFIG_NAME = "network-active.json"
DB_NAME = "network-active.sqlite3"
RETENTION = 14 * 86400
MIN_MANUAL_SECONDS = 45
INTERVALS = {"internet": 60, "ipv4": 90, "ipv6": 300, "dns": 300, "stun": 300, "direct": 300,
             "ownership": 86400, "reputation": 86400, "services": 300}
MINIMUMS = {**INTERVALS, "internet": 30, "ipv4": 60}
AGENTS = {
    "claude": ("https://api.anthropic.com/", "https://status.claude.com/api/v2/status.json"),
    "codex": ("https://api.openai.com/", "https://status.openai.com/api/v2/status.json"),
    "grok": ("https://api.x.ai/", "https://status.x.ai/"),
    "antigravity": ("https://antigravity.google/", None),
}
JOBS = {
    **{name: name for name in INTERVALS if name not in {"services", "ownership", "reputation"}},
    **{f"{name}{family}": name for name in ("ownership", "reputation") for family in (4, 6)},
    **{agent: "services" for agent in AGENTS},
}
TARGETS = ("https://www.cloudflare.com/robots.txt", "https://www.microsoft.com/robots.txt")
RETRYABLE = {"dns", "proxy_dns", "tcp", "tls", "connection_closed", "timeout",
             "http", "rate_limit", "proxy_auth", "unavailable", "udp_timeout", "udp_error",
             "all_failed", "remote_error"}
SKIPPED = {"policy_unknown", "policy_restricted", "unsupported"}


def read_settings(folder):
    try:
        raw = json.loads((folder / CONFIG_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    categories = raw.get("categories")
    categories = categories if isinstance(categories, dict) else {}
    intervals = raw.get("intervals")
    intervals = intervals if isinstance(intervals, dict) else {}
    request = raw.get("requested_at")
    return {
        "enabled": type(raw.get("policy_version")) is int and raw["policy_version"] == POLICY_VERSION
                   and raw.get("enabled") is True,
        "extra_sources": raw.get("extra_sources") is True,
        "categories": {name: categories.get(name) is True for name in INTERVALS},
        "intervals": {name: min(7 * 86400, max(MINIMUMS[name], intervals[name]))
                      if type(intervals.get(name)) is int else default for name, default in INTERVALS.items()},
        "requested_at": request if type(request) is int and 0 < request < 2**53 else 0,
    }


def save_settings(folder, settings):
    folder.mkdir(parents=True, exist_ok=True)
    fd, filename = tempfile.mkstemp(prefix="network-active-", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump({**settings, "policy_version": POLICY_VERSION}, file)
        os.replace(filename, folder / CONFIG_NAME)
    finally:
        if os.path.exists(filename):
            os.unlink(filename)


def _read(folder):
    return closing(sqlite3.connect((folder / DB_NAME).resolve().as_uri() + "?mode=ro", uri=True, timeout=1))


def _write(folder):
    return closing(sqlite3.connect(folder / DB_NAME, timeout=2))


def _init(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS active_route(
            id INTEGER PRIMARY KEY CHECK(id=1), signature TEXT NOT NULL, epoch INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS active_result(
            id INTEGER PRIMARY KEY, epoch INTEGER NOT NULL, job TEXT NOT NULL,
            stamp INTEGER NOT NULL, due INTEGER, retries INTEGER NOT NULL, data TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS active_result_job ON active_result(epoch, job, stamp DESC, id DESC);
        CREATE INDEX IF NOT EXISTS active_result_history ON active_result(job, stamp, id);
        CREATE INDEX IF NOT EXISTS active_result_stamp ON active_result(stamp);
    """)


def _route(conn):
    return conn.execute("SELECT signature, epoch FROM active_route WHERE id=1").fetchone()


def current_epoch(folder):
    try:
        with _read(folder) as conn:
            row = _route(conn)
            return row[1] if row and row[0] else None
    except sqlite3.Error:
        return None


def _open_route(folder, signature, now, *, changed_exit=False):
    with _write(folder) as conn, conn:
        _init(conn)
        old = _route(conn)
        if old is None or old[0] != signature or changed_exit:
            epoch = max(now, old[1] + 1) if old else now
            conn.execute("INSERT OR REPLACE INTO active_route VALUES (1, ?, ?)", (signature, epoch))
        else:
            epoch = old[1]
        conn.execute("DELETE FROM active_result WHERE stamp < ?", (now - RETENTION,))
    return epoch


def _append(folder, epoch, job, stamp, due, retries, result):
    with _write(folder) as conn, conn:
        conn.execute("INSERT INTO active_result(epoch,job,stamp,due,retries,data) VALUES (?,?,?,?,?,?)",
                     (epoch, job, stamp, due, retries, json.dumps(result, ensure_ascii=False)))


def _prune(folder, now):
    with _write(folder) as conn, conn:
        conn.execute("DELETE FROM active_result WHERE stamp < ?", (now - RETENTION,))


def save_browser_result(folder, epoch, result):
    if epoch is None:
        return False
    with _write(folder) as conn, conn:
        row = _route(conn)
        if not row or not row[0] or row[1] != epoch:
            return False
        conn.execute("INSERT INTO active_result(epoch,job,stamp,retries,data) VALUES (?,?,?,?,?)",
                     (epoch, "browser", int(time.time()), 0, json.dumps(result)))
    return True


def _rows(conn, epoch, job, limit):
    return [{"at": stamp, "next_at": due, "retries": retries, **json.loads(data)}
            for stamp, due, retries, data in conn.execute(
                "SELECT stamp,due,retries,data FROM active_result WHERE epoch=? AND job=? "
                "ORDER BY stamp DESC,id DESC LIMIT ?", (epoch, job, limit)
            )]


def _address_history(conn, job):
    return [{"at": stamp, "address": address} for stamp, address in conn.execute("""
        WITH ips AS (
            SELECT id, stamp, json_extract(data, '$.address') AS address FROM active_result WHERE job=?
        ), changes AS (
            SELECT id, stamp, address, lag(address) OVER (ORDER BY stamp,id) AS previous
            FROM ips WHERE address IS NOT NULL
        )
        SELECT stamp,address FROM changes WHERE address IS NOT previous
        ORDER BY stamp DESC,id DESC LIMIT 100
    """, (job,))]


def _outages(rows):
    start = None
    outages = []
    for row in reversed(rows):
        if row["status"] in {"all_failed", "dns"}:
            if start is None:
                start = row["at"]
            if row["at"] > start and row.get("confirmations", 0) >= 2:
                if not outages or outages[-1]["start"] != start:
                    outages.append({"start": start, "end": None, "minimum_seconds": 0})
                outages[-1]["minimum_seconds"] = row["at"] - start
        elif row["status"] in {"ok", "slow"}:
            if start is not None and outages and outages[-1]["start"] == start:
                outages[-1]["end"] = row["at"]
            start = None
    return outages[-30:][::-1]


def report(folder, *, details=False):
    config = read_settings(folder)
    result = {"settings": config, "jobs": {}, "browser": None}
    if not config["enabled"]:
        return result
    try:
        with _read(folder) as conn:
            row = _route(conn)
            if not row or not row[0]:
                return result
            epoch = row[1]
            jobs = {job: rows[0] for job, category in JOBS.items() if config["categories"][category]
                    and (rows := _rows(conn, epoch, job, 1))}
            result["jobs"] = jobs
            if details:
                browser = _rows(conn, epoch, "browser", 12)
                result["browser"] = browser[0] if browser else None
                result["browser_modes"] = {
                    mode: row for mode in ("local", "external")
                    if (row := next((item for item in browser if item.get("mode", "local") == mode), None)) is not None
                }
                result["address_history"] = {job: _address_history(conn, job) for job in ("ipv4", "ipv6")}
                result["recent"] = {job: _rows(conn, epoch, job, 12) for job in jobs if job != "internet"}
                samples = _rows(conn, epoch, "internet", 1440) if "internet" in jobs else []
                result["outages"] = _outages(samples)
                result["quality"] = _quality(samples)
                result["timeline"] = samples[:12]
                result["last_internet_success"] = next((row["at"] for row in samples
                                                        if row["status"] in {"ok", "slow"}), None)
    except (sqlite3.Error, ValueError):
        pass
    return result


def _quality(rows):
    per_target = {}
    for target in TARGETS:
        observations = [row["targets"][target] for row in rows
                        if target in row.get("targets", {}) and row["targets"][target]["status"] not in SKIPPED]
        times = [probe["ms"] for probe in reversed(observations)
                 if probe["status"] == "ok" and "ms" in probe]
        differences = [abs(a - b) for a, b in zip(times, times[1:])]
        ordered = sorted(times)
        per_target[target] = {
            "requests": len(observations), "failed": sum(probe["status"] != "ok" for probe in observations),
            "median_ms": round(statistics.median(times), 1) if times else None,
            "mean_ms": round(statistics.fmean(times), 1) if times else None,
            "p95_ms": ordered[math.ceil(0.95 * len(ordered)) - 1] if ordered else None,
            "variation_ms": round(statistics.median(differences), 1) if differences else None,
        }
    return per_target


def _internet():
    targets = {target: probes.http(target, "HEAD") for target in TARGETS}
    for item in targets.values():
        item.pop("data", None)
        if 300 <= item.get("code", 0) < 400:
            item["status"] = "redirect"
    healthy = [item["ms"] for item in targets.values() if item["status"] == "ok"]
    if healthy:
        status = "slow" if len(healthy) == len(TARGETS) and min(healthy) >= 1000 else "ok"
    elif any("code" in item and item["status"] != "proxy_auth" for item in targets.values()):
        status = "remote_error"
    elif any(item["status"] in SKIPPED or item["status"] == "proxy_auth" for item in targets.values()):
        status = "policy_unknown"
    elif all(item["status"] == "dns" for item in targets.values()):
        status = "dns"
    else:
        status = "all_failed"
    return {"status": status, "targets": targets,
            "ms": round(statistics.median(healthy), 1) if healthy else None}


def _provider(job):
    public_url, status_url = AGENTS[job]
    request = probes.http(public_url, "HEAD")
    request.pop("data", None)
    public = {"source": public_url, **request}
    official = {"source": status_url, "status": "unsupported"}
    if status_url:
        answer = probes.http(status_url, "GET" if status_url.endswith(".json") else "HEAD")
        status_data = answer.pop("data", {}).get("status")
        indicator = status_data.get("indicator") if isinstance(status_data, dict) else None
        indicators = {"none", "minor", "major", "critical", "maintenance"}
        official.update(answer, indicator=indicator if isinstance(indicator, str) and indicator in indicators else None)
    reached = public.get("code") in {401, 403, 404, 405}
    return {"status": "ok" if reached else public["status"], "public": public, "official": official}


def _run_job(job, address, *, extra_sources=False, db=None):
    if job == "internet":
        return _internet()
    if job == "dns":
        return probes.dns_health()
    if job == "stun":
        return probes.stun()
    if job == "direct":
        return probes.direct_quality()
    if job in AGENTS:
        return _provider(job)
    if job in {"ipv4", "ipv6"}:
        return probes.external_ip(int(job[-1]), extra_sources=extra_sources)
    if job.startswith("ownership"):
        return probes.ownership(address)
    drop = check_drop(db, address, probes.http) if extra_sources and db is not None else None
    return probes.reputation(address, extra_sources=extra_sources, drop=drop)


class ActiveWorker:
    """Runs serially under the existing collector's writer lock."""

    def __init__(self, folder):
        self.folder = folder
        self.stop = threading.Event()
        self._wake = threading.Event()
        self._signature = None
        self._route_observed = False
        self._next_attempt = {}
        self._thread = threading.Thread(target=self._run, name="ai-limits-network-active", daemon=True)

    def start(self):
        self._thread.start()

    def set_route(self, signature):
        if signature != self._signature or not self._route_observed:
            self._signature = signature
            self._route_observed = True
            self._wake.set()

    def finish(self):
        self.stop.set()
        self._wake.set()
        self._thread.join()

    def _run(self):
        epoch = None
        saved = None
        handled = 0
        next_prune = 0
        while not self.stop.is_set():
            signature = self._signature or ""
            settings = read_settings(self.folder)
            try:
                if settings["enabled"] and self._route_observed:
                    now = int(time.time())
                    if epoch is None or signature != saved:
                        epoch = _open_route(self.folder, signature, now)
                        saved = signature
                    if now >= next_prune:
                        _prune(self.folder, now)
                        next_prune = now + 3600
                    if signature:
                        requested = settings["requested_at"]
                        manual = handled < requested <= now and now - requested <= 600
                        ran, epoch = self._step(settings, epoch, signature, now, requested if manual else 0)
                        if not ran:
                            handled = requested
            except (OSError, sqlite3.Error, ValueError, TypeError):
                # Local errors leave the last measurement intact.
                pass
            self._wake.wait(2)
            self._wake.clear()

    def _step(self, settings, epoch, signature, now, request_at):
        with _read(self.folder) as conn:
            for job, category in JOBS.items():
                if not settings["categories"][category] or time.monotonic() < self._next_attempt.get(job, 0):
                    continue
                previous = next(iter(_rows(conn, epoch, job, 1)), {})
                address = None
                if category in {"ownership", "reputation"}:
                    ip_row = next(iter(_rows(conn, epoch, "ipv" + job[-1], 1)), {})
                    address = ip_row.get("address")
                    if not address or not settings["categories"]["ipv" + job[-1]]:
                        continue
                interval = settings["intervals"][category]
                retries = previous.get("retries", 0)
                changed = address is not None and address != previous.get("address")
                changed = changed or (job == "ipv6" or category == "reputation") and bool(previous) and (
                    bool(previous.get("extra_sources")) != settings["extra_sources"]
                )
                at = previous.get("at", 0)
                earliest = at + max(interval, min(6 * 3600, interval * 2**retries))
                if at and now < earliest and not changed and not (
                        not retries and at < request_at and now - at >= max(MIN_MANUAL_SECONDS, MINIMUMS[category])
                ):
                    continue
                break
            else:
                return False, epoch
        self._next_attempt[job] = time.monotonic() + min(60, MINIMUMS[category])
        result = _run_job(job, address, extra_sources=settings["extra_sources"], db=self.folder / DB_NAME)
        current = read_settings(self.folder)
        if self.stop.is_set() or self._signature != signature or not current["enabled"] or not current["categories"][category]:
            return True, epoch
        if job == "internet":
            result["confirmations"] = (previous.get("confirmations", 0) + 1
                                       if previous.get("status") == result["status"] else 1)
        if job == "ipv6" or category == "reputation":
            result["extra_sources"] = settings["extra_sources"]
        failed = result["status"] in RETRYABLE
        retries = min(retries + 1, 4) if failed else 0
        delay = min(6 * 3600, interval * 2**retries) if retries else interval
        delay = max(interval, delay)
        stamp = int(time.time())
        if job in {"ipv4", "ipv6"} and previous.get("address") and result.get("address") and (
            previous["address"] != result["address"]
        ):
            epoch = _open_route(self.folder, signature, stamp, changed_exit=True)
        _append(self.folder, epoch, job, stamp, stamp + delay, retries, result)
        return True, epoch


def pulse_state(folder, signature, now: datetime):
    if not signature:
        return None
    settings = read_settings(folder)
    if not settings["enabled"] or not settings["categories"]["internet"]:
        return None
    try:
        with _read(folder) as conn:
            current = _route(conn)
            if current is None or current[0] != signature:
                return {"status": "pending"}
            latest = next(iter(_rows(conn, current[1], "internet", 1)), None)
    except (OSError, sqlite3.Error, ValueError):
        return {"status": "pending"}
    if latest is None:
        return {"status": "pending"}
    if latest and 0 <= now.timestamp() - latest["at"] <= settings["intervals"]["internet"] * 3:
        return latest
    return None
