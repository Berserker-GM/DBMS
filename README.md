# Wildfire Early-Warning and IoT Sensor Network Database

A college DBMS project. Simulated sensor nodes in forest zones report temperature,
humidity, wind speed and smoke. PostgreSQL 18 stores the readings, scores each
zone's fire risk and raises alerts automatically when several danger signs appear
together. **Most of the logic lives in the database** (constraints, triggers,
views); the Python code only feeds data in and shows it.

> Status: **complete**: schema, views, triggers, simulator, API and a **live** dashboard (every database
> change is pushed to the page through PostgreSQL `LISTEN/NOTIFY`), with 170 tests.
> New here? Read [docs/HOW_IT_WORKS.md](docs/HOW_IT_WORKS.md) for the full walkthrough.
> Jump to the [5-minute demo script](#5-minute-demo-script).

![Dashboard during the fire scenario](docs/dashboard-fire.jpg)

## Requirements

- Windows 10/11 with PowerShell
- PostgreSQL 18 programs installed (the EDB installer puts them in `C:\Program Files\PostgreSQL\18\bin`)
- Python 3.11+

Docker is **not** required. `docker-compose.yml` is an optional alternative (untested; see [Optional: Docker (UNTESTED)](#optional-docker-untested)).

## Setup

The project runs its **own PostgreSQL 18 server** in `.pgdata\` on port **5433**. It uses the
installed PostgreSQL programs but needs no admin rights, no Windows service and no superuser
password from the installer. `pg-init` generates a random password and writes it to `.env`.

```powershell
.\run.ps1 setup          # creates .venv, installs requirements, copies .env.example to .env
.\run.ps1 pg-init        # one-time: creates the project server in .pgdata (port 5433, localhost only)
.\run.ps1 pg-start       # start it (after every reboot); pg-stop / pg-status also exist
.\run.ps1 check-db       # prints the PostgreSQL version and port if the connection works
.\run.ps1 psql           # opens psql on the 'wildfire' database (password read from .env, never shown)
.\run.ps1 db-reset       # builds the 'wildfire' database: migrations + seed
.\run.ps1 test           # runs pytest against 'wildfire_test' (rebuilt every run)
```

To use a different server instead (e.g. the installed service on port 5432), skip `pg-init`/`pg-start`
and set `PGHOST`, `PGPORT`, `PGUSER` and `PGPASSWORD` in `.env`. The server log is in `pg.log`.
If the PostgreSQL programs live elsewhere, set `PG_BIN` to their `bin` folder.

`db/manage.py` applies the SQL files with psycopg, so `psql` does not need to be on the PATH.
`.\run.ps1 db-reset --no-seed` builds the schema and reference data without the sample network.

## Project layout

```
db/migrations/   001_schema.sql (tables, types, constraints, rule/config rows)
                 002_views.sql  (views, risk-score functions, report queries)
                 003_triggers.sql (reading validation, alert rules engine, alert lifecycle)
db/reports/      report_queries.sql (example report calls for psql)
wildfire/        shared Python: db.py (connection settings), ingest.py (insert + log rejections)
simulator/       simulate.py (CLI), scenarios.py (value generators)
api/             main.py (FastAPI), __main__.py (python -m api), templates/, static/ (dashboard)
db/migrations/   004_api_views.sql (read models for the API: zone status, alerts, attention, rejections)
db/migrations/   005_change_feed.sql (change_log audit table, log_change() triggers, NOTIFY, v_change_feed)
docs/            HOW_IT_WORKS.md (full project guide), dashboard screenshots
db/seed/         001_seed.sql (4 zones, 5 stations, 12 nodes)
db/manage.py     create/reset a database and apply migrations + seed
.pgdata/         project-local PostgreSQL 18 server (git-ignored, created by pg-init)
tests/           pytest, run against a real PostgreSQL test database
run.ps1          task runner (Windows replacement for a Makefile)
```

## ER diagram

```mermaid
erDiagram
    forest_zone ||--|{ weather_station : "is served by"
    forest_zone ||--|{ sensor_node : contains
    weather_station ||--o{ sensor_node : "relays (same zone, composite FK)"
    sensor_node ||--o{ sensor_reading : reports
    forest_zone ||--o{ alert_log : "has alerts"
    sensor_reading ||--o{ alert_log : "triggers / latest reading"
    sensor_node |o--o{ rejected_reading : "attempted"

    forest_zone {
        int id PK
        text name UK
        text vegetation_type "CHECK in fixed list"
        numeric risk_multiplier "0.5 to 2.0"
        numeric area_km2 "> 0"
    }
    weather_station {
        int id PK
        int zone_id FK
        text name UK
        numeric latitude "-90 to 90"
        numeric longitude "-180 to 180"
        timestamptz installed_at
    }
    sensor_node {
        int id PK
        text code UK "N-01 ..."
        int zone_id FK
        int station_id FK "(station_id, zone_id) -> weather_station"
        numeric latitude
        numeric longitude
        numeric battery_pct "0 to 100"
        text status "active | maintenance | offline"
        timestamptz installed_at
    }
    sensor_reading {
        bigint id PK
        int node_id FK
        timestamptz recorded_at "UNIQUE with node_id"
        numeric temperature_c "-30 to 70"
        numeric humidity_pct "0 to 100"
        numeric wind_kmh "0 to 200"
        numeric smoke_ppm "0 to 5000"
    }
    alert_log {
        int id PK
        int zone_id FK "one unresolved per zone"
        bigint trigger_reading_id FK
        alert_severity severity "watch < warning < critical"
        text reason
        alert_status status "open | acknowledged | resolved"
        timestamptz opened_at
        timestamptz escalated_at
        timestamptz acknowledged_at
        text acknowledged_by
        timestamptz resolved_at
        bigint last_reading_id FK
    }
    alert_rule {
        alert_severity severity PK
        numeric min_temp_c "NULL = not checked"
        numeric max_humidity_pct
        numeric min_wind_kmh
        numeric min_smoke_ppm
        boolean is_enabled
        text description
    }
    system_config {
        boolean id PK "always TRUE: single row"
        int silent_threshold_minutes "10"
        int risk_window_minutes "30"
        int max_future_skew_minutes "5"
    }
    rejected_reading {
        bigint id PK
        int node_id FK "nullable"
        timestamptz recorded_at
        numeric temperature_c "unchecked: holds the bad value"
        numeric humidity_pct
        numeric wind_kmh
        numeric smoke_ppm
        text error_message
        text source "simulator | api"
        timestamptz rejected_at
    }
```

`alert_rule` and `system_config` are standalone configuration tables. The trigger and
views read them, so thresholds can change with an `UPDATE` instead of a code edit.

## Views

All three read their thresholds from `system_config`, so changing them takes one `UPDATE`:

```sql
UPDATE system_config SET silent_threshold_minutes = 15, risk_window_minutes = 60;
```

| View | One row per | Key columns |
|---|---|---|
| `v_latest_telemetry` | node, **including nodes that never reported** (LEFT JOIN) | newest reading, battery, `is_silent`, `health` |
| `v_zone_risk` | zone, **including zones with no recent data** | window averages, `reading_count`, `active_node_count`, `risk_score`, `risk_band` |
| `v_active_alerts` | open or acknowledged alert | zone, severity, reason, `open_minutes`, coordinates of the triggering node |

- **Silent vs. planned downtime.** `is_silent` is true only for an *active* node with no reading in the
  last `silent_threshold_minutes` (default 10), or one that has never reported. Nodes in `maintenance`
  or `offline` are never silent. `health` is one of `reporting`, `silent`, `never reported`,
  `maintenance` or `offline`, so the dashboard can tell a fault from planned downtime.
- **Newest reading per node** uses `DISTINCT ON (node_id) … ORDER BY node_id, recorded_at DESC`.
  That ordering matches the `(node_id, recorded_at DESC)` index, so the plan is
  `Unique → Index Scan using uq_sensor_reading_node_time`, with no sort step.
- **Missing data never looks safe.** A zone with no readings in the risk window has
  `risk_score = NULL` and `risk_band = 'no data'`, not `0` / `low`.

## Risk score

Defined once, in the SQL function `fire_risk_score()` (002_views.sql); `v_zone_risk` applies it to the
averages over the last `risk_window_minutes` (default 30). Each input becomes a 0–1 danger factor,
clamped so values beyond the floor or ceiling can never go below 0 or above 1:

| Factor | Formula | 0 at | 1 at | Weight |
|---|---|---|---|---|
| temperature | (t − 10) / 35 | 10 °C | 45 °C | 0.30 |
| dryness | (60 − humidity) / 60 | 60 % | 0 % | 0.25 |
| wind | wind / 60 | 0 km/h | 60 km/h | 0.15 |
| smoke | smoke / 300 | 0 ppm | 300 ppm | 0.30 |

```
risk_score = min(100, 100 × (0.30·temp + 0.25·dry + 0.15·wind + 0.30·smoke) × risk_multiplier)
```

Bands: **low** < 25 ≤ **moderate** < 50 ≤ **high** < 75 ≤ **extreme**, and **no data** when there are no readings.

**Worked example** (the Watch threshold): 35 °C, 30 % humidity, 10 km/h wind, 10 ppm smoke.

```
temp  = (35 − 10) / 35 = 0.714  × 0.30 = 0.214
dry   = (60 − 30) / 60 = 0.500  × 0.25 = 0.125
wind  =  10 / 60       = 0.167  × 0.15 = 0.025
smoke =  10 / 300      = 0.033  × 0.30 = 0.010
                                   sum = 0.374
Oak Hollow  (×0.80): 29.9  moderate
Cedar Mixed (×1.00): 37.4  moderate
Dry Grass   (×1.25): 46.8  moderate
Pine Ridge  (×1.40): 52.4  high
```

The same zone conditions are more dangerous in resin-rich conifer than in deciduous woodland.
Other tested examples: the minimum Critical reading (35 °C / 30 % / 10 km/h / 250 ppm) scores 61.4
(high) at ×1.00 and 86.0 (extreme) at ×1.40. A typical fire reading (42 °C / 15 % / 25 km/h / 300 ppm)
scores 82.4 (extreme) at ×1.00.

The score is a 30-minute **trend** indicator and the alert rules (Stage 3) react to **single readings**,
so a zone can briefly hold a Critical alert while its average still says "high".

## Report queries

Defined in 002_views.sql. `db/reports/report_queries.sql` has ready-made calls:

| Object | Answers |
|---|---|
| `rpt_alerts_by_zone` | alerts per zone split by severity, plus how many are unresolved (zones with none show zeros) |
| `rpt_node_uptime(from, to, every)` | readings received vs. expected per node; nodes installed mid-period are only expected from installation; maintenance/offline nodes are listed last with uptime NULL (n/a) |
| `rpt_low_battery(threshold = 20)` | nodes below the battery threshold, lowest first |

```powershell
& "C:\Program Files\PostgreSQL\18\bin\psql.exe" -h localhost -p 5433 -U postgres -d wildfire -f db/reports/report_queries.sql
```
(psql asks for the password from `.env`.)

## Alerts (triggers)

Everything below happens inside PostgreSQL. No client can skip it.

**Reading validation** (`BEFORE INSERT` on `sensor_reading`). These cases can't be expressed as a CHECK
constraint:

| Case | SQLSTATE | Message (stored in `rejected_reading.error_message`) |
|---|---|---|
| node in maintenance/offline | `WF100` | `N-08: node is in maintenance, readings are only accepted from active nodes` |
| timestamp > 5 min ahead (`system_config.max_future_skew_minutes`) | `WF101` | `N-01: reading time is 12.0 min in the future (limit 5 min), check the node clock` |
| unknown node | `23503` | `Unknown node id 424242: no such sensor node` |

The CHECK constraints from Stage 1 still reject out-of-range values. `wildfire/ingest.py` turns their
violations into the same style of message, for example `N-11: humidity 150.0 % is outside 0 to 100 %`.
After the failed insert rolls back, the client writes the attempt to `rejected_reading` in its own transaction.

**Rules engine** (`AFTER INSERT` on `sensor_reading`):

1. `matching_alert_rule()` returns the highest-severity enabled rule in `alert_rule` whose non-NULL
   thresholds all hold. If nothing matches, the trigger stops.
2. The trigger locks the zone row (`SELECT … FOR NO KEY UPDATE`), so readings for the same zone are
   handled one at a time. Readings for other zones aren't blocked.
3. What it does next depends on the zone's unresolved alert:
   - **No unresolved alert:** it opens one. `ON CONFLICT … DO NOTHING` on the partial unique index is a backstop.
   - **Higher severity than the current alert:** it escalates the **same** alert, updating severity, reason
     and `escalated_at`. If the alert was acknowledged, it goes back to `open`, its acknowledgement is cleared,
     and the reason says it was acknowledged by that person and needs re-acknowledging.
   - **Same or lower severity:** it only updates `last_reading_id`. Alerts are never downgraded.
4. The trigger reports what it did in the transaction-local setting `wildfire.alert_event`
   (`escalated|1|critical|warning`). That's how the simulator can print `ESCALATED WARNING -> CRITICAL`.

**Lifecycle** (`BEFORE UPDATE` on `alert_log`):

```
open ──► acknowledged ──► resolved
  │            │
  └────────────┴─────────► resolved        acknowledged ──► open   only when the alert escalates
```

- Acknowledging needs a name. `acknowledged_at`, `resolved_at` and `escalated_at` are set by the
  trigger; values supplied by hand are ignored.
- A resolved alert is final: any update fails with `WF410`, and new danger opens a new alert.
- Illegal transitions fail with `WF409`, which the API will map to HTTP 409. Severity can't be lowered,
  and zone, triggering reading and `opened_at` can't be changed (`WF410`).
- `acknowledge_alert(id, name)` and `resolve_alert(id)` are thin wrappers for the API.

**Concurrency.** Alert timestamps use `clock_timestamp()`, not `now()`. `now()` is the *transaction start*,
so a session that waited on the zone lock would stamp its escalation *before* the alert it escalates.
`tests/test_concurrency.py` caught exactly that.

## Simulator

```powershell
.\.venv\Scripts\python.exe simulator\simulate.py --scenario normal   --duration 60 --interval 2
.\.venv\Scripts\python.exe simulator\simulate.py --scenario heatwave --duration 30 --interval 2
.\.venv\Scripts\python.exe simulator\simulate.py --scenario fire     --zone "Pine Ridge" --duration 60 --interval 2 --seed 7 --demo
.\.venv\Scripts\python.exe simulator\simulate.py --scenario faulty   --duration 90 --interval 5 --seed 4 --demo
```

| Option | Meaning |
|---|---|
| `--scenario` | `normal`, `heatwave`, `fire` or `faulty` (below) |
| `--interval` / `--duration` | seconds between ticks / seconds to run; each tick sends one reading per node |
| `--ticks` | number of ticks instead of a duration (with `--interval 0` it runs as fast as possible) |
| `--zone` | `fire`: the zone that burns (default Pine Ridge). Other scenarios: only simulate this zone |
| `--seed` | makes the generated values reproducible |
| `--start-hour` | where the simulated day/night cycle starts (default 14 = 14:00). Same `--seed` + `--start-hour` from the same database state gives byte-identical output |
| `--demo` | sets `system_config` to a 1-minute silent threshold and 5-minute risk window for the run, and restores the previous values on exit, including Ctrl+C |
| `--db` | database name (default `WILDFIRE_DB`) |

The scenarios:
- **normal**: safe values with noise. The day/night drift runs on a simulated clock that starts at `--start-hour` and moves 10 minutes per tick (each line shows it as `sim HH:MM`), so you can see it in a short run.
- **heatwave**: hot and dry, but calm and smoke-free, so every zone in scope reaches Watch and nothing higher.
- **fire**: the zone moves through four phases: smouldering, heating (Watch), smoke (Warning), fire front (Critical).
  That produces **one** alert escalated twice. The other zones stay normal.
- **faulty**: about 12 % of readings get an impossible value (humidity 150, 85 °C, wind −4, smoke 6200).
  The maintenance node N-08 keeps trying, one node's clock jumps 12 minutes ahead, and one node goes silent
  after its first reading, so with `--demo` it's flagged about a minute into the run. Every rejection is printed and logged, and the run carries on.

Every reading drains a little of its node's `battery_pct`. Each reading prints one line, for example:

```
[  5] sim 14:50  N-01 Pine Ridge   T  38.0 C  H  20.6 %  W  25.4 km/h  S  214.0 ppm  bat  95.7%  [smoke]  >> ALERT #1 ESCALATED WATCH -> WARNING
[  6] sim 15:00  N-11 Cedar Mixed  T  19.4 C  H 150.0 %  W   5.0 km/h  S    4.1 ppm  REJECTED: N-11: humidity 150.0 % is outside 0 to 100 %
```

If a `--demo` run is killed outright (not with Ctrl+C), the next `--demo` run spots the leftover
1 / 5 minute values and restores the defaults 10 / 30 when it finishes.

## API

`.\run.ps1 api` serves the API and the dashboard on **http://127.0.0.1:8000** only, not on other
network interfaces. It reads the database settings from `.env`. Interactive docs are at `/docs`.

| Method and path | Reads / calls | Notes |
|---|---|---|
| `GET /zones/risk` | `v_zone_status` | risk score and band, plus the zone's unresolved alert |
| `GET /nodes/latest` | `v_latest_telemetry` | every node's newest reading |
| `GET /nodes/attention` | `v_node_attention` | silent nodes and maintenance/offline nodes |
| `GET /alerts?status=` | `v_active_alerts` / `v_alerts` | `active` (default), `open`, `acknowledged`, `resolved`, `all` |
| `GET /zones/{id}/readings?minutes=30` | `v_reading_detail` | 404 for an unknown zone |
| `GET /rejections?minutes=60` | `v_rejected_reading` | count plus the newest messages |
| `POST /alerts/{id}/acknowledge` `{"name": "…"}` | `acknowledge_alert()` | blank name → 422; already acknowledged or resolved → **409** |
| `POST /alerts/{id}/resolve` | `resolve_alert()` | resolved alerts are final → **409**; unknown alert → 404 |
| `POST /readings` | `INSERT` via `wildfire/ingest.py` | 201 with the alert event, or **422** with the plain-language reason (also logged) |
| `GET /changes?limit=25` | `v_change_feed` | newest rows of the `change_log` audit trail |
| `GET /events` | `LISTEN wildfire_changes` | **live stream** (Server-Sent Events): one event per committed change |
| `GET /health` | `SHOW server_version` | also the database name, host and port (shown on the dashboard) |

The 409 body is the database's own message, for example
`{"detail": "Alert 1 is resolved and final; new danger opens a new alert"}`.

If PostgreSQL is down, every endpoint returns **503** with
`Database unavailable at localhost:5433. Start it with .\run.ps1 pg-start (then reload this page).`
The dashboard shows the same message in a red banner instead of a stack trace.

A test (`test_api_reads_only_from_views`) checks that every `FROM`/`JOIN` in `api/main.py` targets a `v_*` view.

```powershell
Invoke-RestMethod -Method Post http://127.0.0.1:8000/readings -ContentType application/json -Body '{"node_code":"N-04","temperature_c":41,"humidity_pct":18,"wind_kmh":22,"smoke_ppm":320}'
```

## Dashboard

http://127.0.0.1:8000/ updates **immediately** when anything in the database changes (see
[Live updates](#live-updates-backend--frontend)) and also polls every 5 seconds. Under the header, a
flow bar shows the path a change takes: **PostgreSQL → trigger `log_change()` → FastAPI `/events` → this page**.
Each step lights up as a change passes through it. Every panel shows the endpoint and view it reads,
e.g. `GET /zones/risk ← v_zone_status`.

The panels:

1. **Zone risk**: the score and its colour band (the 30-minute *trend*) next to the zone's open alert
   severity (the *instant* signal). A ✓ marks an acknowledged alert.
2. **Active alerts**: severity, reason, how long it has been open, and the triggering node and its
   coordinates. Type your name once in "Acknowledge as" (it's remembered), then use **Acknowledge** / **Resolve**.
   Errors such as a 409 appear in a banner.
3. **Silent and maintenance nodes**: a silent node is a fault (red); maintenance/offline is planned downtime (grey).
4. **Rejected readings, last hour**: the count plus the plain-language messages from `rejected_reading`.
5. **Live database changes**: every INSERT / UPDATE / DELETE with the old → new values and who made it
   (`psql`, `wildfire-simulator`, `wildfire-api`).

A panel only redraws when its data has changed, so its buttons aren't replaced while you're clicking them.

![All four panels: a critical alert, a silent node, planned maintenance and rejected readings](docs/dashboard-all-panels.jpg)

## Live updates (backend → frontend)

```
 any client            PostgreSQL 18                                  FastAPI               browser
 (psql, simulator,  ─► table row changes ─► AFTER trigger log_change() ─► LISTEN       ─► EventSource("/events")
  dashboard button)                          • INSERT INTO change_log     wildfire_       • adds the row to "Live database changes"
                                             • pg_notify('wildfire_       changes         • lights up the affected panels
                                               changes', JSON)  ──commit──► GET /events     • re-reads the views at once
```

- `005_change_feed.sql` puts one trigger on each of the 8 project tables. It records the change in
  `change_log` (an audit trail you can query) and sends `NOTIFY wildfire_changes` with a small JSON payload.
- `NOTIFY` is **transactional**: PostgreSQL delivers it only when the transaction commits. A rejected
  reading or a rolled-back `BEGIN … ROLLBACK` never reaches the page.
- `GET /events` keeps one `LISTEN` connection per open dashboard tab and forwards each notification as a
  Server-Sent Event. The page then re-reads the views. The data still comes only from views; the event only
  says *when* to read.
- The header shows **● LIVE** while the stream is connected. If the API restarts it shows
  "reconnecting… (polling)" and reconnects by itself. Polling every 5 s continues either way, because some
  states change with time and not with data (a node *becomes* silent when 10 minutes pass).

### Try it: change the database by hand and watch the page

Keep the dashboard open, then in a second PowerShell window:

```powershell
.\run.ps1 psql -c "UPDATE sensor_node SET status = 'maintenance' WHERE code = 'N-03'"
.\run.ps1 psql -c "UPDATE sensor_node SET status = 'active' WHERE code = 'N-03'"
.\run.ps1 psql -c "INSERT INTO sensor_reading (node_id, recorded_at, temperature_c, humidity_pct, wind_kmh, smoke_ppm) SELECT id, now(), 41, 18, 22, 320 FROM sensor_node WHERE code = 'N-01'"
.\run.ps1 psql -c "SELECT acknowledge_alert(1, 'Ranger Asha')"
.\run.ps1 psql -c "SELECT * FROM v_change_feed ORDER BY change_id DESC LIMIT 5"
```

Each command shows up on the dashboard within about a second, labelled `psql`. The third one opens a
**critical** alert, because the trigger engine runs no matter who inserts the row.

![Live dashboard: a change from psql passed through the flow bar and lit up the affected panels](docs/dashboard-live.jpg)

## 5-minute demo script

From a freshly rebooted PC, with setup already done once (`setup` and `pg-init`). Use **two** PowerShell
windows in the project folder: window A runs the API, window B everything else.

| # | Window | Command / action | Takes | What to point out |
|---|---|---|---|---|
| 1 | B | `.\run.ps1 pg-start` | ~3 s | the project's own PostgreSQL 18 on port 5433 |
| 2 | B | `.\run.ps1 db-reset` | ~3 s | migrations 001–004 and the seed are applied |
| 3 | A | `.\run.ps1 api` | ~2 s | listens on 127.0.0.1:8000 only; leave it running |
| 4 | browser | open http://127.0.0.1:8000/ | ~20 s | every zone shows **no data**, not "low"; N-08 is in maintenance; type your name in "Acknowledge as" |
| 5 | B | `.\run.ps1 sim fire --zone "Pine Ridge" --duration 60 --interval 2 --seed 7 --demo` | 60 s | the terminal prints `ALERT #1 OPENED WATCH` (~10 s), then `ESCALATED WATCH -> WARNING` (~25 s), then `WARNING -> CRITICAL` (~40 s). The dashboard shows **one** alert changing colour, and Pine Ridge's band climbs to EXTREME |
| 6 | browser | click **Acknowledge** on alert #1 | ~20 s | status changes to acknowledged by your name; the zone shows `CRITICAL ✓` |
| 7 | browser | click **Resolve** | ~20 s | the alert leaves the list. Optional: run `Invoke-RestMethod -Method Post http://127.0.0.1:8000/alerts/1/resolve` to show the **409** "resolved and final" |
| 7b | B | `.\run.ps1 psql -c "UPDATE sensor_node SET status = 'maintenance' WHERE code = 'N-03'"` | ~20 s | a change made *outside* the app appears at once: N-03 moves to maintenance, the flow bar lights up, and "Live database changes" shows `status: active -> maintenance` by `psql` |
| 8 | B | `.\run.ps1 sim faulty --duration 120 --interval 5 --seed 4 --demo` | 2 min | the terminal prints `REJECTED: N-11: humidity 150.0 % is outside 0 to 100 %` and similar lines; they appear under "Rejected readings". About 1 min in, one node shows as **SILENT** (demo threshold 1 min) until the run ends |
| 9 | — | Ctrl+C in window A | — | `--demo` has already restored the normal thresholds (10 / 30 min) |

That's about 6 minutes in total. To run it again, start from step 2: `db-reset` gives a clean database.
If the dashboard shows "Database unavailable", step 1 was skipped.

## Optional: Docker (UNTESTED)

> **Untested.** Docker isn't installed on the development machine, so `docker-compose.yml` and the
> `Dockerfile` have never been run. The supported route is the local PostgreSQL 18 setup above.

Nothing depends on Docker. If it's installed:

```powershell
docker compose up --build        # PostgreSQL 18 + API, dashboard on http://127.0.0.1:8000
docker compose exec api python simulator/simulate.py --scenario fire --demo
```

The container database is published on `127.0.0.1:5434`, so it doesn't clash with the local server on 5433.
The schema and seed load the first time the volume is created; `docker compose down -v` starts over.
Stop the local `.\run.ps1 api` first, because both use port 8000.

## Design notes (normalisation and integrity)

- **3NF.** Every non-key column depends only on its table's key. A node's zone is
  stored on the node *and* reachable through its station. The composite foreign key
  `(station_id, zone_id) → weather_station(id, zone_id)` makes the two always agree,
  so the redundancy can't drift out of sync. In return, per-zone queries don't need
  to join through the station.
- **Impossible data is rejected by CHECK constraints:** 150 % humidity, a battery at 101 %,
  smoke above 5000 ppm, an unknown vegetation type, a multiplier outside 0.5 to 2.0, and so on.
- **`sensor_reading`** has one unique index on `(node_id, recorded_at DESC)`. It enforces
  "one reading per node per instant" and also serves "newest reading per node" queries.
- **`alert_log`** has a partial unique index on `zone_id WHERE status IN ('open','acknowledged')`,
  so a zone can never have two unresolved alerts. CHECK constraints keep the
  timestamps consistent with the status: for example, `resolved_at` is set exactly when the alert is resolved.
- **`rejected_reading`** has no range checks on its value columns on purpose,
  because it records the bad values the real table refused.

## Tests

| File | Tests | Covers |
|---|---|---|
| `test_constraints.py` | 58 | impossible values rejected, boundaries accepted, keys and checks |
| `test_views.py` | 33 | silent detection (9 vs. 11 min, never reported, maintenance/offline, config change), newest reading and index use, every risk example, cap at 100, clamp at 0, bands, "no data", the window, `v_active_alerts`, all three reports |
| `test_triggers.py` | 37 | validation messages, each rule at and just below its threshold, highest severity wins, dedup (5 readings → 1 alert), escalation without downgrade, re-opening an acknowledged alert, every lifecycle transition, new alert after resolve |
| `test_concurrency.py` | 2 | a forced interleaving (B waits on A's zone lock, then updates the same alert) and 25 rounds of truly simultaneous inserts: always one alert, never an error |
| `test_api.py` | 18 | every endpoint through FastAPI's TestClient: happy paths, 409 with the database message, blank name → 422, 404s, rejected reading → 422 and logged, database down → 503 message, "reads only from views" |
| `test_change_feed.py` | 10 | reading and the alert it opens logged in order, old → new values and `application_name`, no-op updates ignored, readable keys, rollback leaves no trace, **NOTIFY only on commit**, the SSE generator (ready / change / keep-alive / closes its connection), `/changes`, `/health`, the flow bar on the page |
| `test_simulator.py` | 12 | **end-to-end** through the real simulator: fire = one alert, watch → warning → critical; identical output for the same `--seed` + `--start-hour` (normal, fire, faulty); start hour shifts the day/night cycle; heatwave = Watch only; battery drain; faulty run logs rejections and goes silent; `--demo` restores config, also on Ctrl+C; the CLI as a subprocess |

Tests that must commit (concurrency, simulator) use the `committed` fixture. It truncates readings, alerts
and rejections afterwards and restores batteries, statuses and config.

All other tests run inside a transaction that is rolled back afterwards.

## Limitations

- **Simulated data.** There's no real hardware. The readings come from scenario generators with noise, so they
  show that the database logic works, not how a real forest behaves.
- **Fixed, illustrative rules.** The thresholds in `alert_rule` and the risk weights are demo values, not
  fire science. They are easy to change, but nobody has calibrated them.
- **No detection accuracy.** One node's reading can raise an alert, so a faulty sensor that still reports
  values inside the valid ranges would cause a false alarm. The system doesn't measure precision or recall.
- **Single site, no authentication.** The API is bound to 127.0.0.1 and has no logins. The "acknowledged by"
  name is whatever the user types.
- **Polling, not push.** The dashboard polls every 5 seconds. Fine for a demo, wasteful at scale.

## Future work

- **Confirmation from neighbouring nodes:** escalate only when two or more nodes in the zone, or the nearest
  neighbours by distance, agree within a time window. This cuts false alarms from a single faulty sensor.
- **Map view** of zones and nodes, with alert and silent markers (the coordinates are already stored).
- **SMS / e-mail alerts** to rangers when an alert opens or escalates, for example via `LISTEN/NOTIFY` and a small worker.
- **Real hardware:** LoRa/ESP32 nodes posting to `POST /readings` through a gateway, with authentication.
- Table partitioning by month for `sensor_reading` once the data grows, and retention rules for old readings.
