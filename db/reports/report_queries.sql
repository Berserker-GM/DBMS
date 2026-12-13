-- =====================================================================
-- Report queries. Run with psql against the 'wildfire' database, e.g.
--   & "C:\Program Files\PostgreSQL\18\bin\psql.exe" -h localhost -p 5433 -U postgres -d wildfire -f db/reports/report_queries.sql
-- The logic lives in 002_views.sql (rpt_* objects); these are the calls.
-- =====================================================================

-- 1. Alerts per zone by severity (all time)
SELECT zone_name, watch, warning, critical, total, unresolved
FROM rpt_alerts_by_zone
ORDER BY total DESC, zone_name;

-- 2. Node uptime over the last 24 hours, expecting one reading per minute
SELECT *
FROM rpt_node_uptime(now() - INTERVAL '24 hours', now(), INTERVAL '1 minute');

-- 3. Nodes with battery below 20 %
SELECT * FROM rpt_low_battery(20);

-- 4. Zone risk right now (for reference)
SELECT zone_name, risk_score, risk_band, reading_count, active_node_count
FROM v_zone_risk
ORDER BY risk_score DESC NULLS LAST;
