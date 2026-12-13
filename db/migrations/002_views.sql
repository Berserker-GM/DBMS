-- =====================================================================
-- 002_views.sql: read models for the dashboard/API and report queries
--
-- The API reads only from these objects, so the risk logic exists in one
-- place (here) and never gets re-implemented in Python.
-- Thresholds come from system_config, so changing them is one UPDATE.
-- =====================================================================

-- ---------------------------------------------------------------------
-- Risk formula
-- ---------------------------------------------------------------------
-- Each input is scaled to a 0..1 "danger factor" and clamped, so values
-- beyond the floor/ceiling can never push the score below 0 or above 1:
--
--   temp_f    = clamp((temperature_c - 10) / 35)   10 C -> 0,  45 C -> 1
--   dry_f     = clamp((60 - humidity_pct)  / 60)   60 % -> 0,   0 % -> 1
--   wind_f    = clamp(wind_kmh  / 60)               0   -> 0,  60  -> 1
--   smoke_f   = clamp(smoke_ppm / 300)              0   -> 0,  300 -> 1
--
--   risk_score = min(100, 100 * (0.30*temp_f + 0.25*dry_f + 0.15*wind_f + 0.30*smoke_f)
--                              * risk_multiplier)
--
-- The weights sum to 1.0, so before the multiplier the score is 0..100.
-- Demo values, not real fire science.
CREATE FUNCTION fire_risk_score(
    p_temperature_c   NUMERIC,
    p_humidity_pct    NUMERIC,
    p_wind_kmh        NUMERIC,
    p_smoke_ppm       NUMERIC,
    p_risk_multiplier NUMERIC
) RETURNS NUMERIC(5,1)
LANGUAGE sql IMMUTABLE PARALLEL SAFE
RETURN CASE
    WHEN num_nulls(p_temperature_c, p_humidity_pct, p_wind_kmh, p_smoke_ppm, p_risk_multiplier) > 0
        THEN NULL
    ELSE round(LEAST(100,
        100 * (  0.30 * GREATEST(0, LEAST(1, (p_temperature_c - 10) / 35.0))
               + 0.25 * GREATEST(0, LEAST(1, (60 - p_humidity_pct)  / 60.0))
               + 0.15 * GREATEST(0, LEAST(1,  p_wind_kmh            / 60.0))
               + 0.30 * GREATEST(0, LEAST(1,  p_smoke_ppm           / 300.0)))
            * p_risk_multiplier), 1)
END;
COMMENT ON FUNCTION fire_risk_score(NUMERIC, NUMERIC, NUMERIC, NUMERIC, NUMERIC) IS
    'Single definition of the 0-100 zone risk score (formula in the header of 002_views.sql and the README). '
    'NULL in -> NULL out, so missing data never looks safe.';

CREATE FUNCTION fire_risk_band(p_score NUMERIC) RETURNS TEXT
LANGUAGE sql IMMUTABLE PARALLEL SAFE
RETURN CASE
    WHEN p_score IS NULL THEN 'no data'
    WHEN p_score < 25    THEN 'low'
    WHEN p_score < 50    THEN 'moderate'
    WHEN p_score < 75    THEN 'high'
    ELSE                      'extreme'
END;
COMMENT ON FUNCTION fire_risk_band(NUMERIC) IS
    'Maps a risk score to low (<25), moderate (<50), high (<75), extreme (>=75), or ''no data'' for NULL.';

-- ---------------------------------------------------------------------
-- v_latest_telemetry
-- ---------------------------------------------------------------------
CREATE VIEW v_latest_telemetry AS
WITH latest AS (
    -- Newest reading per node. DISTINCT ON + this ORDER BY matches the
    -- (node_id, recorded_at DESC) index, so it is a single index walk.
    SELECT DISTINCT ON (r.node_id)
           r.node_id, r.id AS reading_id, r.recorded_at,
           r.temperature_c, r.humidity_pct, r.wind_kmh, r.smoke_ppm
    FROM sensor_reading r
    ORDER BY r.node_id, r.recorded_at DESC
)
SELECT
    n.id                AS node_id,
    n.code              AS node_code,
    n.zone_id,
    z.name              AS zone_name,
    n.station_id,
    n.status            AS node_status,
    n.battery_pct,
    n.latitude,
    n.longitude,
    l.reading_id,
    l.recorded_at       AS last_reading_at,
    l.temperature_c,
    l.humidity_pct,
    l.wind_kmh,
    l.smoke_ppm,
    now() - l.recorded_at AS reading_age,
    -- Only active nodes can be "silent": maintenance/offline is planned downtime.
    -- An active node that has never reported is silent.
    (n.status = 'active'
     AND (l.recorded_at IS NULL
          OR l.recorded_at < now() - make_interval(mins => c.silent_threshold_minutes))) AS is_silent,
    CASE
        WHEN n.status <> 'active' THEN n.status          -- 'maintenance' / 'offline'
        WHEN l.recorded_at IS NULL THEN 'never reported'
        WHEN l.recorded_at < now() - make_interval(mins => c.silent_threshold_minutes) THEN 'silent'
        ELSE 'reporting'
    END                 AS health
FROM sensor_node n
JOIN forest_zone z  ON z.id = n.zone_id
CROSS JOIN system_config c
LEFT JOIN latest l  ON l.node_id = n.id;
COMMENT ON VIEW v_latest_telemetry IS
    'One row per node (including nodes that never reported) with its newest reading. '
    'is_silent = active node with no reading within system_config.silent_threshold_minutes; '
    'health separates silent nodes from planned maintenance/offline downtime.';

-- ---------------------------------------------------------------------
-- v_zone_risk
-- ---------------------------------------------------------------------
CREATE VIEW v_zone_risk AS
WITH window_avg AS (
    -- Averages over the risk window (system_config.risk_window_minutes).
    SELECT n.zone_id,
           avg(r.temperature_c) AS avg_temperature_c,
           avg(r.humidity_pct)  AS avg_humidity_pct,
           avg(r.wind_kmh)      AS avg_wind_kmh,
           avg(r.smoke_ppm)     AS avg_smoke_ppm,
           count(*)             AS reading_count,
           max(r.recorded_at)   AS last_reading_at
    FROM sensor_reading r
    JOIN sensor_node n ON n.id = r.node_id
    CROSS JOIN system_config c
    WHERE r.recorded_at >= now() - make_interval(mins => c.risk_window_minutes)
    GROUP BY n.zone_id
),
node_counts AS (
    SELECT zone_id,
           count(*) FILTER (WHERE status = 'active') AS active_node_count,
           count(*)                                  AS total_node_count
    FROM sensor_node
    GROUP BY zone_id
),
scored AS (
    SELECT z.id AS zone_id, z.name AS zone_name, z.vegetation_type, z.risk_multiplier,
           round(w.avg_temperature_c, 1) AS avg_temperature_c,
           round(w.avg_humidity_pct, 1)  AS avg_humidity_pct,
           round(w.avg_wind_kmh, 1)      AS avg_wind_kmh,
           round(w.avg_smoke_ppm, 1)     AS avg_smoke_ppm,
           COALESCE(w.reading_count, 0)  AS reading_count,
           COALESCE(nc.active_node_count, 0) AS active_node_count,
           COALESCE(nc.total_node_count, 0)  AS total_node_count,
           w.last_reading_at,
           -- No readings in the window -> NULL score (fire_risk_score is NULL-in/NULL-out).
           fire_risk_score(w.avg_temperature_c, w.avg_humidity_pct, w.avg_wind_kmh,
                           w.avg_smoke_ppm, z.risk_multiplier) AS risk_score
    FROM forest_zone z
    LEFT JOIN window_avg  w  ON w.zone_id  = z.id
    LEFT JOIN node_counts nc ON nc.zone_id = z.id
)
SELECT s.*, fire_risk_band(s.risk_score) AS risk_band
FROM scored s;
COMMENT ON VIEW v_zone_risk IS
    'Every zone with its average conditions over the risk window, the 0-100 risk score and band. '
    'A zone with no recent readings shows risk_score NULL and band ''no data'', never 0/low. '
    'reading_count and active_node_count show how much data the score rests on.';

-- ---------------------------------------------------------------------
-- v_active_alerts
-- ---------------------------------------------------------------------
CREATE VIEW v_active_alerts AS
SELECT
    a.id                 AS alert_id,
    a.zone_id,
    z.name               AS zone_name,
    a.severity,
    a.status,
    a.reason,
    a.opened_at,
    a.escalated_at,
    a.acknowledged_at,
    a.acknowledged_by,
    now() - a.opened_at  AS open_for,
    GREATEST(0, floor(extract(epoch FROM now() - a.opened_at) / 60))::int AS open_minutes,
    a.trigger_reading_id,
    a.last_reading_id,
    n.id                 AS trigger_node_id,
    n.code               AS trigger_node_code,
    n.latitude           AS trigger_latitude,
    n.longitude          AS trigger_longitude
FROM alert_log a
JOIN forest_zone    z ON z.id = a.zone_id
JOIN sensor_reading r ON r.id = a.trigger_reading_id
JOIN sensor_node    n ON n.id = r.node_id
WHERE a.status IN ('open', 'acknowledged')
ORDER BY a.severity DESC, a.opened_at;
COMMENT ON VIEW v_active_alerts IS
    'Unresolved alerts, most severe first, with zone name, how long they have been open '
    'and the coordinates of the node whose reading triggered them.';

-- =====================================================================
-- Report queries (used by db/reports/report_queries.sql and the tests)
-- =====================================================================

CREATE VIEW rpt_alerts_by_zone AS
SELECT
    z.id   AS zone_id,
    z.name AS zone_name,
    count(a.id) FILTER (WHERE a.severity = 'watch')    AS watch,
    count(a.id) FILTER (WHERE a.severity = 'warning')  AS warning,
    count(a.id) FILTER (WHERE a.severity = 'critical') AS critical,
    count(a.id)                                         AS total,
    count(a.id) FILTER (WHERE a.status <> 'resolved')  AS unresolved
FROM forest_zone z
LEFT JOIN alert_log a ON a.zone_id = z.id
GROUP BY z.id, z.name;
COMMENT ON VIEW rpt_alerts_by_zone IS
    'Report: number of alerts per zone by (final) severity, all time. Zones with no alerts show zeros.';

CREATE FUNCTION rpt_node_uptime(
    p_from           TIMESTAMPTZ,
    p_to             TIMESTAMPTZ,
    p_expected_every INTERVAL DEFAULT INTERVAL '1 minute'
) RETURNS TABLE (
    node_id            INTEGER,
    node_code          TEXT,
    zone_name          TEXT,
    node_status        TEXT,
    readings_received  BIGINT,
    readings_expected  BIGINT,
    uptime_pct         NUMERIC(5,1)
)
LANGUAGE sql STABLE
AS $$
    WITH span AS (
        -- A node installed during the period is only expected to report after installation.
        SELECT n.id, n.code, n.status, z.name AS zone_name,
               GREATEST(p_from, n.installed_at) AS span_start
        FROM sensor_node n
        JOIN forest_zone z ON z.id = n.zone_id
    ),
    expected AS (
        SELECT s.*,
               GREATEST(0, floor(extract(epoch FROM p_to - s.span_start)
                                 / extract(epoch FROM p_expected_every)))::bigint AS n_expected
        FROM span s
    )
    SELECT e.id, e.code, e.zone_name, e.status,
           count(r.id) AS readings_received,
           e.n_expected,
           CASE WHEN e.status <> 'active' THEN NULL     -- planned downtime: n/a, not 0 %
                WHEN e.n_expected = 0 THEN NULL
                ELSE round(LEAST(100, 100.0 * count(r.id) / e.n_expected), 1)
           END AS uptime_pct
    FROM expected e
    LEFT JOIN sensor_reading r
           ON r.node_id = e.id AND r.recorded_at >= e.span_start AND r.recorded_at < p_to
    GROUP BY e.id, e.code, e.zone_name, e.status, e.n_expected
    ORDER BY (e.status <> 'active'), uptime_pct NULLS FIRST, e.code;
$$;
COMMENT ON FUNCTION rpt_node_uptime(TIMESTAMPTZ, TIMESTAMPTZ, INTERVAL) IS
    'Report: readings received vs expected per node over [p_from, p_to), given the expected '
    'reporting interval. Capped at 100 %. NULL (shown as n/a) for maintenance/offline nodes, which are '
    'listed last with their status, and when nothing was expected (e.g. installed after p_to).';

CREATE FUNCTION rpt_low_battery(p_threshold_pct NUMERIC DEFAULT 20)
RETURNS TABLE (
    node_id         INTEGER,
    node_code       TEXT,
    zone_name       TEXT,
    node_status     TEXT,
    battery_pct     NUMERIC(5,2),
    last_reading_at TIMESTAMPTZ
)
LANGUAGE sql STABLE
AS $$
    SELECT t.node_id, t.node_code, t.zone_name, t.node_status, t.battery_pct, t.last_reading_at
    FROM v_latest_telemetry t
    WHERE t.battery_pct < p_threshold_pct
    ORDER BY t.battery_pct, t.node_code;
$$;
COMMENT ON FUNCTION rpt_low_battery(NUMERIC) IS
    'Report: nodes whose battery is below the threshold (default 20 %), lowest first, for maintenance planning.';
