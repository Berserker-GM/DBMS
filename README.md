# Wildfire Early-Warning and IoT Sensor Network Database

A college DBMS project. Simulated sensor nodes in forest zones report temperature,
humidity, wind speed and smoke. PostgreSQL 18 stores the readings, scores each
zone's fire risk and raises alerts automatically when several danger signs appear
together. **Most of the logic lives in the database** (constraints, triggers,
views); the Python code only feeds data in and shows it.

> Status: **Stage 2 of 4** (schema, seed data, views, risk score, report queries, 91 tests).
> Triggers, simulator, API, dashboard and the demo script arrive in later stages.

## Requirements

- Windows 10/11 with PowerShell
- PostgreSQL 18 programs installed (the EDB installer puts them in `C:\Program Files\PostgreSQL\18\bin`)
- Python 3.11+

Docker is **not** required. An optional `docker-compose.yml` (postgres:18) is added in Stage 4.

## Setup

The project runs its **own PostgreSQL 18 server** in `.pgdata\` on port **5433**. It uses the
installed PostgreSQL programs but needs no admin rights, no Windows service and no superuser
password from the installer. `pg-init` generates a random password and writes it to `.env`.

```powershell
.\run.ps1 setup          # creates .venv, installs requirements, copies .env.example to .env
.\run.ps1 pg-init        # one-time: creates the project server in .pgdata (port 5433, localhost only)
.\run.ps1 pg-start       # start it (after every reboot); pg-stop / pg-status also exist
.\run.ps1 check-db       # prints the PostgreSQL version and port if the connection works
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
                 003_triggers.sql (stage 3)
db/reports/      report_queries.sql (example report calls for psql)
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

`tests/test_views.py` (33 tests) covers silent-node detection (9 vs. 11 minutes, never-reported,
maintenance/offline, config change), newest-reading selection and index use, every risk example above,
the cap at 100, clamping at 0, band boundaries, the "no data" case, the averaging window,
`v_active_alerts` (with alerts inserted directly) and all three reports.

`tests/test_constraints.py` has 58 constraint tests. They cover each impossible
value being rejected, the boundary values being accepted, uniqueness, the
same-zone station rule, the one-unresolved-alert index and the status/timestamp checks.
Each test runs in a transaction that is rolled back afterwards.
