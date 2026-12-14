-- =====================================================================
-- 003_triggers.sql: reading validation, alert rules engine, alert lifecycle
--
-- Custom SQLSTATEs (class WF) let clients tell the cases apart without
-- parsing text:
--   WF100  reading from a node that is not active
--   WF101  reading timestamp too far in the future
--   WF409  illegal alert status transition (the API maps this to HTTP 409)
--   WF410  attempt to change a resolved alert / downgrade / edit a fixed column
--   WF404  acknowledge/resolve an alert that does not exist (the API maps this to HTTP 404)
-- Messages start with the node code and say why, because they are stored
-- verbatim in rejected_reading.error_message and shown on the dashboard.
-- =====================================================================

-- ---------------------------------------------------------------------
-- 1. BEFORE INSERT on sensor_reading: reject readings that must not exist
-- ---------------------------------------------------------------------
CREATE FUNCTION trg_sensor_reading_validate() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    v_code    sensor_node.code%TYPE;
    v_status  sensor_node.status%TYPE;
    v_skew    INTEGER;
BEGIN
    SELECT n.code, n.status INTO v_code, v_status
    FROM sensor_node n WHERE n.id = NEW.node_id;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'Unknown node id %: no such sensor node', NEW.node_id
            USING ERRCODE = 'foreign_key_violation';
    END IF;

    IF v_status <> 'active' THEN
        RAISE EXCEPTION '%: node is in %, readings are only accepted from active nodes', v_code, v_status
            USING ERRCODE = 'WF100',
                  HINT = 'Set sensor_node.status to ''active'' when the node is back in service.';
    END IF;

    SELECT max_future_skew_minutes INTO v_skew FROM system_config;
    IF NEW.recorded_at > now() + make_interval(mins => v_skew) THEN
        RAISE EXCEPTION '%: reading time is % min in the future (limit % min), check the node clock',
                v_code,
                round(extract(epoch FROM NEW.recorded_at - now()) / 60, 1),
                v_skew
            USING ERRCODE = 'WF101';
    END IF;

    RETURN NEW;
END;
$$;
COMMENT ON FUNCTION trg_sensor_reading_validate() IS
    'Rejects readings from non-active nodes and readings dated more than '
    'system_config.max_future_skew_minutes ahead, with messages fit for the dashboard. '
    'Range checks stay as CHECK constraints in 001.';

CREATE TRIGGER sensor_reading_validate
    BEFORE INSERT ON sensor_reading
    FOR EACH ROW EXECUTE FUNCTION trg_sensor_reading_validate();
COMMENT ON TRIGGER sensor_reading_validate ON sensor_reading IS
    'Cross-table and time-dependent rules a CHECK constraint cannot express.';

-- ---------------------------------------------------------------------
-- 2. Which rule does a reading match?
-- ---------------------------------------------------------------------
CREATE FUNCTION matching_alert_rule(
    p_temperature_c NUMERIC, p_humidity_pct NUMERIC, p_wind_kmh NUMERIC, p_smoke_ppm NUMERIC
) RETURNS alert_rule
LANGUAGE sql STABLE AS $$
    SELECT r.*
    FROM alert_rule r
    WHERE r.is_enabled
      AND (r.min_temp_c       IS NULL OR p_temperature_c >= r.min_temp_c)
      AND (r.max_humidity_pct IS NULL OR p_humidity_pct  <= r.max_humidity_pct)
      AND (r.min_wind_kmh     IS NULL OR p_wind_kmh      >= r.min_wind_kmh)
      AND (r.min_smoke_ppm    IS NULL OR p_smoke_ppm     >= r.min_smoke_ppm)
    ORDER BY r.severity DESC      -- enum order: highest severity wins
    LIMIT 1;
$$;
COMMENT ON FUNCTION matching_alert_rule(NUMERIC, NUMERIC, NUMERIC, NUMERIC) IS
    'Highest-severity enabled rule whose non-NULL thresholds all hold for the given values; '
    'all-NULL row when nothing matches. Reads alert_rule, so thresholds change without code edits.';

-- ---------------------------------------------------------------------
-- 3. AFTER INSERT on sensor_reading: open / escalate / touch the zone alert
-- ---------------------------------------------------------------------
CREATE FUNCTION trg_sensor_reading_evaluate() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    v_rule    alert_rule;
    v_zone_id INTEGER;
    v_code    TEXT;
    v_reason  TEXT;
    v_alert   alert_log;
    v_new_id  INTEGER;
BEGIN
    v_rule := matching_alert_rule(NEW.temperature_c, NEW.humidity_pct, NEW.wind_kmh, NEW.smoke_ppm);
    IF v_rule.severity IS NULL THEN
        RETURN NULL;                     -- no danger: nothing to do
    END IF;

    SELECT n.zone_id, n.code INTO v_zone_id, v_code FROM sensor_node n WHERE n.id = NEW.node_id;

    v_reason := format('%s rule on %s: %s (temp %s C, humidity %s %%, wind %s km/h, smoke %s ppm)',
                       upper(v_rule.severity::text), v_code, v_rule.description,
                       NEW.temperature_c, NEW.humidity_pct, NEW.wind_kmh, NEW.smoke_ppm);

    -- Timestamps use clock_timestamp(), not now(): now() is the transaction START,
    -- so a session that waited on the lock below would stamp an escalation
    -- earlier than the alert it escalates.
    --
    -- Concurrency: serialise alert handling per zone. A second transaction
    -- for the same zone waits here, then (READ COMMITTED) its next statement
    -- sees the alert the first one created. NO KEY UPDATE does not block
    -- the KEY SHARE locks that foreign-key checks take on forest_zone.
    PERFORM 1 FROM forest_zone WHERE id = v_zone_id FOR NO KEY UPDATE;

    SELECT * INTO v_alert
    FROM alert_log
    WHERE zone_id = v_zone_id AND status IN ('open', 'acknowledged')
    FOR UPDATE;

    IF NOT FOUND THEN
        -- ON CONFLICT is the backstop if anything bypasses the zone lock;
        -- the partial unique index guarantees at most one unresolved alert.
        INSERT INTO alert_log (zone_id, trigger_reading_id, last_reading_id, severity, reason, opened_at)
        VALUES (v_zone_id, NEW.id, NEW.id, v_rule.severity, v_reason, clock_timestamp())
        ON CONFLICT (zone_id) WHERE status IN ('open', 'acknowledged') DO NOTHING
        RETURNING id INTO v_new_id;

        IF v_new_id IS NOT NULL THEN
            PERFORM set_config('wildfire.alert_event',
                               format('opened|%s|%s|', v_new_id, v_rule.severity), true);
            RETURN NULL;
        END IF;

        SELECT * INTO v_alert
        FROM alert_log
        WHERE zone_id = v_zone_id AND status IN ('open', 'acknowledged')
        FOR UPDATE;
    END IF;

    IF v_rule.severity > v_alert.severity THEN
        -- Escalate. The lifecycle trigger sets escalated_at and, when the alert
        -- was acknowledged, clears the acknowledgement.
        UPDATE alert_log
        SET severity        = v_rule.severity,
            status          = 'open',
            last_reading_id = NEW.id,
            reason          = v_reason || format(' [escalated from %s', v_alert.severity)
                              || CASE WHEN v_alert.status = 'acknowledged'
                                      THEN format('; was acknowledged by %s, re-acknowledgement required',
                                                  v_alert.acknowledged_by)
                                      ELSE '' END
                              || ']'
        WHERE id = v_alert.id;
        PERFORM set_config('wildfire.alert_event',
                           format('escalated|%s|%s|%s', v_alert.id, v_rule.severity, v_alert.severity), true);
    ELSE
        -- Same or lower severity: never downgrade, just record the latest reading.
        UPDATE alert_log SET last_reading_id = NEW.id WHERE id = v_alert.id;
        PERFORM set_config('wildfire.alert_event',
                           format('updated|%s|%s|', v_alert.id, v_alert.severity), true);
    END IF;

    RETURN NULL;
END;
$$;
COMMENT ON FUNCTION trg_sensor_reading_evaluate() IS
    'Rules engine: matches the reading against alert_rule, then opens a zone alert, escalates the '
    'unresolved one (never downgrades), or records the reading on it. Row-locks the zone for concurrency. '
    'Reports what it did in the transaction-local setting wildfire.alert_event '
    '(event|alert_id|severity|previous_severity) for the client that inserted the reading.';

CREATE TRIGGER sensor_reading_evaluate
    AFTER INSERT ON sensor_reading
    FOR EACH ROW EXECUTE FUNCTION trg_sensor_reading_evaluate();
COMMENT ON TRIGGER sensor_reading_evaluate ON sensor_reading IS
    'Raises and escalates alerts automatically from every new reading.';

-- ---------------------------------------------------------------------
-- 4. BEFORE UPDATE on alert_log: lifecycle and automatic timestamps
-- ---------------------------------------------------------------------
--   open         -> acknowledged   (needs acknowledged_by)  sets acknowledged_at
--   open         -> resolved                                  sets resolved_at
--   acknowledged -> resolved                                  sets resolved_at
--   acknowledged -> open           only as part of an escalation (severity rises);
--                                  clears the acknowledgement
--   resolved     -> anything       forbidden: a resolved alert is final
CREATE FUNCTION trg_alert_log_lifecycle() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.status = 'resolved' THEN
        RAISE EXCEPTION 'Alert % is resolved and final; new danger opens a new alert', OLD.id
            USING ERRCODE = 'WF410';
    END IF;

    IF NEW.zone_id <> OLD.zone_id OR NEW.trigger_reading_id <> OLD.trigger_reading_id
       OR NEW.opened_at <> OLD.opened_at THEN
        RAISE EXCEPTION 'Alert %: zone, triggering reading and opened_at cannot be changed', OLD.id
            USING ERRCODE = 'WF410';
    END IF;

    IF NEW.severity < OLD.severity THEN
        RAISE EXCEPTION 'Alert %: severity cannot be lowered from % to % (alerts never downgrade)',
                OLD.id, OLD.severity, NEW.severity
            USING ERRCODE = 'WF410';
    END IF;

    IF NEW.severity > OLD.severity THEN
        NEW.escalated_at := clock_timestamp();
    ELSE
        NEW.escalated_at := OLD.escalated_at;       -- not settable by hand
    END IF;

    IF NEW.status = OLD.status THEN
        -- No transition: keep lifecycle timestamps as they were.
        NEW.acknowledged_at := OLD.acknowledged_at;
        NEW.acknowledged_by := OLD.acknowledged_by;
        NEW.resolved_at     := OLD.resolved_at;
        RETURN NEW;
    END IF;

    CASE
        WHEN OLD.status = 'open' AND NEW.status = 'acknowledged' THEN
            IF NEW.acknowledged_by IS NULL OR btrim(NEW.acknowledged_by) = '' THEN
                RAISE EXCEPTION 'Alert %: acknowledging needs the name of the person acknowledging', OLD.id
                    USING ERRCODE = 'WF409';
            END IF;
            NEW.acknowledged_at := clock_timestamp();

        WHEN NEW.status = 'resolved' THEN          -- from open or acknowledged
            NEW.resolved_at := clock_timestamp();

        WHEN OLD.status = 'acknowledged' AND NEW.status = 'open' THEN
            IF NEW.severity <= OLD.severity THEN
                RAISE EXCEPTION 'Alert %: an acknowledged alert only reopens when it escalates', OLD.id
                    USING ERRCODE = 'WF409';
            END IF;
            NEW.acknowledged_at := NULL;
            NEW.acknowledged_by := NULL;

        ELSE
            RAISE EXCEPTION 'Alert %: illegal status change % -> %', OLD.id, OLD.status, NEW.status
                USING ERRCODE = 'WF409';
    END CASE;

    RETURN NEW;
END;
$$;
COMMENT ON FUNCTION trg_alert_log_lifecycle() IS
    'Enforces open -> acknowledged -> resolved (or open -> resolved), reopening only on escalation, '
    'resolved as final, no downgrades; sets acknowledged_at, resolved_at and escalated_at itself.';

CREATE TRIGGER alert_log_lifecycle
    BEFORE UPDATE ON alert_log
    FOR EACH ROW EXECUTE FUNCTION trg_alert_log_lifecycle();
COMMENT ON TRIGGER alert_log_lifecycle ON alert_log IS
    'The database, not the API, decides which alert status changes are legal.';

-- ---------------------------------------------------------------------
-- 5. Convenience procedures used by the API (Stage 4) and the demo
-- ---------------------------------------------------------------------
CREATE FUNCTION acknowledge_alert(p_alert_id INTEGER, p_by TEXT) RETURNS alert_log
LANGUAGE plpgsql AS $$
DECLARE
    v alert_log;
BEGIN
    SELECT * INTO v FROM alert_log WHERE id = p_alert_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Alert % does not exist', p_alert_id USING ERRCODE = 'WF404';
    END IF;
    IF v.status = 'acknowledged' THEN
        RAISE EXCEPTION 'Alert % is already acknowledged by %', p_alert_id, v.acknowledged_by
            USING ERRCODE = 'WF409';
    END IF;
    -- The lifecycle trigger checks the transition (e.g. resolved is final) and stamps the time.
    UPDATE alert_log SET status = 'acknowledged', acknowledged_by = btrim(p_by)
    WHERE id = p_alert_id
    RETURNING * INTO v;
    RETURN v;
END;
$$;
COMMENT ON FUNCTION acknowledge_alert(INTEGER, TEXT) IS
    'Acknowledge an alert. WF404 if it does not exist, WF409 if already acknowledged; the lifecycle '
    'trigger rejects other illegal transitions and stamps acknowledged_at.';

CREATE FUNCTION resolve_alert(p_alert_id INTEGER) RETURNS alert_log
LANGUAGE plpgsql AS $$
DECLARE
    v alert_log;
BEGIN
    SELECT * INTO v FROM alert_log WHERE id = p_alert_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Alert % does not exist', p_alert_id USING ERRCODE = 'WF404';
    END IF;
    UPDATE alert_log SET status = 'resolved' WHERE id = p_alert_id RETURNING * INTO v;
    RETURN v;
END;
$$;
COMMENT ON FUNCTION resolve_alert(INTEGER) IS
    'Resolve an alert. WF404 if it does not exist; the lifecycle trigger refuses resolved alerts '
    '(WF410) and stamps resolved_at.';

COMMENT ON COLUMN alert_log.trigger_reading_id IS
    'The reading that opened the alert. Fixed for the alert''s lifetime (see last_reading_id).';
