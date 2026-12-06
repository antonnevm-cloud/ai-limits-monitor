"""Deltas and health rules for independent system and interface counters."""
from __future__ import annotations

from datetime import datetime, timedelta
from statistics import median

WINDOWS = (5, 15, 60)
MIN_COVERAGE_SECONDS = 180
MIN_PACKETS = 1000
ALERT_GRACE_SECONDS = 300
METHOD_VERSION = 2
REFERENCE_MINIMUM = 24
REFERENCE_HOURS = 6
RATE_SCALE = 1000
SYSTEM_THRESHOLDS = {
    "retransmissions": ("20 и индекс 1%", "100 и индекс 5%"),
    "interface_rx": ("10 и доля 1%", "50 и доля 5%"),
    "interface_tx": ("25 и 5 в минуту", "100 и 20 в минуту"),
}
COUNTER_FIELDS = {"connection_resets": "established_resets", "connection_failures": "connection_attempt_failures"}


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


def counter_profile(rows, traffic, metric):
    """Compare only complete, similarly loaded windows across several hours."""
    selected = [r for r in rows if traffic / 2 <= r["segments"] <= traffic * 2 and r["seconds"] >= 240]
    if len(selected) < REFERENCE_MINIMUM:
        return {"samples": len(selected), "ready": False}
    extent = (datetime.fromisoformat(selected[-1]["bucket"])
              - datetime.fromisoformat(selected[0]["bucket"])).total_seconds()
    if extent < REFERENCE_HOURS * 3600:
        return {"samples": len(selected), "ready": False}
    values = [RATE_SCALE * r[metric] / r["segments"] for r in selected]
    middle = median(values)
    mad = median(abs(value - middle) for value in values)
    return {"samples": len(values), "ready": True, "median": middle,
            "upper": middle + max(4 * mad, middle * 0.5, 0.25)}


def counter_observation(reason, source, reference):
    metrics = measurements(source)
    count = metrics[COUNTER_FIELDS[reason]]
    volume = metrics["sent_segments"]
    density = RATE_SCALE * count / volume if volume else None
    profile = counter_profile(reference, volume, COUNTER_FIELDS[reason])
    minimum = 15 if reason == "connection_resets" else 10
    high = count >= minimum and source["seconds"] >= MIN_COVERAGE_SECONDS and volume >= MIN_PACKETS
    return {"reason": reason, "evidence": metrics, "count": count, "density": density,
            "profile": profile, "objective_minimum": minimum, "high": high,
            "elevated": high and profile["ready"] and density > profile["upper"]}


def _threshold(count, ratio, *, warn_count, red_count) -> int:
    if ratio is None:
        return 0
    if count >= red_count and ratio >= 0.05:
        return 2
    if count >= warn_count and ratio >= 0.01:
        return 1
    return 0


def _signals(sources: dict, references=None) -> tuple[dict, set]:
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
        elif source["kind"] in {"physical", "virtual", "tunnel"}:
            if m["rx_total"] >= MIN_PACKETS:
                enough.add(key)
                result[key, "interface_rx"] = _threshold(
                    m["rx_error"] + m["rx_drop"], (m["rx_error"] + m["rx_drop"]) / m["rx_total"],
                    warn_count=10, red_count=50,
                )
                profile = counter_profile((references or {}).get((key, "rx"), []),
                                          m["rx_total"], "problems")
                intensity = RATE_SCALE * (m["rx_error"] + m["rx_drop"]) / m["rx_total"]
                if result[key, "interface_rx"] == 1 and profile["ready"] and intensity <= profile["upper"]:
                    result[key, "interface_rx"] = 0
            if m["tx_packets"] >= MIN_PACKETS:
                enough.add(key)
                # Drivers do not consistently expose the same denominator for outbound loss.
                problems = m["tx_error"] + m["tx_drop"]
                rate = problems * 60 / source["seconds"]
                result[key, "interface_tx"] = 2 if problems >= 100 and rate >= 20 else (
                    1 if problems >= 25 and rate >= 5 else 0
                )
                profile = counter_profile((references or {}).get((key, "tx"), []),
                                          m["tx_packets"], "problems")
                if (result[key, "interface_tx"] == 1 and profile["ready"]
                        and RATE_SCALE * problems / m["tx_packets"] <= profile["upper"]):
                    result[key, "interface_tx"] = 0
    return result, enough


def system_health(rows, latest, previous_health=None, references=None, link_references=None):
    now = datetime.fromisoformat(latest["observed_at"])
    recent = window(rows, now, 5)
    earlier = window(rows, now - timedelta(minutes=5), 5)
    fresh_sources = rows[-1]["sources"] if rows else {}
    recent = {key: data for key, data in recent.items() if key in fresh_sources}
    scope = latest.get("scope")
    if scope is not None:
        included = {item["id"] for item in scope["interfaces"] if item["included"]}
        recent = {key: data for key, data in recent.items() if key in included and data["kind"] != "tcp"}
        earlier = {key: data for key, data in earlier.items() if key in recent}
    a, adequate_a = _signals(recent, link_references)
    b, adequate_b = _signals(earlier, link_references)
    sustained = sorted((min(level, b.get(key, 0)), key) for key, level in a.items() if level)
    findings = []
    for level, (key, reason) in reversed(sustained):
        if not level:
            continue
        warn, red = SYSTEM_THRESHOLDS[reason]
        evidence = measurements(recent[key])
        direction = "rx" if reason == "interface_rx" else "tx"
        traffic = evidence.get("rx_total" if direction == "rx" else "tx_packets", 0)
        profile = counter_profile((link_references or {}).get((key, direction), []), traffic, "problems")
        findings.append({
            "level": "red" if level == 2 else "yellow", "reason": reason,
            "source": key, "kind": recent[key]["kind"], "confirmed_at": latest["observed_at"],
            "evidence": evidence, "seconds": recent[key]["seconds"],
            "threshold": red if level == 2 else warn, "confidence": "confirmed_metric",
            "scope_mode": scope["mode"] if scope else "legacy", "link_profile": profile,
        })
    for key in ("ipv4", "ipv6"):
        if key not in recent:
            continue
        reference = (references or {}).get(key, [])
        for reason in COUNTER_FIELDS:
            observed = counter_observation(reason, recent[key], reference)
            if not observed["high"]:
                continue
            earlier_observation = counter_observation(reason, earlier[key], reference) if key in earlier else {}
            elevated = observed["elevated"] and earlier_observation.get("elevated")
            findings.append({
                **observed, "level": "yellow" if elevated else "gray", "source": key, "kind": "tcp",
                "confidence": "baseline_deviation" if elevated else "counter_only",
                "seconds": recent[key]["seconds"], "confirmed_at": latest["observed_at"],
            })
    severity = {"red": 2, "yellow": 1, "gray": 0}
    findings.sort(key=lambda finding: severity[finding["level"]], reverse=True)
    interfaces = latest["interfaces"]
    available = (interfaces is not None and any(source["kind"] == "tcp" for source in fresh_sources.values())
                 and any(source["kind"] in {"physical", "virtual", "tunnel"} for source in fresh_sources.values()))
    if scope is not None:
        available = scope["status"] == "known" and bool(recent)
    base = {"observed_at": latest["observed_at"], "level": "gray", "reason": "system_coverage",
            "method": METHOD_VERSION, "findings": findings}
    if scope is not None:
        base.update(scope_mode=scope["mode"], scope=scope)
    if not rows or rows[-1]["seconds"] is None:
        return base
    if findings and findings[0]["level"] != "gray":
        head = findings[0]
        source, reason = head["source"], head["reason"]
        previous_level = (previous_health or {}).get("level")
        previous_stamp = (previous_health or {}).get("confirmed_at")
        if (previous_level == "red" and head["level"] == "yellow" and previous_health.get("source") == source
                and previous_health.get("reason") == reason and previous_stamp
                and (now - datetime.fromisoformat(previous_stamp)).total_seconds() < ALERT_GRACE_SECONDS):
            return dict(previous_health, **{**base, "level": "red",
                                           "reason": previous_health["reason"], "recovering": True})
        if previous_health and previous_health.get("source") == source and previous_health.get("reason") == reason:
            head["detected_at"] = previous_health.get("detected_at", head["confirmed_at"])
        else:
            head["detected_at"] = head["confirmed_at"]
        return {**base, **head}
    if (available or scope and recent) and adequate_a.intersection(adequate_b):
        previous_stamp = (previous_health or {}).get("confirmed_at")
        if previous_stamp and previous_health.get("level") in {"yellow", "red"} and previous_health.get("source") in recent and (
            0 <= (now - datetime.fromisoformat(previous_stamp)).total_seconds() < ALERT_GRACE_SECONDS
        ):
            return dict(previous_health, **{**base, "level": previous_health["level"],
                                           "reason": previous_health["reason"], "recovering": True})
        if any(a.values()):
            return {**base, "reason": "system_pending"}
        if (previous_health and previous_health.get("level") in {"yellow", "red"}
                and previous_health.get("source") in adequate_a.intersection(adequate_b)):
            base["cleared"] = previous_health["reason"]
        if any(not finding["profile"]["ready"] or finding["elevated"] for finding in findings):
            return {**base, **findings[0]}
        return {**base, "level": "green", "reason": "clear"} if available else base
    if findings:
        return {**base, **findings[0]}
    return base
