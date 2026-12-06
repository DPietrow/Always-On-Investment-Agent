-- P0.5: agent schema (project plan 6.2). Timestamps come from the application clock.

CREATE TABLE agent.signals (
    signal_id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ticker        text        NOT NULL,
    signal_type   text        NOT NULL,
    value         numeric,
    as_of         timestamptz NOT NULL,
    available_at  timestamptz NOT NULL,
    evidence_ids  bigint[]    NOT NULL DEFAULT '{}',
    UNIQUE (ticker, signal_type, as_of)
);
CREATE INDEX signals_ticker_asof_idx ON agent.signals (ticker, as_of);
CREATE INDEX signals_available_idx ON agent.signals (available_at);

CREATE TABLE agent.runs (
    run_id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job_name        text        NOT NULL,
    run_date        date        NOT NULL,
    mode            text        NOT NULL CHECK (mode IN ('live', 'simulated', 'replay')),
    prompt_version  text,
    model           text,
    packet_hash     text,
    report_text     text,
    tokens_in       integer,
    tokens_out      integer,
    cost_usd        numeric(12, 6),
    created_at      timestamptz NOT NULL
);
CREATE INDEX runs_job_date_idx ON agent.runs (job_name, run_date);

CREATE TABLE agent.recommendations (
    rec_id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id           bigint      NOT NULL REFERENCES agent.runs (run_id),
    ticker           text        NOT NULL,
    kind             text        NOT NULL,
    posted_at        timestamptz NOT NULL,
    price_at_post    numeric,
    thesis           text,
    confidence       text,
    source_clusters  bigint[]    NOT NULL DEFAULT '{}',
    prompt_version   text
);
CREATE INDEX recommendations_ticker_posted_idx ON agent.recommendations (ticker, posted_at);

CREATE TABLE agent.shadow_candidates (
    run_id           bigint  NOT NULL REFERENCES agent.runs (run_id),
    ticker           text    NOT NULL,
    rank             integer NOT NULL,
    reason_excluded  text,
    PRIMARY KEY (run_id, ticker)
);

CREATE TABLE agent.outcomes (
    rec_id            bigint      NOT NULL REFERENCES agent.recommendations (rec_id),
    horizon           text        NOT NULL CHECK (horizon IN ('1m', '3m', '6m', '12m', '24m')),
    benchmark         text        NOT NULL,
    ticker_return     numeric,
    benchmark_return  numeric,
    excess            numeric,
    measured_at       timestamptz NOT NULL,
    PRIMARY KEY (rec_id, horizon, benchmark)
);

CREATE TABLE agent.verifier_scores (
    score_id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id            bigint      NOT NULL REFERENCES agent.runs (run_id),
    layer             smallint    NOT NULL CHECK (layer IN (1, 2)),
    check_name        text        NOT NULL,
    score             numeric,
    passed            boolean     NOT NULL,
    evidence          jsonb,
    verifier_version  text        NOT NULL,
    created_at        timestamptz NOT NULL
);
CREATE INDEX verifier_scores_run_idx ON agent.verifier_scores (run_id);

CREATE TABLE agent.human_labels (
    label_id    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id      bigint      NOT NULL REFERENCES agent.runs (run_id),
    reaction    text        NOT NULL,
    note        text,
    labeled_at  timestamptz NOT NULL
);

-- rec_id is nullable: `off_list` labels a buy that was never recommended.
CREATE TABLE agent.adoption (
    adoption_id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    rec_id          bigint REFERENCES agent.recommendations (rec_id),
    label           text        NOT NULL
                    CHECK (label IN ('adopted', 'passed', 'no_cash', 'off_list', 'exited')),
    matched_txn_id  text,
    labeled_at      timestamptz NOT NULL
);

CREATE TABLE agent.contribution_periods (
    period_id       bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    expected_date   date        NOT NULL UNIQUE,
    window_end      date        NOT NULL,
    status          text        NOT NULL CHECK (status IN ('open', 'funded', 'skipped', 'closed')),
    deposit_amount  numeric,
    deposit_at      timestamptz,
    CHECK (window_end >= expected_date)
);

CREATE TABLE agent.messages (
    msg_id      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    discord_id  text        NOT NULL UNIQUE,
    channel_id  text,
    thread_id   text,
    run_id      bigint REFERENCES agent.runs (run_id),
    author      text        NOT NULL,
    body        text        NOT NULL,
    sent_at     timestamptz NOT NULL
);
CREATE INDEX messages_thread_idx ON agent.messages (thread_id);
CREATE INDEX messages_sent_idx ON agent.messages (sent_at);

CREATE TABLE agent.memory_items (
    item_id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind           text        NOT NULL
                   CHECK (kind IN ('constraint', 'preference', 'thesis', 'open_question')),
    content        text        NOT NULL,
    structured     jsonb,
    source_msg_id  bigint REFERENCES agent.messages (msg_id),
    status         text        NOT NULL CHECK (status IN ('proposed', 'active', 'retired')),
    created_at     timestamptz NOT NULL,
    confirmed_at   timestamptz,
    expires_at     timestamptz,
    supersedes     bigint REFERENCES agent.memory_items (item_id)
);
CREATE INDEX memory_items_status_idx ON agent.memory_items (status, kind);

CREATE TABLE agent.change_proposals (
    proposal_id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    diagnosis       text        NOT NULL,
    diff            text        NOT NULL,
    replay_results  jsonb,
    status          text        NOT NULL
                    CHECK (status IN ('proposed', 'approved', 'rejected', 'superseded')),
    created_at      timestamptz NOT NULL,
    decided_at      timestamptz
);

CREATE TABLE agent.job_runs (
    job_run_id   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job_name     text        NOT NULL,
    mode         text        NOT NULL CHECK (mode IN ('live', 'simulated', 'replay')),
    started_at   timestamptz NOT NULL,
    finished_at  timestamptz,
    status       text        NOT NULL CHECK (status IN ('running', 'success', 'failed', 'skipped')),
    watermark    text,
    error        text,
    tokens       integer,
    cost_usd     numeric(12, 6)
);
CREATE INDEX job_runs_job_started_idx ON agent.job_runs (job_name, started_at);

CREATE TABLE agent.schedule_slots (
    slot_id      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job_name     text        NOT NULL,
    due_at       timestamptz NOT NULL,
    deadline_at  timestamptz NOT NULL,
    status       text        NOT NULL
                 CHECK (status IN ('pending', 'running', 'done', 'missed', 'folded', 'skipped')),
    run_id       bigint REFERENCES agent.runs (run_id),
    resolved_at  timestamptz,
    UNIQUE (job_name, due_at),
    CHECK (deadline_at >= due_at)
);
CREATE INDEX schedule_slots_status_due_idx ON agent.schedule_slots (status, due_at);

CREATE TABLE agent.away_periods (
    away_id   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    start_at  timestamptz NOT NULL,
    end_at    timestamptz NOT NULL,
    note      text,
    CHECK (end_at > start_at)
);
