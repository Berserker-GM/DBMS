# How the Wildfire Early-Warning project works

A complete guide to the project: what it does, how each part works, how to run it, and how to watch the
database change. The [README](../README.md) is the reference; this page explains things in order.

---

## 1. The idea in one paragraph

Forests are split into **zones**. Each zone has battery-powered **sensor nodes** that report temperature,
humidity, wind speed and smoke every few minutes. PostgreSQL stores every reading, **checks it**, works out
each zone's **fire risk score**, and **raises an alert automatically** when danger signs appear together
(Watch → Warning → Critical). Rangers see everything on a web dashboard and acknowledge or resolve alerts.
Because there's no real hardware, a **simulator** plays the sensors (normal day, heatwave, fire, faulty sensors).

**The key design choice:** the intelligence lives in the database. Constraints reject impossible data,
triggers raise and escalate alerts, and views compute risk. Python only moves data in and out.
Whatever inserts a reading (the simulator, the API, or you in psql), the same rules apply.

---

## 2. Architecture

```
┌──────────────────┐    INSERT readings     ┌───────────────────────────────────────────────┐
│ simulator/       │ ─────────────────────► │ PostgreSQL 18  (project server, port 5433)     │
│ simulate.py      │                        │                                               │
└──────────────────┘                        │  tables ── constraints (CHECK, FOREGIN KEY, UNIQUE)    │
┌──────────────────┐    any SQL             │    │                                          │
│ you, in psql     │ ─────────────────────► │    ├─ BEFORE INSERT trigger: validate reading  │
└──────────────────┘                        │    ├─ AFTER INSERT trigger: alert rules engine │
┌──────────────────┐  SELECT from views     │    ├─ BEFORE UPDATE trigger: alert lifecycle   │
│ api/main.py      │ ◄───────────────────── │    └─ AFTER trigger log_change(): change_log   │
│ FastAPI          │  call functions        │                         + NOTIFY ──────────┐   │
│ 127.0.0.1:8000   │ ─────────────────────► │  views: v_zone_status, v_active_alerts, ...│   │
│                  │  LISTEN wildfire_changes ◄────────────────────────────────────────────┘   │
└────────┬─────────┘                        └───────────────────────────────────────────────┘
         │ JSON (GET /zones/risk ...) + live stream (GET /events)
         ▼
┌──────────────────┐
│ Dashboard        │  api/templates/dashboard.html + api/static/app.js
│ (browser)        │  re-reads the views the moment a change event arrives
└──────────────────┘
```

| Layer | Files | Job |
|---|---|---|
| Database | `db/migrations/001`–`005`, `db/seed/001_seed.sql` | tables, rules, triggers, views, change feed |
| Shared Python | `wildfire/db.py`, `wildfire/ingest.py` | connection settings; insert a reading and log a rejection |
| Simulator | `simulator/simulate.py`, `scenarios.py` | fake sensors |
| Backend | `api/main.py` | JSON API + live event stream |
| Frontend | `api/templates/dashboard.html`, `api/static/app.js`, `style.css` | the dashboard |
| Tasks | `run.ps1` | one command per job (Windows replacement for a Makefile) |
| Tests | `tests/` (170 tests) | run against a real PostgreSQL test database |

---

## 3. The database, table by table

| Table | One row is… | Important rules |
|---|---|---|
| `forest_zone` | a forest area | vegetation type; `risk_multiplier` 0.50–2.00 (conifer 1.40 burns faster than deciduous 0.80) |
| `weather_station` | a gateway the nodes talk to | belongs to one zone |
| `sensor_node` | one sensor (code `N-01`…) | `status` active / maintenance / offline, `battery_pct` 0–100. **Composite foreign key** `(station_id, zone_id)`: a node can only use a station in its own zone |
| `sensor_reading` | one measurement | temp −30…70 °C, humidity 0…100 %, wind 0…200 km/h, smoke 0…5000 ppm; `UNIQUE (node_id, recorded_at)`; index `(node_id, recorded_at DESC)` for "newest reading" |
| `alert_rule` | one severity's thresholds | editable config, one row per severity, can be disabled |
| `system_config` | the single settings row | silent after 10 min, risk window 30 min, max clock skew 5 min |
| `alert_log` | one alert | severity ENUM (watch < warning < critical), status ENUM (open / acknowledged / resolved), timestamps; **partial unique index**: at most one unresolved alert per zone |
| `rejected_reading` | a reading the database refused | the values that were tried plus a plain-language reason |
| `change_log` | one data change | table, operation, row, "old → new", who made it; feeds the live dashboard |

Seed data: 4 zones, 5 weather stations, 12 nodes. N-08 is in maintenance and N-06 has a low battery (18 %).

### Alert rules (table `alert_rule`)

| Severity | Condition |
|---|---|
| Watch | temperature ≥ 35 °C **and** humidity ≤ 30 % |
| Warning | smoke ≥ 120 ppm **and** wind ≥ 15 km/h |
| Critical | smoke ≥ 250 ppm **and** temperature ≥ 35 °C |

When several rules match, the highest severity wins.

### Risk score (function `fire_risk_score`)

Four factors, each scaled to 0–1 and weighted: temperature `(t−10)/35` × 0.30, dryness `(60−h)/60` × 0.25,
wind `w/60` × 0.15, smoke `s/300` × 0.30. Multiply by the zone's `risk_multiplier`, cap at 100, round.
Bands: < 25 low, < 50 moderate, < 75 high, otherwise extreme; no readings gives **"no data"** (not "low").
The score uses the average of the last 30 minutes (the *trend*); the alert reacts to a single reading
(the *instant* signal). The dashboard shows both side by side.

---

## 4. What happens when one reading arrives

Take `INSERT INTO sensor_reading (…) VALUES (N-01, now(), 41, 18, 22, 320)`:

1. **CHECK constraints** reject impossible values (for example humidity 150 %).
2. **BEFORE INSERT trigger `sensor_reading_validate`** rejects a reading from a node in maintenance
   (`WF100`) or one stamped more than 5 minutes in the future (`WF101`), with a message that names the node.
3. The row is stored.
4. **AFTER INSERT trigger `sensor_reading_change_log`** writes "N-01: temp 41.00 C, …" to `change_log`
   and queues `NOTIFY wildfire_changes`.
5. **AFTER INSERT trigger `sensor_reading_evaluate`** (the rules engine):
   - finds the highest matching rule (here **critical**);
   - locks the zone row (`FOR NO KEY UPDATE`), so two simultaneous readings can't both open an alert;
   - if the zone has no unresolved alert, it **opens** one;
   - if it has a lower one, it **escalates** it (never downgrades). An *acknowledged* alert that escalates
     is reopened, because a person must look again;
   - if it has an equal or higher one, it only records the latest reading (dedup: 5 readings → 1 alert).
6. The `alert_log` change is logged and announced as well.
7. On **COMMIT**, PostgreSQL delivers the notifications. The API is listening and pushes them to the browser.

If any step fails, the whole insert rolls back. The client (simulator or API) then writes a row to
`rejected_reading` in a **separate** transaction, so the failure is still recorded.

### Alert lifecycle (trigger `alert_log_lifecycle`)

```
open ──acknowledge(name)──► acknowledged ──resolve──► resolved (final)
  └──────────────────resolve──────────────────────────────►┘
acknowledged ──escalation──► open   (re-acknowledgement required)
```

Anything else raises `WF409`/`WF410`, which the API turns into HTTP **409** with the database's own message.
New danger after "resolved" opens a **new** alert.

### Why `clock_timestamp()` and not `now()`

`now()` returns the time the *transaction* started. When two sessions write to the same zone, the second
waits for the first's lock. If it then escalated the alert using its own `now()`, the escalation time would be
earlier than the time the alert was opened, and the CHECK constraint `escalated_at >= opened_at` failed.
`clock_timestamp()` returns the real time when it runs, so the timestamps follow the actual order of events.

---

## 5. How the backend and frontend are connected

There are **two channels** between them, and the dashboard makes both visible.

### a) Request/response: the page asks, the API answers from views

| Panel | Browser calls | API runs |
|---|---|---|
| Zone risk | `GET /zones/risk` | `SELECT * FROM v_zone_status` |
| Active alerts | `GET /alerts` | `SELECT * FROM v_active_alerts` |
| Silent and maintenance nodes | `GET /nodes/attention` | `SELECT * FROM v_node_attention` |
| Rejected readings | `GET /rejections` | `SELECT … FROM v_rejected_reading` |
| Live database changes | `GET /changes` | `SELECT … FROM v_change_feed` |
| Header (which database) | `GET /health` | `SHOW server_version` + connection info |
| Acknowledge button | `POST /alerts/{id}/acknowledge` | `SELECT acknowledge_alert(id, name)` |
| Resolve button | `POST /alerts/{id}/resolve` | `SELECT resolve_alert(id)` |

Each panel shows its endpoint and view in a small grey label, e.g. `GET /zones/risk ← v_zone_status`.
A test checks that the API never reads from anything but `v_*` views and never writes with raw
`INSERT`/`UPDATE`/`DELETE`.

### b) Push: the database tells the page that something changed

```
row changes ─► trigger log_change() ─► change_log row + pg_notify('wildfire_changes', JSON)
           ─► COMMIT ─► FastAPI GET /events (holds LISTEN) ─► Server-Sent Event ─► browser EventSource
           ─► page adds the change to the feed, lights up the panels, re-reads the views
```

- **LISTEN/NOTIFY** is PostgreSQL's built-in message system. A session that ran `LISTEN wildfire_changes`
  receives every `NOTIFY` on that channel.
- **Server-Sent Events (SSE)** is a long-lived HTTP response the server keeps writing lines to; the browser's
  `EventSource` reads them and reconnects by itself if the connection drops.
- Notifications are **sent only on commit**. A rolled-back change never appears. The tests check this.
- The header shows **● LIVE** while connected. The flow bar (PostgreSQL → trigger → FastAPI → this page)
  lights up for every change, and the counter shows how many changes have arrived.
- The page also polls every 5 s, because some states change with *time* rather than data: a node becomes
  "silent" when 10 minutes pass without a reading.

---

## 6. How to run it

### One-time setup (already done on this PC)

```powershell
.\run.ps1 setup      # .venv + Python packages + .env
.\run.ps1 pg-init    # creates the project's own PostgreSQL 18 server in .pgdata (port 5433, random password in .env)
```

### Every time (after a reboot)

| Window | Command | What it does |
|---|---|---|
| A | `.\run.ps1 pg-start` | starts the project's PostgreSQL server |
| A | `.\run.ps1 db-reset` | rebuilds the `wildfire` database: migrations 001–005 + seed (clean slate) |
| A | `.\run.ps1 api` | starts the API + dashboard; leave this window running |
| browser | http://127.0.0.1:8000/ | the dashboard (API docs at `/docs`) |
| B | `.\run.ps1 sim fire --zone "Pine Ridge" --duration 60 --interval 2 --seed 7 --demo` | a fire: one alert goes Watch → Warning → Critical |
| B | `.\run.ps1 sim faulty --duration 120 --interval 5 --seed 4 --demo` | bad values, a node in maintenance, a wrong clock, a node that goes silent |
| B | `.\run.ps1 test` | the 170 tests (uses the separate `wildfire_test` database) |

Other scenarios: `normal` (nothing should happen) and `heatwave` (Watch only). `--demo` shortens the
silent threshold to 1 minute and the risk window to 5 minutes for the duration of the run, and restores
them afterwards, even after Ctrl+C.

Stop: Ctrl+C in window A, then `.\run.ps1 pg-stop` (optional).

---

## 7. How to see the changes in the database

### On the dashboard (easiest)

The **Live database changes** panel lists every INSERT / UPDATE / DELETE as it happens, with the old → new
values and who made it (`wildfire-simulator`, `wildfire-api` for dashboard buttons, `psql` for you).

### In psql

`.\run.ps1 psql` opens psql on the `wildfire` database (the password comes from `.env` and is never shown).
Useful queries:

```sql
-- what changed most recently (the audit trail behind the live feed)
SELECT change_id, changed_at, table_name, operation, row_key, summary, changed_by
  FROM v_change_feed ORDER BY change_id DESC LIMIT 20;

SELECT * FROM v_zone_status;                                  -- risk + current alert per zone
SELECT * FROM v_active_alerts;                                -- open / acknowledged alerts
SELECT * FROM v_latest_telemetry ORDER BY node_code;          -- newest reading of every node
SELECT * FROM v_rejected_reading ORDER BY rejection_id DESC LIMIT 10;
SELECT * FROM sensor_reading ORDER BY id DESC LIMIT 10;       -- raw readings
\dt          -- list tables      \dv   -- list views      \d+ alert_log   -- structure + comments
```

### Change something yourself and watch the page react

```sql
UPDATE sensor_node SET status = 'maintenance' WHERE code = 'N-03';   -- node moves to the maintenance list
UPDATE sensor_node SET status = 'active'      WHERE code = 'N-03';

INSERT INTO sensor_reading (node_id, recorded_at, temperature_c, humidity_pct, wind_kmh, smoke_ppm)
SELECT id, now(), 41, 18, 22, 320 FROM sensor_node WHERE code = 'N-01';   -- opens a CRITICAL alert

SELECT acknowledge_alert(1, 'Ranger Asha');                          -- the alert shows "acknowledged"
SELECT resolve_alert(1);                                             -- it leaves the list
SELECT resolve_alert(1);                                             -- ERROR: Alert 1 is resolved and final

UPDATE alert_rule SET min_temp_c = 30 WHERE severity = 'watch';      -- change a rule (takes effect for new readings)

INSERT INTO sensor_reading (node_id, recorded_at, temperature_c, humidity_pct, wind_kmh, smoke_ppm)
SELECT id, now(), 25, 150, 5, 3 FROM sensor_node WHERE code = 'N-02';   -- ERROR: CHECK violation (humidity 150)

BEGIN;
UPDATE sensor_node SET battery_pct = 5 WHERE code = 'N-04';
ROLLBACK;                                                            -- nothing appears: NOTIFY waits for COMMIT
```

Each successful statement shows up on the dashboard within about a second.

---

## 8. Things worth knowing for the viva

| Question | Answer |
|---|---|
| Why put the logic in the database? | Every client gets the same rules; bad data can't get in through any route; it's easy to test with SQL. |
| Normalisation | Zones, stations, nodes, readings and alerts are separate entities with foreign keys; no repeated groups. Thresholds are data (`alert_rule`), not code. |
| How is "one alert per zone" guaranteed? | Partial unique index `WHERE status <> 'resolved'`, plus a zone row lock in the trigger, plus `ON CONFLICT DO NOTHING` as a backstop. Tested with 25 rounds of truly simultaneous inserts. |
| Why an enum for severity? | Enums are ordered, so `severity > 'watch'` works and "never downgrade" is a single comparison. |
| Why `DISTINCT ON` for the latest reading? | One row per node, and with the `(node_id, recorded_at DESC)` index the plan is an index scan with no sort. |
| Why `clock_timestamp()`? | See section 4. |
| How does the page update instantly? | Trigger → `pg_notify` → `LISTEN` in FastAPI → Server-Sent Events → `EventSource` in the browser. |
| What if the database is down? | Every endpoint returns 503: "Database unavailable … run `.\run.ps1 pg-start`". The page shows that message, never a stack trace. |
| Is it secure? | Local only (127.0.0.1), random password in `.env` (git-ignored), parameterised SQL everywhere, `textContent` in the browser (no HTML injection). No login: see Limitations in the README. |

Limitations and future work are listed at the end of the [README](../README.md#limitations).
