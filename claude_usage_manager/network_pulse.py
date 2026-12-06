"""Conservative status derived solely from retained observations."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

TRANSPORT = frozenset({
    "dns", "timeout", "connection_reset", "connection_refused", "tls",
    "disconnected", "reconnect",
})
WINDOW_MINUTES = 15
COOLDOWN_MINUTES = 5


@dataclass(frozen=True)
class Pulse:
    level: str
    reason: str
    events: int = 0
    agent: str | None = None
    category: str | None = None
    minutes: int = WINDOW_MINUTES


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


def evaluate(snapshot: dict, *, now: datetime | None = None) -> Pulse:
    now = now or datetime.now(timezone.utc)
    latest = snapshot.get("latest")
    status = snapshot.get("status", "waiting")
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

    scan = snapshot.get("incident_scan") or {}
    scanned = timestamp(scan.get("until"))
    coverage = [source.get("status") for source in scan.get("coverage", ())
                if source.get("status") != "not_configured"]
    if not latest or latest.get("status") != "ok":
        return Pulse("gray", "partial", len(current))
    if not scanned or not 0 <= (now - scanned).total_seconds() <= 600 or not coverage:
        return Pulse("gray", "coverage", len(current))
    if scan.get("details_truncated") or any(source != "available" for source in coverage):
        return Pulse("gray", "partial", len(current))
    if current:
        return Pulse("gray", "isolated", len(current))
    return Pulse("green", "clear")
