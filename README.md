# Wildfire Early-Warning and IoT Sensor Network Database

A college DBMS project. Simulated sensor nodes in forest zones report temperature,
humidity, wind speed and smoke. PostgreSQL 18 stores the readings, scores each
zone's fire risk and raises alerts automatically when several danger signs appear
together. **Most of the logic lives in the database** (constraints, triggers,
views); the Python code only feeds data in and shows it.

> Status: **Stage 1 of 4** (schema, ER diagram, seed data, constraint tests).
> Views, triggers, simulator, API, dashboard and the demo script arrive in later stages.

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
                 002_views.sql, 003_triggers.sql (stages 2 and 3)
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

Stage 1 has 58 constraint tests in `tests/test_constraints.py`. They cover each impossible
value being rejected, the boundary values being accepted, uniqueness, the
same-zone station rule, the one-unresolved-alert index and the status/timestamp checks.
Each test runs in a transaction that is rolled back afterwards.
