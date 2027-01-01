-- Schema version 7. A change here needs a script migrate_N_M.sql as well.
-- Days are ISO text, times are UTC ISO text ending in Z.
-- The CHECK lists repeat the values of the enums in types.py.

CREATE TABLE fetches (
    id INTEGER PRIMARY KEY,
    app_id TEXT NOT NULL,
    fetched_at TEXT NOT NULL CHECK (fetched_at GLOB '????-??-??T??:??:??*Z' AND datetime(fetched_at) IS NOT NULL),
    service_version TEXT,
    first_day TEXT CHECK (first_day IS date(first_day)),
    last_day TEXT CHECK (last_day IS date(last_day)),
    row_count INTEGER NOT NULL,
    rejected TEXT NOT NULL,
    error TEXT,
    observations_refused TEXT -- JSON: why, and how many
) STRICT;

CREATE TABLE covered_days (
    app_id TEXT NOT NULL,
    day TEXT NOT NULL CHECK (day IS date(day)),
    fetch_id INTEGER NOT NULL REFERENCES fetches (id),
    PRIMARY KEY (app_id, day)
) STRICT;

CREATE TABLE signals (
    id INTEGER PRIMARY KEY,
    app_id TEXT NOT NULL,
    day TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('daily_count', 'error_count')),
    hour INTEGER,
    operation TEXT,
    channel TEXT,
    error_type TEXT,
    level TEXT,
    module TEXT,
    code_location TEXT,
    count INTEGER NOT NULL CHECK (count > 0),
    avg_duration_ms REAL,
    distinct_items INTEGER,
    FOREIGN KEY (app_id, day) REFERENCES covered_days (app_id, day) ON DELETE CASCADE
) STRICT;

CREATE INDEX signals_app_day ON signals (app_id, day);

CREATE TABLE problems (
    id INTEGER PRIMARY KEY,
    app_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('error_rate', 'error_volume', 'repeated_work')),
    operation TEXT,
    error_type TEXT,
    module TEXT,
    code_location TEXT,
    level TEXT,
    state TEXT NOT NULL DEFAULT 'queued' CHECK (state IN ('queued', 'has_card', 'rejected', 'solved', 'manual')),
    failed_fixes INTEGER NOT NULL DEFAULT 0,
    rejected_measure REAL,
    first_seen TEXT NOT NULL CHECK (first_seen IS date(first_seen)),
    UNIQUE (app_id, fingerprint)
) STRICT;

CREATE TABLE cards (
    id INTEGER PRIMARY KEY,
    app_id TEXT NOT NULL,
    problem_id INTEGER NOT NULL REFERENCES problems (id),
    kind TEXT NOT NULL CHECK (kind IN ('fix', 'needs_data')),
    evidence TEXT NOT NULL,
    cause TEXT,
    cause_location TEXT,
    confidence TEXT CHECK (confidence IN ('low', 'medium', 'high')),
    fix TEXT NOT NULL,
    risk TEXT NOT NULL CHECK (risk IN ('low', 'medium', 'high')),
    promise_target REAL,
    promise_days INTEGER,
    status TEXT NOT NULL DEFAULT 'open'
        CHECK (status IN ('open', 'later', 'rejected', 'in_repair', 'measuring', 'closed')),
    language TEXT NOT NULL DEFAULT 'en' CHECK (language IN ('en', 'pl')),
    announced INTEGER NOT NULL DEFAULT 0 CHECK (announced IN (0, 1)), -- the owner was told it waits
    created_at TEXT NOT NULL CHECK (created_at GLOB '????-??-??T??:??:??*Z' AND datetime(created_at) IS NOT NULL),
    hidden_until TEXT CHECK (hidden_until IS date(hidden_until)),
    release_version TEXT,
    release_day TEXT CHECK (release_day IS date(release_day)),
    reminded_at TEXT CHECK (reminded_at IS NULL OR (reminded_at GLOB '????-??-??T??:??:??*Z' AND datetime(reminded_at) IS NOT NULL))
) STRICT;

CREATE UNIQUE INDEX cards_one_active_per_problem ON cards (problem_id)
    WHERE status IN ('open', 'later', 'in_repair', 'measuring');

CREATE TABLE decisions (
    id INTEGER PRIMARY KEY,
    card_id INTEGER NOT NULL REFERENCES cards (id),
    decision TEXT NOT NULL CHECK (decision IN ('yes', 'no', 'later')),
    reason TEXT CHECK (reason IN ('wrong_cause', 'not_a_problem', 'not_worth_it', 'already_fixed')),
    decided_at TEXT NOT NULL CHECK (decided_at GLOB '????-??-??T??:??:??*Z' AND datetime(decided_at) IS NOT NULL),
    note TEXT CHECK (note IS NULL OR (decision = 'no' AND length(note) <= 500)),
    CHECK ((reason IS NOT NULL) = (decision = 'no'))
) STRICT;

CREATE TABLE cause_ratings (
    id INTEGER PRIMARY KEY,
    card_id INTEGER NOT NULL REFERENCES cards (id),
    rating TEXT NOT NULL CHECK (rating IN ('yes', 'no', 'unknown')),
    rated_at TEXT NOT NULL CHECK (rated_at GLOB '????-??-??T??:??:??*Z' AND datetime(rated_at) IS NOT NULL),
    note TEXT CHECK (length(note) <= 500)
) STRICT;

CREATE TABLE verdicts (
    id INTEGER PRIMARY KEY,
    card_id INTEGER NOT NULL REFERENCES cards (id),
    verdict TEXT NOT NULL CHECK (verdict IN ('helped', 'worse', 'no_change', 'not_enough_data')),
    before_value REAL,
    after_value REAL,
    before_calls INTEGER,
    after_calls INTEGER,
    first_day TEXT NOT NULL CHECK (first_day IS date(first_day)),
    last_day TEXT NOT NULL CHECK (last_day IS date(last_day)),
    final INTEGER NOT NULL CHECK (final IN (0, 1)),
    decided_at TEXT NOT NULL CHECK (decided_at GLOB '????-??-??T??:??:??*Z' AND datetime(decided_at) IS NOT NULL)
) STRICT;

CREATE TABLE model_calls (
    id INTEGER PRIMARY KEY,
    app_id TEXT NOT NULL,
    problem_id INTEGER,
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cost_microusd INTEGER NOT NULL CHECK (cost_microusd >= 0),
    called_at TEXT NOT NULL CHECK (called_at GLOB '????-??-??T??:??:??*Z' AND datetime(called_at) IS NOT NULL),
    diagnosis_id INTEGER,
    repair_id INTEGER,
    idea_id INTEGER
) STRICT;

-- The scheduled jobs that have started. finished_at stays empty when the process died.
CREATE TABLE runs (
    id INTEGER PRIMARY KEY,
    job TEXT NOT NULL CHECK (job IN ('night', 'week')),
    started_at TEXT NOT NULL CHECK (started_at GLOB '????-??-??T??:??:??*Z' AND datetime(started_at) IS NOT NULL),
    finished_at TEXT CHECK (finished_at IS NULL OR (finished_at GLOB '????-??-??T??:??:??*Z' AND datetime(finished_at) IS NOT NULL)),
    failure TEXT -- why a finished run does not count as done
) STRICT;

-- The highest cost of a model call that is under way, committed before it is sent. It is
-- replaced by the call's row when the answer comes; what stays counts as spent.
CREATE TABLE reservations (
    id INTEGER PRIMARY KEY,
    app_id TEXT NOT NULL,
    problem_id INTEGER,
    cost_microusd INTEGER NOT NULL CHECK (cost_microusd >= 0),
    called_at TEXT NOT NULL CHECK (called_at GLOB '????-??-??T??:??:??*Z' AND datetime(called_at) IS NOT NULL),
    diagnosis_id INTEGER,
    repair_id INTEGER,
    idea_id INTEGER
) STRICT;

-- A diagnosis that was started. Without an end it was cut off, by a restart for one, and its
-- calls do not make the problem rest.
CREATE TABLE diagnoses (
    id INTEGER PRIMARY KEY,
    app_id TEXT NOT NULL,
    problem_id INTEGER NOT NULL,
    slot TEXT NOT NULL, -- the weekly time it belongs to
    calls INTEGER NOT NULL DEFAULT 0, -- paid ones, and those still under way
    started_at TEXT NOT NULL CHECK (started_at GLOB '????-??-??T??:??:??*Z' AND datetime(started_at) IS NOT NULL),
    ended_at TEXT CHECK (ended_at IS NULL OR (ended_at GLOB '????-??-??T??:??:??*Z' AND datetime(ended_at) IS NOT NULL)),
    engine_version TEXT,
    prompt_version TEXT,
    model TEXT,
    reason TEXT, -- how it ended; empty while it runs or when the process died
    card_id INTEGER
) STRICT;

-- How the last try of a week went for an application. Without a failure it is not run again.
CREATE TABLE week_apps (
    slot TEXT NOT NULL,
    app_id TEXT NOT NULL,
    failure TEXT,
    PRIMARY KEY (slot, app_id)
) STRICT;

-- A change made by the workshop, bound to its commit. The diff is what git made of the two commits.
CREATE TABLE changes (
    id INTEGER PRIMARY KEY,
    app_id TEXT NOT NULL,
    commit_id TEXT NOT NULL CHECK (length(commit_id) = 40),
    base_commit TEXT NOT NULL CHECK (length(base_commit) = 40),
    card_id INTEGER REFERENCES cards (id),
    idea_id INTEGER REFERENCES ideas (id), -- a row belongs to a card or to an idea, never to both
    files TEXT NOT NULL, -- JSON
    tests_passed INTEGER NOT NULL CHECK (tests_passed IN (0, 1)),
    review_passed INTEGER NOT NULL CHECK (review_passed IN (0, 1)),
    author_model TEXT NOT NULL,
    reviewer_model TEXT NOT NULL,
    has_migration INTEGER NOT NULL CHECK (has_migration IN (0, 1)),
    risk TEXT NOT NULL CHECK (risk IN ('low', 'medium', 'high')),
    path TEXT NOT NULL, -- the clone that holds the commit
    diff TEXT NOT NULL,
    review TEXT NOT NULL,
    topics TEXT, -- JSON; of a change of an idea, what the reviewer says it touches
    saved_at TEXT NOT NULL CHECK (saved_at GLOB '????-??-??T??:??:??*Z' AND datetime(saved_at) IS NOT NULL),
    UNIQUE (app_id, commit_id),
    CHECK ((card_id IS NULL) <> (idea_id IS NULL))
) STRICT;

CREATE INDEX changes_card ON changes (card_id);
CREATE INDEX changes_idea ON changes (idea_id);

-- What the owner said after the first yes: about one commit, or (again) that the workshop is to
-- write another fix for the card.
CREATE TABLE orders (
    id INTEGER PRIMARY KEY,
    card_id INTEGER REFERENCES cards (id),
    idea_id INTEGER REFERENCES ideas (id),
    change_id INTEGER REFERENCES changes (id),
    kind TEXT NOT NULL CHECK (kind IN ('approve', 'reject', 'roll_back', 'again')),
    ordered_at TEXT NOT NULL CHECK (ordered_at GLOB '????-??-??T??:??:??*Z' AND datetime(ordered_at) IS NOT NULL),
    CHECK ((change_id IS NULL) = (kind = 'again')),
    CHECK ((card_id IS NULL) <> (idea_id IS NULL))
) STRICT;

CREATE TABLE release_steps (
    id INTEGER PRIMARY KEY,
    change_id INTEGER NOT NULL REFERENCES changes (id),
    step TEXT NOT NULL CHECK (step IN
        ('merging', 'merged', 'deployed', 'healthy', 'rolling_back', 'rolled_back', 'failed')),
    recorded_at TEXT NOT NULL CHECK (recorded_at GLOB '????-??-??T??:??:??*Z' AND datetime(recorded_at) IS NOT NULL)
) STRICT;

CREATE INDEX release_steps_change ON release_steps (change_id);

-- What the last try of the release part gave, a code or nothing. A state, no history.
CREATE TABLE release_tries (
    change_id INTEGER PRIMARY KEY REFERENCES changes (id),
    code TEXT,
    last_order INTEGER NOT NULL, -- the newest order that was dealt with
    tried_at TEXT NOT NULL CHECK (tried_at GLOB '????-??-??T??:??:??*Z' AND datetime(tried_at) IS NOT NULL)
) STRICT;

-- The runs of the workshop. finished_at stays empty when the process died.
CREATE TABLE repairs (
    id INTEGER PRIMARY KEY,
    card_id INTEGER REFERENCES cards (id),
    idea_id INTEGER REFERENCES ideas (id),
    order_id INTEGER NOT NULL, -- the order "again" that it follows, or 0
    started_at TEXT NOT NULL CHECK (started_at GLOB '????-??-??T??:??:??*Z' AND datetime(started_at) IS NOT NULL),
    finished_at TEXT CHECK (finished_at IS NULL OR (finished_at GLOB '????-??-??T??:??:??*Z' AND datetime(finished_at) IS NOT NULL)),
    reason TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    engine_version TEXT,
    prompt_version TEXT,
    model TEXT,
    reviewer_model TEXT,
    review_rejections INTEGER,
    CHECK ((card_id IS NULL) <> (idea_id IS NULL))
) STRICT;

-- Messages to the owner, each written down before it is sent and sent until it arrives.
CREATE TABLE messages (
    id INTEGER PRIMARY KEY,
    topic TEXT NOT NULL UNIQUE, -- the same message comes once
    card_id INTEGER,
    idea_id INTEGER REFERENCES ideas (id),
    event TEXT NOT NULL,
    code TEXT,
    written_at TEXT NOT NULL CHECK (written_at GLOB '????-??-??T??:??:??*Z' AND datetime(written_at) IS NOT NULL),
    sent_at TEXT CHECK (sent_at IS NULL OR (sent_at GLOB '????-??-??T??:??:??*Z' AND datetime(sent_at) IS NOT NULL)),
    CHECK ((card_id IS NULL) <> (idea_id IS NULL))
) STRICT;

CREATE TRIGGER decisions_no_update BEFORE UPDATE ON decisions
BEGIN SELECT RAISE (ABORT, 'history is append-only'); END;
CREATE TRIGGER decisions_no_delete BEFORE DELETE ON decisions
BEGIN SELECT RAISE (ABORT, 'history is append-only'); END;

CREATE TRIGGER cause_ratings_no_update BEFORE UPDATE ON cause_ratings
BEGIN SELECT RAISE (ABORT, 'history is append-only'); END;
CREATE TRIGGER cause_ratings_no_delete BEFORE DELETE ON cause_ratings
BEGIN SELECT RAISE (ABORT, 'history is append-only'); END;

CREATE TRIGGER verdicts_no_update BEFORE UPDATE ON verdicts
BEGIN SELECT RAISE (ABORT, 'history is append-only'); END;
CREATE TRIGGER verdicts_no_delete BEFORE DELETE ON verdicts
BEGIN SELECT RAISE (ABORT, 'history is append-only'); END;

CREATE TRIGGER model_calls_no_update BEFORE UPDATE ON model_calls
BEGIN SELECT RAISE (ABORT, 'history is append-only'); END;
CREATE TRIGGER model_calls_no_delete BEFORE DELETE ON model_calls
BEGIN SELECT RAISE (ABORT, 'history is append-only'); END;

CREATE TRIGGER changes_no_update BEFORE UPDATE ON changes
BEGIN SELECT RAISE (ABORT, 'history is append-only'); END;
CREATE TRIGGER changes_no_delete BEFORE DELETE ON changes
BEGIN SELECT RAISE (ABORT, 'history is append-only'); END;

CREATE TRIGGER orders_no_update BEFORE UPDATE ON orders
BEGIN SELECT RAISE (ABORT, 'history is append-only'); END;
CREATE TRIGGER orders_no_delete BEFORE DELETE ON orders
BEGIN SELECT RAISE (ABORT, 'history is append-only'); END;

CREATE TRIGGER release_steps_no_update BEFORE UPDATE ON release_steps
BEGIN SELECT RAISE (ABORT, 'history is append-only'); END;
CREATE TRIGGER release_steps_no_delete BEFORE DELETE ON release_steps
BEGIN SELECT RAISE (ABORT, 'history is append-only'); END;

-- The owner has stopped an application, or let it go on. The newest row holds.
CREATE TABLE app_pauses (
    id INTEGER PRIMARY KEY,
    app_id TEXT NOT NULL,
    paused INTEGER NOT NULL CHECK (paused IN (0, 1)),
    changed_by TEXT NOT NULL CHECK (length(trim(changed_by)) BETWEEN 1 AND 100),
    changed_at TEXT NOT NULL CHECK (changed_at GLOB '????-??-??T??:??:??*Z' AND datetime(changed_at) IS NOT NULL)
) STRICT;

-- When small fixes may go on without a question. The newest row holds, until a release after
-- `after_step` or a verdict after `after_verdict` went wrong: then only the owner switches it on again.
CREATE TABLE automation_switches (
    id INTEGER PRIMARY KEY,
    app_id TEXT NOT NULL,
    switched_on INTEGER NOT NULL CHECK (switched_on IN (0, 1)),
    switched_by TEXT NOT NULL CHECK (switched_by IN ('owner', 'settings')),
    after_step INTEGER NOT NULL,
    after_verdict INTEGER NOT NULL,
    switched_at TEXT NOT NULL CHECK (switched_at GLOB '????-??-??T??:??:??*Z' AND datetime(switched_at) IS NOT NULL)
) STRICT;

-- What the fixed rules said of a card or an idea (no change_id), or of a finished change.
CREATE TABLE automatic_decisions (
    id INTEGER PRIMARY KEY,
    app_id TEXT NOT NULL,
    card_id INTEGER REFERENCES cards (id),
    idea_id INTEGER REFERENCES ideas (id),
    change_id INTEGER REFERENCES changes (id),
    result TEXT NOT NULL CHECK (result IN ('passed', 'asked')),
    rules TEXT NOT NULL, -- JSON: the name of every rule, and whether it was met
    engine_version TEXT NOT NULL,
    decided_at TEXT NOT NULL CHECK (decided_at GLOB '????-??-??T??:??:??*Z' AND datetime(decided_at) IS NOT NULL),
    CHECK ((card_id IS NULL) <> (idea_id IS NULL))
) STRICT;

CREATE INDEX automatic_decisions_card ON automatic_decisions (card_id);
CREATE INDEX automatic_decisions_idea ON automatic_decisions (idea_id);

CREATE TRIGGER app_pauses_no_update BEFORE UPDATE ON app_pauses
BEGIN SELECT RAISE (ABORT, 'history is append-only'); END;
CREATE TRIGGER app_pauses_no_delete BEFORE DELETE ON app_pauses
BEGIN SELECT RAISE (ABORT, 'history is append-only'); END;
CREATE TRIGGER automation_switches_no_update BEFORE UPDATE ON automation_switches
BEGIN SELECT RAISE (ABORT, 'history is append-only'); END;
CREATE TRIGGER automation_switches_no_delete BEFORE DELETE ON automation_switches
BEGIN SELECT RAISE (ABORT, 'history is append-only'); END;
CREATE TRIGGER automatic_decisions_no_update BEFORE UPDATE ON automatic_decisions
BEGIN SELECT RAISE (ABORT, 'history is append-only'); END;
CREATE TRIGGER automatic_decisions_no_delete BEFORE DELETE ON automatic_decisions
BEGIN SELECT RAISE (ABORT, 'history is append-only'); END;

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
