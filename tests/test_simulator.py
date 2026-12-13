"""Stage 3 end-to-end: run the real simulator against the test database.

Readings go through wildfire.ingest -> INSERT -> triggers, exactly as in the demo.
interval=0 with a fixed tick count keeps the tests fast; --seed makes them repeatable.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from simulator.simulate import SimConfig, run
from wildfire import db

ROOT = Path(__file__).resolve().parent.parent


def simulate(dbname, scenario, ticks, **kwargs):
    lines: list[str] = []
    summary = run(SimConfig(scenario=scenario, ticks=ticks, interval=0, seed=7, dbname=dbname,
                            out=lines.append, **kwargs))
    return summary, lines


def test_fire_scenario_is_one_alert_escalating_watch_warning_critical(committed):
    summary, lines = simulate(committed, "fire", ticks=20, zone="Pine Ridge")

    events = [(e.zone, e.event, e.from_severity, e.to_severity) for e in summary.alert_events]
    assert events == [
        ("Pine Ridge", "opened", None, "watch"),
        ("Pine Ridge", "escalated", "watch", "warning"),
        ("Pine Ridge", "escalated", "warning", "critical"),
    ]
    assert len({e.alert_id for e in summary.alert_events}) == 1

    with db.connect(committed) as conn:
        rows = conn.execute("""
            SELECT z.name, a.severity::text, a.status::text, a.escalated_at IS NOT NULL
            FROM alert_log a JOIN forest_zone z ON z.id = a.zone_id""").fetchall()
        risk = dict(conn.execute("SELECT zone_name, risk_band FROM v_zone_risk").fetchall())
    assert rows == [("Pine Ridge", "critical", "open", True)]          # ONE alert in the whole DB
    assert risk["Pine Ridge"] == "extreme"
    assert summary.rejected == 0
    assert any("ESCALATED WARNING -> CRITICAL" in line for line in lines)


def test_fire_scenario_is_reproducible_with_seed(committed):
    first, _ = simulate(committed, "fire", ticks=12)
    with db.connect(committed) as conn:
        values_1 = conn.execute("""SELECT temperature_c, humidity_pct, wind_kmh, smoke_ppm
                                   FROM sensor_reading ORDER BY id""").fetchall()
        conn.execute("TRUNCATE alert_log, sensor_reading RESTART IDENTITY")
        conn.commit()
    second, _ = simulate(committed, "fire", ticks=12)
    with db.connect(committed) as conn:
        values_2 = conn.execute("""SELECT temperature_c, humidity_pct, wind_kmh, smoke_ppm
                                   FROM sensor_reading ORDER BY id""").fetchall()
    assert values_1 == values_2
    assert [e.to_severity for e in first.alert_events] == [e.to_severity for e in second.alert_events]


def _reset_run_state(dbname):
    """Put the test DB back to the seed state between two runs (what the `committed` fixture does)."""
    with db.connect(dbname, autocommit=True) as conn:
        conn.execute("TRUNCATE alert_log, sensor_reading, rejected_reading RESTART IDENTITY")
        conn.execute("""UPDATE sensor_node n SET battery_pct = s.battery FROM (VALUES
            ('N-01',96.0),('N-02',88.5),('N-03',91.0),('N-04',99.0),('N-05',73.5),('N-06',18.0),
            ('N-07',92.0),('N-08',41.0),('N-09',85.0),('N-10',97.5),('N-11',90.0),('N-12',58.0))
            AS s(code, battery) WHERE n.code = s.code""")


@pytest.mark.parametrize("scenario", ["normal", "fire", "faulty"])
def test_same_seed_and_start_hour_give_identical_output(committed, scenario):
    """Same --seed and --start-hour from the same starting state -> byte-identical output."""
    runs = []
    for _ in range(2):
        _reset_run_state(committed)
        _, lines = simulate(committed, scenario, ticks=10, start_hour=6)
        runs.append(lines)
    assert runs[0] == runs[1]
    assert any("sim 06:00" in line for line in runs[0])
    assert any("sim 07:30" in line for line in runs[0])          # 9 ticks x 10 min later


def test_start_hour_moves_the_day_night_cycle(committed):
    def mean_temp(start_hour):
        _reset_run_state(committed)
        simulate(committed, "normal", ticks=3, start_hour=start_hour)
        with db.connect(committed) as conn:
            return conn.execute("SELECT avg(temperature_c) FROM sensor_reading").fetchone()[0]

    afternoon, night = mean_temp(14), mean_temp(3)
    assert afternoon - night > 6          # day_cycle: +5 C peak at 15:00, -5 C at 03:00


def test_heatwave_reaches_watch_only(committed):
    summary, _ = simulate(committed, "heatwave", ticks=5)
    assert {e.to_severity for e in summary.alert_events} == {"watch"}
    assert sorted(e.zone for e in summary.alert_events) == [
        "Cedar Mixed Slopes", "Dry Grass Plateau", "Oak Hollow", "Pine Ridge"]


def test_normal_scenario_raises_nothing_and_drains_battery(committed):
    with db.connect(committed) as conn:
        before = conn.execute("SELECT sum(battery_pct) FROM sensor_node WHERE status = 'active'").fetchone()[0]
    summary, _ = simulate(committed, "normal", ticks=10)
    with db.connect(committed) as conn:
        after = conn.execute("SELECT sum(battery_pct) FROM sensor_node WHERE status = 'active'").fetchone()[0]
        maintenance = conn.execute("SELECT battery_pct FROM sensor_node WHERE code = 'N-08'").fetchone()[0]
    assert summary.alert_events == [] and summary.rejected == 0
    assert summary.accepted == 11 * 10
    assert before - after > 0                       # batteries drained
    assert maintenance == 41                        # node that sent nothing did not drain


def test_faulty_scenario_rejects_logs_and_goes_silent(committed):
    summary, lines = simulate(committed, "faulty", ticks=16)
    assert summary.rejected > 0 and summary.accepted > 0         # kept running after rejections
    with db.connect(committed) as conn:
        logged = conn.execute("SELECT error_message FROM rejected_reading ORDER BY id").fetchall()
        silent_last = conn.execute("""
            SELECT max(r.recorded_at) < (SELECT max(recorded_at) FROM sensor_reading)
            FROM sensor_reading r JOIN sensor_node n ON n.id = r.node_id WHERE n.code = %s""",
            (summary.silent_node,)).fetchone()[0]
    messages = [m[0] for m in logged]
    assert len(messages) == summary.rejected
    assert any("N-08: node is in maintenance" in m for m in messages)
    assert any("min in the future" in m for m in messages)
    assert any("is outside" in m for m in messages)                 # a range CHECK, phrased for humans
    assert silent_last                                               # the silent node stopped early
    assert any("goes silent" in line for line in lines)


def test_demo_flag_sets_and_restores_config(committed, monkeypatch):
    seen = []

    import simulator.simulate as sim
    real_insert = sim.insert_reading

    def spy(conn, *args, **kwargs):
        seen.append(conn.execute(
            "SELECT silent_threshold_minutes, risk_window_minutes FROM system_config").fetchone())
        return real_insert(conn, *args, **kwargs)

    monkeypatch.setattr(sim, "insert_reading", spy)
    simulate(committed, "normal", ticks=1, demo=True)
    with db.connect(committed) as conn:
        after = conn.execute("SELECT silent_threshold_minutes, risk_window_minutes FROM system_config").fetchone()
    assert set(seen) == {(1, 5)}
    assert after == (10, 30)


def test_demo_flag_restores_config_on_ctrl_c(committed, monkeypatch):
    import simulator.simulate as sim
    calls = {"n": 0}
    real_insert = sim.insert_reading

    def interrupt_on_third(conn, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 3:
            raise KeyboardInterrupt
        return real_insert(conn, *args, **kwargs)

    monkeypatch.setattr(sim, "insert_reading", interrupt_on_third)
    with pytest.raises(KeyboardInterrupt):
        simulate(committed, "normal", ticks=5, demo=True)
    with db.connect(committed) as conn:
        assert conn.execute(
            "SELECT silent_threshold_minutes, risk_window_minutes FROM system_config").fetchone() == (10, 30)


def test_cli_runs_as_a_script(committed):
    """The command-line entry point works (argument parsing, env, exit code)."""
    proc = subprocess.run(
        [sys.executable, "simulator/simulate.py", "--scenario", "fire", "--ticks", "10", "--interval", "0",
         "--seed", "3", "--db", committed],
        cwd=ROOT, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    assert "ALERT #1 OPENED WATCH" in proc.stdout
    assert "ESCALATED WARNING -> CRITICAL" in proc.stdout
