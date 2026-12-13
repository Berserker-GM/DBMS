"""Stage 1: the schema must reject impossible data and accept boundary values."""

from __future__ import annotations

import pytest
from psycopg import errors

READING_SQL = """
    INSERT INTO sensor_reading (node_id, recorded_at, temperature_c, humidity_pct, wind_kmh, smoke_ppm)
    VALUES (%(node)s, now() - %(age)s::interval, %(t)s, %(h)s, %(w)s, %(s)s)
"""
SAFE = {"t": 22, "h": 55, "w": 8, "s": 5, "age": "1 minute"}


def rejects(conn, exc_type, query, params=None):
    """Run `query` in a savepoint and assert it fails with `exc_type`."""
    with pytest.raises(exc_type):
        with conn.transaction():
            conn.execute(query, params)


def accepts(conn, query, params=None):
    with conn.transaction():
        conn.execute(query, params)


# --------------------------------------------------------------------- seed
def test_seed_shape(conn):
    counts = conn.execute("""
        SELECT (SELECT count(*) FROM forest_zone),
               (SELECT count(*) FROM weather_station),
               (SELECT count(*) FROM sensor_node),
               (SELECT count(*) FROM alert_rule),
               (SELECT count(*) FROM system_config)
    """).fetchone()
    assert counts == (4, 5, 12, 3, 1)


def test_every_zone_has_a_station_and_nodes(conn):
    missing = conn.execute("""
        SELECT z.name FROM forest_zone z
        WHERE NOT EXISTS (SELECT 1 FROM weather_station s WHERE s.zone_id = z.id)
           OR NOT EXISTS (SELECT 1 FROM sensor_node n WHERE n.zone_id = z.id)
    """).fetchall()
    assert missing == []


# --------------------------------------------------------------- forest_zone
ZONE_SQL = "INSERT INTO forest_zone (name, vegetation_type, risk_multiplier, area_km2) VALUES (%s, %s, %s, %s)"


@pytest.mark.parametrize(
    "name, veg, mult, area, exc",
    [
        ("Z", "rainforest", 1.0, 10, errors.CheckViolation),   # vegetation not in list
        ("Z", "conifer", 0.49, 10, errors.CheckViolation),     # multiplier below 0.5
        ("Z", "conifer", 2.01, 10, errors.CheckViolation),     # multiplier above 2.0
        ("Z", "conifer", 1.0, 0, errors.CheckViolation),       # area must be > 0
        ("Z", "conifer", 1.0, -5, errors.CheckViolation),
        ("  ", "conifer", 1.0, 10, errors.CheckViolation),     # blank name
        ("Pine Ridge", "conifer", 1.0, 10, errors.UniqueViolation),  # duplicate name
    ],
)
def test_zone_rejects(conn, name, veg, mult, area, exc):
    rejects(conn, exc, ZONE_SQL, (name, veg, mult, area))


def test_zone_accepts_multiplier_bounds(conn):
    accepts(conn, ZONE_SQL, ("Low", "grassland", 0.5, 1))
    accepts(conn, ZONE_SQL, ("High", "shrubland", 2.0, 1))


# ----------------------------------------------------------- weather_station
STATION_SQL = "INSERT INTO weather_station (zone_id, name, latitude, longitude) VALUES (%s, %s, %s, %s)"


@pytest.mark.parametrize(
    "lat, lon",
    [(90.5, 78.0), (-91, 78.0), (30.0, 180.1), (30.0, -181)],
)
def test_station_rejects_bad_coordinates(conn, ids, lat, lon):
    rejects(conn, errors.CheckViolation, STATION_SQL, (ids["Oak Hollow"], "WS-X", lat, lon))


def test_station_rejects_unknown_zone(conn):
    rejects(conn, errors.ForeignKeyViolation, STATION_SQL, (999_999, "WS-X", 30, 78))


# --------------------------------------------------------------- sensor_node
NODE_SQL = """
    INSERT INTO sensor_node (code, zone_id, station_id, latitude, longitude, battery_pct, status)
    VALUES (%(code)s, %(zone)s, %(station)s, %(lat)s, %(lon)s, %(battery)s, %(status)s)
"""


def node_params(ids, **overrides):
    params = {
        "code": "N-99", "zone": ids["Oak Hollow"], "station": ids["WS-OH"],
        "lat": 30.17, "lon": 78.55, "battery": 80, "status": "active",
    }
    params.update(overrides)
    return params


@pytest.mark.parametrize(
    "overrides, exc",
    [
        ({"battery": 100.01}, errors.CheckViolation),        # battery above 100
        ({"battery": -1}, errors.CheckViolation),            # battery below 0
        ({"status": "broken"}, errors.CheckViolation),       # status not in list
        ({"lat": 95}, errors.CheckViolation),
        ({"lon": -200}, errors.CheckViolation),
        ({"code": "node7"}, errors.CheckViolation),          # code format N-##
        ({"code": "N-01"}, errors.UniqueViolation),          # duplicate code
    ],
)
def test_node_rejects(conn, ids, overrides, exc):
    rejects(conn, exc, NODE_SQL, node_params(ids, **overrides))


def test_node_station_must_serve_same_zone(conn, ids):
    """Composite FK: a node in Oak Hollow cannot hang off a Pine Ridge station."""
    rejects(conn, errors.ForeignKeyViolation, NODE_SQL, node_params(ids, station=ids["WS-PR-North"]))


def test_node_station_is_required(conn, ids):
    rejects(conn, errors.NotNullViolation, NODE_SQL, node_params(ids, station=None))


def test_node_accepts_battery_bounds(conn, ids):
    accepts(conn, NODE_SQL, node_params(ids, code="N-90", battery=0))
    accepts(conn, NODE_SQL, node_params(ids, code="N-91", battery=100))


def test_node_status_values_accepted(conn, ids):
    for i, status in enumerate(("active", "maintenance", "offline")):
        accepts(conn, NODE_SQL, node_params(ids, code=f"N-8{i}", status=status))


# ------------------------------------------------------------ sensor_reading
@pytest.mark.parametrize(
    "field, value",
    [
        ("h", 150), ("h", -0.5),        # humidity 0..100 (150 % is impossible)
        ("t", -30.5), ("t", 70.5),      # temperature -30..70
        ("w", -1), ("w", 200.5),        # wind 0..200
        ("s", -1), ("s", 5000.1),       # smoke 0..5000
    ],
)
def test_reading_rejects_out_of_range(conn, ids, field, value):
    params = {**SAFE, "node": ids["N-01"], field: value}
    rejects(conn, errors.CheckViolation, READING_SQL, params)


@pytest.mark.parametrize("field", ["t", "h", "w", "s"])
def test_reading_rejects_missing_value(conn, ids, field):
    params = {**SAFE, "node": ids["N-01"], field: None}
    rejects(conn, errors.NotNullViolation, READING_SQL, params)


def test_reading_accepts_range_bounds(conn, ids):
    node = ids["N-01"]
    accepts(conn, READING_SQL, {"node": node, "age": "3 minutes", "t": -30, "h": 100, "w": 0, "s": 0})
    accepts(conn, READING_SQL, {"node": node, "age": "2 minutes", "t": 22, "h": 0, "w": 200, "s": 5000})


def test_reading_unique_per_node_and_time(conn, ids):
    query = """
        INSERT INTO sensor_reading (node_id, recorded_at, temperature_c, humidity_pct, wind_kmh, smoke_ppm)
        VALUES (%s, '2026-01-01 12:00+00', 20, 50, 5, 1)
    """
    accepts(conn, query, (ids["N-02"],))
    rejects(conn, errors.UniqueViolation, query, (ids["N-02"],))
    accepts(conn, query, (ids["N-03"],))   # same instant, different node is fine


def test_reading_rejects_unknown_node(conn):
    rejects(conn, errors.ForeignKeyViolation, READING_SQL, {**SAFE, "node": 999_999})


# ------------------------------------------------------- alert_rule / config
def test_alert_rule_needs_a_condition(conn):
    conn.execute("DELETE FROM alert_rule WHERE severity = 'watch'")
    rejects(conn, errors.CheckViolation,
            "INSERT INTO alert_rule (severity, description) VALUES ('watch', 'matches everything')")


def test_alert_rule_one_per_severity(conn):
    rejects(conn, errors.UniqueViolation,
            "INSERT INTO alert_rule (severity, min_temp_c, description) VALUES ('watch', 40, 'dup')")


def test_alert_rule_threshold_range(conn):
    rejects(conn, errors.CheckViolation, "UPDATE alert_rule SET max_humidity_pct = 120 WHERE severity = 'watch'")


def test_alert_rule_defaults_match_spec(conn):
    rows = conn.execute("""
        SELECT severity::text, min_temp_c, max_humidity_pct, min_wind_kmh, min_smoke_ppm
        FROM alert_rule ORDER BY alert_rule.severity   -- enum order, not the ::text alias
    """).fetchall()
    assert rows == [
        ("watch", 35, 30, None, None),
        ("warning", None, None, 15, 120),
        ("critical", 35, None, None, 250),
    ]


def test_severity_enum_is_ordered(conn):
    assert conn.execute("SELECT 'watch'::alert_severity < 'warning' AND 'warning'::alert_severity < 'critical'").fetchone()[0]


def test_system_config_is_single_row(conn):
    rejects(conn, errors.UniqueViolation, "INSERT INTO system_config DEFAULT VALUES")
    rejects(conn, errors.CheckViolation, "INSERT INTO system_config (id) VALUES (FALSE)")
    rejects(conn, errors.CheckViolation, "UPDATE system_config SET silent_threshold_minutes = 0")


# ----------------------------------------------------------------- alert_log
@pytest.fixture
def reading_id(conn, ids) -> int:
    return conn.execute(
        READING_SQL + " RETURNING id", {**SAFE, "node": ids["N-04"], "age": "4 minutes"}
    ).fetchone()[0]


ALERT_SQL = """
    INSERT INTO alert_log (zone_id, trigger_reading_id, last_reading_id, severity, reason, status,
                           acknowledged_at, acknowledged_by, resolved_at)
    VALUES (%(zone)s, %(r)s, %(r)s, %(sev)s, 'test', %(status)s, %(ack_at)s, %(ack_by)s, %(res_at)s)
"""


def alert_params(zone, r, **overrides):
    params = {"zone": zone, "r": r, "sev": "watch", "status": "open",
              "ack_at": None, "ack_by": None, "res_at": None}
    params.update(overrides)
    return params


def test_one_unresolved_alert_per_zone(conn, ids, reading_id):
    zone = ids["Dry Grass Plateau"]
    accepts(conn, ALERT_SQL, alert_params(zone, reading_id))
    rejects(conn, errors.UniqueViolation, ALERT_SQL, alert_params(zone, reading_id, sev="critical"))
    # Another zone is unaffected.
    accepts(conn, ALERT_SQL, alert_params(ids["Oak Hollow"], reading_id))


def test_resolved_alerts_do_not_block_a_new_one(conn, ids, reading_id):
    zone = ids["Dry Grass Plateau"]
    accepts(conn, ALERT_SQL, alert_params(zone, reading_id, status="resolved", res_at="2099-01-01"))
    accepts(conn, ALERT_SQL, alert_params(zone, reading_id))


@pytest.mark.parametrize(
    "overrides",
    [
        {"status": "resolved"},                                   # resolved needs resolved_at
        {"res_at": "2099-01-01"},                                 # resolved_at only when resolved
        {"status": "acknowledged"},                               # acknowledged needs who/when
        {"ack_at": "2099-01-01"},                                 # when without who
        {"ack_by": "ranger"},                                     # who without when
        {"ack_at": "2099-01-01", "ack_by": "   "},                # blank name
    ],
)
def test_alert_status_and_timestamps_must_agree(conn, ids, reading_id, overrides):
    rejects(conn, errors.CheckViolation, ALERT_SQL, alert_params(ids["Pine Ridge"], reading_id, **overrides))


def test_alert_rejects_bad_severity(conn, ids, reading_id):
    rejects(conn, errors.InvalidTextRepresentation, ALERT_SQL,
            alert_params(ids["Pine Ridge"], reading_id, sev="apocalyptic"))


def test_alert_rejects_unknown_reading(conn, ids):
    rejects(conn, errors.ForeignKeyViolation, ALERT_SQL, alert_params(ids["Pine Ridge"], 999_999_999))


# ---------------------------------------------------------- rejected_reading
def test_rejected_reading_stores_invalid_values(conn, ids):
    """The audit table must hold the bad values the real table refused."""
    accepts(conn, """
        INSERT INTO rejected_reading (node_id, temperature_c, humidity_pct, wind_kmh, smoke_ppm, error_message)
        VALUES (%s, 95, 150, -3, 9000, 'humidity out of range')
    """, (ids["N-05"],))
    rejects(conn, errors.CheckViolation,
            "INSERT INTO rejected_reading (error_message, source) VALUES ('x', 'carrier pigeon')")
