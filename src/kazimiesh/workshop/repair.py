"""From an approved card or idea to a tested and reviewed commit. Nothing is merged or sent anywhere.

The model hands in files as data. Code checks the paths, a new test must fail on the old code, all
tests must pass with the fix, so must the application's checks of style and types where the tester
has some, and another model must say yes to the exact diff. Slow tests, where the tester has some, come
last, for they may take hours. Every result comes
from exit codes and git, never from what a model says about them.

`tests_passed` is no proof against hostile code: it runs in the same process as the tests and can end
it with success. The reviewer and the owner are the barrier against that.

Like the diagnosis, this spends from the monthly limit: the two must not run at the same time on
one database.
"""

import logging
import os
import shutil
import stat
import time
import uuid
from bisect import bisect_left
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from pathlib import Path

from kazimiesh.core.changes import ChangeStore, Material, ReadyChange, Subject, is_migration
from kazimiesh.core.profiles import Profile
from kazimiesh.core.settings import AppSettings, is_closed, is_sensitive
from kazimiesh.core.types import Card, CardKind, CardStatus, NotAllowed, Risk
from kazimiesh.diagnosis.budget import Budget, BudgetReached
from kazimiesh.diagnosis.code import CodeReader, Hiding, holds_private_key, without_line
from kazimiesh.diagnosis.model import Model, ModelError, Reply
from kazimiesh.diagnosis.risk import decide_risk
from kazimiesh.diagnosis.tools import ReadingTools, ToolError
from kazimiesh.growth.types import Idea, IdeaStatus, named_files
from kazimiesh.source import idea_mark
from kazimiesh.workshop import talk
from kazimiesh.workshop.paths import RepoRules, Refused, check
from kazimiesh.workshop.repo import RepoError, WorkCopy
from kazimiesh.workshop.runner import Runner, RunnerError, RunResult

MOST_ATTEMPTS = 3
MAX_TURNS = 30  # of the author, over all attempts
MAX_DIFF_BYTES = 150_000
# How long to wait before a model is asked again after an unusable answer; as many tries in one repair.
_RETRY_WAITS_S = (5, 15)
# With these the tries of this repair are over: nothing that the author writes could help.
_FINAL = ("ready", "base_checks_fail", "base_slow_tests_fail", "secret_files_left_out", "tester_failed")
_AUTHOR_TOKENS = 16_000
_REVIEWER_TOKENS = 4000
_OUTPUT_CHARS = 4000  # of a failed run, for the author
# With these docker says that the engine, the image or the command is at fault.
_DOCKER_FAILED = (125, 126, 127)
_EDIT_HELP = """Nothing was written. Each old_text must stand exactly once in the file as it was before any change of
yours, copied from read_file without line numbers. A line shown with a \\u code or with [cut] cannot be copied: take
other text beside it."""
_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Job:
    """What the workshop is to do, for a card and an idea alike."""

    subject: Subject
    app_id: str
    text: str  # what the author and the reviewer are given, its data already fenced
    risk: Risk
    named: frozenset[str]  # the files the owner was shown
    problem_id: int | None
    records_data: bool = False  # the card only records more, which the owner always sees


def order_of_card(card: Card) -> Job:
    if card.status != CardStatus.IN_REPAIR:
        raise ValueError("only an approved card is repaired")
    return Job(Subject("card", card.id), card.app_id, talk.card_text(card), card.draft.risk,
               frozenset(_named(card)), card.draft.problem_id, card.draft.kind != CardKind.FIX)


def order_of_idea(idea: Idea, profile: Profile | None) -> Job:
    if (idea.status != IdeaStatus.BUILDING or idea.draft is None or idea.release_version is not None
            or idea.release_day is not None):
        raise ValueError("only an idea that is to be built is built")
    return Job(Subject("idea", idea.id), idea.app_id, talk.idea_text(idea, profile.goal if profile else ""),
               idea.draft.risk, named_files(idea.draft), None)


class _NotWanted(Exception):
    """The owner took the yes back while the change was being written."""


class _Halted(Exception):
    """A pause: nothing more is paid for until it is over."""


@dataclass(frozen=True)
class Outcome:
    reason: str  # "ready", or why there is no releasable change
    attempts: int
    change: ReadyChange | None  # as saved
    path: Path | None  # the clone that holds the change; None when there is none
    sensitive_files: tuple[str, ...] = ()
    review_rejections: int = 0  # over all attempts


@dataclass
class _Run:
    job: Job
    app: AppSettings
    rules: RepoRules
    copy: WorkCopy
    folder: Path
    now: datetime
    original: Path  # the code before any change: what the author reads and what edits apply to
    attempts: int = 0
    # The commit on the branch now, with what it passed.
    commit: str | None = None
    tests_passed: bool = False
    review_passed: bool = False
    review: str = ""  # the words of the reviewer
    topics: tuple[str, ...] | None = None  # what it says a change of an idea touches
    stages: int = field(default=0)
    left_out: bool = False  # the tests ran without some file, for it is a secret
    rejections: int = 0
    retries: int = 0  # of unusable answers, of both models


class Workshop:
    def __init__(
        self, budget: Budget, author: Model, reviewer: Model, runner: Runner, store: ChangeStore, work_root: Path,
        progress: Callable[[int, int], None] = lambda attempts, rejections: None,
        sleep: Callable[[float], None] = time.sleep, wanted: Callable[[], bool] = lambda: True,
        halted: Callable[[], bool] = lambda: False,
    ):
        """`progress` is told the attempts and the rejections so far after each attempt, so that they
        are known also of a run that is cut off. `wanted` and `halted` are asked before each call that
        costs."""
        if author.name == reviewer.name:
            raise ValueError("the reviewer must be another model than the author")
        self._budget = budget
        self._author = author
        self._reviewer = reviewer
        self._runner = runner
        self._store = store
        self._progress = progress
        self._sleep = sleep
        self._wanted = wanted
        self._halted = halted
        self._root = Path(work_root).resolve()

    def repair(
        self, job: Card | Job, app: AppSettings, source: Path, base_commit: str, now: datetime,
        rules: RepoRules = RepoRules(),
    ) -> Outcome:
        """Write, test and review the change of `job` on a clone of `source` at `base_commit`.

        A change that reached a commit is saved, releasable or not."""
        if isinstance(job, Card):
            job = order_of_card(job)
        kind, number = job.subject.kind, job.subject.id
        if job.app_id != app.id:
            raise ValueError(f"the {kind} is of another application")
        folder = self._root / app.id / f"{kind}-{number}-{uuid.uuid4().hex[:8]}"
        folder.mkdir(parents=True)
        run = None
        keep = False
        try:
            copy = WorkCopy.create(source, base_commit, folder / "code", f"kazimiesh/{kind}-{number}")
            original = folder / "original"
            copy.export(original, Hiding.of(app))
            run = _Run(job, app, rules, copy, folder, now, original)
            reason = self._attempts(run)
        except BudgetReached as error:
            reason = str(error)
        except _NotWanted:
            reason = "not_wanted"
        except _Halted:
            reason = "paused"
        except ModelError as error:
            reason = f"model_{error}"
        except (RepoError, RunnerError) as error:
            reason = str(error)
        except OSError as error:
            # Only the type: the message may name anything.
            _log.error("repair of %s %d failed: %s", kind, number, type(error).__name__)
            reason = "workshop_failed"
        except BaseException:
            remove(folder)  # told to stop, or a fault of our own
            raise
        try:
            drop = run is None or reason in ("not_wanted", "paused")
            if not drop and kind == "idea" and run.commit is not None and not self._wanted():
                drop, reason = True, "not_wanted"
            change, sensitive = (None, ()) if drop else self._save(run)
            keep = change is not None
        except RepoError as error:
            change, sensitive, reason = None, (), str(error)
        except NotAllowed:
            if kind != "idea":
                raise
            change, sensitive, reason = None, (), "not_wanted"
        finally:
            remove(folder if not keep else folder / "original")
        return Outcome(reason, run.attempts if run else 0, change, folder / "code" if keep else None, sensitive,
                       run.rejections if run else 0)

    def _save(self, run: _Run) -> tuple[ReadyChange | None, tuple[str, ...]]:
        if run.commit is None:
            return None, ()
        run.copy.check_unchanged(run.commit)
        files = run.copy.files(run.commit)
        sensitive = tuple(path for path in files if is_sensitive(path, run.app))
        migration = any(map(is_migration, files))
        change = ReadyChange(
            card_id=run.job.subject.id if run.job.subject.kind == "card" else None,
            idea_id=run.job.subject.id if run.job.subject.kind == "idea" else None, app_id=run.app.id, base_commit=run.copy.base, commit=run.commit,
            files=files, tests_passed=run.tests_passed, review_passed=run.review_passed,
            author_model=self._author.name, reviewer_model=self._reviewer.name,
            has_migration=migration, topics=run.topics,
            risk=Risk.HIGH if sensitive or migration else _risk(run, files),
        )
        material = Material(run.copy.path, run.copy.diff(run.commit), run.review)
        self._store.save(change, self._budget.moment(run.now), material)
        return change, sensitive

    def _attempts(self, run: _Run) -> str:
        # Before anything is paid: with red tests nothing could be shown.
        base = self._test(run)
        # Later these numbers may come from the code of a model, which must not get a paid try again.
        if base.exit_code in _DOCKER_FAILED and not base.timed_out:
            return "tester_failed"
        if base.exit_code != 0:
            return "secret_files_left_out" if run.left_out else "base_tests_fail"
        tools = ReadingTools(CodeReader(run.original, Hiding.of(run.app)))
        system = talk.AUTHOR if run.job.subject.kind == "card" else talk.AUTHOR_IDEA
        author = talk.Talk(
            self._author, self._budget, run.job, run.now, system, talk.AUTHOR_TOOLS,
            talk.task(run.job.text, run.rules, run.app.closed_paths), _AUTHOR_TOKENS,
        )
        reason, silent = "no_submission", 0
        for _ in range(MAX_TURNS):
            reply = self._ask(run, author)
            if reply.stop in ("refusal", "model_context_window_exceeded"):
                return reply.stop
            if reply.stop != "tool_use" or not reply.calls:
                silent += 1
                if silent > 1:
                    return reason
                author.add(reply, _not_run(reply) or "Finish with a call of submit_change.")
                continue
            results = []
            submitted = False
            for call in reply.calls:
                failed = True
                if call.name == talk.SUBMIT["name"] and not submitted:
                    submitted = True
                    run.attempts += 1
                    reason, text = self._attempt(run, call.input)
                    self._progress(run.attempts, run.rejections)
                    if reason in _FINAL or run.attempts == MOST_ATTEMPTS:
                        return reason
                else:
                    try:
                        if submitted:
                            raise ToolError("after_the_submission")
                        text, failed = tools.run(call.name, call.input), False
                    except ToolError as error:
                        text = str(error)
                results.append(
                    {"type": "tool_result", "tool_use_id": call.id, "content": text, "is_error": failed}
                )
            author.add(reply, results)
        return reason

    def _ask(self, run: _Run, conversation: talk.Talk) -> Reply:
        """One turn. An unusable answer is asked for again; every try is booked and within the limit."""
        while True:
            if not self._wanted():
                raise _NotWanted
            if self._halted():
                raise _Halted
            try:
                return conversation.ask()
            except ModelError as error:
                if str(error) != "bad_answer":
                    raise
                # Only the kind: the answer may repeat anything it was shown.
                _log.warning("unusable answer: %s %d, %s", run.job.subject.kind, run.job.subject.id, error.kind or "unknown")
                if run.retries == len(_RETRY_WAITS_S):
                    raise
                self._sleep(_RETRY_WAITS_S[run.retries])
                run.retries += 1

    def _attempt(self, run: _Run, given: object) -> tuple[str, str]:
        """Try one submission. Give the reason code and the text for the author."""
        parsed = talk.submission(given)
        if parsed is None:
            return _refused("bad_submission", "Each file needs one path, and either edits or its whole content.")
        edits, files, tests = parsed
        tree, hiding = run.copy.tree(), Hiding.of(run.app)
        closed = partial(is_closed, app=run.app)
        try:
            # The paths before anything is read: an answer about an edit tells what stands in the file.
            check({**files, **dict.fromkeys(edits, "")}, tests, tree, run.rules, hiding, closed=closed)
            files = {**files, **{path: _edited(run.original, path, pairs) for path, pairs in edits.items()}}
            # Of an edited file the limit counts what the model wrote, not what stood there before.
            sizes = {path: sum(len(new.encode("utf-8", "surrogatepass")) for _, new in pairs)
                     for path, pairs in edits.items()}
            check(files, tests, tree, run.rules, hiding, sizes, closed)
        except Refused as error:
            return _refused(str(error), _EDIT_HELP if str(error).startswith("edit_") else "Nothing was written.")
        run.copy.reset()
        run.commit, run.tests_passed, run.review_passed, run.review, run.topics = None, False, False, "", None
        if any(holds_private_key(place.read_bytes()) for place in map(run.copy.path.joinpath, files) if place.is_file()):
            return _refused("hidden_path", "Nothing was written.")
        new_tests = tuple(tests)

        run.copy.write(tests)
        result = self._test(run, new_tests)
        # Exit code 1 is "tests failed"; anything else did not get to test anything.
        if result.exit_code == 0:
            return _refused("new_test_passes_on_old_code", result.output)
        if result.exit_code != 1 or result.timed_out:
            return _refused("new_test_does_not_run", result.output)

        run.copy.write(files)
        run.commit = run.copy.commit(_message(run.job))
        for selection in (new_tests, ()):
            result = self._test(run, selection)
            if result.exit_code != 0 or result.timed_out:
                return _refused("tests_fail", result.output)
        run.tests_passed = True
        refused = self._checks(run) or self._review(run) or self._slow(run)
        return refused or ("ready", "")

    def _slow(self, run: _Run) -> tuple[str, str] | None:
        """Run the tests that the application's usual command leaves out; None: all passed."""
        slow = getattr(self._runner, "slow", None)
        if slow is None:
            return None
        # Not before they passed: a tester that breaks down here must not leave a releasable change.
        run.tests_passed = False
        run.stages += 1
        stage = run.folder / f"stage-{run.stages}"
        try:
            run.left_out = run.copy.export(stage, Hiding.of(run.app))
            results = slow(stage)
        finally:
            remove(stage)
        failed = next((i for i, result in enumerate(results) if result.exit_code != 0 or result.timed_out), None)
        if failed is None:
            run.tests_passed = True
            return None
        if results[failed].exit_code == 125:  # the docker engine
            return "tester_failed", ""
        # They were not run before the change, for the time they take. What fails without it too may be
        # an old fault or the rest of this problem: only the owner can tell.
        base = slow(run.original, failed)
        if any(result.exit_code == 125 for result in base):
            return "tester_failed", ""
        if any(result.exit_code != 0 or result.timed_out for result in base):
            _log.warning("slow tests fail without the change: %s %d, part %d, %s", run.job.subject.kind,
                         run.job.subject.id, failed,
                         "out of time" if any(result.timed_out for result in base) else "failed")
            return "secret_files_left_out" if run.left_out else "base_slow_tests_fail", ""
        return _refused("slow_tests_fail", results[failed].output)

    def _checks(self, run: _Run) -> tuple[str, str] | None:
        """Run the application's checks of style and types on the changed files; None: all passed."""
        check = getattr(self._runner, "check", None)
        if check is None:
            return None
        files = run.copy.files(run.commit)
        run.stages += 1
        stage = run.folder / f"stage-{run.stages}"
        try:
            run.copy.export(stage, Hiding.of(run.app))
            results = check(stage, files)
        finally:
            remove(stage)
        failed = [i for i, result in enumerate(results) if result.exit_code != 0 or result.timed_out]
        if not failed:
            return None
        codes = {results[i].exit_code for i in failed}
        if 125 in codes:  # the docker engine
            return "tester_failed", ""
        # What fails without the change too is for the owner to mend, not for the author.
        tree = run.copy.tree()
        before = [p for p in files if p in tree] or sorted(p for p in run.job.named if p in tree)
        if before:
            base = check(run.original, before)
            broken = any(base[i].exit_code != 0 or base[i].timed_out for i in failed)
        else:
            broken = bool(codes & {126, 127})  # the command cannot start
        if broken:
            _log.warning("checks fail without the change: %s %d, check settings of the tester",
                         run.job.subject.kind, run.job.subject.id)
            return "base_checks_fail", ""
        share = _OUTPUT_CHARS // len(failed)
        return _refused("checks_fail", "\n".join(results[i].output[-share:] for i in failed))

    def _test(self, run: _Run, selection: Sequence[str] = ()) -> RunResult:
        run.stages += 1
        stage = run.folder / f"stage-{run.stages}"
        try:
            run.left_out = run.copy.export(stage, Hiding.of(run.app))
            return self._runner.run(stage, (*run.rules.command, *selection))
        finally:
            remove(stage)

    def _review(self, run: _Run) -> tuple[str, str] | None:
        """Ask the other model; None: it said yes."""
        diff = run.copy.diff(run.commit)
        if len(diff.encode("utf-8")) > MAX_DIFF_BYTES:
            return _refused("diff_too_large", "Change less.")
        idea = run.job.subject.kind == "idea"
        system, verdict = (talk.REVIEWER_IDEA, talk.VERDICT_IDEA) if idea else (talk.REVIEWER, talk.VERDICT)
        reviewer = talk.Talk(
            self._reviewer, self._budget, run.job, run.now, system, (verdict,),
            f"{run.job.text}\n\nThe diff:\n{talk.quote(diff)}", _REVIEWER_TOKENS,
        )
        reply = self._ask(run, reviewer)
        if idea:
            approved, why, run.topics = talk.idea_yes(reply)
        else:
            approved, why = talk.yes(reply)
        run.review = why
        if not approved:
            run.rejections += 1
            return _refused("review_rejected", why)
        run.review_passed = True
        return None


def _message(job: Job) -> str:
    if job.subject.kind == "card":
        return f"Fix card {job.subject.id}"
    # The same line as the builder of an idea is asked for, so that the running code shows it.
    return f"Build idea {job.subject.id}\n\n{idea_mark(job.app_id, job.subject.id)}"


def _risk(run: _Run, files: Sequence[str]) -> Risk:
    """The card was judged by the files it names; the change may have touched others."""
    changed = [path for path in files if not run.rules.is_test(path)]
    # What is recorded may be personal data, so the owner always sees a change that records more.
    known = not run.job.records_data and run.job.named.issuperset(changed)
    opinion = max(run.job.risk, Risk.LOW if known else Risk.MEDIUM, key=list(Risk).index)
    return decide_risk(run.app, CodeReader(run.copy.path, Hiding.of(run.app)), changed, (),
                       changes_existing_test=False, opinion=opinion)


def _named(card: Card) -> set[str]:
    """Give the files that the card names."""
    draft = card.draft
    named = {line[2:].split(" (")[0] for line in draft.fix.splitlines() if line.startswith("- ")}
    named.add(without_line(draft.cause_location or ""))
    return named


def _edited(root: Path, path: str, pairs: Sequence[tuple[str, str]]) -> str:
    """Give the text of a file, whose path was checked, after the edits."""
    try:
        text = root.joinpath(path).read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        raise Refused("edit_not_found") from None
    for old, new in pairs:
        text = _replaced(text, old, new)
    return text


def _replaced(text: str, old: str, new: str) -> str:
    """Put `new` in the place of `old`, which must stand once. The author sees and writes plain ends
    of lines; a file may have those of Windows, or both."""
    plain, old, new = (part.replace("\r\n", "\n") for part in (text, old, new))
    found = plain.count(old)
    if found != 1:
        raise Refused("edit_not_unique" if found else "edit_not_found")
    first = plain.index(old)
    last = first + len(old)
    # Where in `plain` an end of line stands that has a "\r" in `text`.
    windows, before = [], 0
    for place, line in enumerate(text.split("\r\n")[:-1]):
        before += len(line)
        windows.append(before + place)
    start, end = (i + bisect_left(windows, i) for i in (first, last))
    # The new text takes the end of line of what it replaces, else of the line it stands in.
    near = plain.find("\n", first)
    if near < 0:
        near = plain.rfind("\n", 0, first)
    if near in windows:
        new = new.replace("\n", "\r\n")
    return text[:start] + new + text[end:]


def _refused(reason: str, detail: str) -> tuple[str, str]:
    return reason, f"{reason}\n{talk.quote(detail[-_OUTPUT_CHARS:])}"


def _not_run(reply: Reply) -> list[dict]:
    """Answer the calls of a reply that was cut short, which the service requires."""
    blocks = reply.content if isinstance(reply.content, list) else []
    ids = [getattr(block, "id", None) for block in blocks if getattr(block, "type", None) == "tool_use"]
    return [{"type": "tool_result", "tool_use_id": i, "content": "cut_short", "is_error": True} for i in ids]


def remove(folder: Path) -> None:
    """Remove a folder of the workshop. Links in it are removed, never followed."""

    def writable(function, path, _):
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)  # git's objects on Windows
        function(path)

    if folder.exists():
        shutil.rmtree(folder, onexc=writable)
