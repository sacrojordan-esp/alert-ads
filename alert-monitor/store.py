"""SQLite persistence wrapper for the campaign-metric alert monitor.

Design contract (design.md §2/§3, spec §2): a thin stdlib ``sqlite3`` wrapper over the
monitor's three tables (``metric_snapshots``, ``failed_fetches``,
``incident_state``). It exposes snapshot insertion, failed-fetch auditing, incident
load/restore, and an atomic ``compare_and_swap_incident`` wrapped in a
``BEGIN IMMEDIATE`` read-modify-write transaction (single-threaded MVP).

``IncidentKey`` / ``IncidentState`` are imported from ``fsm.py`` (the single source of
truth), so persistence and the pure FSM share one definition without a circular import.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timezone
from typing import Dict, List, Optional

from fsm import IncidentKey, IncidentState
from normalizer import NormMetric

log = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS metric_snapshots (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign         TEXT    NOT NULL,
    account          TEXT,
    metric           TEXT    NOT NULL,
    value_normalized REAL    NOT NULL,
    currency         TEXT    NOT NULL,
    raw              TEXT,
    check_ts         TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_snapshots_campaign_ts
    ON metric_snapshots (campaign, check_ts);
CREATE INDEX IF NOT EXISTS idx_snapshots_metric_ts
    ON metric_snapshots (metric, check_ts);

CREATE TABLE IF NOT EXISTS failed_fetches (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    check_ts    TEXT NOT NULL,
    error       TEXT,
    http_status INTEGER,
    attempts    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS incident_state (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign         TEXT    NOT NULL,
    metric           TEXT    NOT NULL,
    rule_id          TEXT    NOT NULL,
    state            TEXT    NOT NULL,
    fired_at         TEXT,
    resolved_at      TEXT,
    last_notified_at TEXT,
    reminders_sent   INTEGER NOT NULL DEFAULT 0,
    fire_level       REAL,
    resolve_level    REAL,
    updated_at       TEXT    NOT NULL,
    UNIQUE (campaign, rule_id, metric)
);
"""


def _now_iso() -> str:
    """Current UTC time as an ISO-8601 UTC string with millisecond precision."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )


class Store:
    """SQLite-backed persistence for snapshots, failed fetches, and incidents.

    Single-threaded; opens/owns one ``sqlite3`` connection. Schema is created/migrated
    in ``__init__``.
    """

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    # ------------------------------------------------------------------ #
    # Snapshots
    # ------------------------------------------------------------------ #

    def insert_snapshots(self, metrics: List[NormMetric]) -> None:
        """Persist one row per normalized metric for the current check."""
        rows = [
            (
                m.campaign,
                m.account,
                m.metric,
                m.value_normalized,
                m.currency,
                m.raw,
                m.check_ts,
            )
            for m in metrics
        ]
        self._conn.executemany(
            """
            INSERT INTO metric_snapshots
                (campaign, account, metric, value_normalized, currency, raw, check_ts)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        self._conn.commit()

    # ------------------------------------------------------------------ #
    # Failed fetches (audit)
    # ------------------------------------------------------------------ #

    def record_failed_fetch(
        self, *, error: str, http_status: Optional[int], attempts: int
    ) -> None:
        """Audit a failed fetch / parse so no evaluation happens for that check."""
        self._conn.execute(
            """
            INSERT INTO failed_fetches (check_ts, error, http_status, attempts)
            VALUES (?, ?, ?, ?)
            """,
            (_now_iso(), error, http_status, attempts),
        )
        self._conn.commit()

    # ------------------------------------------------------------------ #
    # Incident state (load / atomic update)
    # ------------------------------------------------------------------ #

    def load_incidents(self) -> Dict[IncidentKey, IncidentState]:
        """Load every persisted incident row into ``IncidentState`` objects.

        Restores OK/FIRED/RESOLVED state and notification timestamps on restart so a
        restart does not re-fire an already-FIRED incident (AC #10).
        """
        out: Dict[IncidentKey, IncidentState] = {}
        cur = self._conn.execute(
            """
            SELECT campaign, metric, rule_id, state, fired_at, resolved_at,
                   last_notified_at, reminders_sent, fire_level, resolve_level,
                   updated_at
            FROM incident_state
            """
        )
        for r in cur:
            key = IncidentKey(
                campaign=r["campaign"],
                metric=r["metric"],
                rule_id=r["rule_id"],
            )
            out[key] = IncidentState(
                state=r["state"],
                fired_at=r["fired_at"],
                resolved_at=r["resolved_at"],
                last_notified_at=r["last_notified_at"],
                reminders_sent=r["reminders_sent"],
                fire_level=r["fire_level"],
                resolve_level=r["resolve_level"],
                updated_at=r["updated_at"],
            )
        return out

    def compare_and_swap_incident(
        self,
        key: IncidentKey,
        expected: IncidentState,
        new: IncidentState,
    ) -> bool:
        """Atomically update ``key`` from ``expected`` to ``new`` if unchanged.

        Runs under a ``BEGIN IMMEDIATE`` read-modify-write transaction. Returns ``True``
        if the swap persisted; ``False`` if the expected state no longer matches the
        persisted row (lost update) and nothing was written.

        Matching rule: an ``expected`` state of ``OK`` matches when there is no incident
        row (or an OK row); a non-OK expected state must match the persisted row across
        ``state`` and the notification/level fields.
        """
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                """
                SELECT state, fired_at, resolved_at, last_notified_at, reminders_sent,
                       fire_level, resolve_level
                FROM incident_state
                WHERE campaign = ? AND rule_id = ? AND metric = ?
                """,
                (key.campaign, key.rule_id, key.metric),
            ).fetchone()

            if not self._matches(row, expected):
                self._conn.rollback()
                return False

            updated_at = _now_iso()
            if row is None:
                # New incident row (e.g. OK -> FIRED).
                self._conn.execute(
                    """
                    INSERT INTO incident_state
                        (campaign, metric, rule_id, state, fired_at, resolved_at,
                         last_notified_at, reminders_sent, fire_level, resolve_level,
                         updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        key.campaign,
                        key.metric,
                        key.rule_id,
                        new.state,
                        new.fired_at,
                        new.resolved_at,
                        new.last_notified_at,
                        new.reminders_sent,
                        new.fire_level,
                        new.resolve_level,
                        updated_at,
                    ),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE incident_state
                    SET state = ?, fired_at = ?, resolved_at = ?, last_notified_at = ?,
                        reminders_sent = ?, fire_level = ?, resolve_level = ?,
                        updated_at = ?
                    WHERE campaign = ? AND rule_id = ? AND metric = ?
                    """,
                    (
                        new.state,
                        new.fired_at,
                        new.resolved_at,
                        new.last_notified_at,
                        new.reminders_sent,
                        new.fire_level,
                        new.resolve_level,
                        updated_at,
                        key.campaign,
                        key.rule_id,
                        key.metric,
                    ),
                )
            self._conn.commit()
            return True
        except sqlite3.Error as exc:  # pragma: no cover - defensive
            log.error("compare_and_swap_incident failed: %s", exc)
            self._conn.rollback()
            return False

    def touch_last_notified(
        self, key: IncidentKey, ts: str, increments_reminders: bool
    ) -> None:
        """Record a confirmed send: update ``last_notified_at`` (and reminders if any)."""
        if increments_reminders:
            self._conn.execute(
                """
                UPDATE incident_state
                SET last_notified_at = ?, reminders_sent = reminders_sent + 1
                WHERE campaign = ? AND rule_id = ? AND metric = ?
                """,
                (ts, key.campaign, key.rule_id, key.metric),
            )
        else:
            self._conn.execute(
                """
                UPDATE incident_state
                SET last_notified_at = ?
                WHERE campaign = ? AND rule_id = ? AND metric = ?
                """,
                (ts, key.campaign, key.rule_id, key.metric),
            )
        self._conn.commit()

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        if self._conn is not None:
            self._conn.close()
            self._conn = None  # type: ignore[assignment]

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #

    @staticmethod
    def _matches(row: Optional[sqlite3.Row], expected: IncidentState) -> bool:
        """Return True if the persisted row matches the caller's expected state."""
        if expected.state == IncidentState(state="OK").state:
            # Expected OK: matches when there is no row, or only an OK row exists.
            if row is None:
                return True
            return row["state"] == "OK"
        if row is None:
            # Expected a real incident but none persists -> stale expectation.
            return False
        return (
            row["state"] == expected.state
            and row["fired_at"] == expected.fired_at
            and row["resolved_at"] == expected.resolved_at
            and row["last_notified_at"] == expected.last_notified_at
            and row["reminders_sent"] == expected.reminders_sent
            and row["fire_level"] == expected.fire_level
            and row["resolve_level"] == expected.resolve_level
        )
