-- P5.4: the backup role dumps with SET ROLE pg_read_all_data (it is NOINHERIT, so it has no
-- privileges of its own) and pg_dump --enable-row-security. RLS still applies, so the dump needs
-- a read-all policy on every RLS table for pg_read_all_data (only `backup` is a member).
CREATE POLICY memory_items_backup ON agent.memory_items
    FOR SELECT TO pg_read_all_data USING (true);
