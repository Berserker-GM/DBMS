"""Sensor network simulator.

Sends readings for the seeded nodes through the same path a real gateway would:
one INSERT per reading. The database validates, scores and raises alerts; this
script only generates values and prints what happened.

    python simulator/simulate.py --scenario normal  --duration 60 --interval 2
    python simulator/simulate.py --scenario fire    --zone "Pine Ridge" --seed 7 --demo
    python simulator/simulate.py --scenario faulty  --duration 120 --demo

Scenarios
    normal    safe values with noise and day/night drift (simulated clock from --start-hour,
              default 14:00, advancing 10 min per tick; printed as "sim HH:MM")
    heatwave  hot and dry everywhere (or in --zone): Watch alerts
    fire      one zone (--zone, default Pine Ridge) ramps Watch -> Warning -> Critical as
              escalations of ONE alert; the other zones stay normal
    faulty    normal values plus invalid ones (rejected and logged, never fatal), a node in
              maintenance that keeps trying, one future-dated reading, and one node that
              goes silent after its first reading (flagged ~1 min later with --demo)

--demo shortens system_config (silent threshold 1 min, risk window 5 min) for the run
and restores the previous values on exit, including Ctrl+C.
"""

from __future__ import annotations

import argparse
import random
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from simulator import scenarios  # noqa: E402
from wildfire import db  # noqa: E402
from wildfire.ingest import IngestResult, insert_reading  # noqa: E402

SCENARIOS = ("normal", "heatwave", "fire", "faulty")
DEMO_SETTINGS = {"silent_threshold_minutes": 1, "risk_window_minutes": 5}
DEFAULT_SETTINGS = {"silent_threshold_minutes": 10, "risk_window_minutes": 30}
DEFAULT_FIRE_ZONE = "Pine Ridge"
SIM_MINUTES_PER_TICK = 10


@dataclass
class Node:
    id: int
    code: str
    status: str
    zone_id: int
    zone_name: str
    offset: float = 0.0          # small per-node bias so nodes are not identical
    last_at: datetime | None = None


@dataclass
class AlertEvent:
    tick: int
    node: str
    zone: str
    alert_id: int
    event: str                   # 'opened' | 'escalated'
    from_severity: str | None
    to_severity: str


@dataclass
class Summary:
    scenario: str
    ticks: int = 0
    accepted: int = 0
    rejected: int = 0
    alert_events: list[AlertEvent] = field(default_factory=list)
    rejections: list[str] = field(default_factory=list)
    silent_node: str | None = None


@dataclass
class SimConfig:
    scenario: str = "normal"
    interval: float = 2.0
    duration: float = 60.0
    ticks: int | None = None
    zone: str | None = None
    seed: int | None = None
    demo: bool = False
    start_hour: float = 14.0
    dbname: str | None = None
    out: Callable[[str], None] = print


# ------------------------------------------------------------------ helpers
def load_nodes(conn) -> list[Node]:
    rows = conn.execute("""
        SELECT n.id, n.code, n.status, z.id, z.name
        FROM sensor_node n JOIN forest_zone z ON z.id = n.zone_id
        ORDER BY n.code
    """).fetchall()
    return [Node(*row) for row in rows]


def resolve_zone(conn, zone: str) -> tuple[int, str]:
    row = conn.execute(
        "SELECT id, name FROM forest_zone WHERE name ILIKE %s OR id::text = %s",
        (zone, zone),
    ).fetchone()
    if row is None:
        names = ", ".join(r[0] for r in conn.execute("SELECT name FROM forest_zone ORDER BY id"))
        raise SystemExit(f"Unknown zone '{zone}'. Zones: {names}")
    return row


@contextmanager
def demo_settings(dbname: str | None, out: Callable[[str], None]):
    """Shorten silent/risk thresholds for a live demo, then always put them back."""
    with db.connect(dbname, app="wildfire-simulator", autocommit=True) as conn:
        old = dict(zip(DEMO_SETTINGS, conn.execute(
            "SELECT silent_threshold_minutes, risk_window_minutes FROM system_config").fetchone()))
        if old == DEMO_SETTINGS:
            # A previous demo was killed before it could restore: fall back to the defaults.
            out("! system_config already holds demo values (earlier run was killed?); "
                "will restore the defaults 10 / 30 min")
            old = dict(DEFAULT_SETTINGS)
        conn.execute("UPDATE system_config SET silent_threshold_minutes = %s, risk_window_minutes = %s",
                     (DEMO_SETTINGS["silent_threshold_minutes"], DEMO_SETTINGS["risk_window_minutes"]))
    out(f"demo mode: silent threshold 1 min, risk window 5 min "
        f"(was {old['silent_threshold_minutes']} / {old['risk_window_minutes']} min)")
    try:
        yield
    finally:
        # A fresh connection: the main one may be mid-statement after Ctrl+C.
        with db.connect(dbname, app="wildfire-simulator", autocommit=True) as conn:
            conn.execute("UPDATE system_config SET silent_threshold_minutes = %s, risk_window_minutes = %s",
                         (old["silent_threshold_minutes"], old["risk_window_minutes"]))
        out(f"demo mode off: restored silent threshold {old['silent_threshold_minutes']} min, "
            f"risk window {old['risk_window_minutes']} min")


def next_timestamp(node: Node) -> datetime:
    """Wall-clock time, nudged forward if needed so (node, recorded_at) stays unique."""
    now = datetime.now(timezone.utc)
    if node.last_at is not None and now <= node.last_at:
        now = node.last_at + timedelta(milliseconds=1)
    node.last_at = now
    return now


def sim_clock(sim_hour: float) -> str:
    minutes = round(sim_hour * 60) % (24 * 60)
    return f"sim {minutes // 60:02d}:{minutes % 60:02d}"


def format_line(tick: int, node: Node, values: tuple, result: IngestResult,
                battery: float | None, note: str = "", alert_text: str = "", sim_hour: float = 0.0) -> str:
    t, h, w, s = values
    stamp = sim_clock(sim_hour)
    head = f"[{tick:>3}] {stamp}  {node.code} {node.zone_name:<18}"
    body = f"T {float(t):5.1f} C  H {float(h):5.1f} %  W {float(w):5.1f} km/h  S {float(s):6.1f} ppm"
    if not result.ok:
        return f"{head} {body}  REJECTED: {result.error}"
    bat = f"  bat {battery:5.1f}%" if battery is not None else ""
    extra = f"  {note}" if note else ""
    return f"{head} {body}{bat}{extra}{alert_text}"


# --------------------------------------------------------------------- run
def run(cfg: SimConfig) -> Summary:
    if cfg.scenario not in SCENARIOS:
        raise ValueError(f"unknown scenario {cfg.scenario}")
    if cfg.ticks is None and cfg.interval <= 0:
        raise ValueError("--interval must be > 0 unless --ticks is given")
    ticks = cfg.ticks if cfg.ticks is not None else max(1, round(cfg.duration / cfg.interval))
    out = cfg.out
    rng = random.Random(cfg.seed)
    summary = Summary(scenario=cfg.scenario)

    with db.connect(cfg.dbname, app="wildfire-simulator", autocommit=True) as conn:
        nodes = load_nodes(conn)
        for node in nodes:
            node.offset = round(rng.uniform(-1.5, 1.5), 2)

        fire_zone_id = None
        if cfg.scenario == "fire":
            fire_zone_id, fire_zone_name = resolve_zone(conn, cfg.zone or DEFAULT_FIRE_ZONE)
            scope = nodes                                  # fire zone burns, the rest stay normal
            out(f"fire scenario in {fire_zone_name}; other zones normal")
        elif cfg.zone:
            zone_id, zone_name = resolve_zone(conn, cfg.zone)
            scope = [n for n in nodes if n.zone_id == zone_id]
            out(f"{cfg.scenario} scenario limited to {zone_name}")
        else:
            scope = nodes

        senders = [n for n in scope if n.status == "active"]
        downtime = [n for n in scope if n.status != "active"]
        silent_node, silent_from = None, None
        if cfg.scenario == "faulty":
            silent_node = rng.choice(senders[1:])     # senders[0] sends the future-dated reading
            silent_from = 1        # after its first reading: silent ~1 min in with --demo
            summary.silent_node = silent_node.code

        out(f"{len(senders)} reporting nodes, {ticks} ticks every {cfg.interval}s, seed {cfg.seed}, "
            f"simulated day starts {sim_clock(cfg.start_hour)[4:]} (+{SIM_MINUTES_PER_TICK} min per tick)")
        context = demo_settings(cfg.dbname, out) if cfg.demo else _null_context()
        with context:
            sim_hour = cfg.start_hour % 24
            start = time.monotonic()
            for tick in range(ticks):
                summary.ticks = tick + 1
                progress = tick / max(1, ticks - 1)
                drains: list[tuple[int, float]] = []

                attempts: list[tuple[Node, scenarios.Values, str, datetime | None]] = []
                for node in senders:
                    if node is silent_node and tick >= silent_from:
                        if tick == silent_from:
                            out(f"[{tick:>3}] {node.code} {node.zone_name}: goes silent (simulated fault)")
                        continue
                    note = ""
                    if cfg.scenario == "fire" and node.zone_id == fire_zone_id:
                        values, note = scenarios.fire(rng, progress)
                        note = f"[{note}]"
                    elif cfg.scenario == "heatwave":
                        values = scenarios.heatwave(rng, sim_hour, node.offset)
                    else:
                        values = scenarios.normal(rng, sim_hour, node.offset)
                    when = None
                    if cfg.scenario == "faulty":
                        corrupt = rng.random() < 0.12          # drawn every time: keeps --seed stable
                        if tick == ticks // 2 and node is senders[0]:
                            when = datetime.now(timezone.utc) + timedelta(minutes=12)
                            note = "[clock 12 min fast]"
                        elif corrupt:
                            field_name, bad = rng.choice(scenarios.FAULTS)
                            setattr(values, field_name, bad)
                            note = "[corrupt value]"
                    attempts.append((node, values, note, when))

                # Faulty: a node in maintenance keeps trying every 4th tick.
                if cfg.scenario == "faulty" and tick % 4 == 0:
                    for node in downtime:
                        attempts.append((node, scenarios.normal(rng, sim_hour, node.offset), "", None))

                for node, values, note, when in attempts:
                    recorded_at = when or next_timestamp(node)
                    result = insert_reading(conn, node.id, recorded_at, *values.as_tuple(),
                                            node_label=node.code, source="simulator")
                    battery = None
                    alert_text = ""
                    if result.ok:
                        summary.accepted += 1
                        drain = round(rng.uniform(0.02, 0.08), 2)
                        drains.append((node.id, drain))
                        battery = conn.execute(
                            "SELECT battery_pct FROM sensor_node WHERE id = %s", (node.id,)).fetchone()[0]
                        battery = float(battery) - drain
                        if result.alert_event in ("opened", "escalated"):
                            before = result.previous_severity
                            summary.alert_events.append(AlertEvent(
                                tick, node.code, node.zone_name, result.alert_id, result.alert_event,
                                before, result.alert_severity))
                            if result.alert_event == "opened":
                                alert_text = f"  >> ALERT #{result.alert_id} OPENED {result.alert_severity.upper()}"
                            else:
                                alert_text = (f"  >> ALERT #{result.alert_id} ESCALATED "
                                              f"{(before or '?').upper()} -> {result.alert_severity.upper()}")
                        elif result.alert_event == "updated":
                            alert_text = f"  (alert #{result.alert_id} still {result.alert_severity})"
                    else:
                        summary.rejected += 1
                        summary.rejections.append(result.error)
                    out(format_line(tick, node, values.as_tuple(), result, battery, note, alert_text, sim_hour))

                # Battery drains a little with every reading sent.
                if drains:
                    conn.execute(
                        """UPDATE sensor_node n SET battery_pct = GREATEST(0, n.battery_pct - d.drain)
                           FROM unnest(%s::int[], %s::numeric[]) AS d(id, drain) WHERE n.id = d.id""",
                        ([d[0] for d in drains], [d[1] for d in drains]),
                    )

                sim_hour = (sim_hour + SIM_MINUTES_PER_TICK / 60) % 24
                if cfg.interval > 0 and tick < ticks - 1:
                    time.sleep(max(0.0, start + (tick + 1) * cfg.interval - time.monotonic()))

            print_end_state(conn, summary, out)
    return summary


@contextmanager
def _null_context():
    yield


def print_end_state(conn, summary: Summary, out) -> None:
    out("")
    out(f"== {summary.scenario}: {summary.accepted} readings accepted, {summary.rejected} rejected, "
        f"{len(summary.alert_events)} alert events")
    for e in summary.alert_events:
        change = f"{e.from_severity} -> {e.to_severity}" if e.event == "escalated" else e.to_severity
        out(f"   alert #{e.alert_id} {e.zone}: {e.event} {change} (tick {e.tick}, {e.node})")
    out("== zone risk (v_zone_risk)")
    for name, score, band, count in conn.execute(
            "SELECT zone_name, risk_score, risk_band, reading_count FROM v_zone_risk ORDER BY zone_id"):
        out(f"   {name:<18} {str(score):>6}  {band:<8} ({count} readings in window)")
    silent = [r[0] for r in conn.execute(
        "SELECT node_code FROM v_latest_telemetry WHERE is_silent ORDER BY node_code")]
    out(f"== silent nodes (v_latest_telemetry): {', '.join(silent) if silent else 'none'}")


# ---------------------------------------------------------------------- CLI
def parse_args(argv: list[str] | None = None) -> SimConfig:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--scenario", choices=SCENARIOS, default="normal")
    p.add_argument("--interval", type=float, default=2.0, help="seconds between ticks (default 2)")
    p.add_argument("--duration", type=float, default=60.0, help="seconds to run (default 60)")
    p.add_argument("--ticks", type=int, help="number of ticks; overrides --duration")
    p.add_argument("--zone", help="zone name or id (fire: the burning zone; others: limit to this zone)")
    p.add_argument("--seed", type=int, help="random seed for reproducible values")
    p.add_argument("--demo", action="store_true", help="short silent/risk thresholds during the run")
    p.add_argument("--start-hour", type=float, default=14.0,
                   help="hour (0-24) where the simulated day/night cycle starts (default 14)")
    p.add_argument("--db", dest="dbname", help="database name (default WILDFIRE_DB)")
    a = p.parse_args(argv)
    return SimConfig(scenario=a.scenario, interval=a.interval, duration=a.duration, ticks=a.ticks,
                     zone=a.zone, seed=a.seed, demo=a.demo, start_hour=a.start_hour, dbname=a.dbname)


def main(argv: list[str] | None = None) -> int:
    db.load_env()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    cfg = parse_args(argv)
    try:
        run(cfg)
    except KeyboardInterrupt:
        print("\ninterrupted")
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
