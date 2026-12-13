"""Stage 3: reading validation, alert rules, dedup, escalation and the alert lifecycle."""

from __future__ import annotations

import psycopg
import pytest
from psycopg import errors

SAFE = dict(t=22, h=55, w=8, s=5)
WATCH = dict(t=36, h=25, w=8, s=20)
WARNING = dict(t=30, h=40, w=18, s=150)
CRITICAL = dict(t=40, h=20, w=20, s=300)


def add(conn, node_id, t, h, w, s, age="0 seconds"):
    """Insert a reading and return its id. Each call uses a distinct timestamp."""
    add.counter += 1
    return conn.execute(
        """INSERT INTO sensor_reading (node_id, recorded_at, temperature_c, humidity_pct, wind_kmh, smoke_ppm)
           VALUES (%s, now() - %s::interval - make_interval(secs => %s), %s, %s, %s, %s) RETURNING id""",
        (node_id, age, add.counter / 1000, t, h, w, s),
    ).fetchone()[0]


add.counter = 0


def alerts(conn, zone_id):
    return conn.execute(
        """SELECT id, severity::text, status::text, trigger_reading_id, last_reading_id,
                  escalated_at IS NOT NULL, acknowledged_by, reason
           FROM alert_log WHERE zone_id = %s ORDER BY id""",
        (zone_id,),
    ).fetchall()


def fails(conn, sqlstate_or_type, query, params=None):
    with pytest.raises(psycopg.Error) as info:
        with conn.transaction():
            conn.execute(query, params)
    if isinstance(sqlstate_or_type, str):
        assert info.value.sqlstate == sqlstate_or_type, info.value
    else:
        assert isinstance(info.value, sqlstate_or_type), info.value
    return info.value.diag.message_primary


# ============================================================== validation
def test_reading_from_maintenance_node_is_rejected_with_clear_message(conn, ids):
    message = fails(conn, "WF100", """
        INSERT INTO sensor_reading (node_id, temperature_c, humidity_pct, wind_kmh, smoke_ppm)
        VALUES (%s, 22, 55, 8, 5)""", (ids["N-08"],))
    assert message == "N-08: node is in maintenance, readings are only accepted from active nodes"


def test_reading_from_offline_node_is_rejected(conn, ids):
    conn.execute("UPDATE sensor_node SET status = 'offline' WHERE id = %s", (ids["N-01"],))
    message = fails(conn, "WF100", """
        INSERT INTO sensor_reading (node_id, temperature_c, humidity_pct, wind_kmh, smoke_ppm)
        VALUES (%s, 22, 55, 8, 5)""", (ids["N-01"],))
    assert message.startswith("N-01: node is in offline")


def test_reading_more_than_5_min_in_future_is_rejected(conn, ids):
    message = fails(conn, "WF101", """
        INSERT INTO sensor_reading (node_id, recorded_at, temperature_c, humidity_pct, wind_kmh, smoke_ppm)
        VALUES (%s, now() + interval '6 minutes', 22, 55, 8, 5)""", (ids["N-01"],))
    assert message == "N-01: reading time is 6.0 min in the future (limit 5 min), check the node clock"


def test_reading_slightly_in_future_is_accepted(conn, ids):
    conn.execute("""
        INSERT INTO sensor_reading (node_id, recorded_at, temperature_c, humidity_pct, wind_kmh, smoke_ppm)
        VALUES (%s, now() + interval '4 minutes 59 seconds', 22, 55, 8, 5)""", (ids["N-01"],))


def test_unknown_node_message(conn):
    message = fails(conn, errors.ForeignKeyViolation, """
        INSERT INTO sensor_reading (node_id, temperature_c, humidity_pct, wind_kmh, smoke_ppm)
        VALUES (424242, 22, 55, 8, 5)""")
    assert message == "Unknown node id 424242: no such sensor node"


# ================================================================== rules
@pytest.mark.parametrize(
    "values, expected",
    [
        # Watch: temperature >= 35 AND humidity <= 30
        (dict(t=35, h=30, w=5, s=10), "watch"),
        (dict(t=34.99, h=30, w=5, s=10), None),
        (dict(t=35, h=30.01, w=5, s=10), None),
        # Warning: smoke >= 120 AND wind >= 15
        (dict(t=20, h=50, w=15, s=120), "warning"),
        (dict(t=20, h=50, w=14.99, s=120), None),
        (dict(t=20, h=50, w=15, s=119.9), None),
        # Critical: smoke >= 250 AND temperature >= 35
        (dict(t=35, h=50, w=5, s=250), "critical"),
        (dict(t=34.99, h=50, w=5, s=250), None),
        (dict(t=35, h=50, w=5, s=249.9), None),
    ],
)
def test_rule_fires_at_threshold_not_below(conn, ids, values, expected):
    add(conn, ids["N-04"], **values)
    rows = alerts(conn, ids["Dry Grass Plateau"])
    assert [r[1] for r in rows] == ([expected] if expected else [])


def test_highest_severity_wins_when_several_rules_match(conn, ids):
    # Matches all three rules at once.
    add(conn, ids["N-04"], t=40, h=20, w=20, s=300)
    assert [r[1] for r in alerts(conn, ids["Dry Grass Plateau"])] == ["critical"]


def test_reason_names_rule_node_and_values(conn, ids):
    add(conn, ids["N-05"], t=36, h=25, w=8, s=20)
    reason = alerts(conn, ids["Dry Grass Plateau"])[0][7]
    assert reason == ("WATCH rule on N-05: Hot and dry: temperature >= 35 C AND humidity <= 30 % "
                      "(temp 36.00 C, humidity 25.00 %, wind 8.00 km/h, smoke 20.0 ppm)")


def test_rules_are_read_from_the_config_table(conn, ids):
    conn.execute("UPDATE alert_rule SET min_temp_c = 40 WHERE severity = 'watch'")
    add(conn, ids["N-04"], **WATCH)                     # 36 C no longer enough
    assert alerts(conn, ids["Dry Grass Plateau"]) == []
    conn.execute("UPDATE alert_rule SET is_enabled = FALSE WHERE severity = 'critical'")
    add(conn, ids["N-04"], **CRITICAL)                  # critical disabled -> warning matches
    assert [r[1] for r in alerts(conn, ids["Dry Grass Plateau"])] == ["warning"]


def test_safe_reading_creates_no_alert(conn, ids):
    add(conn, ids["N-04"], **SAFE)
    assert alerts(conn, ids["Dry Grass Plateau"]) == []


# ========================================================== deduplication
def test_five_dangerous_readings_make_one_alert(conn, ids):
    zone = ids["Pine Ridge"]
    first = add(conn, ids["N-01"], **WATCH)
    last = None
    for code in ("N-02", "N-03", "N-01", "N-02"):
        last = add(conn, ids[code], **WATCH)
    rows = alerts(conn, zone)
    assert len(rows) == 1
    alert_id, severity, status, trigger, last_reading, escalated, *_ = rows[0]
    assert (severity, status, trigger, last_reading, escalated) == ("watch", "open", first, last, False)


def test_zones_get_separate_alerts(conn, ids):
    add(conn, ids["N-01"], **WATCH)
    add(conn, ids["N-04"], **WATCH)
    assert len(alerts(conn, ids["Pine Ridge"])) == 1
    assert len(alerts(conn, ids["Dry Grass Plateau"])) == 1


# ============================================================== escalation
def test_watch_to_critical_escalates_the_same_alert(conn, ids):
    zone = ids["Pine Ridge"]
    opener = add(conn, ids["N-01"], **WATCH)
    critical = add(conn, ids["N-02"], **CRITICAL)
    rows = alerts(conn, zone)
    assert len(rows) == 1
    _, severity, status, trigger, last_reading, escalated, _, reason = rows[0]
    assert (severity, status, trigger, last_reading, escalated) == ("critical", "open", opener, critical, True)
    assert reason.startswith("CRITICAL rule on N-02:") and reason.endswith("[escalated from watch]")


def test_watch_warning_critical_is_one_alert(conn, ids):
    zone = ids["Pine Ridge"]
    seen = []
    for values in (WATCH, WARNING, CRITICAL):
        add(conn, ids["N-03"], **values)
        seen.append(alerts(conn, zone))
    assert [len(s) for s in seen] == [1, 1, 1]
    assert len({s[0][0] for s in seen}) == 1
    assert [s[0][1] for s in seen] == ["watch", "warning", "critical"]


def test_lower_severity_never_downgrades(conn, ids):
    zone = ids["Pine Ridge"]
    add(conn, ids["N-01"], **CRITICAL)
    escalated_at = conn.execute("SELECT escalated_at FROM alert_log WHERE zone_id = %s", (zone,)).fetchone()[0]
    watch = add(conn, ids["N-02"], **WATCH)
    row = alerts(conn, zone)[0]
    assert (row[1], row[4]) == ("critical", watch)          # severity kept, last reading updated
    assert escalated_at is None                             # opened as critical, never escalated


def test_escalating_an_acknowledged_alert_reopens_it(conn, ids):
    zone = ids["Pine Ridge"]
    add(conn, ids["N-01"], **WATCH)
    alert_id = alerts(conn, zone)[0][0]
    conn.execute("SELECT acknowledge_alert(%s, 'Asha (ranger)')", (alert_id,))
    add(conn, ids["N-02"], **WARNING)
    row = conn.execute("""SELECT status::text, severity::text, acknowledged_at, acknowledged_by, reason
                          FROM alert_log WHERE id = %s""", (alert_id,)).fetchone()
    assert row[:4] == ("open", "warning", None, None)
    assert row[4].endswith("[escalated from watch; was acknowledged by Asha (ranger), re-acknowledgement required]")


def test_same_severity_on_acknowledged_alert_keeps_it_acknowledged(conn, ids):
    zone = ids["Pine Ridge"]
    add(conn, ids["N-01"], **WARNING)
    alert_id = alerts(conn, zone)[0][0]
    conn.execute("SELECT acknowledge_alert(%s, 'Asha')", (alert_id,))
    reading = add(conn, ids["N-02"], **WATCH)
    row = alerts(conn, zone)[0]
    assert (row[1], row[2], row[4], row[6]) == ("warning", "acknowledged", reading, "Asha")


# =============================================================== lifecycle
@pytest.fixture
def alert_id(conn, ids):
    add(conn, ids["N-04"], **WATCH)
    return alerts(conn, ids["Dry Grass Plateau"])[0][0]


def lifecycle(conn, alert_id):
    return conn.execute("""SELECT status::text, acknowledged_at IS NOT NULL, acknowledged_by, resolved_at IS NOT NULL
                           FROM alert_log WHERE id = %s""", (alert_id,)).fetchone()


def test_acknowledge_then_resolve_sets_timestamps(conn, alert_id):
    conn.execute("SELECT acknowledge_alert(%s, 'Ravi')", (alert_id,))
    assert lifecycle(conn, alert_id) == ("acknowledged", True, "Ravi", False)
    conn.execute("SELECT resolve_alert(%s)", (alert_id,))
    assert lifecycle(conn, alert_id) == ("resolved", True, "Ravi", True)


def test_open_to_resolved_directly(conn, alert_id):
    conn.execute("UPDATE alert_log SET status = 'resolved' WHERE id = %s", (alert_id,))
    assert lifecycle(conn, alert_id) == ("resolved", False, None, True)


def test_acknowledge_needs_a_name(conn, alert_id):
    message = fails(conn, "WF409", "UPDATE alert_log SET status = 'acknowledged' WHERE id = %s", (alert_id,))
    assert "needs the name" in message


def test_acknowledged_cannot_go_back_to_open_by_hand(conn, alert_id):
    conn.execute("SELECT acknowledge_alert(%s, 'Ravi')", (alert_id,))
    fails(conn, "WF409", "UPDATE alert_log SET status = 'open' WHERE id = %s", (alert_id,))


@pytest.mark.parametrize("change", [
    "status = 'open'",
    "status = 'acknowledged', acknowledged_by = 'Ravi'",
    "reason = 'edited later'",
    "last_reading_id = last_reading_id",
])
def test_resolved_alert_is_final(conn, alert_id, change):
    conn.execute("SELECT resolve_alert(%s)", (alert_id,))
    message = fails(conn, "WF410", f"UPDATE alert_log SET {change} WHERE id = %s", (alert_id,))
    assert message == f"Alert {alert_id} is resolved and final; new danger opens a new alert"


def test_manual_downgrade_is_refused(conn, ids):
    add(conn, ids["N-04"], **CRITICAL)
    alert = alerts(conn, ids["Dry Grass Plateau"])[0][0]
    fails(conn, "WF410", "UPDATE alert_log SET severity = 'watch' WHERE id = %s", (alert,))


def test_timestamps_cannot_be_forged(conn, alert_id):
    conn.execute("""UPDATE alert_log SET acknowledged_at = now() - interval '1 day', acknowledged_by = 'x',
                    escalated_at = now() WHERE id = %s""", (alert_id,))
    assert conn.execute("SELECT acknowledged_at, acknowledged_by, escalated_at FROM alert_log WHERE id = %s",
                        (alert_id,)).fetchone() == (None, None, None)


def test_fixed_columns_cannot_change(conn, ids, alert_id):
    fails(conn, "WF410", "UPDATE alert_log SET zone_id = %s WHERE id = %s", (ids["Pine Ridge"], alert_id))


def test_new_danger_after_resolve_opens_a_new_alert(conn, ids, alert_id):
    conn.execute("SELECT resolve_alert(%s)", (alert_id,))
    add(conn, ids["N-05"], **WATCH)
    rows = alerts(conn, ids["Dry Grass Plateau"])
    assert [(r[1], r[2]) for r in rows] == [("watch", "resolved"), ("watch", "open")]
    assert rows[1][0] != alert_id
