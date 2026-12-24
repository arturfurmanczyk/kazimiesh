"""`python -m platnerz demo`: a panel over invented data, made by the real engine.

The last three months of an invented shop are played through: the exports are stored, the
diagnosis runs with a scripted model, the owner's answers are filled in and the releases are
measured. Everything lives in a temporary folder that is removed at the end, so demo data
cannot reach a real database. Nothing is sent anywhere.
"""

import secrets
import signal
import sqlite3
import tempfile
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, time, timedelta
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit

from argon2 import PasswordHasher

from platnerz import service
from platnerz.cards.store import SqliteCards, load_problem
from platnerz.core.db import connect
from platnerz.core.export import parse_export
from platnerz.core.settings import AppSettings, Settings, Source
from platnerz.core.types import CardStatus, CauseRating, Decision
from platnerz.demo.model import Answer, ScriptedModel, ask, fix
from platnerz.demo.world import calls, export, logged
from platnerz.nightly import night, week
from platnerz.signals.queue import SqliteQueue
from platnerz.signals.store import SqliteSignals
from platnerz.web.app import WebConfig, create_app

_CODE = Path(__file__).parent / "app"
# Days before today: the first diagnosis, and the release that followed it.
_DIAGNOSED = 62
_RELEASED = 60
_HISTORY = 30  # days of signals before the diagnosis


def demo(env: Mapping[str, str], clock: Callable[[], datetime]) -> int:
    """Build the demo and serve its panel until the process is asked to stop."""
    port = int(env.get("PLATNERZ_PORT") or 8000)
    address = env.get("PLATNERZ_PUBLIC_URL") or f"http://localhost:{port}"
    parts = urlsplit(address)
    if parts.scheme != "http" or parts.hostname != "localhost":
        raise service.ConfigError("PLATNERZ_PUBLIC_URL: the demo opens only at http://localhost")
    language = service.language(env)
    password = secrets.token_urlsafe(12)
    with tempfile.TemporaryDirectory(prefix="platnerz-demo-") as folder:
        conn, settings = build(Path(folder), clock(), language)
        try:
            cards = SqliteCards(conn, SqliteQueue(conn, settings), settings)
            web = WebConfig(PasswordHasher().hash(password), address, secure_cookies=False, demo=True)
            app = create_app(cards, web, clock, problem_of=partial(load_problem, conn))
            # The server raises the signal once more when it has stopped; the folder must go first.
            signal.signal(signal.SIGTERM, lambda signum, frame: None)
            print(f"\nDEMO with invented data.\nOpen:     {address}\nPassword: {password}\n"
                  "Stop it with Ctrl+C.\n", flush=True)
            service.run_server(app, env)
        except KeyboardInterrupt:
            pass
        finally:
            conn.close()
    return service.OK


def build(
    folder: Path, now: datetime, language: str = "en"
) -> tuple[sqlite3.Connection, Settings]:
    """Make a new database in an empty folder and play the story of the demo shop into it."""
    app = AppSettings("demo-shop", "Demo shop", Source("demo-shop.invalid", "platnerz"), str(_CODE),
                      release_by="date", expected_codes=("forbidden",))
    settings = Settings(apps=(app,), max_open_cards=5, problems_per_diagnosis=5,
                        language=language)
    conn = connect(folder / "demo.db")
    queue = SqliteQueue(conn, settings)
    cards = SqliteCards(conn, queue, settings)

    today = now.astimezone(UTC).date()
    diagnosed = today - timedelta(days=_DIAGNOSED)
    released = today - timedelta(days=_RELEASED)
    rows = partial(_rows, released=released)
    morning = datetime.combine(diagnosed, time(5), UTC)

    SqliteSignals(conn).save(app.id, parse_export(export(diagnosed, _HISTORY, rows)), morning)
    week(settings, conn, ScriptedModel(_answers(language)), morning)

    by_problem = {}
    for card in cards.list():
        key = load_problem(conn, card.draft.problem_id).key
        by_problem[key.operation or key.error_type] = card
    later = morning + timedelta(hours=4)
    # The search card and the report card are left waiting.
    for name in ("KeyError", "coupon.apply", "thumbnail.make"):
        cards.decide(by_problem[name].id, Decision.YES, later)
    cards.rate_cause(by_problem["KeyError"].id, CauseRating.YES, later)
    for name in ("KeyError", "coupon.apply"):
        cards.set_release(by_problem[name].id, day=released)

    since = export(today, _DIAGNOSED, rows)
    night(settings, conn, lambda _: lambda: since, now)
    if len(cards.list(CardStatus.CLOSED)) != 2 or len(cards.list(CardStatus.OPEN)) != 2:
        raise RuntimeError("demo_incomplete")
    return conn, settings


def _rows(day: date, *, released: date) -> list[dict]:
    fixed = day >= released
    return [
        # Still failing: a card waits for the owner.
        *calls(day, "search.query", 230),
        *calls(day, "search.query", 20, "internal_error"),
        # Failing with no visible cause: the card asks for data.
        *calls(day, "report.build", 40, channel="job"),
        *calls(day, "report.build", 6, "timeout", channel="job"),
        # Approved, never released: the card stays in repair.
        *calls(day, "thumbnail.make", 360, channel="job", distinct_items=12),
        # Fixed by the release: the card is closed with "helped".
        *calls(day, "cart.add", 400),
        *logged(day, "KeyError", f"shop/cart.py:{_line('cart.py', 'line[\"discount\"]')}", 0 if fixed else 3),
        # Nobody used coupons after the release, so nothing can be said about the fix.
        *calls(day, "coupon.apply", 0 if fixed else 60),
        *calls(day, "coupon.apply", 0 if fixed else 6, "internal_error"),
        # Refusing access is correct behaviour and never a problem.
        *calls(day, "account.open", 90),
        *calls(day, "account.open", 10, "forbidden"),
    ]


def _line(name: str, text: str) -> int:
    """The number of the line of the demo shop that holds `text`, so it is never out of date."""
    source = (_CODE / "shop" / name).read_text(encoding="utf-8").splitlines()
    return next(number for number, line in enumerate(source, 1) if text in line)


# The texts of the scripted model: evidence, cause and change of every problem.
_SAID = {
    "en": {
        "search.query": (
            "The search reads the first hit without asking whether there is one.",
            "A search with no results is not expected.",
            "Return an empty list when the provider finds nothing, and add a test for it.",
        ),
        "report.build": (
            "The code of the shop holds nothing that builds reports.",
            "Record how long each step of building a report takes and which step ran out of"
            " time. Record no personal data.",
        ),
        "KeyError": (
            "The line total reads a discount that not every product has.",
            "A product without a discount breaks the price of the cart.",
            "Take a missing discount as 0, and add a test for it.",
        ),
        "coupon.apply": (
            "An unknown code is looked up without a check.",
            "A mistyped discount code fails instead of being refused.",
            "Tell the customer that the code is unknown, and add a test for it.",
        ),
        "thumbnail.make": (
            "Nothing adds a finished item to the set of the done ones.",
            "The job never remembers what it has made, so it makes it again on every run.",
            "Add the item to the done set after it is resized, and add a test for it.",
        ),
    },
    "pl": {
        "search.query": (
            "Wyszukiwarka odczytuje pierwszy wynik i nie sprawdza, czy on istnieje.",
            "Kod nie przewiduje wyszukiwania bez wyników.",
            "Zwracaj pustą listę, gdy dostawca nic nie znajdzie, i dodaj na to test.",
        ),
        "report.build": (
            "W kodzie sklepu nie ma niczego, co buduje raporty.",
            "Zapisuj, ile trwa każdy krok budowania raportu i na którym kroku skończył się czas."
            " Nie zapisuj danych osobowych.",
        ),
        "KeyError": (
            "Przy liczeniu pozycji kod czyta rabat, którego nie ma każdy produkt.",
            "Produkt bez rabatu psuje wyliczenie ceny koszyka.",
            "Przyjmuj brakujący rabat jako 0 i dodaj na to test.",
        ),
        "coupon.apply": (
            "Nieznany kod jest wyszukiwany bez sprawdzenia.",
            "Błędnie wpisany kod rabatowy powoduje błąd, zamiast zostać odrzucony.",
            "Powiedz klientowi, że kod jest nieznany, i dodaj na to test.",
        ),
        "thumbnail.make": (
            "Nic nie dodaje zrobionego elementu do zbioru gotowych.",
            "Zadanie nie pamięta, co już zrobiło, więc przy każdym uruchomieniu robi to od nowa.",
            "Po zmniejszeniu obrazka dodaj element do zbioru gotowych i dodaj na to test.",
        ),
    },
}


def _answers(language: str) -> dict[str, Answer]:
    said = _SAID[language]

    def fixed(name: str, file: str, text: str, promise: float, **more: str) -> Answer:
        evidence, cause, change = said[name]
        return fix(f"shop/{file}", _line(file, text), evidence=evidence, cause=cause, change=change,
                   promise=promise, **more)

    evidence, record = said["report.build"]
    return {
        "search.query": fixed("search.query", "search.py", "hits[0]", 0.01),
        "report.build": ask(evidence=evidence, record=record, files=("shop/reports.py",)),
        "KeyError": fixed("KeyError", "cart.py", 'line["discount"]', 0),
        "coupon.apply": fixed("coupon.apply", "coupons.py", "coupons[code", 0.01, confidence="medium"),
        "thumbnail.make": fixed("thumbnail.make", "thumbnails.py", "resize(item)", 1.5),
    }
