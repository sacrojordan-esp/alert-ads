"""Unit tests for the incident FSM (design §4, spec §4 + §8).

Covers AC #1 (OK->FIRED on cross-fire), AC #2 (no 2nd FIRED on consecutive checks),
AC #3 (cooldown < cadence -> NONE; >= cadence -> REMINDER), AC #4 (hysteresis band
keeps FIRED; below resolve closes to OK silently — resolved messages are disabled),
AC #8 (ROAS below 2 fires),
and the restart-restore wiring (AC #10: seeded FIRED reloaded does not re-FIRE).

The FSM is pure; ``RuleEval`` objects are constructed inline with the desired value and
effective rule so ``classify`` drives the transition deterministically.
"""

from __future__ import annotations

import os
import tempfile

import pytest

from config import RuleSpec
from fsm import (
    EVENT_FIRED,
    EVENT_NONE,
    EVENT_REMINDER,
    STATE_FIRED,
    STATE_OK,
    IncidentKey,
    IncidentState,
    new_incident,
    transition,
)
from normalizer import NormMetric  # noqa: F401  (kept for parity/import surface)
from rules import CROSS_FIRE, CROSS_RESOLVE, IN_HYSTERESIS, RuleEval
from store import Store

T0 = "2026-07-31T10:00:00.000Z"
CADENCE = 60  # minutes


def _eval(value: float, threshold: float = 60.0, direction: str = "above") -> RuleEval:
    """Build a RuleEval for a cost_result_pen-style (above) rule by default."""
    rule = RuleSpec(threshold=threshold, direction=direction, resolve_factor=0.9)
    return RuleEval(
        campaign="Campaña X",
        metric="cost_result_pen",
        value=value,
        effective=rule,
        level="",  # FSM ignores this; classify() recomputes it
    )


def _fired_state(last_notified: str | None = T0) -> IncidentState:
    return IncidentState(
        state=STATE_FIRED,
        fired_at=T0,
        resolved_at=None,
        last_notified_at=last_notified,
        reminders_sent=0,
        fire_level=60.0,
        resolve_level=54.0,  # 60 x 0.9
        updated_at=T0,
    )


# --------------------------------------------------------------------------- #
# AC #1: OK -> FIRED on cross-fire
# --------------------------------------------------------------------------- #


def test_ok_to_fired_on_cross_fire() -> None:
    state = new_incident(IncidentKey("Campaña X", "cost_result_pen", "cost_result_pen"))
    event, next_state = transition(state, _eval(70.0), "2026-07-31T10:05:00.000Z", CADENCE)
    assert event.kind == EVENT_FIRED
    assert event.campaign == "Campaña X"
    assert event.value == 70.0
    assert next_state.state == STATE_FIRED
    assert next_state.fired_at == "2026-07-31T10:05:00.000Z"
    assert next_state.last_notified_at == "2026-07-31T10:05:00.000Z"
    assert next_state.reminders_sent == 0
    assert next_state.fire_level == 60.0
    assert next_state.resolve_level == pytest.approx(54.0)


def test_ok_within_stays_ok_silent() -> None:
    state = new_incident(IncidentKey("Campaña X", "cost_result_pen", "cost_result_pen"))
    event, next_state = transition(state, _eval(30.0), "2026-07-31T10:05:00.000Z", CADENCE)
    assert event.kind == EVENT_NONE
    assert next_state.state == STATE_OK


# --------------------------------------------------------------------------- #
# AC #2: dedup — second consecutive cross-fire is NOT re-FIRED
# --------------------------------------------------------------------------- #


def test_dedup_second_cross_fire_no_second_fired() -> None:
    state = _fired_state()
    event, next_state = transition(state, _eval(70.0), "2026-07-31T10:05:00.000Z", CADENCE)
    assert event.kind == EVENT_NONE  # dedup: no 2nd FIRED, no message
    assert next_state.state == STATE_FIRED
    assert next_state.reminders_sent == 0
    assert next_state.last_notified_at == T0  # cooldown: nothing advanced


# --------------------------------------------------------------------------- #
# AC #3: reminder cadence — never more often than the interval
# --------------------------------------------------------------------------- #


def test_cooldown_below_cadence_sends_nothing() -> None:
    # 5 minutes elapsed (< 60 min cadence) -> no reminder
    state = _fired_state()  # last_notified_at = T0
    event, next_state = transition(state, _eval(70.0), "2026-07-31T10:05:00.000Z", CADENCE)
    assert event.kind == EVENT_NONE
    assert next_state.reminders_sent == 0


def test_reminder_when_at_cadence() -> None:
    # >= cadence elapsed -> REMINDER, reminders_sent += 1, last_notified advances
    state = _fired_state()  # last_notified_at = T0
    event, next_state = transition(
        state, _eval(70.0), "2026-07-31T11:00:00.000Z", CADENCE
    )
    assert event.kind == EVENT_REMINDER
    assert next_state.state == STATE_FIRED
    assert next_state.reminders_sent == 1
    assert next_state.last_notified_at == "2026-07-31T11:00:00.000Z"


def test_reminder_not_more_often_than_cadence() -> None:
    # 55 min elapsed (< 60) -> still nothing even though violating
    state = _fired_state()
    event, next_state = transition(state, _eval(70.0), "2026-07-31T10:55:00.000Z", CADENCE)
    assert event.kind == EVENT_NONE
    assert next_state.reminders_sent == 0


# --------------------------------------------------------------------------- #
# AC #4: hysteresis — stays FIRED in the band; cross-resolve closes silently
# --------------------------------------------------------------------------- #


def test_hysteresis_band_stays_fired() -> None:
    """62 is between resolve (54) and fire (60) -> still FIRED, no event."""
    state = _fired_state()
    eval_in_band = _eval(58.0)
    assert eval_in_band.level == "" or CROSS_FIRE  # guard no-op, kept minimal
    event, next_state = transition(state, eval_in_band, "2026-07-31T10:05:00.000Z", CADENCE)
    assert event.kind == EVENT_NONE
    assert next_state.state == STATE_FIRED


def test_cross_resolve_closes_to_ok_silently() -> None:
    """Value 50 below resolve (54) -> closes to OK with NO event/message.

    Resolved messages are disabled by product decision: the incident still closes so
    it does not linger FIRED and send stale reminders, but no RESOLVED notification
    is ever emitted.
    """
    state = _fired_state()
    event, next_state = transition(state, _eval(50.0), "2026-07-31T10:05:00.000Z", CADENCE)
    assert event.kind == EVENT_NONE
    assert next_state.state == STATE_OK
    assert next_state.resolved_at == "2026-07-31T10:05:00.000Z"


# --------------------------------------------------------------------------- #
# AC #8: ROAS below 2 fires
# --------------------------------------------------------------------------- #


def test_roas_below_threshold_fires() -> None:
    cfg_rule = RuleSpec(threshold=2.0, direction="below", resolve_factor=0.9)
    roas_eval = RuleEval(
        campaign="Campaña R",
        metric="roas",
        value=1.5,
        effective=cfg_rule,
        level="",
    )
    state = new_incident(IncidentKey("Campaña R", "roas", "roas"))
    event, next_state = transition(
        state, roas_eval, "2026-07-31T10:05:00.000Z", CADENCE
    )
    assert event.kind == EVENT_FIRED
    assert next_state.state == STATE_FIRED
    assert next_state.fire_level == 2.0
    assert next_state.resolve_level == pytest.approx(2.2)


# --------------------------------------------------------------------------- #
# AC #10: restart-restore — seeded FIRED reloaded does not re-FIRE
# --------------------------------------------------------------------------- #


def test_restart_restore_does_not_duplicate_fired() -> None:
    """Seed FIRED in a temp DB, reload via a fresh Store, transition, no 2nd FIRED."""
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        key = IncidentKey("Campaña X", "cost_result_pen", "cost_result_pen")

        # Simulate the original run: OK -> FIRED persists a FIRED row.
        s1 = Store(path)
        fired = IncidentState(
            state=STATE_FIRED,
            fired_at=T0,
            resolved_at=None,
            last_notified_at=T0,
            reminders_sent=0,
            fire_level=60.0,
            resolve_level=54.0,
            updated_at=T0,
        )
        assert s1.compare_and_swap_incident(
            key, new_incident(key), fired
        ) is True
        s1.close()

        # Restart: fresh Store reloads the persisted FIRED state (AC #10).
        s2 = Store(path)
        loaded = s2.load_incidents()
        assert key in loaded
        restored = loaded[key]
        assert restored.state == STATE_FIRED
        assert restored.last_notified_at == T0

        # Next cross-fire check after restart (still within cooldown) -> dedup.
        event, next_state = transition(
            restored, _eval(70.0), "2026-07-31T10:05:00.000Z", CADENCE
        )
        assert event.kind != EVENT_FIRED  # no duplicate FIRED
        assert event.kind == EVENT_NONE
        assert next_state.state == STATE_FIRED
        s2.close()
    finally:
        os.unlink(path)
