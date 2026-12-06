"""Deltas and health rules for independent system and interface counters."""
from __future__ import annotations

from datetime import datetime, timedelta

WINDOWS = (5, 15, 60)
MIN_COVERAGE_SECONDS = 180
MIN_PACKETS = 1000
ALERT_GRACE_SECONDS = 300


def counter_delta(previous: int, current: int, bits: int, seconds: float) -> int | None:
    limit = 1 << bits
    if not (0 <= previous < limit and 0 <= current < limit):
        return None
    if current >= previous:
        return current - previous
    # Accept a wrap only near both ends and only at a physically plausible rate.
    wrapped = limit - previous + current
    if previous >= limit * 15 // 16 and current <= limit // 16 and wrapped <= seconds * 20_000_000:
        return wrapped
    return None


def continuous(previous: dict, current: dict, interval: int) -> float | None:
    if previous["uptime_ms"] is None or current["uptime_ms"] is None:
        return None
    seconds = (current["uptime_ms"] - previous["uptime_ms"]) / 1000
    wall = (datetime.fromisoformat(current["observed_at"])
            - datetime.fromisoformat(previous["observed_at"])).total_seconds()
    if not 0 < seconds <= max(90, interval * 3) or abs(wall - seconds) > 3:
        return None
    return seconds


def _deltas(before, after, bits, seconds):
    if not before or before.keys() != after.keys():
        return None
    values = {key: counter_delta(before[key], value, bits, seconds) for key, value in after.items()}
    return values if all(value is not None for value in values.values()) else None


def interval_deltas(previous: dict, current: dict, seconds: float | None) -> dict:
    result = {"observed_at": current["observed_at"], "seconds": seconds, "sources": {}, "changes": []}
    old_interfaces, new_interfaces = previous.get("interfaces"), current.get("interfaces")
    if old_interfaces is not None and new_interfaces is not None:
        for key in old_interfaces.keys() | new_interfaces.keys():
            old, new = old_interfaces.get(key), new_interfaces.get(key)
            before, after = old["status"] if old else None, new["status"] if new else None
            if before != after:
                result["changes"].append({
                    "interface": key, "kind": (new or old)["kind"], "before": before, "after": after,
                })
    if seconds is None:
        return result
    for family, value in current["tcp"].items():
        if value is not None:
            data = _deltas(previous["tcp"].get(family), value, 32, seconds)
            if data is not None:
                result["sources"][family] = {"kind": "tcp", "counts": data}
    if old_interfaces is None or new_interfaces is None:
        return result
    for key, new in new_interfaces.items():
        old = old_interfaces.get(key)
        if old is None or old["status"] != 1 or new["status"] != 1 or old["kind"] != new["kind"]:
            continue
        data = _deltas(old["counters"], new["counters"], 64, seconds)
        if data is not None:
            result["sources"][key] = {"kind": new["kind"], "counts": data}
    return result


def add_counts(result: dict, sources: dict, seconds=None) -> None:
    for key, source in sources.items():
        target = result.setdefault(key, {"kind": source["kind"], "seconds": 0.0, "points": 0, "counts": {}})
        target["seconds"] += source["seconds"] if seconds is None else seconds
        target["points"] += source.get("points", 1)
        for name, count in source["counts"].items():
            target["counts"][name] = target["counts"].get(name, 0) + count


def window(rows: list[dict], end: datetime, minutes: int) -> dict:
    result = {}
    start = end - timedelta(minutes=minutes)
    for row in rows:
        when = datetime.fromisoformat(row["observed_at"])
        if start < when <= end and row["seconds"]:
            add_counts(result, row["sources"], row["seconds"])
    return result


def measurements(source: dict) -> dict:
    c = source["counts"]
    values = dict(c)
    if source["kind"] == "tcp":
        total = c["sent_segments"] + c["retransmitted_segments"]
        values["transmitted_segments"] = total
        values["retransmission_ratio"] = c["retransmitted_segments"] / total if total else None
        attempts = c["active_opens"] + c["passive_opens"]
        values["connection_attempts"] = attempts
    else:
        rx = c["rx_unicast"] + c["rx_other"]
        tx = c["tx_unicast"] + c["tx_other"]
        inputs = rx + c["rx_error"] + c["rx_drop"]
        values.update(rx_packets=rx, tx_packets=tx, rx_total=inputs,
                      rx_discard_ratio=c["rx_drop"] / inputs if inputs else None)
    return values


def _threshold(count, ratio, *, warn_count, red_count) -> int:
    if ratio is None:
        return 0
    if count >= red_count and ratio >= 0.05:
        return 2
    if count >= warn_count and ratio >= 0.01:
        return 1
    return 0


def _signals(sources: dict) -> tuple[dict, set]:
    result = {}
    enough = set()
    for key, source in sources.items():
        if source["seconds"] < MIN_COVERAGE_SECONDS:
            continue
        m = measurements(source)
        if source["kind"] == "tcp":
            volume = m["transmitted_segments"]
            if volume < MIN_PACKETS:
                continue
            enough.add(key)
            result[key, "retransmissions"] = _threshold(
                m["retransmitted_segments"], m["retransmission_ratio"], warn_count=20, red_count=100
            )
            attempts = m["connection_attempts"]
            if attempts >= 100:
                count = m["connection_attempt_failures"]
                result[key, "connection_failures"] = _threshold(
                    count, count / attempts, warn_count=10, red_count=30
                )
            resets = m["established_resets"]
            # Use an event rate, not a purported fraction of established sessions.
            per_minute = resets * 60 / source["seconds"]
            result[key, "connection_resets"] = 2 if resets >= 50 and per_minute >= 10 else (
                1 if resets >= 15 and per_minute >= 3 else 0
            )
        elif source["kind"] in {"physical", "virtual", "tunnel"}:
            if m["rx_total"] >= MIN_PACKETS:
                enough.add(key)
                result[key, "interface_rx"] = _threshold(
                    m["rx_error"] + m["rx_drop"], (m["rx_error"] + m["rx_drop"]) / m["rx_total"],
                    warn_count=10, red_count=50,
                )
            if m["tx_packets"] >= MIN_PACKETS:
                enough.add(key)
                # Drivers do not consistently expose the same denominator for outbound loss.
                problems = m["tx_error"] + m["tx_drop"]
                rate = problems * 60 / source["seconds"]
                result[key, "interface_tx"] = 2 if problems >= 100 and rate >= 20 else (
                    1 if problems >= 25 and rate >= 5 else 0
                )
    return result, enough


def system_health(rows, latest, previous_health=None):
    now = datetime.fromisoformat(latest["observed_at"])
    recent = window(rows, now, 5)
    earlier = window(rows, now - timedelta(minutes=5), 5)
    fresh_sources = rows[-1]["sources"] if rows else {}
    recent = {key: data for key, data in recent.items() if key in fresh_sources}
    a, adequate_a = _signals(recent)
    b, adequate_b = _signals(earlier)
    sustained = sorted((min(level, b.get(key, 0)), key) for key, level in a.items() if level)
    level, pair = sustained[-1] if sustained else (0, (None, None))
    interfaces = latest["interfaces"]
    available = (interfaces is not None and any(source["kind"] == "tcp" for source in fresh_sources.values())
                 and any(source["kind"] in {"physical", "virtual", "tunnel"} for source in fresh_sources.values()))
    base = {"observed_at": latest["observed_at"], "level": "gray", "reason": "system_coverage"}
    if not rows or rows[-1]["seconds"] is None:
        return base
    if level:
        source, reason = pair
        previous_level = (previous_health or {}).get("level")
        previous_stamp = (previous_health or {}).get("confirmed_at")
        if (previous_level == "red" and level == 1 and previous_health.get("source") == source
                and previous_health.get("reason") == reason and previous_stamp
                and (now - datetime.fromisoformat(previous_stamp)).total_seconds() < ALERT_GRACE_SECONDS):
            return dict(previous_health, observed_at=latest["observed_at"], recovering=True)
        return {
            **base, "level": "red" if level == 2 else "yellow", "reason": reason,
            "source": source, "kind": recent[source]["kind"], "confirmed_at": latest["observed_at"],
            "evidence": measurements(recent[source]), "seconds": recent[source]["seconds"],
        }
    if available and adequate_a.intersection(adequate_b):
        previous_stamp = (previous_health or {}).get("confirmed_at")
        if previous_stamp and previous_health.get("source") in recent and (
            0 <= (now - datetime.fromisoformat(previous_stamp)).total_seconds() < ALERT_GRACE_SECONDS
        ):
            return dict(previous_health, observed_at=latest["observed_at"], recovering=True)
        if any(a.values()):
            return {**base, "reason": "system_pending"}
        return {**base, "level": "green", "reason": "clear"}
    return base
