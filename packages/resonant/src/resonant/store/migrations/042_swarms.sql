-- 042 (PER-385): research swarms. A swarm is one piece of research worked on by several runs:
-- who asked, the goal, how its runs are arranged (``arch``), its limits and what it has used,
-- and the folder it writes to in the research repo (``slug``). Its codes (``G1``, ``G2`` ...)
-- come from an AUTOINCREMENT key like run codes (``R<n>``) and are never reused; ``G`` is not
-- an approval-code letter (gate/codes.py), so a swarm code never passes for one. Swarms are
-- never deleted: a cancelled one keeps its rows. ``stop_at`` is UTC. Nothing uses these yet.
CREATE TABLE swarms (
    seq            INTEGER PRIMARY KEY AUTOINCREMENT,
    code           TEXT NOT NULL UNIQUE,
    principal      TEXT NOT NULL,
    goal           TEXT NOT NULL,
    arch           TEXT NOT NULL
                   CHECK (arch IN ('lead', 'board', 'independent', 'tournament')),
    state          TEXT NOT NULL DEFAULT 'pending'
                   CHECK (state IN ('pending', 'running', 'paused', 'concluding', 'done',
                                    'cancelled', 'failed')),
    pause_reason   TEXT CHECK (pause_reason IN ('switch_off', 'usage_reset')),
    max_agents     INTEGER NOT NULL,
    max_seconds    INTEGER,
    stop_at        TEXT,
    max_tokens     INTEGER,
    max_usd        REAL,
    tokens_used    INTEGER NOT NULL DEFAULT 0,
    usd_used       REAL NOT NULL DEFAULT 0,
    active_seconds REAL NOT NULL DEFAULT 0,
    explorer_model TEXT,
    lead_model     TEXT,
    score_cmd      TEXT,                    -- tournament only
    slug           TEXT NOT NULL,
    channel_ref    TEXT,                    -- JSON, like runs.channel_ref
    task_id        TEXT,
    stop_reason    TEXT,
    created_at     TEXT NOT NULL,
    started_at     TEXT,
    ended_at       TEXT,
    updated_at     TEXT NOT NULL
);
CREATE INDEX swarms_state ON swarms (state);

-- The swarm's message board: what each member run is exploring, building and found.
CREATE TABLE swarm_posts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    swarm_code TEXT NOT NULL REFERENCES swarms (code),
    run_code   TEXT NOT NULL,               -- the author
    kind       TEXT NOT NULL
               CHECK (kind IN ('exploring', 'building', 'result', 'critique', 'proposal',
                               'assumption', 'spend')),
    body       TEXT NOT NULL,
    reply_to   INTEGER,
    created_at TEXT NOT NULL
);
CREATE INDEX swarm_posts_swarm ON swarm_posts (swarm_code, id);

-- A run's swarm, its role in it and the model it runs on. NULL for every run outside a swarm
-- and every run before this.
ALTER TABLE runs ADD COLUMN swarm_id TEXT REFERENCES swarms (code);
ALTER TABLE runs ADD COLUMN role TEXT
    CHECK (role IN ('explorer', 'lead', 'sublead', 'verifier', 'synthesis'));
ALTER TABLE runs ADD COLUMN model TEXT;
CREATE INDEX runs_swarm ON runs (swarm_id);
