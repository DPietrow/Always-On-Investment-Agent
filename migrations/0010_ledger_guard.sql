-- P3.1: the recommendation ledger never backdates (design principle 6).
-- price_date records which close was used; it must have been knowable at posting time.

ALTER TABLE agent.recommendations ADD COLUMN price_date date;

-- Excluded candidates are logged as shadow candidates too; they have no screen rank.
ALTER TABLE agent.shadow_candidates ALTER COLUMN rank DROP NOT NULL;

CREATE FUNCTION agent.reject_backdating() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE run_created timestamptz;
BEGIN
    SELECT created_at INTO run_created FROM agent.runs WHERE run_id = NEW.run_id;
    IF NEW.posted_at < run_created THEN
        RAISE EXCEPTION 'backdated recommendation: posted_at % is before its run (%)',
            NEW.posted_at, run_created;
    END IF;
    IF NEW.price_date IS NOT NULL AND NEW.price_date > (NEW.posted_at AT TIME ZONE 'America/New_York')::date THEN
        RAISE EXCEPTION 'price_date % is after posted_at %', NEW.price_date, NEW.posted_at;
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER recommendations_no_backdating
    BEFORE INSERT OR UPDATE ON agent.recommendations
    FOR EACH ROW EXECUTE FUNCTION agent.reject_backdating();
