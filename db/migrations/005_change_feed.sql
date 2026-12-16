-- 005_change_feed.sql
-- Live change feed: every INSERT / UPDATE / DELETE / TRUNCATE on the project tables is
-- (1) written to change_log (an audit trail you can query), and
-- (2) announced with NOTIFY on channel 'wildfire_changes'.
-- The API LISTENs on that channel and pushes each change to the dashboard
-- (Server-Sent Events), so a change made anywhere -- psql, the simulator, the API --
-- shows up on the page immediately. NOTIFY is transactional: PostgreSQL delivers it
-- only when the transaction COMMITs, so rolled-back changes are never announced.

CREATE TABLE change_log (
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    changed_at   TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    table_name   TEXT        NOT NULL,
    operation    TEXT        NOT NULL CHECK (operation IN ('INSERT', 'UPDATE', 'DELETE', 'TRUNCATE')),
    row_key      TEXT,
    summary      TEXT        NOT NULL,
    db_user      TEXT        NOT NULL DEFAULT current_user,
    application  TEXT        NOT NULL DEFAULT coalesce(nullif(current_setting('application_name', true), ''), 'unknown')
);

COMMENT ON TABLE change_log IS
    'Audit trail of data changes, filled by log_change() triggers; also the source of the live dashboard feed.';
COMMENT ON COLUMN change_log.row_key IS
    'Human-readable key of the changed row: node code, zone/station name, rule severity, or #id.';
COMMENT ON COLUMN change_log.summary IS
    'What changed, e.g. "status: active -> maintenance" or the values of an inserted reading.';
COMMENT ON COLUMN change_log.application IS
    'application_name of the client session (psql, wildfire-api, wildfire-simulator, ...).';

CREATE INDEX ix_change_log_changed_at ON change_log (changed_at DESC);


-- Readable key for a row of any project table.
CREATE FUNCTION change_row_key(p_table TEXT, p_row JSONB) RETURNS TEXT
LANGUAGE sql STABLE AS $$
    SELECT CASE p_table
        WHEN 'sensor_node'     THEN p_row->>'code'
        WHEN 'forest_zone'     THEN p_row->>'name'
        WHEN 'weather_station' THEN p_row->>'name'
        WHEN 'alert_rule'      THEN p_row->>'severity'
        WHEN 'system_config'   THEN 'settings'
        ELSE '#' || (p_row->>'id')
    END
$$;
COMMENT ON FUNCTION change_row_key(TEXT, JSONB) IS
    'Returns the human-readable key used in change_log.row_key for a row of the given table.';


-- Row-level trigger function shared by all project tables.
CREATE FUNCTION log_change() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    new_row  JSONB := CASE WHEN TG_OP <> 'DELETE' THEN to_jsonb(NEW) END;
    old_row  JSONB := CASE WHEN TG_OP <> 'INSERT' THEN to_jsonb(OLD) END;
    the_row  JSONB := coalesce(new_row, old_row);
    v_key    TEXT  := change_row_key(TG_TABLE_NAME, the_row);
    v_text   TEXT;
    v_node   TEXT;
    entry    change_log%ROWTYPE;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        -- "column: old -> new" for every column whose value changed.
        SELECT string_agg(format('%s: %s -> %s', n.key,
                                 coalesce(old_row->>n.key, 'NULL'), coalesce(n.value #>> '{}', 'NULL')),
                          ', ' ORDER BY n.key)
          INTO v_text
          FROM jsonb_each(new_row) AS n
         WHERE n.value IS DISTINCT FROM old_row->n.key;
        IF v_text IS NULL THEN
            RETURN NULL;                      -- UPDATE that changed nothing: not worth announcing
        END IF;
    ELSIF TG_OP = 'INSERT' THEN
        IF TG_TABLE_NAME IN ('sensor_reading', 'rejected_reading') THEN
            SELECT code INTO v_node FROM sensor_node WHERE id = (new_row->>'node_id')::int;
        ELSIF TG_TABLE_NAME = 'alert_log' THEN
            SELECT name INTO v_node FROM forest_zone WHERE id = (new_row->>'zone_id')::int;
        END IF;
        v_text := CASE TG_TABLE_NAME
            WHEN 'sensor_reading' THEN format('%s: temp %s C, humidity %s %%, wind %s km/h, smoke %s ppm',
                    coalesce(v_node, 'node ' || (new_row->>'node_id')), new_row->>'temperature_c',
                    new_row->>'humidity_pct', new_row->>'wind_kmh', new_row->>'smoke_ppm')
            WHEN 'alert_log' THEN format('new %s alert in %s: %s',
                    new_row->>'severity', coalesce(v_node, 'zone ' || (new_row->>'zone_id')), new_row->>'reason')
            WHEN 'rejected_reading' THEN new_row->>'error_message'
            ELSE 'new row ' || v_key
        END;
    ELSE
        v_text := 'deleted row ' || v_key;
    END IF;

    INSERT INTO change_log (table_name, operation, row_key, summary)
    VALUES (TG_TABLE_NAME, TG_OP, v_key, left(v_text, 1000))
    RETURNING * INTO entry;

    -- Delivered to every LISTENing session when this transaction commits.
    PERFORM pg_notify('wildfire_changes', json_build_object(
        'id', entry.id, 'at', entry.changed_at, 'table', entry.table_name, 'op', entry.operation,
        'key', entry.row_key, 'summary', left(entry.summary, 300), 'by', entry.application)::text);
    RETURN NULL;                              -- AFTER trigger: return value is ignored
END
$$;
COMMENT ON FUNCTION log_change() IS
    'AFTER row trigger: records the change in change_log and sends NOTIFY wildfire_changes with a JSON payload.';


-- Statement-level variant for TRUNCATE (there are no rows to describe).
CREATE FUNCTION log_truncate() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    entry change_log%ROWTYPE;
BEGIN
    INSERT INTO change_log (table_name, operation, row_key, summary)
    VALUES (TG_TABLE_NAME, 'TRUNCATE', NULL, 'all rows removed')
    RETURNING * INTO entry;
    PERFORM pg_notify('wildfire_changes', json_build_object(
        'id', entry.id, 'at', entry.changed_at, 'table', entry.table_name, 'op', entry.operation,
        'key', NULL, 'summary', entry.summary, 'by', entry.application)::text);
    RETURN NULL;
END
$$;
COMMENT ON FUNCTION log_truncate() IS
    'AFTER TRUNCATE statement trigger: records and announces that a table was emptied.';


-- Attach to every project table. The name <table>_change_log sorts before
-- sensor_reading_evaluate (triggers fire in name order), so a reading is logged before the alert it causes.
DO $$
DECLARE
    t TEXT;
BEGIN
    FOREACH t IN ARRAY ARRAY['forest_zone', 'weather_station', 'sensor_node', 'sensor_reading',
                             'alert_rule', 'system_config', 'alert_log', 'rejected_reading']
    LOOP
        EXECUTE format('CREATE TRIGGER %I AFTER INSERT OR UPDATE OR DELETE ON %I
                        FOR EACH ROW EXECUTE FUNCTION log_change()', t || '_change_log', t);
        EXECUTE format('CREATE TRIGGER %I AFTER TRUNCATE ON %I
                        FOR EACH STATEMENT EXECUTE FUNCTION log_truncate()', t || '_truncate_log', t);
        EXECUTE format('COMMENT ON TRIGGER %I ON %I IS %L', t || '_change_log', t,
                       'Logs each changed row to change_log and NOTIFYs wildfire_changes.');
        EXECUTE format('COMMENT ON TRIGGER %I ON %I IS %L', t || '_truncate_log', t,
                       'Logs a TRUNCATE to change_log and NOTIFYs wildfire_changes.');
    END LOOP;
END
$$;


-- Read model for the API: newest changes first.
CREATE VIEW v_change_feed AS
SELECT id          AS change_id,
       changed_at,
       table_name,
       operation,
       row_key,
       summary,
       application AS changed_by,
       db_user
  FROM change_log;
COMMENT ON VIEW v_change_feed IS
    'change_log for the API and dashboard (GET /changes); newest first when ordered by change_id DESC.';
