-- Owner request 2026-12-08: a report with no picks says why, and we measure it.
-- Per report run: the picks the policy allowed (0 when the contribution window is closed),
-- the candidates eligible to be picks (two independent sources), the picks made, and the
-- generator's one-line reason when it made fewer picks than allowed. Rules-only control runs
-- leave these NULL. agent_reader already has INSERT/UPDATE on agent.runs.

ALTER TABLE agent.runs
    ADD COLUMN pick_slots     smallint,
    ADD COLUMN pick_eligible  smallint,
    ADD COLUMN picks_made     smallint,
    ADD COLUMN pick_shortfall text;

-- Earlier report runs, from their stored packets (the reason wasn't recorded then).
UPDATE agent.runs r
   SET pick_slots = CASE
           WHEN r.job_name LIKE 'buy-candidates%'
             OR coalesce((p.body -> 'contribution' ->> 'window_open')::boolean, false)
           THEN coalesce((p.body -> 'portfolio' ->> 'names_this_period')::int, 0)
           ELSE 0 END,
       pick_eligible = (SELECT count(*) FROM jsonb_array_elements(p.body -> 'candidates') c
                         WHERE coalesce((c ->> 'pick_eligible')::boolean, false)),
       picks_made = (SELECT count(*) FROM agent.recommendations x
                      WHERE x.run_id = r.run_id AND x.kind = 'pick')
  FROM agent.packets p
 WHERE p.packet_hash = r.packet_hash AND r.job_name <> 'control';
