-- =====================================================================
-- 001_schema.sql: core tables, types, constraints and reference data
-- Wildfire Early-Warning and IoT Sensor Network Database (PostgreSQL 18)
--
-- Design rule for the whole project: the database is the source of truth.
-- Anything that can be checked declaratively (ranges, enums, foreign keys,
-- uniqueness) is checked here, so no client can store impossible data.
-- =====================================================================

-- ---------------------------------------------------------------------
-- Enumerated types
-- ---------------------------------------------------------------------
-- Declaration order matters: PostgreSQL compares enum values in the order
-- they are declared, so 'watch' < 'warning' < 'critical' works with < and >.
CREATE TYPE alert_severity AS ENUM ('watch', 'warning', 'critical');
COMMENT ON TYPE alert_severity IS
    'Alert severity, ordered lowest to highest so severities can be compared with < and >.';

CREATE TYPE alert_status AS ENUM ('open', 'acknowledged', 'resolved');
COMMENT ON TYPE alert_status IS
    'Alert lifecycle state. Allowed transitions are enforced by a trigger in 003_triggers.sql.';

-- ---------------------------------------------------------------------
-- forest_zone
-- ---------------------------------------------------------------------
CREATE TABLE forest_zone (
    id               INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name             TEXT          NOT NULL UNIQUE CHECK (btrim(name) <> ''),
    vegetation_type  TEXT          NOT NULL
        CHECK (vegetation_type IN ('grassland', 'shrubland', 'conifer', 'deciduous', 'mixed')),
    risk_multiplier  NUMERIC(3,2)  NOT NULL DEFAULT 1.00
        CHECK (risk_multiplier BETWEEN 0.50 AND 2.00),
    area_km2         NUMERIC(10,2) NOT NULL CHECK (area_km2 > 0)
);
COMMENT ON TABLE forest_zone IS
    'A monitored forest area. Risk is scored and alerts are raised per zone.';
COMMENT ON COLUMN forest_zone.vegetation_type IS
    'Fixed list kept as a CHECK: it rarely changes and has no attributes of its own.';
COMMENT ON COLUMN forest_zone.risk_multiplier IS
    'Scales the zone risk score (e.g. dry conifer burns faster than deciduous). Range 0.5 to 2.0.';

-- ---------------------------------------------------------------------
-- weather_station
-- ---------------------------------------------------------------------
CREATE TABLE weather_station (
    id            INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    zone_id       INTEGER      NOT NULL REFERENCES forest_zone (id) ON DELETE RESTRICT,
    name          TEXT         NOT NULL UNIQUE CHECK (btrim(name) <> ''),
    latitude      NUMERIC(9,6) NOT NULL CHECK (latitude  BETWEEN -90  AND 90),
    longitude     NUMERIC(9,6) NOT NULL CHECK (longitude BETWEEN -180 AND 180),
    installed_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
    -- Target for the composite FK from sensor_node. id alone is already
    -- unique; this pair exists so a node can reference (station, zone).
    CONSTRAINT uq_weather_station_id_zone UNIQUE (id, zone_id)
);
COMMENT ON TABLE weather_station IS
    'A gateway/weather station that serves exactly one zone and relays its nodes.';
COMMENT ON CONSTRAINT uq_weather_station_id_zone ON weather_station IS
    'Lets sensor_node reference (station_id, zone_id), proving the station serves the node''s zone.';

-- ---------------------------------------------------------------------
-- sensor_node
-- ---------------------------------------------------------------------
CREATE TABLE sensor_node (
    id            INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    code          TEXT         NOT NULL UNIQUE CHECK (code ~ '^N-[0-9]{2,}$'),
    zone_id       INTEGER      NOT NULL REFERENCES forest_zone (id) ON DELETE RESTRICT,
    station_id    INTEGER      NOT NULL,
    latitude      NUMERIC(9,6) NOT NULL CHECK (latitude  BETWEEN -90  AND 90),
    longitude     NUMERIC(9,6) NOT NULL CHECK (longitude BETWEEN -180 AND 180),
    battery_pct   NUMERIC(5,2) NOT NULL DEFAULT 100 CHECK (battery_pct BETWEEN 0 AND 100),
    status        TEXT         NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'maintenance', 'offline')),
    installed_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT fk_sensor_node_station_same_zone
        FOREIGN KEY (station_id, zone_id)
        REFERENCES weather_station (id, zone_id) ON DELETE RESTRICT
);
COMMENT ON TABLE sensor_node IS
    'A field sensor that reports temperature, humidity, wind and smoke for one zone.';
COMMENT ON COLUMN sensor_node.code IS
    'Human-readable label (N-01, N-02, ...) used in the dashboard and simulator output.';
COMMENT ON COLUMN sensor_node.status IS
    'Only active nodes may submit readings (enforced by a BEFORE INSERT trigger in 003).';
COMMENT ON CONSTRAINT fk_sensor_node_station_same_zone ON sensor_node IS
    'Declarative guarantee that a node''s station serves the same zone as the node.';

CREATE INDEX ix_sensor_node_zone ON sensor_node (zone_id);
COMMENT ON INDEX ix_sensor_node_zone IS 'Per-zone node lookups (risk view, simulator --zone).';

-- ---------------------------------------------------------------------
-- sensor_reading
-- ---------------------------------------------------------------------
CREATE TABLE sensor_reading (
    id             BIGSERIAL    PRIMARY KEY,
    node_id        INTEGER      NOT NULL REFERENCES sensor_node (id) ON DELETE RESTRICT,
    recorded_at    TIMESTAMPTZ  NOT NULL DEFAULT now(),
    temperature_c  NUMERIC(5,2) NOT NULL CHECK (temperature_c BETWEEN -30 AND 70),
    humidity_pct   NUMERIC(5,2) NOT NULL CHECK (humidity_pct  BETWEEN 0   AND 100),
    wind_kmh       NUMERIC(5,2) NOT NULL CHECK (wind_kmh      BETWEEN 0   AND 200),
    smoke_ppm      NUMERIC(6,1) NOT NULL CHECK (smoke_ppm     BETWEEN 0   AND 5000)
);
COMMENT ON TABLE sensor_reading IS
    'Append-only telemetry. Inserting a row fires the alert rules (003_triggers.sql).';
COMMENT ON COLUMN sensor_reading.recorded_at IS
    'Time measured at the node. Readings more than 5 minutes in the future are rejected (003).';

-- One index serves both requirements: it enforces UNIQUE (node_id, recorded_at)
-- and, being ordered DESC, gives "newest reading per node" an index-only path.
-- (A UNIQUE constraint cannot carry a sort order, hence a unique index.)
CREATE UNIQUE INDEX uq_sensor_reading_node_time
    ON sensor_reading (node_id, recorded_at DESC);
COMMENT ON INDEX uq_sensor_reading_node_time IS
    'One reading per node per instant; DESC order serves latest-reading and time-window queries.';

-- ---------------------------------------------------------------------
-- alert_rule (configuration)
-- ---------------------------------------------------------------------
CREATE TABLE alert_rule (
    severity          alert_severity PRIMARY KEY,
    min_temp_c        NUMERIC(5,2) CHECK (min_temp_c       BETWEEN -30 AND 70),
    max_humidity_pct  NUMERIC(5,2) CHECK (max_humidity_pct BETWEEN 0   AND 100),
    min_wind_kmh      NUMERIC(5,2) CHECK (min_wind_kmh     BETWEEN 0   AND 200),
    min_smoke_ppm     NUMERIC(6,1) CHECK (min_smoke_ppm    BETWEEN 0   AND 5000),
    is_enabled        BOOLEAN      NOT NULL DEFAULT TRUE,
    description       TEXT         NOT NULL,
    updated_at        TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT ck_alert_rule_has_condition CHECK (
        num_nonnulls(min_temp_c, max_humidity_pct, min_wind_kmh, min_smoke_ppm) >= 1)
);
COMMENT ON TABLE alert_rule IS
    'One rule per severity. Thresholds live here, not in code, so they can be tuned with UPDATE. '
    'A NULL threshold means that condition is not checked; all non-NULL conditions must hold (AND).';
COMMENT ON CONSTRAINT ck_alert_rule_has_condition ON alert_rule IS
    'A rule with no conditions would match every reading.';

INSERT INTO alert_rule (severity, min_temp_c, max_humidity_pct, min_wind_kmh, min_smoke_ppm, description) VALUES
    ('watch',    35,   30,   NULL, NULL, 'Hot and dry: temperature >= 35 C AND humidity <= 30 %'),
    ('warning',  NULL, NULL, 15,   120,  'Smoke with wind: smoke >= 120 ppm AND wind >= 15 km/h'),
    ('critical', 35,   NULL, NULL, 250,  'Heavy smoke and heat: smoke >= 250 ppm AND temperature >= 35 C');

-- ---------------------------------------------------------------------
-- system_config (single row of tunable settings)
-- ---------------------------------------------------------------------
CREATE TABLE system_config (
    id                        BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (id),
    silent_threshold_minutes  INTEGER NOT NULL DEFAULT 10 CHECK (silent_threshold_minutes > 0),
    risk_window_minutes       INTEGER NOT NULL DEFAULT 30 CHECK (risk_window_minutes > 0),
    max_future_skew_minutes   INTEGER NOT NULL DEFAULT 5  CHECK (max_future_skew_minutes >= 0)
);
COMMENT ON TABLE system_config IS
    'Exactly one row (PK is a boolean forced TRUE). Holds thresholds the views and triggers read, '
    'so they can be changed with one UPDATE instead of editing SQL.';

INSERT INTO system_config DEFAULT VALUES;

-- ---------------------------------------------------------------------
-- alert_log
-- ---------------------------------------------------------------------
CREATE TABLE alert_log (
    id                  INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    zone_id             INTEGER        NOT NULL REFERENCES forest_zone (id) ON DELETE RESTRICT,
    trigger_reading_id  BIGINT         NOT NULL REFERENCES sensor_reading (id) ON DELETE RESTRICT,
    severity            alert_severity NOT NULL,
    reason              TEXT           NOT NULL CHECK (btrim(reason) <> ''),
    status              alert_status   NOT NULL DEFAULT 'open',
    opened_at           TIMESTAMPTZ    NOT NULL DEFAULT now(),
    escalated_at        TIMESTAMPTZ,
    acknowledged_at     TIMESTAMPTZ,
    acknowledged_by     TEXT           CHECK (acknowledged_by IS NULL OR btrim(acknowledged_by) <> ''),
    resolved_at         TIMESTAMPTZ,
    last_reading_id     BIGINT         NOT NULL REFERENCES sensor_reading (id) ON DELETE RESTRICT,

    -- Timestamps must agree with the status. The lifecycle trigger (003) sets
    -- them automatically; these CHECKs stop anyone bypassing it with bad data.
    CONSTRAINT ck_alert_ack_pair CHECK (
        (acknowledged_at IS NULL) = (acknowledged_by IS NULL)),
    CONSTRAINT ck_alert_ack_when_acknowledged CHECK (
        status <> 'acknowledged' OR acknowledged_at IS NOT NULL),
    CONSTRAINT ck_alert_resolved_at_matches_status CHECK (
        (status = 'resolved') = (resolved_at IS NOT NULL)),
    CONSTRAINT ck_alert_time_order CHECK (
            (escalated_at    IS NULL OR escalated_at    >= opened_at)
        AND (acknowledged_at IS NULL OR acknowledged_at >= opened_at)
        AND (resolved_at     IS NULL OR resolved_at     >= opened_at))
);
COMMENT ON TABLE alert_log IS
    'Fire-risk alerts, one row per incident. Created and escalated only by the reading trigger; '
    'humans move it through open -> acknowledged -> resolved.';
COMMENT ON COLUMN alert_log.trigger_reading_id IS
    'The reading that opened the alert (or last escalated it).';
COMMENT ON COLUMN alert_log.last_reading_id IS
    'Most recent dangerous reading for this alert; updated even when severity does not change.';
COMMENT ON CONSTRAINT ck_alert_ack_pair ON alert_log IS
    'An acknowledgement always records both who and when.';
COMMENT ON CONSTRAINT ck_alert_resolved_at_matches_status ON alert_log IS
    'resolved_at is set exactly when the alert is resolved.';

-- The "no duplicates" rule: at most one unresolved alert per zone.
CREATE UNIQUE INDEX uq_alert_one_unresolved_per_zone
    ON alert_log (zone_id)
    WHERE status IN ('open', 'acknowledged');
COMMENT ON INDEX uq_alert_one_unresolved_per_zone IS
    'A zone can have at most one open/acknowledged alert. Backstop for the trigger''s dedup logic.';

CREATE INDEX ix_alert_log_status ON alert_log (status, opened_at DESC);
COMMENT ON INDEX ix_alert_log_status IS 'Serves GET /alerts?status= and the active-alerts view.';

-- ---------------------------------------------------------------------
-- rejected_reading (audit of readings the database refused)
-- ---------------------------------------------------------------------
CREATE TABLE rejected_reading (
    id             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    node_id        INTEGER     REFERENCES sensor_node (id) ON DELETE SET NULL,
    recorded_at    TIMESTAMPTZ,
    temperature_c  NUMERIC,
    humidity_pct   NUMERIC,
    wind_kmh       NUMERIC,
    smoke_ppm      NUMERIC,
    error_message  TEXT        NOT NULL CHECK (btrim(error_message) <> ''),
    source         TEXT        NOT NULL DEFAULT 'simulator' CHECK (source IN ('simulator', 'api')),
    rejected_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
COMMENT ON TABLE rejected_reading IS
    'Readings the database refused, written by the client in a separate transaction after the '
    'failed insert rolled back. Value columns have no range checks on purpose: they hold the bad data.';
COMMENT ON COLUMN rejected_reading.node_id IS
    'NULL when the submitted node id does not exist.';

CREATE INDEX ix_rejected_reading_time ON rejected_reading (rejected_at DESC);
COMMENT ON INDEX ix_rejected_reading_time IS 'Serves the dashboard "rejected in the last hour" count.';
