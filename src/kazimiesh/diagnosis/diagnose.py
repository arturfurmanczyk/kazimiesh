"""Finds the cause of one problem with a model, and does so for the first problems in the queue."""

import json
import logging
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta

from kazimiesh.core import own
from kazimiesh.core.contracts import CardStore, PastFix, ProblemQueue, SignalStore
from kazimiesh.core.settings import AppSettings, Settings
from kazimiesh.core.types import CardDraft, CardStatus, Problem, ProblemState
from kazimiesh.diagnosis.answer import ANSWER_TOOLS, WrongAnswer, card_from_answer, card_without_cause
from kazimiesh.diagnosis.budget import Budget, BudgetReached
from kazimiesh.diagnosis.code import CodeReader
from kazimiesh.diagnosis.measure import describe, highest_promise, least_possible, measure
from kazimiesh.diagnosis.model import Model, ModelError, Reply, Request
from kazimiesh.diagnosis.prompt import NUDGE, TOOLS, TURNS_LEFT, first_message, prompt_version, system_prompt
from kazimiesh.diagnosis.tools import ReadingTools, ToolError

MAX_TURNS = 25
MAX_TOKENS = 8000
MAX_CALLS_PER_TURN = 10
DAYS = 28
MAX_LOOKED_AT = 20  # problems in one run, also those that fail without a cost
PAUSE_DAYS = 13  # after a diagnosis that gave no card

_ACTIVE = (CardStatus.OPEN, CardStatus.LATER, CardStatus.IN_REPAIR, CardStatus.MEASURING)
# Added to every estimate for the parts of a prompt that the service writes itself.
_EXTRA_TOKENS = 1000

_log = logging.getLogger(__name__)


class DiagnosisError(RuntimeError):
    """No card could be made; str() is a reason code."""


def diagnose(
    problem: Problem,
    app: AppSettings,
    signals: SignalStore,
    history: Sequence[PastFix],
    reader: CodeReader,
    model: Model,
    budget: Budget,
    now: datetime,
    *,
    language: str = "en",
    gave_up: Callable[[], None] = lambda: None,
) -> CardDraft:
    """Return a card. Raises BudgetReached, ModelError or DiagnosisError when there is none."""
    if problem.app_id != app.id:
        raise DiagnosisError("wrong_application")
    today = now.astimezone(UTC).date()
    totals = signals.totals(problem, today - timedelta(days=DAYS), today - timedelta(days=1))
    kind = problem.key.kind
    value = measure(kind, totals)
    if not value:
        raise DiagnosisError("no_data")
    if highest_promise(value) < least_possible(kind):
        raise DiagnosisError("too_small")  # no promise could be accepted, so do not pay for an answer
    facts = describe(kind, totals, language)
    tools = ReadingTools(reader)
    talk = _Talk(
        model, budget, problem, now, system_prompt(language), first_message(problem, totals, value, history)
    )

    wrong_answers = missing_answers = 0
    for turns_left in reversed(range(MAX_TURNS)):
        reply = talk.ask()
        if reply.stop in ("refusal", "model_context_window_exceeded"):
            raise DiagnosisError(reply.stop)
        if reply.stop not in ("tool_use", "end_turn"):
            # Cut short or not in the agreed form: thrown away and asked once more.
            missing_answers += 1
        elif not reply.calls:
            missing_answers += 1
            talk.add(reply, NUDGE)
        else:
            # The answer is looked at before the other calls run: lines read in this same turn
            # do not count, because the model has not seen them yet.
            answer = next((call for call in reply.calls if call.name in ANSWER_TOOLS), None)
            refusal = ""
            if answer is not None:
                try:
                    return card_from_answer(
                        answer.name, answer.input, problem=problem, app=app, value=value, facts=facts,
                        reader=reader, tools=tools, language=language,
                    )
                except WrongAnswer as error:
                    wrong_answers += 1
                    refusal = str(error)
            results = []
            for number, call in enumerate(reply.calls):
                failed = True
                if call is answer:
                    text = refusal
                elif call.name in ANSWER_TOOLS:
                    text = "only_one_answer"
                elif number >= MAX_CALLS_PER_TURN:
                    text = "too_many_calls_at_once"
                else:
                    try:
                        text, failed = tools.run(call.name, call.input), False
                    except ToolError as error:
                        text = str(error)
                results.append(
                    {"type": "tool_result", "tool_use_id": call.id, "content": text, "is_error": failed}
                )
            if turns_left <= 3:
                results[-1]["content"] += "\n\n" + TURNS_LEFT.format(turns=turns_left)
            talk.add(reply, results)
        if wrong_answers > 1 or missing_answers > 1:
            break
    gave_up()  # no answer that could be used: the card only asks for data
    return card_without_cause(problem, app, facts, reader, language)


def run(
    app: AppSettings,
    queue: ProblemQueue,
    cards: CardStore,
    signals: SignalStore,
    reader: CodeReader,
    model: Model,
    budget: Budget,
    settings: Settings,
    now: datetime,
    *,
    unavailable: Callable[[], None] = lambda: None,
    slot: datetime | None = None,
    stopped: Callable[[str], None] = lambda reason: None,
) -> int:
    """Diagnose the first problems of one application and return the number of new cards.

    Only one `run` may work on a database at a time; the caller holds the lock. Two at once could
    pass the monthly limit and pay twice for the same problem.

    A problem whose last diagnosis gave no card rests for PAUSE_DAYS, and the next takes its place.
    A failure that cost nothing takes no place either. The run ends when the model service is down.

    `slot` is the weekly time the run belongs to. `problems_per_diagnosis` and the limit of paid
    tries hold for it, however often the run is repeated."""
    slot = now if slot is None else slot
    free = cards.places_left(app.id)
    if free <= 0:
        return 0
    queue.refresh(app.id, now.astimezone(UTC).date())
    known_cards = cards.list()
    with_card = {card.draft.problem_id for card in known_cards if card.status in _ACTIVE}
    cut_off = budget.cut_off()
    resting = {
        problem_id
        for problem_id, called_at in budget.last_calls(app.id, now - timedelta(days=PAUSE_DAYS)).items()
        if problem_id not in cut_off
        and not any(c.draft.problem_id == problem_id and c.created_at >= called_at for c in known_cards)
    }
    taken = budget.paid_problems(app.id, slot)
    most = own.MOST_CARDS if app.own else settings.problems_per_diagnosis
    made = paid = looked_at = 0
    # Resting problems and those with a card are passed over and not counted.
    for problem in queue.top(app.id, MAX_LOOKED_AT + len(with_card | resting)):
        # Asked again each time: a diagnosis takes minutes and costs money.
        if paid == free or looked_at == MAX_LOOKED_AT or cards.places_left(app.id) <= 0:
            break
        if problem.id in resting and problem.id not in with_card:
            continue
        # A problem already paid for this week may be tried again without taking another place.
        full = len(taken) >= most
        if full and problem.id not in taken and problem.id not in with_card:
            continue
        booked = budget.booked
        diagnosis = card_id = None
        reason = "failed"
        answerless: list[bool] = []
        try:
            if problem.id not in with_card:
                looked_at += 1
                diagnosis = budget.begin(app.id, problem.id, slot, now, model=model.name,
                                         prompt=prompt_version(settings.language))
                draft = diagnose(
                    problem, app, signals, cards.history(problem.id), reader, model, budget, now,
                    language=settings.language, gave_up=lambda: answerless.append(True),
                )
                # Not `now`: a card older than its own calls would look like a failure later.
                card_id = cards.create(app.id, draft, budget.moment(now)).id
                made += 1
                reason = "card_no_answer" if answerless else f"card_{draft.kind}"
            # Also for a card whose problem was left in the queue by an interrupted run.
            queue.set_state(problem.id, ProblemState.HAS_CARD)
        except BudgetReached as error:
            _log.warning("diagnosis stopped: %s", error)
            stopped(str(error))
            if diagnosis is not None:
                budget.stop(diagnosis, str(error))
            break
        except (DiagnosisError, ModelError) as error:
            reason = f"model_{error}" if isinstance(error, ModelError) else str(error)
            if isinstance(error, ModelError) and error.service_down:
                _log.warning("diagnosis stopped: %s", error)
                unavailable()
                if diagnosis is not None:
                    budget.stop(diagnosis, reason)
                break
            _log.warning("diagnosis failed: problem %d, %s", problem.id, error)
        except Exception as error:
            # Only the type: the message of an unknown error may contain anything.
            _log.error("diagnosis failed: problem %d, %s", problem.id, type(error).__name__)
        except BaseException:
            if diagnosis is not None:
                budget.stop(diagnosis, "interrupted")
            raise
        # Not after a break above, and not when the process is told to end: then it is made up.
        if diagnosis is not None:
            budget.end(diagnosis, now, reason, card_id)
        if budget.booked > booked:
            paid += 1
            taken.add(problem.id)
    return made


class _Talk:
    """The conversation with the model. It only grows, and knows an upper bound of its size in tokens."""

    def __init__(
        self, model: Model, budget: Budget, problem: Problem, now: datetime, system: str, message: str
    ):
        self._system = system
        self._model = model
        self._budget = budget
        self._problem = problem
        self._now = now
        self._messages: list[dict] = [{"role": "user", "content": message}]
        # A token is at least one byte of UTF-8, so the number of bytes is never too low.
        self._most_tokens = _size([system, TOOLS, message]) + _EXTRA_TOKENS

    def ask(self) -> Reply:
        return self._budget.call(
            self._model,
            Request(self._system, TOOLS, tuple(self._messages), MAX_TOKENS),
            prompt_tokens=self._most_tokens,
            app_id=self._problem.app_id,
            problem_id=self._problem.id,
            now=self._now,
        )

    def add(self, reply: Reply, content: str | list[dict]) -> None:
        if reply.content:
            self._messages.append({"role": "assistant", "content": reply.content})
        self._messages.append({"role": "user", "content": content})
        # From here on the service has counted all but the newest message.
        usage = reply.usage
        self._most_tokens = usage.prompt_tokens + usage.output_tokens + _size(content) + _EXTRA_TOKENS


def _size(content: object) -> int:
    return len(json.dumps(content, ensure_ascii=False).encode("utf-8"))
