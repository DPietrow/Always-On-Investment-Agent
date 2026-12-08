-- Owner requests 2026-12-08: one 👍/👎 rating per report, and taking a thumb off un-rates it.
-- A report posts in several messages; each label row now records which message (part) the
-- reaction was on, and a removed reaction is stored as 'up_removed' / 'down_removed'
-- (agent_reader can only INSERT here). agent/ratings.py derives each report's rating: the most
-- recent thumb still standing on any part. Chat feedback rows keep message_id NULL.

ALTER TABLE agent.human_labels ADD COLUMN message_id text;
CREATE INDEX human_labels_message_idx ON agent.human_labels (message_id);
