"""Live change feed (005_change_feed.sql + GET /changes + GET /events).

Every change to a project table is written to change_log and announced with
NOTIFY wildfire_changes, which the API forwards to the dashboard.
"""

from __future__ import annotations

import json

import psycopg
import pytest
from fastapi.testclient import TestClient

from api.main import app, change_stream
from wildfire import db


def new_changes(conn, after_id):
    return conn.execute("""SELECT table_name, operation, row_key, summary, application
                             FROM change_log WHERE id > %s ORDER BY id""", (after_id,)).fetchall()


def last_change_id(conn):
    return conn.execute("SELECT coalesce(max(id), 0) FROM change_log").fetchone()[0]


# ------------------------------------------------------------- change_log
def test_reading_and_the_alert_it_opens_are_both_logged_in_order(conn, ids):
    start = last_change_id(conn)
    conn.execute("""INSERT INTO sensor_reading (node_id, recorded_at, temperature_c, humidity_pct, wind_kmh, smoke_ppm)
                    VALUES (%s, now(), 36, 25, 8, 20)""", (ids["N-01"],))
    logged = new_changes(conn, start)
    assert [(t, op) for t, op, *_ in logged] == [("sensor_reading", "INSERT"), ("alert_log", "INSERT")]
    assert logged[0][3] == "N-01: temp 36.00 C, humidity 25.00 %, wind 8.00 km/h, smoke 20.0 ppm"
    assert logged[1][3].startswith("new watch alert in Pine Ridge: WATCH rule on N-01")


def test_update_lists_old_and_new_values_and_who_changed_it(conn, ids):
    start = last_change_id(conn)
    conn.execute("UPDATE sensor_node SET status = 'maintenance' WHERE code = 'N-03'")
    [(table, op, key, summary, application)] = new_changes(conn, start)
    assert (table, op, key) == ("sensor_node", "UPDATE", "N-03")
    assert summary == "status: active -> maintenance"
    assert application == "wildfire"          # the application_name from wildfire.db.conninfo


def test_update_that_changes_nothing_is_not_logged(conn):
    start = last_change_id(conn)
    conn.execute("UPDATE system_config SET risk_window_minutes = risk_window_minutes")
    assert new_changes(conn, start) == []


def test_rule_change_and_delete_use_readable_keys(conn, ids):
    start = last_change_id(conn)
    conn.execute("UPDATE alert_rule SET is_enabled = false WHERE severity = 'watch'")
    conn.execute("""INSERT INTO rejected_reading (node_id, source, error_message)
                    VALUES (%s, 'api', 'test message')""", (ids["N-02"],))
    conn.execute("DELETE FROM rejected_reading WHERE error_message = 'test message'")
    logged = new_changes(conn, start)
    assert [(t, op, k is not None) for t, op, k, *_ in logged] == [
        ("alert_rule", "UPDATE", True), ("rejected_reading", "INSERT", True), ("rejected_reading", "DELETE", True)]
    assert logged[0][2] == "watch" and logged[0][3] == "is_enabled: true -> false"
    assert logged[1][3] == "test message"
    assert logged[2][3].startswith("deleted row #")


def test_rolled_back_change_leaves_no_trace(test_db):
    with db.connect(test_db) as c:
        start = last_change_id(c)
        c.execute("UPDATE sensor_node SET battery_pct = 1 WHERE code = 'N-02'")
        c.rollback()
        assert new_changes(c, start) == []


# ------------------------------------------------------------------ NOTIFY
def test_notify_is_sent_only_on_commit(committed):
    with db.connect(committed, autocommit=True) as listener, db.connect(committed, app="psql") as writer:
        listener.execute("LISTEN wildfire_changes")

        writer.execute("UPDATE sensor_node SET status = 'offline' WHERE code = 'N-05'")
        assert list(listener.notifies(timeout=0.5)) == []          # not committed yet: nothing
        writer.commit()

        [note] = list(listener.notifies(timeout=2, stop_after=1))
        payload = json.loads(note.payload)
        assert note.channel == "wildfire_changes"
        assert payload["table"] == "sensor_node" and payload["op"] == "UPDATE" and payload["key"] == "N-05"
        assert payload["summary"] == "status: active -> offline"
        assert payload["by"] == "psql"


def test_change_stream_turns_notifies_into_server_sent_events(committed):
    listen_conn = db.connect(committed, autocommit=True)
    listen_conn.execute("LISTEN wildfire_changes")
    stream = change_stream(listen_conn, keepalive=0.5)

    assert "event: ready" in next(stream)
    assert next(stream) == ": keep-alive\n\n"                     # idle: keep-alive comment

    with db.connect(committed, autocommit=True) as writer:
        writer.execute("UPDATE system_config SET silent_threshold_minutes = 11")
    event = next(stream)
    assert event.startswith("event: change\ndata: ")
    payload = json.loads(event.split("data: ", 1)[1])
    assert payload["table"] == "system_config"
    assert payload["summary"] == "silent_threshold_minutes: 10 -> 11"

    stream.close()                                                  # browser tab closed
    assert listen_conn.closed


# --------------------------------------------------------------------- API
@pytest.fixture
def client(committed):
    app.state.dbname = committed
    with TestClient(app) as c:
        yield c
    app.state.dbname = None


def test_changes_endpoint_newest_first_and_after_id(client):
    r = client.post("/readings", json={"node_code": "N-04", "temperature_c": 21, "humidity_pct": 60,
                                       "wind_kmh": 6, "smoke_ppm": 4})
    assert r.status_code == 201
    feed = client.get("/changes?limit=5").json()
    assert feed[0]["table_name"] == "sensor_reading" and feed[0]["operation"] == "INSERT"
    assert feed[0]["changed_by"] == "wildfire-api"
    assert [c["change_id"] for c in feed] == sorted((c["change_id"] for c in feed), reverse=True)
    assert client.get(f"/changes?after_id={feed[0]['change_id']}").json() == []


def test_health_says_which_database(client, committed):
    body = client.get("/health").json()
    assert body["dbname"] == committed and body["live_channel"] == "wildfire_changes"
    assert isinstance(body["port"], int)


def test_dashboard_shows_the_data_flow(client):
    html = client.get("/").text
    for text in ("LISTEN wildfire_changes", "GET /events", "v_zone_status", "Live database changes"):
        assert text in html
