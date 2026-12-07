"""Conservative status derived solely from retained observations."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

TRANSPORT = frozenset({
    "dns", "timeout", "connection_reset", "connection_refused", "tls",
    "disconnected", "reconnect",
})
ACTIVE_LEVELS = {"ok": ("green", "internet_ok"), "slow": ("yellow", "internet_slow"),
                 "dns": ("yellow", "internet_dns"), "all_failed": ("yellow", "internet_unreachable")}
WINDOW_MINUTES = 15
COOLDOWN_MINUTES = 5
SOURCE_READY = {"available", "no_events"}
SEVERITY = {"gray": 0, "green": 1, "yellow": 2, "red": 3}


@dataclass(frozen=True)
class Pulse:
    level: str
    reason: str
    events: int = 0
    agent: str | None = None
    category: str | None = None
    minutes: int = WINDOW_MINUTES
    origin: str = "agents"
    observed_at: str | None = None
    details: dict | None = None
    evaluated_at: str | None = None
    collector_status: str = "waiting"
    coverage: tuple = ()
    findings: tuple = ()
    internet_scope: dict | None = None


def timestamp(value: str | None) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(value)
        return stamp if stamp.tzinfo is not None else None
    except (TypeError, ValueError):
        return None


def sample_status(config: dict, latest: dict | None, now: datetime) -> str:
    if not config["enabled"]:
        return "disabled"
    if not latest:
        return "waiting"
    observed = timestamp(latest.get("observed_at"))
    if observed is None or not 0 <= (now - observed).total_seconds() <= max(
        90, config["interval_seconds"] * 3
    ):
        return "stale"
    if latest.get("status") == "unavailable":
        return "sample_unavailable"
    return "collecting"


def _classify(events: list[tuple]) -> Pulse | None:
    groups = Counter((agent, category) for _, agent, category in events)
    if not groups:
        return None
    (agent, category), repeats = groups.most_common(1)[0]
    agents = Counter(observed_agent for _, observed_agent, _ in events)
    affected = agent if list(groups.values()).count(repeats) == 1 else None
    if affected is None:
        ranked_agents = agents.most_common()
        if len(ranked_agents) == 1 or ranked_agents[0][1] > ranked_agents[1][1]:
            affected = ranked_agents[0][0]
    if repeats >= 6 or sum(count >= 3 for count in agents.values()) >= 2:
        detail = category if affected == agent and repeats >= 6 else None
        count = repeats if detail else agents[affected] if affected else len(events)
        return Pulse("red", "concentration", count, affected, detail)
    if repeats >= 3:
        detail = category if affected == agent else None
        count = repeats if detail else agents[affected] if affected else len(events)
        return Pulse("yellow", "repeated", count, affected, detail)
    return None


def _evaluate_agents(snapshot: dict, now: datetime) -> Pulse:
    latest = snapshot.get("latest")
    status = snapshot.get("status", "waiting")
    scan = snapshot.get("incident_scan") or {}
    scanned = timestamp(scan.get("until"))
    scan_fresh = scanned is not None and 0 <= (now - scanned).total_seconds() <= 600
    if status != "collecting":
        return Pulse("gray", status)

    window = timedelta(minutes=WINDOW_MINUTES)
    cooldown = timedelta(minutes=COOLDOWN_MINUTES)
    # Log severity is not part of event identity. The same signal repeated within
    # one timestamp bucket is deliberately counted as one confirmed observation.
    events = set()
    for event in snapshot.get("incidents", ()):
        category = event.get("category")
        observed = timestamp(event.get("observed_at"))
        agent = event.get("agent")
        if category in TRANSPORT and agent and observed and now - window - cooldown <= observed <= now:
            events.add((observed, agent, category))
    ordered = sorted(events)
    current = [event for event in ordered if event[0] >= now - window]
    result = _classify(current)
    if result and result.level == "red":
        return result
    # If an event just aged out, retain the previous severity for a short,
    # deterministic grace period. Reopening the window cannot reset this timer.
    remaining = result
    for boundary in sorted({event[0] for event in ordered if event[0] < now - window}, reverse=True):
        prior = _classify([event for event in ordered if boundary <= event[0] <= boundary + window])
        if prior and (remaining is None or prior.level == "red"):
            remaining = Pulse(prior.level, "cooldown", prior.events, prior.agent, prior.category,
                              WINDOW_MINUTES + COOLDOWN_MINUTES)
            if prior.level == "red":
                break
    if remaining:
        return remaining

    coverage = [source.get("status") for source in scan.get("coverage", ())
                if source.get("status") not in {"not_configured", "disabled", "inactive", "client_stopped"}]
    if not latest or latest.get("status") != "ok":
        return Pulse("gray", "partial", len(current))
    if not scan_fresh or not coverage:
        return Pulse("gray", "coverage", len(current))
    if scan.get("details_truncated") or any(source not in SOURCE_READY for source in coverage):
        return Pulse("gray", "partial", len(current))
    if current:
        return Pulse("gray", "isolated", len(current))
    return Pulse("green", "clear")


def _event_findings(incidents, now):
    grouped = {}
    start = now - timedelta(minutes=WINDOW_MINUTES)
    for event in incidents:
        when = timestamp(event.get("observed_at"))
        agent, category = event.get("agent"), event.get("category")
        if when and start <= when <= now and agent and category:
            grouped.setdefault((agent, category), set()).add(when)
    findings = []
    for (agent, category), times in grouped.items():
        if category in TRANSPORT and len(times) < 3:
            continue
        outcome = "transport" if category in TRANSPORT else (
            "quota" if category == "http_429" else "access" if category in {"http_401", "http_403"} else "service"
        )
        findings.append({
            "origin": "agents", "reason": outcome, "category": category, "agent": agent,
            "events": len(times), "minutes": WINDOW_MINUTES, "detected_at": min(times).isoformat(),
            "confirmed_at": max(times).isoformat(), "confidence": "agent_log",
            "level": ("red" if len(times) >= 6 else "yellow") if outcome == "transport" else "gray",
            "threshold": ("6 за 15 мин" if len(times) >= 6 else "3 за 15 мин") if outcome == "transport" else None,
        })
    return findings


def evaluate(snapshot: dict, *, now: datetime | None = None) -> Pulse:
    now = now or datetime.now(timezone.utc)
    agent = _evaluate_agents(snapshot, now)
    latest = snapshot.get("latest") or {}
    scan = snapshot.get("incident_scan") or {}
    meta = {"observed_at": latest.get("observed_at"), "evaluated_at": now.isoformat(),
            "collector_status": snapshot.get("status", "waiting"),
            "coverage": tuple(scan.get("coverage", ()))}
    agent = replace(agent, **meta)
    if snapshot.get("status") == "disabled":
        return replace(agent, origin="sources")
    if "system" not in snapshot:
        return replace(agent, origin="sources") if agent.level == "gray" and not agent.events else agent
    system = snapshot["system"]
    if snapshot.get("internet_only") and system.get("scope_mode") != "internet":
        system = {}
    meta["internet_scope"] = system.get("scope")
    observed = timestamp(system.get("observed_at"))
    fresh = observed is not None and 0 <= (now - observed).total_seconds() <= max(
        90, snapshot.get("interval_seconds", 30) * 3
    )
    findings = _event_findings(snapshot.get("incidents", ()), now)
    if fresh:
        findings.extend({**item, "origin": "system", "minutes": 5} for item in system.get("findings", ()))
    findings.sort(key=lambda item: (-SEVERITY.get(item.get("level"), 0), -item.get("events", 0), item.get("reason", "")))
    meta["findings"] = tuple(findings)
    agent = replace(agent, findings=meta["findings"], internet_scope=meta["internet_scope"])
    systemic = fresh and SEVERITY.get(system.get("level"), 0) >= 2
    activity = fresh and system.get("confidence") == "counter_only" and agent.level not in {"red", "yellow"}
    if (systemic and SEVERITY[system["level"]] > SEVERITY[agent.level]) or activity:
        meta["observed_at"] = system["observed_at"]
        return Pulse(system["level"], system["reason"], minutes=5, origin="system", details=system, **meta)
    if agent.level in {"red", "yellow"}:
        return agent
    active = snapshot.get("active") or {}
    active_status = active.get("status")
    if active_status in ACTIVE_LEVELS and (active_status == "ok" or active.get("confirmations", 0) >= 2):
        level, reason = ACTIVE_LEVELS[active_status]
        observed_at = datetime.fromtimestamp(active["at"], timezone.utc).isoformat()
        return Pulse(level, reason, origin="active", observed_at=observed_at,
                     details={"ms": active.get("ms"), "confirmations": active.get("confirmations", 1)},
                     **{key: value for key, value in meta.items() if key != "observed_at"})
    if not fresh or system.get("level") != "green":
        meta["observed_at"] = system.get("observed_at") or agent.observed_at
        reason = "internet_pending" if active_status == "pending" else (
            system.get("reason", "system_coverage") if fresh else "system_coverage"
        )
        return Pulse("gray", reason,
                     origin="sources", details=system, **meta)
    meta["observed_at"] = system["observed_at"]
    return Pulse("green", "link_clear", minutes=5, origin="system", details=system, **meta)
