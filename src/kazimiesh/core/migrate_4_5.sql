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

-- What the fixed rules said of a card (no change_id) or of a finished change.
CREATE TABLE automatic_decisions (
    id INTEGER PRIMARY KEY,
    app_id TEXT NOT NULL,
    card_id INTEGER NOT NULL REFERENCES cards (id),
    change_id INTEGER REFERENCES changes (id),
    result TEXT NOT NULL CHECK (result IN ('passed', 'asked')),
    rules TEXT NOT NULL, -- JSON: the name of every rule, and whether it was met
    engine_version TEXT NOT NULL,
    decided_at TEXT NOT NULL CHECK (decided_at GLOB '????-??-??T??:??:??*Z' AND datetime(decided_at) IS NOT NULL)
) STRICT;

CREATE INDEX automatic_decisions_card ON automatic_decisions (card_id);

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
