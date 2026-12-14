-- =====================================================================
-- 004_api_views.sql: read models for the API and dashboard
--
-- The API only ever SELECTs from views (and calls acknowledge_alert /
-- resolve_alert / INSERTs readings), so no business logic lives in Python.
-- =====================================================================

CREATE VIEW v_zone_status AS
SELECT r.*,
       a.alert_id,
       a.severity      AS alert_severity,
       a.status        AS alert_status,
       a.open_minutes  AS alert_open_minutes
FROM v_zone_risk r
LEFT JOIN v_active_alerts a ON a.zone_id = r.zone_id;
COMMENT ON VIEW v_zone_status IS
    'Zone risk plus the zone''s unresolved alert (at most one, by the partial unique index), '
    'so the dashboard can show the trend band next to the instant alert severity.';

CREATE VIEW v_alerts AS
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
    a.resolved_at,
    GREATEST(0, floor(extract(epoch FROM COALESCE(a.resolved_at, now()) - a.opened_at) / 60))::int
                         AS duration_minutes,
    a.trigger_reading_id,
    a.last_reading_id,
    n.code               AS trigger_node_code,
    n.latitude           AS trigger_latitude,
    n.longitude          AS trigger_longitude
FROM alert_log a
JOIN forest_zone    z ON z.id = a.zone_id
JOIN sensor_reading r ON r.id = a.trigger_reading_id
JOIN sensor_node    n ON n.id = r.node_id;
COMMENT ON VIEW v_alerts IS
    'Every alert, any status, with zone and triggering node; GET /alerts?status= filters it. '
    'duration_minutes runs to resolved_at for resolved alerts, to now otherwise.';

CREATE VIEW v_node_attention AS
SELECT node_id, node_code, zone_id, zone_name, node_status, health, battery_pct,
       last_reading_at, reading_age, is_silent
FROM v_latest_telemetry
WHERE is_silent OR node_status <> 'active';
COMMENT ON VIEW v_node_attention IS
    'Nodes the dashboard lists: silent active nodes (a fault) and maintenance/offline nodes '
    '(planned downtime), told apart by health.';

CREATE VIEW v_reading_detail AS
SELECT r.id AS reading_id, r.recorded_at, n.zone_id, z.name AS zone_name, r.node_id, n.code AS node_code,
       r.temperature_c, r.humidity_pct, r.wind_kmh, r.smoke_ppm
FROM sensor_reading r
JOIN sensor_node n ON n.id = r.node_id
JOIN forest_zone z ON z.id = n.zone_id;
COMMENT ON VIEW v_reading_detail IS
    'Readings with node code and zone; GET /zones/{id}/readings filters it by zone and time.';

CREATE VIEW v_rejected_reading AS
SELECT j.id AS rejection_id, j.rejected_at, j.source, j.node_id, n.code AS node_code, z.name AS zone_name,
       j.recorded_at, j.temperature_c, j.humidity_pct, j.wind_kmh, j.smoke_ppm, j.error_message
FROM rejected_reading j
LEFT JOIN sensor_node n ON n.id = j.node_id
LEFT JOIN forest_zone z ON z.id = n.zone_id;
COMMENT ON VIEW v_rejected_reading IS
    'Rejected readings with node code and zone; the dashboard shows the last hour''s messages.';
