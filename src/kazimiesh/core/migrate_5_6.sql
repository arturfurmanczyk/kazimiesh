ALTER TABLE fetches ADD COLUMN observations_refused TEXT;
ALTER TABLE model_calls ADD COLUMN idea_id INTEGER;
ALTER TABLE reservations ADD COLUMN idea_id INTEGER;

-- Ideas for growth: what the owner asks for, apart from the repairs. A day without an export is not a
-- day without use, so the days that were heard of are kept beside what was counted on them.
CREATE TABLE observed_days (
    app_id TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('app', 'robot', 'external')),
    day TEXT NOT NULL CHECK (day IS date(day)),
    PRIMARY KEY (app_id, source, day)
) STRICT;

CREATE TABLE observations (
    id INTEGER PRIMARY KEY,
    app_id TEXT NOT NULL,
    source TEXT NOT NULL,
    day TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('step_count', 'action_count', 'check_result', 'metric', 'feedback_count')),
    hour INTEGER,
    name TEXT NOT NULL,
    step TEXT,
    area TEXT,
    device TEXT CHECK (device IN ('phone', 'computer', 'other')),
    outcome TEXT,
    count INTEGER CHECK (count > 0),
    succeeded INTEGER,
    value REAL,
    duration_ms REAL,
    FOREIGN KEY (app_id, source, day) REFERENCES observed_days (app_id, source, day) ON DELETE CASCADE
) STRICT;

CREATE INDEX observations_app_source_day ON observations (app_id, source, day);

CREATE TABLE ideas (
    id INTEGER PRIMARY KEY,
    project TEXT NOT NULL,
    app_id TEXT NOT NULL,
    words TEXT NOT NULL CHECK (length(words) BETWEEN 1 AND 2000),
    status TEXT NOT NULL DEFAULT 'waiting' CHECK (status IN
        ('waiting', 'draft', 'open', 'later', 'talking', 'rejected', 'building', 'measuring', 'closed')),
    stage TEXT CHECK (stage IN ('talk', 'worth', 'requirements', 'build')),
    draft TEXT, -- JSON
    created_at TEXT NOT NULL CHECK (created_at GLOB '????-??-??T??:??:??*Z' AND datetime(created_at) IS NOT NULL),
    hidden_until TEXT CHECK (hidden_until IS date(hidden_until)),
    release_version TEXT,
    release_day TEXT CHECK (release_day IS date(release_day)),
    tries INTEGER NOT NULL DEFAULT 0,
    tried_at TEXT CHECK (tried_at IS NULL OR (tried_at GLOB '????-??-??T??:??:??*Z' AND datetime(tried_at) IS NOT NULL)),
    failure TEXT
) STRICT;

CREATE TABLE idea_decisions (
    id INTEGER PRIMARY KEY,
    idea_id INTEGER NOT NULL REFERENCES ideas (id),
    decision TEXT NOT NULL CHECK (decision IN ('yes', 'talk', 'later', 'no')),
    reason TEXT CHECK (reason IN ('not_the_goal', 'too_expensive', 'weak_evidence', 'already_there', 'bad_idea')),
    note TEXT CHECK (length(note) <= 500),
    decided_at TEXT NOT NULL CHECK (decided_at GLOB '????-??-??T??:??:??*Z' AND datetime(decided_at) IS NOT NULL),
    CHECK ((reason IS NOT NULL) = (decision = 'no'))
) STRICT;

-- The days are empty for what the owner says without numbers.
CREATE TABLE idea_verdicts (
    id INTEGER PRIMARY KEY,
    idea_id INTEGER NOT NULL REFERENCES ideas (id),
    verdict TEXT NOT NULL CHECK (verdict IN ('helped', 'worse', 'no_change', 'not_enough_data')),
    given_by TEXT NOT NULL CHECK (given_by IN ('measured', 'owner')),
    before_value REAL,
    after_value REAL,
    first_day TEXT CHECK (first_day IS date(first_day)),
    last_day TEXT CHECK (last_day IS date(last_day)),
    decided_at TEXT NOT NULL CHECK (decided_at GLOB '????-??-??T??:??:??*Z' AND datetime(decided_at) IS NOT NULL)
) STRICT;

CREATE TRIGGER idea_decisions_no_update BEFORE UPDATE ON idea_decisions
BEGIN SELECT RAISE (ABORT, 'history is append-only'); END;
CREATE TRIGGER idea_decisions_no_delete BEFORE DELETE ON idea_decisions
BEGIN SELECT RAISE (ABORT, 'history is append-only'); END;
CREATE TRIGGER idea_verdicts_no_update BEFORE UPDATE ON idea_verdicts
BEGIN SELECT RAISE (ABORT, 'history is append-only'); END;
CREATE TRIGGER idea_verdicts_no_delete BEFORE DELETE ON idea_verdicts
BEGIN SELECT RAISE (ABORT, 'history is append-only'); END;
