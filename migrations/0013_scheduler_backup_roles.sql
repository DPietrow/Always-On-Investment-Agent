-- P5.1 / P5.4: least-privilege roles for the scheduler/recovery job and for backups, so no
-- scheduled job ever runs as the owner.

DO $$
DECLARE r text;
BEGIN
    FOREACH r IN ARRAY ARRAY['scheduler', 'backup'] LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
            EXECUTE format(
                'CREATE ROLE %I LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS',
                r);
        END IF;
    END LOOP;
END
$$;

DO $$
BEGIN
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO scheduler, backup', current_database());
END
$$;

-- scheduler: owns schedule_slots; reads what it needs to decide what was missed.
GRANT USAGE ON SCHEMA agent TO scheduler;
GRANT SELECT, INSERT, UPDATE ON agent.schedule_slots TO scheduler;
GRANT SELECT ON agent.job_runs, agent.away_periods, agent.runs TO scheduler;
GRANT SELECT, INSERT, UPDATE ON agent.job_runs TO scheduler;

-- backup: read everything for pg_dump (built-in pg_read_all_data, PostgreSQL 14+).
-- NOINHERIT means the dump connection must SET ROLE pg_read_all_data (pg_dump --role).
GRANT pg_read_all_data TO backup;
