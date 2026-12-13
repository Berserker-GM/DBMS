"""Stage 2: views, risk formula and report queries.

All timestamps are relative to now(). Inside one transaction now() is fixed,
so "9 minutes ago" vs "11 minutes ago" is exact, not timing-dependent.
"""

from __future__ import annotations

from decimal import Decimal

import pytest


def add_reading(conn, node_id, age, t=22, h=55, w=8, s=5):
    """Insert a reading `age` (an interval string) in the past and return its id."""
    return conn.execute(
        """INSERT INTO sensor_reading (node_id, recorded_at, temperature_c, humidity_pct, wind_kmh, smoke_ppm)
           VALUES (%s, now() - %s::interval, %s, %s, %s, %s) RETURNING id""",
        (node_id, age, t, h, w, s),
    ).fetchone()[0]


def telemetry(conn, code):
    return conn.execute(
        """SELECT is_silent, health, node_status, reading_id, temperature_c
           FROM v_latest_telemetry WHERE node_code = %s""",
        (code,),
    ).fetchone()


def zone_risk(conn, zone):
    return conn.execute(
        """SELECT risk_score, risk_band, reading_count, active_node_count
           FROM v_zone_risk WHERE zone_name = %s""",
        (zone,),
    ).fetchone()


def score(conn, t, h, w, s, mult):
    return conn.execute(
        """WITH s AS (SELECT fire_risk_score(%s::numeric, %s::numeric, %s::numeric, %s::numeric, %s::numeric) AS v)
           SELECT v, fire_risk_band(v) FROM s""",
        (t, h, w, s, mult),
    ).fetchone()


# =========================================================== v_latest_telemetry
def test_telemetry_lists_every_node_even_without_readings(conn):
    rows = conn.execute("SELECT count(*), count(reading_id) FROM v_latest_telemetry").fetchone()
    assert rows == (12, 0)


def test_never_reported_active_node_is_silent(conn):
    assert telemetry(conn, "N-01")[:2] == (True, "never reported")


def test_maintenance_and_offline_nodes_are_not_silent(conn, ids):
    # N-08 is seeded in maintenance and has never reported.
    assert telemetry(conn, "N-08")[:3] == (False, "maintenance", "maintenance")
    conn.execute("UPDATE sensor_node SET status = 'offline' WHERE id = %s", (ids["N-09"],))
    assert telemetry(conn, "N-09")[:3] == (False, "offline", "offline")


def test_recent_reading_is_not_silent(conn, ids):
    add_reading(conn, ids["N-01"], "9 minutes")
    assert telemetry(conn, "N-01")[:2] == (False, "reporting")


def test_old_reading_is_silent(conn, ids):
    add_reading(conn, ids["N-01"], "11 minutes")
    assert telemetry(conn, "N-01")[:2] == (True, "silent")


def test_silent_threshold_comes_from_config(conn, ids):
    add_reading(conn, ids["N-01"], "11 minutes")
    conn.execute("UPDATE system_config SET silent_threshold_minutes = 15")
    assert telemetry(conn, "N-01")[:2] == (False, "reporting")


def test_latest_reading_is_the_newest_one(conn, ids):
    add_reading(conn, ids["N-02"], "5 minutes", t=20)
    newest = add_reading(conn, ids["N-02"], "1 minute", t=31)
    add_reading(conn, ids["N-02"], "3 minutes", t=25)   # inserted last, but older
    row = telemetry(conn, "N-02")
    assert row[3] == newest
    assert row[4] == Decimal("31.00")


def test_latest_telemetry_uses_the_reading_index(conn):
    """DISTINCT ON (node_id) ORDER BY node_id, recorded_at DESC can walk uq_sensor_reading_node_time."""
    conn.execute("SET LOCAL enable_seqscan = off")   # tiny test tables would otherwise seq-scan
    plan = "\n".join(r[0] for r in conn.execute("EXPLAIN SELECT * FROM v_latest_telemetry"))
    assert "uq_sensor_reading_node_time" in plan
    assert "Sort Key: r.node_id" not in plan   # rows arrive pre-sorted from the index


# ================================================================ risk formula
# Expected numbers worked out by hand (see README "Risk score"):
#   watch threshold  35 C / 30 % / 10 km/h / 10 ppm   -> 0.2143+0.125+0.025+0.010 = 0.3743
#   critical minimum 35 C / 30 % / 10 km/h / 250 ppm  -> 0.2143+0.125+0.025+0.250 = 0.6143
#   typical fire     42 C / 15 % / 25 km/h / 300 ppm  -> 0.2743+0.1875+0.0625+0.300 = 0.8243
@pytest.mark.parametrize(
    "label, t, h, w, s, mult, expected_score, expected_band",
    [
        ("watch threshold, x1.00",     35, 30, 10, 10,  1.00, "37.4", "moderate"),
        ("watch threshold, x1.40",     35, 30, 10, 10,  1.40, "52.4", "high"),
        ("watch threshold, x0.80",     35, 30, 10, 10,  0.80, "29.9", "moderate"),
        ("critical minimum, x1.00",    35, 30, 10, 250, 1.00, "61.4", "high"),
        ("critical minimum, x1.40",    35, 30, 10, 250, 1.40, "86.0", "extreme"),
        ("typical fire, x1.00",        42, 15, 25, 300, 1.00, "82.4", "extreme"),
        ("calm day, x1.00",            22, 55, 8,  5,   1.00, "14.9", "low"),
    ],
)
def test_risk_score_examples(conn, label, t, h, w, s, mult, expected_score, expected_band):
    assert score(conn, t, h, w, s, mult) == (Decimal(expected_score), expected_band), label


def test_risk_score_caps_at_100_with_multiplier(conn):
    # Every factor maxed: 100 * 1.0 * 1.40 = 140 -> capped to 100.
    assert score(conn, 70, 0, 200, 5000, 1.40) == (Decimal("100.0"), "extreme")
    assert score(conn, 45, 0, 60, 300, 1.00) == (Decimal("100.0"), "extreme")


def test_risk_score_clamps_below_floor_to_zero(conn):
    # Cold, humid, still, clean air: every factor below its floor -> 0, never negative.
    assert score(conn, -30, 100, 0, 0, 2.0) == (Decimal("0.0"), "low")
    assert score(conn, 5, 80, 0, 0, 1.0) == (Decimal("0.0"), "low")


def test_risk_band_boundaries(conn):
    bands = conn.execute("""
        SELECT array_agg(fire_risk_band(v) ORDER BY v NULLS FIRST)
        FROM unnest(ARRAY[NULL, 0, 24.9, 25, 49.9, 50, 74.9, 75, 100]::numeric[]) AS v
    """).fetchone()[0]
    assert bands == ["no data", "low", "low", "moderate", "moderate", "high", "high", "extreme", "extreme"]


def test_risk_score_is_null_when_any_input_missing(conn):
    assert score(conn, None, 30, 10, 10, 1.0) == (None, "no data")


# ================================================================== v_zone_risk
def test_zone_without_readings_shows_no_data(conn):
    rows = conn.execute("""
        SELECT zone_name, risk_score, risk_band, reading_count FROM v_zone_risk ORDER BY zone_id
    """).fetchall()
    assert len(rows) == 4
    assert all(r[1] is None and r[2] == "no data" and r[3] == 0 for r in rows)


def test_zone_counts_active_nodes(conn):
    counts = dict(conn.execute("SELECT zone_name, active_node_count FROM v_zone_risk").fetchall())
    assert counts == {"Pine Ridge": 3, "Dry Grass Plateau": 3, "Oak Hollow": 2, "Cedar Mixed Slopes": 3}


def test_zone_risk_averages_the_window(conn, ids):
    # Two nodes average to the watch-threshold example with smoke 0:
    # avg 35 C / 30 % / 10 km/h / 0 ppm -> 0.2143+0.125+0.025+0 = 36.4, multiplier 1.00.
    add_reading(conn, ids["N-10"], "2 minutes", t=30, h=40, w=10, s=0)
    add_reading(conn, ids["N-11"], "4 minutes", t=40, h=20, w=10, s=0)
    assert zone_risk(conn, "Cedar Mixed Slopes") == (Decimal("36.4"), "moderate", 2, 3)


def test_zone_risk_ignores_readings_outside_window(conn, ids):
    add_reading(conn, ids["N-07"], "31 minutes", t=45, h=0, w=60, s=300)
    assert zone_risk(conn, "Oak Hollow")[:3] == (None, "no data", 0)
    conn.execute("UPDATE system_config SET risk_window_minutes = 60")
    assert zone_risk(conn, "Oak Hollow")[:3] == (Decimal("80.0"), "extreme", 1)   # 100 * 0.80


def test_zone_risk_caps_at_100_in_pine_ridge(conn, ids):
    for code, age in (("N-01", "1 minute"), ("N-02", "2 minutes"), ("N-03", "3 minutes")):
        add_reading(conn, ids[code], age, t=48, h=8, w=70, s=900)
    assert zone_risk(conn, "Pine Ridge") == (Decimal("100.0"), "extreme", 3, 3)


def test_zone_risk_never_negative(conn, ids):
    add_reading(conn, ids["N-04"], "1 minute", t=-25, h=100, w=0, s=0)
    assert zone_risk(conn, "Dry Grass Plateau")[:2] == (Decimal("0.0"), "low")


def test_zone_risk_score_always_within_bounds(conn, ids):
    # A spread of extreme and ordinary readings across every zone.
    samples = [(-30, 100, 0, 0), (70, 0, 200, 5000), (35, 30, 15, 120), (22, 55, 8, 5)]
    for i, code in enumerate(f"N-{n:02d}" for n in (1, 2, 3, 4, 5, 6, 7, 9, 10, 11, 12)):
        t, h, w, s = samples[i % len(samples)]
        add_reading(conn, ids[code], f"{i + 1} minutes", t=t, h=h, w=w, s=s)
    lo, hi = conn.execute("SELECT min(risk_score), max(risk_score) FROM v_zone_risk").fetchone()
    assert Decimal(0) <= lo <= hi <= Decimal(100)


# ============================================================== v_active_alerts
def insert_alert(conn, zone_id, reading_id, severity="watch", status="open", opened="20 minutes"):
    ack = status == "acknowledged"
    return conn.execute(
        """INSERT INTO alert_log (zone_id, trigger_reading_id, last_reading_id, severity, reason, status,
                                  opened_at, acknowledged_at, acknowledged_by, resolved_at)
           VALUES (%(z)s, %(r)s, %(r)s, %(sev)s::alert_severity, 'test alert', %(st)s::alert_status,
                   now() - %(op)s::interval,
                   CASE WHEN %(ack)s THEN now() END, CASE WHEN %(ack)s THEN 'ranger' END,
                   CASE WHEN %(st)s::alert_status = 'resolved' THEN now() END)
           RETURNING id""",
        {"z": zone_id, "r": reading_id, "sev": severity, "st": status, "op": opened, "ack": ack},
    ).fetchone()[0]


def test_active_alerts_empty_without_alerts(conn):
    assert conn.execute("SELECT count(*) FROM v_active_alerts").fetchone()[0] == 0


def test_active_alerts_shows_unresolved_only_most_severe_first(conn, ids):
    r_pine = add_reading(conn, ids["N-03"], "25 minutes")
    r_grass = add_reading(conn, ids["N-05"], "25 minutes")
    r_oak = add_reading(conn, ids["N-07"], "25 minutes")
    insert_alert(conn, ids["Pine Ridge"], r_pine, "watch", "open", "20 minutes")
    insert_alert(conn, ids["Dry Grass Plateau"], r_grass, "critical", "acknowledged", "5 minutes")
    insert_alert(conn, ids["Oak Hollow"], r_oak, "warning", "resolved", "15 minutes")

    rows = conn.execute("""
        SELECT zone_name, severity::text, status::text, open_minutes, acknowledged_by,
               trigger_node_code, trigger_latitude, trigger_longitude
        FROM v_active_alerts
    """).fetchall()
    assert rows == [
        ("Dry Grass Plateau", "critical", "acknowledged", 5, "ranger", "N-05",
         Decimal("30.274600"), Decimal("78.410700")),
        ("Pine Ridge", "watch", "open", 20, None, "N-03",
         Decimal("30.391300"), Decimal("78.150200")),
    ]


# ==================================================================== reports
def test_report_alerts_by_zone(conn, ids):
    r = add_reading(conn, ids["N-01"], "50 minutes")
    insert_alert(conn, ids["Pine Ridge"], r, "watch", "resolved", "45 minutes")
    insert_alert(conn, ids["Pine Ridge"], r, "critical", "resolved", "30 minutes")
    insert_alert(conn, ids["Pine Ridge"], r, "warning", "open", "10 minutes")
    rows = {row[0]: row[1:] for row in conn.execute(
        "SELECT zone_name, watch, warning, critical, total, unresolved FROM rpt_alerts_by_zone")}
    assert rows["Pine Ridge"] == (1, 1, 1, 3, 1)
    assert rows["Oak Hollow"] == (0, 0, 0, 0, 0)
    assert len(rows) == 4


def test_report_node_uptime(conn, ids):
    # Window of 10 minutes, one reading expected per minute.
    for minute in range(1, 9):           # 8 of 10 readings for N-01
        add_reading(conn, ids["N-01"], f"{minute} minutes")
    add_reading(conn, ids["N-02"], "30 minutes")   # outside the window: does not count
    rows = {r[1]: r[4:] for r in conn.execute(
        "SELECT * FROM rpt_node_uptime(now() - interval '10 minutes', now(), interval '1 minute')")}
    assert rows["N-01"] == (8, 10, Decimal("80.0"))
    assert rows["N-02"] == (0, 10, Decimal("0.0"))
    assert len(rows) == 12


def test_report_node_uptime_is_na_for_planned_downtime(conn, ids):
    """Maintenance/offline nodes stay in the list with their status, but uptime is NULL (n/a), not 0 %."""
    conn.execute("UPDATE sensor_node SET status = 'offline' WHERE id = %s", (ids["N-09"],))
    rows = conn.execute("""
        SELECT node_code, node_status, uptime_pct
        FROM rpt_node_uptime(now() - interval '10 minutes', now())
    """).fetchall()
    assert rows[-2:] == [("N-08", "maintenance", None), ("N-09", "offline", None)]
    assert all(r[2] is not None for r in rows[:-2])


def test_report_node_uptime_respects_install_date(conn, ids):
    # A node installed 5 minutes ago is only expected to send 5 readings in a 10-minute window.
    conn.execute("UPDATE sensor_node SET installed_at = now() - interval '5 minutes' WHERE id = %s", (ids["N-12"],))
    for minute in range(1, 6):
        add_reading(conn, ids["N-12"], f"{minute} minutes")
    row = conn.execute("""
        SELECT readings_received, readings_expected, uptime_pct
        FROM rpt_node_uptime(now() - interval '10 minutes', now()) WHERE node_code = 'N-12'
    """).fetchone()
    assert row == (5, 5, Decimal("100.0"))


def test_report_low_battery(conn, ids):
    conn.execute("UPDATE sensor_node SET battery_pct = 19.99 WHERE id = %s", (ids["N-11"],))
    conn.execute("UPDATE sensor_node SET battery_pct = 20 WHERE id = %s", (ids["N-12"],))   # not below 20
    rows = conn.execute("SELECT node_code, battery_pct FROM rpt_low_battery()").fetchall()
    assert rows == [("N-06", Decimal("18.00")), ("N-11", Decimal("19.99"))]
