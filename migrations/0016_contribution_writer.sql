-- P6.5: the broker sync detects deposits, so broker_sync maintains contribution periods
-- (open -> funded / skipped -> closed). Everyone else keeps read access as before.
GRANT SELECT, INSERT, UPDATE ON agent.contribution_periods TO broker_sync;
