"""Stage 3: two sessions inserting dangerous readings for the same zone at the same time
must end with ONE alert and no error (no unique violation, no deadlock).

These tests commit, so they use the `committed` fixture, which cleans up afterwards.
"""

from __future__ import annotations

import threading
import time

import psycopg

from wildfire import db

INSERT = """
    INSERT INTO sensor_reading (node_id, recorded_at, temperature_c, humidity_pct, wind_kmh, smoke_ppm)
    VALUES ((SELECT id FROM sensor_node WHERE code = %s), clock_timestamp(), %s, %s, %s, %s)
    RETURNING id
"""
WATCH = (36, 25, 8, 20)
CRITICAL = (40, 20, 20, 300)


def unresolved(conn, zone="Pine Ridge"):
    return conn.execute("""
        SELECT a.id, a.severity::text, a.last_reading_id
        FROM alert_log a JOIN forest_zone z ON z.id = a.zone_id
        WHERE z.name = %s AND a.status IN ('open', 'acknowledged')""", (zone,)).fetchall()


def test_second_session_waits_then_updates_the_same_alert(committed):
    """Forced interleaving: A opens the alert but has not committed when B arrives."""
    a = db.connect(committed)
    b = db.connect(committed)
    try:
        a.execute(INSERT, ("N-01", *CRITICAL))                 # A: alert created, uncommitted, zone locked
        b_result: dict = {}

        def session_b():
            try:
                b_result["reading"] = b.execute(INSERT, ("N-02", *WATCH)).fetchone()[0]
                b.commit()
            except Exception as exc:                           # pragma: no cover - reported below
                b_result["error"] = exc

        worker = threading.Thread(target=session_b)
        worker.start()
        time.sleep(0.5)
        assert worker.is_alive(), "B should be waiting for A's zone lock"
        with db.connect(committed, autocommit=True) as watcher:
            waiting = watcher.execute(
                "SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s", (b.info.backend_pid,)
            ).fetchone()[0]
        assert waiting == "Lock"

        a.commit()
        worker.join(timeout=10)
        assert "error" not in b_result, b_result.get("error")

        with db.connect(committed, autocommit=True) as check:
            rows = unresolved(check)
        assert len(rows) == 1
        _, severity, last_reading = rows[0]
        assert severity == "critical"                          # B's watch did not downgrade it
        assert last_reading == b_result["reading"]            # ...but B's reading was recorded
    finally:
        a.close()
        b.close()


def test_simultaneous_inserts_create_one_alert(committed):
    """25 rounds of two sessions released together by a barrier, each on an alert-free zone."""
    rounds = 25
    conns = [db.connect(committed, autocommit=True) for _ in range(2)]
    errors: list[Exception] = []
    try:
        with db.connect(committed, autocommit=True) as check:
            for round_no in range(rounds):
                barrier = threading.Barrier(2)

                def worker(conn, code, values):
                    try:
                        barrier.wait(timeout=5)
                        conn.execute(INSERT, (code, *values))
                    except Exception as exc:
                        errors.append(exc)

                threads = [
                    threading.Thread(target=worker, args=(conns[0], "N-01", WATCH)),
                    threading.Thread(target=worker, args=(conns[1], "N-02", CRITICAL)),
                ]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=10)

                assert errors == [], f"round {round_no}: {errors}"
                rows = unresolved(check)
                assert len(rows) == 1, f"round {round_no}: {rows}"
                assert rows[0][1] == "critical", f"round {round_no}: {rows}"   # whichever came first
                check.execute("SELECT resolve_alert(%s)", (rows[0][0],))

            total = check.execute("""
                SELECT count(*) FROM alert_log a JOIN forest_zone z ON z.id = a.zone_id
                WHERE z.name = 'Pine Ridge'""").fetchone()[0]
            assert total == rounds
    finally:
        for c in conns:
            c.close()
