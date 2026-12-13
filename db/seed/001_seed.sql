-- =====================================================================
-- 001_seed.sql: sample network for the demo and tests
-- 4 zones, 5 stations (2 in the largest zone), 12 nodes (3 per zone).
-- N-06 starts with a low battery (18 %) so the low-battery report has something to show.
-- Names and coordinates are made up. Rows are looked up by name, never by
-- hard-coded id, so the seed works on any fresh database.
-- =====================================================================

INSERT INTO forest_zone (name, vegetation_type, risk_multiplier, area_km2) VALUES
    ('Pine Ridge',        'conifer',   1.40, 182.50),   -- largest zone, resin-rich, burns fast
    ('Dry Grass Plateau', 'grassland', 1.25,  64.00),
    ('Oak Hollow',        'deciduous', 0.80,  97.30),
    ('Cedar Mixed Slopes','mixed',     1.00, 120.75);

INSERT INTO weather_station (zone_id, name, latitude, longitude, installed_at)
SELECT z.id, s.name, s.lat, s.lon, s.installed_at
FROM (VALUES
    ('Pine Ridge',         'WS-PR-North', 30.452100, 78.112300, TIMESTAMPTZ '2025-03-01 09:00+00'),
    ('Pine Ridge',         'WS-PR-South', 30.398700, 78.145600, TIMESTAMPTZ '2025-03-02 09:00+00'),
    ('Dry Grass Plateau',  'WS-DGP',      30.281400, 78.402200, TIMESTAMPTZ '2025-03-05 09:00+00'),
    ('Oak Hollow',         'WS-OH',       30.175500, 78.551800, TIMESTAMPTZ '2025-03-08 09:00+00'),
    ('Cedar Mixed Slopes', 'WS-CMS',      30.522900, 78.689100, TIMESTAMPTZ '2025-03-10 09:00+00')
) AS s(zone_name, name, lat, lon, installed_at)
JOIN forest_zone z ON z.name = s.zone_name;

INSERT INTO sensor_node (code, zone_id, station_id, latitude, longitude, battery_pct, status, installed_at)
SELECT n.code, ws.zone_id, ws.id, n.lat, n.lon, n.battery, n.status, n.installed_at
FROM (VALUES
    -- Pine Ridge: split across its two stations
    ('N-01', 'WS-PR-North', 30.461200, 78.105400, 96.0, 'active',      TIMESTAMPTZ '2025-03-15 10:00+00'),
    ('N-02', 'WS-PR-North', 30.444800, 78.121900, 88.5, 'active',      TIMESTAMPTZ '2025-03-15 10:30+00'),
    ('N-03', 'WS-PR-South', 30.391300, 78.150200, 91.0, 'active',      TIMESTAMPTZ '2025-03-16 10:00+00'),
    -- Dry Grass Plateau
    ('N-04', 'WS-DGP',      30.290100, 78.395500, 99.0, 'active',      TIMESTAMPTZ '2025-03-18 10:00+00'),
    ('N-05', 'WS-DGP',      30.274600, 78.410700, 73.5, 'active',      TIMESTAMPTZ '2025-03-18 10:30+00'),
    ('N-06', 'WS-DGP',      30.268200, 78.389900, 18.0, 'active',      TIMESTAMPTZ '2025-03-18 11:00+00'),
    -- Oak Hollow: one node is in maintenance (its readings must be rejected)
    ('N-07', 'WS-OH',       30.181900, 78.545000, 92.0, 'active',      TIMESTAMPTZ '2025-03-20 10:00+00'),
    ('N-08', 'WS-OH',       30.169400, 78.560300, 41.0, 'maintenance', TIMESTAMPTZ '2025-03-20 10:30+00'),
    ('N-09', 'WS-OH',       30.177700, 78.538600, 85.0, 'active',      TIMESTAMPTZ '2025-03-20 11:00+00'),
    -- Cedar Mixed Slopes
    ('N-10', 'WS-CMS',      30.530400, 78.682500, 97.5, 'active',      TIMESTAMPTZ '2025-03-22 10:00+00'),
    ('N-11', 'WS-CMS',      30.515100, 78.697300, 90.0, 'active',      TIMESTAMPTZ '2025-03-22 10:30+00'),
    ('N-12', 'WS-CMS',      30.527800, 78.701000, 58.0, 'active',      TIMESTAMPTZ '2025-03-22 11:00+00')
) AS n(code, station_name, lat, lon, battery, status, installed_at)
JOIN weather_station ws ON ws.name = n.station_name;
