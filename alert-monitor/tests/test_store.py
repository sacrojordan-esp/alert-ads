"""Unit tests for the SQLite store (design §3, spec §2).

Covers schema creation, `insert_snapshots`, `record_failed_fetch`, `load_incidents`,
the atomic `compare_and_swap_incident` (CAS) semantics, and `touch_last_notified`.
Verified against an in-memory / temp SQLite DB (no real data).
"""

from __future__ import annotations

import os
import tempfile

import pytest

from fsm import (
    STATE_FIRED,
    STATE_OK,
    IncidentKey,
    IncidentState,
    new_incident,
)
from normalizer import NormMetric
from store import Store

T0 = "2026-07-31T10:00:00.000Z"


def _metric(campaign: str = "Campaña A", value: float = 2.78) -> NormMetric:
    return NormMetric(
        campaign=campaign,
        account="Cuenta Demo",
        metric="cost_result_pen",
        value_normalized=value,
        currency="PEN",
        raw="S/ 2,78",
        check_ts=T0,
    )


def _tmp_store() -> tuple[Store, str]:
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    return Store(path), path


# --------------------------------------------------------------------------- #
# Schema / snapshots / failed fetches
# --------------------------------------------------------------------------- #


def test_schema_created_and_snapshots_inserted() -> None:
    s, _ = _tmp_store()
    try:
        s.insert_snapshots([_metric()])
        s.insert_snapshots([_metric(value=3.5)])
        n = s._conn.execute("SELECT COUNT(*) FROM metric_snapshots").fetchone()[0]
        assert n == 2
    finally:
        s.close()


def test_failed_fetch_recorded() -> None:
    s, _ = _tmp_store()
    try:
        s.record_failed_fetch(error="connection refused", http_status=None, attempts=3)
        row = s._conn.execute(
            "SELECT error, http_status, attempts FROM failed_fetches"
        ).fetchone()
        assert row["error"] == "connection refused"
        assert row["http_status"] is None
        assert row["attempts"] == 3
    finally:
        s.close()


def test_snapshot_schema_has_required_columns() -> None:
    s, _ = _tmp_store()
    try:
        cols = {r[1] for r in s._conn.execute("PRAGMA table_info(metric_snapshots)")}
        assert {"campaign", "metric", "value_normalized", "currency", "raw", "check_ts"} <= cols
    finally:
        s.close()


# --------------------------------------------------------------------------- #
# Incident CAS
# --------------------------------------------------------------------------- #


def _fired_state() -> IncidentState:
    return IncidentState(
        state=STATE_FIRED,
        fired_at=T0,
        resolved_at=None,
        last_notified_at=T0,
        reminders_sent=0,
        fire_level=60.0,
        resolve_level=54.0,
        updated_at=T0,
    )


def test_load_incidents_empty() -> None:
    s, _ = _tmp_store()
    try:
        assert s.load_incidents() == {}
    finally:
        s.close()


def test_cas_insert_new_incident() -> None:
    s, _ = _tmp_store()
    try:
        key = IncidentKey("Campaña A", "cost_result_pen", "cost_result_pen")
        assert s.compare_and_swap_incident(key, new_incident(key), _fired_state()) is True
        loaded = s.load_incidents()
        assert loaded[key].state == STATE_FIRED
        assert loaded[key].last_notified_at == T0
    finally:
        s.close()


def test_cas_ok_expected_accepts_existing_ok_row() -> None:
    s, _ = _tmp_store()
    try:
        key = IncidentKey("Campaña A", "cost_result_pen", "cost_result_pen")
        # A previous OK row persisted (e.g. after a resolve).
        ok_state = IncidentState(state=STATE_OK, updated_at=T0)
        assert s.compare_and_swap_incident(key, ok_state, ok_state) is True
        assert s.load_incidents()[key].state == STATE_OK
    finally:
        s.close()


def test_cas_rejects_stale_expected() -> None:
    """If the persisted row no longer matches expected, CAS returns False and no swap."""
    s, _ = _tmp_store()
    try:
        key = IncidentKey("Campaña A", "cost_result_pen", "cost_result_pen")
        assert s.compare_and_swap_incident(key, new_incident(key), _fired_state()) is True
        # Stale expected: an OK state but the row is FIRED -> should NOT swap.
        stale_expected = new_incident(key)
        assert s.compare_and_swap_incident(key, stale_expected, stale_expected) is False
        # Row unchanged (still FIRED).
        assert s.load_incidents()[key].state == STATE_FIRED
    finally:
        s.close()


def test_cas_update_existing_incident() -> None:
    s, _ = _tmp_store()
    try:
        key = IncidentKey("Campaña A", "cost_result_pen", "cost_result_pen")
        assert s.compare_and_swap_incident(key, new_incident(key), _fired_state()) is True
        # Update: reminders_sent bump with matching expected.
        updated = _fired_state()
        updated.reminders_sent = 1
        updated.last_notified_at = "2026-07-31T11:00:00.000Z"
        assert s.compare_and_swap_incident(key, _fired_state(), updated) is True
        loaded = s.load_incidents()[key]
        assert loaded.reminders_sent == 1
        assert loaded.last_notified_at == "2026-07-31T11:00:00.000Z"
    finally:
        s.close()


def test_touch_last_notified_and_increment_reminders() -> None:
    s, _ = _tmp_store()
    try:
        key = IncidentKey("Campaña A", "cost_result_pen", "cost_result_pen")
        assert s.compare_and_swap_incident(key, new_incident(key), _fired_state()) is True
        s.touch_last_notified(key, "2026-07-31T11:00:00.000Z", increments_reminders=True)
        loaded = s.load_incidents()[key]
        assert loaded.last_notified_at == "2026-07-31T11:00:00.000Z"
        assert loaded.reminders_sent == 1
    finally:
        s.close()


def test_pytest_smoke() -> None:
    """Guarantee the module imports even if no sqlite path is needed."""
    assert Store is not None
