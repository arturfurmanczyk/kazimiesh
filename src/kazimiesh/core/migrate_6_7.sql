-- Rows of the workshop and of releases may belong to an idea instead of a card. SQLite cannot drop
-- NOT NULL, so each table is built anew. The connection has foreign keys off meanwhile and checks
-- them before the commit; the legacy renaming keeps the references of other tables on the new one.
PRAGMA legacy_alter_table = ON;

ALTER TABLE changes RENAME TO changes_v6;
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
INSERT INTO changes (id, app_id, commit_id, base_commit, card_id, files, tests_passed, review_passed, author_model, reviewer_model, has_migration, risk, path, diff, review, saved_at)
    SELECT id, app_id, commit_id, base_commit, card_id, files, tests_passed, review_passed, author_model, reviewer_model, has_migration, risk, path, diff, review, saved_at FROM changes_v6;
DROP TABLE changes_v6;
CREATE INDEX changes_card ON changes (card_id);
CREATE INDEX changes_idea ON changes (idea_id);
CREATE TRIGGER changes_no_update BEFORE UPDATE ON changes
BEGIN SELECT RAISE (ABORT, 'history is append-only'); END;
CREATE TRIGGER changes_no_delete BEFORE DELETE ON changes
BEGIN SELECT RAISE (ABORT, 'history is append-only'); END;

ALTER TABLE orders RENAME TO orders_v6;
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
INSERT INTO orders (id, card_id, change_id, kind, ordered_at)
    SELECT id, card_id, change_id, kind, ordered_at FROM orders_v6;
DROP TABLE orders_v6;
CREATE TRIGGER orders_no_update BEFORE UPDATE ON orders
BEGIN SELECT RAISE (ABORT, 'history is append-only'); END;
CREATE TRIGGER orders_no_delete BEFORE DELETE ON orders
BEGIN SELECT RAISE (ABORT, 'history is append-only'); END;

ALTER TABLE repairs RENAME TO repairs_v6;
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
INSERT INTO repairs (id, card_id, order_id, started_at, finished_at, reason, attempts, engine_version, prompt_version, model, reviewer_model, review_rejections)
    SELECT id, card_id, order_id, started_at, finished_at, reason, attempts, engine_version, prompt_version, model, reviewer_model, review_rejections FROM repairs_v6;
DROP TABLE repairs_v6;

ALTER TABLE messages RENAME TO messages_v6;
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
INSERT INTO messages (id, topic, card_id, event, code, written_at, sent_at)
    SELECT id, topic, card_id, event, code, written_at, sent_at FROM messages_v6;
DROP TABLE messages_v6;

ALTER TABLE automatic_decisions RENAME TO automatic_decisions_v6;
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
INSERT INTO automatic_decisions (id, app_id, card_id, change_id, result, rules, engine_version, decided_at)
    SELECT id, app_id, card_id, change_id, result, rules, engine_version, decided_at FROM automatic_decisions_v6;
DROP TABLE automatic_decisions_v6;
CREATE INDEX automatic_decisions_card ON automatic_decisions (card_id);
CREATE INDEX automatic_decisions_idea ON automatic_decisions (idea_id);
CREATE TRIGGER automatic_decisions_no_update BEFORE UPDATE ON automatic_decisions
BEGIN SELECT RAISE (ABORT, 'history is append-only'); END;
CREATE TRIGGER automatic_decisions_no_delete BEFORE DELETE ON automatic_decisions
BEGIN SELECT RAISE (ABORT, 'history is append-only'); END;

PRAGMA legacy_alter_table = OFF;

-- A card of an idea waits for its decision at once: there is no draft to check any more.
UPDATE ideas SET status = 'open' WHERE status = 'draft';

-- An idea in building was given to the owner as a file. It is not built as well until the owner asks.
INSERT INTO automatic_decisions (app_id, idea_id, result, rules, engine_version, decided_at)
    SELECT app_id, id, 'asked', '{"built_by_hand": true}', 'conversion', strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
    FROM ideas WHERE status = 'building';
