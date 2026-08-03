"""Pure incident state machine for the campaign-metric alert monitor.

Design contract (design.md §2/§4, spec §4): a per-rule incident state
(``OK -> FIRED -> RESOLVED -> OK``) tracked through a pure ``transition`` function.
The FSM is the single source of truth for ``IncidentKey`` and ``IncidentState``:
``store.py`` imports these dataclasses from here so persistence and logic share one
definition and there is no circular import (``fsm`` depends only on ``rules``).

The FSM is deliberately pure / I/O-free: it returns a "candidate" next state and an
event; the caller (``main.py`` in PR2) persists the state and advances notification
timestamps only on confirmed successful sends.

``strict_tdd: false`` in config; tests are recommended verification, not blocking.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from rules import RuleEval, classify, resolve_level

#: The four classification levels produced by ``rules.classify``.
WITHIN = "within"
CROSS_FIRE = "cross-fire"
IN_HYSTERESIS = "in-hysteresis"
CROSS_RESOLVE = "cross-resolve"

#: Incident FSM states.
STATE_OK = "OK"
STATE_FIRED = "FIRED"
STATE_RESOLVED = "RESOLVED"

#: Incident event kinds.
EVENT_FIRED = "FIRED"
EVENT_REMINDER = "REMINDER"
EVENT_NONE = "NONE"


@dataclass(frozen=True)
class IncidentKey:
    """Uniquely identifies one incident row (persisted across restarts)."""

    campaign: str
    metric: str  # 'cost_result_pen' | 'roas'
    rule_id: str  # human rule key, typically equal to ``metric``


@dataclass
class IncidentState:
    """Mutable, persisted per-rule incident state (maps 1:1 to incident_state)."""

    state: str = STATE_OK  # 'OK' | 'FIRED' | 'RESOLVED'
    fired_at: Optional[str] = None  # ISO-8601 UTC, set on OK->FIRED
    resolved_at: Optional[str] = None  # ISO-8601 UTC, set on transition to RESOLVED
    last_notified_at: Optional[str] = None  # last successful Telegram send time
    reminders_sent: int = 0
    fire_level: Optional[float] = None  # snapshot of effective fire threshold
    resolve_level: Optional[float] = None  # snapshot of effective resolve level
    updated_at: str = ""  # ISO-8601 UTC last write


@dataclass(frozen=True)
class IncidentEvent:
    """A discrete notification-worthy event produced by the FSM."""

    kind: str  # 'FIRED' | 'REMINDER' | 'NONE'
    campaign: str
    metric: str
    value: float
    threshold: float
    currency: Optional[str] = None
    fired_at: Optional[str] = None
    check_ts: str = field(default="")


def new_incident(key: IncidentKey) -> IncidentState:
    """Return a fresh ``OK`` incident state for ``key`` (nothing persisted)."""
    key = key  # key carried by the caller for persistence; kept for symmetry
    return IncidentState(state=STATE_OK)


def _minutes_since(last_notified_at: str | None, now: str) -> float:
    """Number of minutes (float) between ``last_notified_at`` and ``now``.

    Both are ISO-8601 UTC strings. If ``last_notified_at`` is missing (e.g. a
    freshly-restored state with no send yet) the elapsed is treated as equal to the
    reminder interval so a reminder is not starved.
    """
    if not last_notified_at:
        # Unknown last-send -> treat as already elapsed (reminder due).
        return float("inf")
    try:
        ref = datetime.fromisoformat(_normalize_ts(last_notified_at))
    except ValueError:
        return float("inf")
    try:
        current = datetime.fromisoformat(_normalize_ts(now))
    except ValueError:
        return float("inf")
    return (current - ref).total_seconds() / 60.0


def _normalize_ts(ts: str) -> str:
    """Normalize a trailing 'Z' so ``datetime.fromisoformat`` accepts it."""
    return ts if not ts.endswith("Z") else ts[:-1] + "+00:00"


def transition(
    state: IncidentState,
    eval_: RuleEval,
    now: str,
    reminder_interval_minutes: int,
) -> tuple[IncidentEvent, IncidentState]:
    """Compute the (event, next state) given the current state and evaluation.

    Pure function (no I/O, no persistence). ``eval_`` is a ``rules.RuleEval`` carrying
    the effective rule and the classified level.

    Transition semantics (spec §4 / design §4.2):
    - ``OK`` + cross-fire       -> FIRED event, state -> FIRED
    - ``OK`` + otherwise        -> NONE, stays OK
    - ``FIRED`` + cross-resolve -> NO event, state closes to OK silently (resolved
      messages are disabled by product decision; the incident still closes so it
      does not linger FIRED and send stale reminders)
    - ``FIRED`` + in-hysteresis -> NONE, stays FIRED (band, no flapping)
    - ``FIRED`` + cross-fire + elapsed >= cadence -> REMINDER event, stays FIRED
    - ``FIRED`` + cross-fire + elapsed <  cadence -> NONE (dedup/cooldown), stays FIRED
    - transient ``RESOLVED``    -> NONE, moves to OK
    """
    level = classify(eval_.value, eval_.effective)
    fire = eval_.effective.threshold

    base = IncidentEvent(
        kind=EVENT_NONE,
        campaign=eval_.campaign,
        metric=eval_.metric,
        value=eval_.value,
        threshold=fire,
        check_ts=now,
    )

    next_state = _copy_state(state)

    if state.state == STATE_OK:
        if level == CROSS_FIRE:
            resolved = resolve_level(eval_.effective)
            event = _replace(
                base,
                kind=EVENT_FIRED,
                fired_at=now,
            )
            next_state.state = STATE_FIRED
            next_state.fired_at = now
            next_state.resolved_at = None
            next_state.last_notified_at = now
            next_state.reminders_sent = 0
            next_state.fire_level = fire
            next_state.resolve_level = resolved
            next_state.updated_at = now
        else:
            # OK stays OK silently (within / in-hysteresis / cross-resolve)
            event = base
        return event, next_state

    if state.state == STATE_FIRED:
        if level == CROSS_RESOLVE:
            # Resolved messages are disabled: close the incident silently (OK) with
            # no notification event, so it does not linger FIRED or send stale
            # reminders. Bookkeeping is still updated for diagnostics.
            event = base
            next_state.state = STATE_OK
            next_state.resolved_at = now
            next_state.updated_at = now
        elif level == IN_HYSTERESIS:
            # flapping guard: no resolve between fire and resolve levels
            event = base
        elif level == CROSS_FIRE:
            elapsed = _minutes_since(state.last_notified_at, now)
            if elapsed >= reminder_interval_minutes:
                event = _replace(base, kind=EVENT_REMINDER, fired_at=state.fired_at)
                next_state.reminders_sent += 1
                next_state.last_notified_at = now
                next_state.updated_at = now
            else:
                # cooldown / dedup: no 2nd FIRED, no reminder yet
                event = base
        else:  # WITHIN (or any other unexpected level while FIRED)
            event = base
        return event, next_state

    # transient RESOLVED -> immediately OK, silent
    next_state.state = STATE_OK
    return base, next_state


def _copy_state(state: IncidentState) -> IncidentState:
    return IncidentState(
        state=state.state,
        fired_at=state.fired_at,
        resolved_at=state.resolved_at,
        last_notified_at=state.last_notified_at,
        reminders_sent=state.reminders_sent,
        fire_level=state.fire_level,
        resolve_level=state.resolve_level,
        updated_at=state.updated_at,
    )


def _replace(event: IncidentEvent, **changes) -> IncidentEvent:
    """Return a copy of ``event`` with the given fields replaced (frozen dataclass)."""
    return IncidentEvent(
        kind=changes.get("kind", event.kind),
        campaign=changes.get("campaign", event.campaign),
        metric=changes.get("metric", event.metric),
        value=changes.get("value", event.value),
        threshold=changes.get("threshold", event.threshold),
        currency=changes.get("currency", event.currency),
        fired_at=changes.get("fired_at", event.fired_at),
        check_ts=changes.get("check_ts", event.check_ts),
    )
