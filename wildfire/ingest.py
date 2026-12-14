"""Insert one reading; on rejection, log it to rejected_reading in a separate transaction.

The database decides what is valid (CHECK constraints and the BEFORE INSERT
trigger). This module only turns its errors into readable messages and
reports what the alert trigger did. Used by the simulator and the API.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import psycopg
from psycopg import errors
from psycopg.rows import tuple_row

# Column -> (label, unit, low, high), matching the CHECKs in 001_schema.sql.
# Used only to phrase CHECK-violation messages; the limits are enforced by the DB.
_RANGES = {
    "temperature_c": ("temperature", "C", -30, 70),
    "humidity_pct": ("humidity", "%", 0, 100),
    "wind_kmh": ("wind", "km/h", 0, 200),
    "smoke_ppm": ("smoke", "ppm", 0, 5000),
}


@dataclass
class IngestResult:
    ok: bool
    reading_id: int | None = None
    error: str | None = None
    sqlstate: str | None = None
    alert_id: int | None = None
    alert_severity: str | None = None
    alert_event: str | None = None       # 'opened' | 'escalated' | 'updated' | None
    previous_severity: str | None = None # set for 'escalated'


def friendly_error(exc: psycopg.Error, node_label: str, values: dict) -> str:
    """One line for the dashboard: starts with the node, says what was wrong."""
    diag = exc.diag
    if isinstance(exc, errors.CheckViolation) and diag.constraint_name:
        for column, (label, unit, low, high) in _RANGES.items():
            if diag.constraint_name == f"sensor_reading_{column}_check":
                return f"{node_label}: {label} {values.get(column)} {unit} is outside {low} to {high} {unit}"
    if isinstance(exc, errors.NotNullViolation) and diag.column_name:
        return f"{node_label}: {diag.column_name} is missing"
    if isinstance(exc, errors.UniqueViolation):
        return f"{node_label}: a reading for this node at {values.get('recorded_at')} already exists"
    # Trigger messages (WF100/WF101, unknown node) already start with the node.
    return diag.message_primary or str(exc)


def insert_reading(
    conn: psycopg.Connection,
    node_id: int,
    recorded_at: datetime,
    temperature_c,
    humidity_pct,
    wind_kmh,
    smoke_ppm,
    *,
    node_label: str | None = None,
    source: str = "simulator",
) -> IngestResult:
    """Insert a reading in its own transaction. `conn` must be in autocommit mode."""
    values = {
        "recorded_at": recorded_at, "temperature_c": temperature_c, "humidity_pct": humidity_pct,
        "wind_kmh": wind_kmh, "smoke_ppm": smoke_ppm,
    }
    label = node_label or f"node {node_id}"
    cur = conn.cursor(row_factory=tuple_row)    # independent of the caller's row factory
    try:
        with conn.transaction():
            reading_id = cur.execute(
                """INSERT INTO sensor_reading (node_id, recorded_at, temperature_c, humidity_pct, wind_kmh, smoke_ppm)
                   VALUES (%s, %s, %s, %s, %s, %s) RETURNING id""",
                (node_id, recorded_at, temperature_c, humidity_pct, wind_kmh, smoke_ppm),
            ).fetchone()[0]
            # What did the AFTER INSERT trigger do? It reports in a transaction-local
            # setting: 'event|alert_id|severity|previous_severity' (empty if no rule matched).
            event = cur.execute("SELECT current_setting('wildfire.alert_event', true)").fetchone()[0]
    except psycopg.Error as exc:
        # The failed transaction has rolled back; record the rejection in a new one.
        message = friendly_error(exc, label, values)
        with conn.transaction():
            conn.execute(
                """INSERT INTO rejected_reading (node_id, recorded_at, temperature_c, humidity_pct,
                                                 wind_kmh, smoke_ppm, error_message, source)
                   VALUES ((SELECT id FROM sensor_node WHERE id = %s), %s, %s, %s, %s, %s, %s, %s)""",
                (node_id, recorded_at, temperature_c, humidity_pct, wind_kmh, smoke_ppm, message, source),
            )
        return IngestResult(ok=False, error=message, sqlstate=exc.sqlstate)

    result = IngestResult(ok=True, reading_id=reading_id)
    if event:
        kind, alert_id, severity, previous = event.split("|")
        result.alert_event, result.alert_id, result.alert_severity = kind, int(alert_id), severity
        result.previous_severity = previous or None
    return result
