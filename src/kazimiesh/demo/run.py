"""`python -m kazimiesh demo`: a panel over invented data, made by the real engine.

The last three months of an invented shop are played through: the exports are stored, the
diagnosis runs with a scripted model, the owner's answers are filled in, the workshop writes fixes,
one is released and measured and one is taken back. The owner has ideas too: a scripted model writes
their cards, and they stand at different points of their way. While the panel is open the workshop
and the release part go on working, on an invented server, and a new idea gets its card. Everything lives in a temporary folder that is removed at the end, so demo data
cannot reach a real database. Nothing is sent anywhere.
"""

import secrets
import signal
import sqlite3
import tempfile
import threading
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit

from argon2 import PasswordHasher

from kazimiesh import service
from kazimiesh.analytics.report import report
from kazimiesh.cards.store import SqliteCards, load_problem
from kazimiesh.changes.desk import ChangeDesk
from kazimiesh.changes.store import SqliteChanges
from kazimiesh.core.db import connect, transaction, utc_text
from kazimiesh.core.export import parse_export
from kazimiesh.core.profiles import with_profiles
from kazimiesh.core.settings import AppSettings, ReleaseSettings, Settings, Source, WorkshopSettings
from kazimiesh.core.types import CardStatus, CauseRating, Decision, Verdict
from kazimiesh.core.version import engine_version
from kazimiesh.demo.loop import COMMAND, Shop
from kazimiesh.demo.model import Answer, ScriptedModel, ScriptedWriter, ask, fix
from kazimiesh.demo.world import calls, export, logged, measured, pressed, stepped
from kazimiesh.growth.jobs import draft_next, measure_ideas
from kazimiesh.growth.store import SqliteIdeas
from kazimiesh.growth.types import IdeaDecision, IdeaStatus
from kazimiesh.nightly import night, week
from kazimiesh.signals.queue import SqliteQueue
from kazimiesh.signals.store import SqliteSignals
from kazimiesh.web.app import WebConfig, create_app
from kazimiesh.web.projects import Projects

_CODE = Path(__file__).parent / "app"
# Days before today: the first diagnosis, and the release that followed it.
_DIAGNOSED = 62
_RELEASED = 60
_IDEA_RELEASED = 35  # long enough ago for the result of the two ideas that were released
_HISTORY = 30  # days of signals before the diagnosis
_TICK_S = 2  # of the workshop and the release part while the panel is open
_EARLIER = "demo-earlier"  # a version of the engine that never was
_NOTE = {"en": "The code was right; the codes in the file had expired.",
         "pl": "Kod był w porządku; to kody w pliku straciły ważność."}


def demo(env: Mapping[str, str], clock: Callable[[], datetime]) -> int:
    """Build the demo and serve its panel until the process is asked to stop."""
    port = int(env.get("KAZIMIESH_PORT") or 8000)
    address = env.get("KAZIMIESH_PUBLIC_URL") or f"http://localhost:{port}"
    parts = urlsplit(address)
    if parts.scheme != "http" or parts.hostname != "localhost":
        raise service.ConfigError("KAZIMIESH_PUBLIC_URL: the demo opens only at http://localhost")
    language = service.language(env)
    password = secrets.token_urlsafe(12)
    with tempfile.TemporaryDirectory(prefix="kazimiesh-demo-") as folder:
        conn, settings, shop = build(Path(folder), clock(), language)
        stopping = threading.Event()
        loop = threading.Thread(target=_go_on, args=(Path(folder), settings, shop, clock, stopping), daemon=True)
        try:
            cards = SqliteCards(conn, SqliteQueue(conn, settings), settings)
            web = WebConfig(PasswordHasher().hash(password), address, secure_cookies=False, demo=True)
            app = create_app(cards, web, clock, problem_of=partial(load_problem, conn),
                             desk=ChangeDesk(conn, settings), projects=Projects(conn, settings),
                             ideas=SqliteIdeas(conn, settings),
                             analytics=lambda filters: report(conn, filters, clock(), count_demo=True))
            loop.start()
            # The server raises the signal once more when it has stopped; the folder must go first.
            signal.signal(signal.SIGTERM, lambda signum, frame: None)
            print(f"\nDEMO with invented data.\nOpen:     {address}\nPassword: {password}\n"
                  "Stop it with Ctrl+C.\n", flush=True)
            service.run_server(app, env)
        except KeyboardInterrupt:
            pass
        finally:
            stopping.set()
            if loop.ident is not None:
                loop.join()
            conn.close()
    return service.OK


def _go_on(folder: Path, settings: Settings, shop: Shop, clock: Callable[[], datetime],
           stopping: threading.Event) -> None:
    """The workshop and the release part, which are processes of their own in the real service."""
    conn = connect(folder / "demo.db")
    try:
        while not stopping.wait(_TICK_S):
            go_on_once(settings, conn, shop, clock)
    finally:
        conn.close()


def go_on_once(settings: Settings, conn: sqlite3.Connection, shop: Shop, clock: Callable[[], datetime]) -> None:
    """One step of all that the service does beside the panel."""
    shop.repair(settings, conn, clock)
    shop.release(settings, conn, clock)
    draft_next(settings, conn, ScriptedWriter(_IDEAS_SAID[settings.language]), clock)


def rows_of(today: date) -> Callable[[date], list[dict]]:
    """What the shop exports about one day, as seen on `today`."""
    return partial(_rows, released=today - timedelta(days=_RELEASED),
                   idea_released=today - timedelta(days=_IDEA_RELEASED))


def build(
    folder: Path, now: datetime, language: str = "en"
) -> tuple[sqlite3.Connection, Settings, Shop]:
    """Make a new database in an empty folder and play the story of the demo shop into it."""
    shop = Shop(folder)
    app = AppSettings("demo-shop", "Demo shop", Source("demo-shop.invalid", "kazimiesh"), str(shop.code),
                      release_by="date", expected_codes=("forbidden",),
                      workshop=WorkshopSettings(enabled=True, command=COMMAND),
                      release=ReleaseSettings(enabled=True, remote=str(shop.shared)), project="demo")
    # A second part of the same project, about which the service knows next to nothing: no export, no code.
    site = AppSettings("demo-site", "Demo site", None, "", project="demo", connection="connector")
    settings = with_profiles(Settings(apps=(app, site), max_open_cards=6, problems_per_diagnosis=6,
                                      language=language), {"demo": _PROFILE[language]})
    app = settings.apps[0]  # with the sensitive paths of the profile
    conn = connect(folder / "demo.db")
    queue = SqliteQueue(conn, settings)
    cards = SqliteCards(conn, queue, settings)

    today = now.astimezone(UTC).date()
    diagnosed = today - timedelta(days=_DIAGNOSED)
    released = today - timedelta(days=_RELEASED)
    rows = rows_of(today)
    morning = datetime.combine(diagnosed, time(5), UTC)

    SqliteSignals(conn).save(app.id, parse_export(export(diagnosed, _HISTORY, rows, observes=True)), morning)
    week(settings, conn, ScriptedModel(_answers(language)), morning)

    by_problem = {}
    for card in cards.list():
        key = load_problem(conn, card.draft.problem_id).key
        by_problem[key.operation or key.error_type] = card
    changes = SqliteChanges(conn)

    def ready(name: str, moment: datetime) -> None:
        """The owner approves the card and the workshop writes the fix."""
        cards.decide(by_problem[name].id, Decision.YES, moment)
        shop.repair(settings, conn, lambda: moment + timedelta(minutes=20))

    def released_change(name: str, moment: datetime) -> None:
        ready(name, moment)
        change = changes.of_card(by_problem[name].id)[0].change
        changes.approve(app.id, change.commit, moment + timedelta(hours=1))
        shop.release(settings, conn, lambda: moment + timedelta(hours=1, minutes=5))

    # The search card and the report card are left waiting.
    later = morning + timedelta(hours=4)
    cards.decide(by_problem["coupon.apply"].id, Decision.YES, later)
    cards.set_release(by_problem["coupon.apply"].id, day=released)  # by hand, without the workshop
    cards.rate_cause(by_problem["KeyError"].id, CauseRating.YES, later)
    cards.rate_cause(by_problem["coupon.apply"].id, CauseRating.NO, later, _NOTE[language])
    cards.rate_cause(by_problem["thumbnail.make"].id, CauseRating.YES, later)
    cards.rate_cause(by_problem["search.query"].id, CauseRating.UNKNOWN, later)
    morning_of_release = datetime.combine(released, time(8), UTC)
    released_change("KeyError", morning_of_release)
    shop.server.next_is_sick = True
    released_change("thumbnail.make", morning_of_release + timedelta(hours=2))

    since = export(today, _DIAGNOSED, rows, observes=True)
    night(settings, conn, lambda _: lambda: since, now)
    ready("stock.check", now - timedelta(hours=1))  # the finished change waits for the owner
    _ideas_of_the_owner(conn, settings, now)
    _history_of_an_earlier_engine(conn)
    if len(cards.list(CardStatus.CLOSED)) != 2 or len(cards.list(CardStatus.OPEN)) != 2:
        raise RuntimeError("demo_incomplete")
    return conn, settings, shop


def _ideas_of_the_owner(conn: sqlite3.Connection, settings: Settings, now: datetime) -> None:
    """Four ideas: one waits for a yes or no, one is being built, one helped, and one was released without a
    measure, so the owner is asked what came of it."""
    ideas = SqliteIdeas(conn, settings)
    said = _IDEAS_SAID[settings.language]
    helped, unmeasured, building, open_ = (words for words in said if words)

    def card(words: str, moment: datetime) -> int:
        number = ideas.create("demo-shop", words, moment).id
        draft_next(by_hand, conn, ScriptedWriter(said), lambda: moment + timedelta(minutes=1))
        return number

    today = now.astimezone(UTC).date()
    released = today - timedelta(days=_IDEA_RELEASED)
    # Their cards are written as where nothing is built by itself: these ideas are of the time of files.
    by_hand = replace(settings, apps=tuple(replace(app, workshop=WorkshopSettings()) for app in settings.apps))
    # Written before the release, so that their cards show the numbers of that time.
    for words in (helped, unmeasured):
        moment = datetime.combine(released - timedelta(days=3), time(9), UTC)
        number = card(words, moment)
        ideas.decide(number, IdeaDecision.YES, moment + timedelta(hours=1))
        ideas.set_release(number, day=released)
    number = card(building, now - timedelta(days=3))
    ideas.decide(number, IdeaDecision.YES, now - timedelta(days=2))
    # The one still being built was given as a file, so the panel offers to build it here.
    with transaction(conn):
        conn.execute(
            "INSERT INTO automatic_decisions (app_id, idea_id, result, rules, engine_version, decided_at)"
            " VALUES ('demo-shop', ?, 'asked', '{\"built_by_hand\": true}', ?, ?)",
            (number, engine_version(), utc_text(now - timedelta(days=2))))
    card(open_, now - timedelta(hours=3))
    measure_ideas(conn, settings, "demo-shop", today, now=now)
    found = [(idea.status, ideas.record(idea.id).verdict) for idea in ideas.list()]
    if found != [(IdeaStatus.CLOSED, Verdict.HELPED), (IdeaStatus.CLOSED, Verdict.NOT_ENOUGH_DATA),
                 (IdeaStatus.BUILDING, None), (IdeaStatus.OPEN, None)]:
        raise RuntimeError("demo_incomplete")


def _history_of_an_earlier_engine(conn: sqlite3.Connection) -> None:
    """Invented for the screen of numbers: half of the diagnoses are of a version before this one,
    and two of those gave no card."""
    with transaction(conn):
        conn.execute("UPDATE diagnoses SET engine_version = ? WHERE id % 2 = 1", (_EARLIER,))
        conn.execute("UPDATE repairs SET engine_version = ? WHERE id % 2 = 1", (_EARLIER,))
        for number, reason in enumerate(("too_small", "refusal"), 1000):  # problems that got no card
            conn.execute(
                "INSERT INTO diagnoses (app_id, problem_id, slot, calls, started_at, ended_at, engine_version,"
                " reason) SELECT app_id, ?, slot, 0, strftime('%Y-%m-%dT%H:%M:%SZ', started_at, '-14 days'),"
                " strftime('%Y-%m-%dT%H:%M:%SZ', ended_at, '-14 days'), ?, ? FROM diagnoses ORDER BY id LIMIT 1",
                (number, _EARLIER, reason))


def _rows(day: date, *, released: date, idea_released: date) -> list[dict]:
    fixed = day >= released
    return [*_visitors(day, bought=21 if day > idea_released else 12),
        # Still failing: a card waits for the owner.
        *calls(day, "search.query", 230),
        *calls(day, "search.query", 20, "internal_error"),
        # Failing with no visible cause: the card asks for data.
        *calls(day, "report.build", 40, channel="job"),
        *calls(day, "report.build", 6, "timeout", channel="job"),
        # The release of its fix failed and was taken back: the card stays in repair.
        *calls(day, "thumbnail.make", 360, channel="job", distinct_items=12),
        # Still failing: the finished fix waits for the owner.
        *calls(day, "stock.check", 150),
        *calls(day, "stock.check", 9, "internal_error"),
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


def _visitors(day: date, *, bought: int) -> list[dict]:
    """What visitors did: the steps to an order, two buttons and how long a page took."""
    return [
        *stepped(day, "buy", "product", 200),
        *stepped(day, "buy", "cart", 60),
        *stepped(day, "buy", "order", bought),
        *pressed(day, "add-to-cart", 70, 68),
        *pressed(day, "search", 150, 148),
        *measured(day, "load-time", 2.8, "product"),
        *measured(day, "load-time", 1.4, "product", "computer"),
    ]


def _line(name: str, text: str) -> int:
    """The number of the line of the demo shop that holds `text`, so it is never out of date."""
    source = (_CODE / "shop" / name).read_text(encoding="utf-8").splitlines()
    return next(number for number, line in enumerate(source, 1) if text in line)


_PROFILE_OF = """\
name: {name}
goal: "{goal}"
target: {{app: demo-shop, path: buy, from: product, to: order, value: 0.12}}
paths:
  buy: {{app: demo-shop, steps: [product, cart, order]}}
actions: {{demo-shop: [add-to-cart, search]}}
metrics:
  load-time: {{app: demo-shop, better: lower, areas: [home, product]}}
feedback: [idea, problem]
sensitive_paths: {{demo-shop: ["shop/payment*"]}}
monthly_limit_usd: 2
"""
_PROFILE = {
    "en": _PROFILE_OF.format(name="Demo shop", goal="More visitors finish an order, at least 12 of 100."),
    "pl": _PROFILE_OF.format(name="Sklep demo",
                             goal="Więcej odwiedzających kończy zamówienie: co najmniej 12 na 100."),
}


def _said(measure: str, seen: str, proposal: str, serves: str, alternative: str, why_unsure: str) -> dict[str, str]:
    return {"measure": measure, "seen": seen, "proposal": proposal, "serves": serves, "alternative": alternative,
            "why_unsure": why_unsure}


# The ideas of the demo and their cards, in this order: helped, unmeasured, being built, waiting. The last
# entry, under the empty key, is the card of any idea typed into the panel.
_IDEAS_SAID = {
    "en": {
        "Show how much delivery costs already in the cart.": _said(
            "step_share:buy:cart:order",
            "Many visitors leave the cart without an order.",
            "Show the cost of delivery under the sum of the cart, before the next step.",
            "More visitors finish an order.",
            "Write one line about delivery on the page of a product first.",
            "Nobody asked the visitors why they leave.",
        ),
        "Write warmer texts on the confirmation of an order.": _said(
            "none",
            "The confirmation is short and says nothing about what happens next.",
            "Thank the visitor and say in plain words when the parcel goes out.",
            "Visitors trust the shop more.",
            "Leave it as it is.",
            "No number shows how a visitor felt.",
        ),
        "Keep the cart of a visitor who comes back.": _said(
            "step_share:buy:product:cart",
            "Few visitors put a product in the cart.",
            "Keep the cart for a week, so that a visitor can go on where they stopped.",
            "More visitors finish an order.",
            "Remind visitors that the cart is kept only while the page is open.",
            "It is not known how many visitors come back.",
        ),
        "Show three example searches when a search finds nothing.": _said(
            "step_share:buy:product:order",
            "A search without a result is a dead end.",
            "Show three searches that find something, under the note that nothing was found.",
            "More visitors reach a product and order it.",
            "Fix the search first, so that it finds more.",
            "It is not known how often a search finds nothing.",
        ),
        "": _said(
            "step_share:buy:product:order",
            "Nothing measured speaks for or against this idea yet.",
            "Build the idea as you wrote it, in one place first.",
            "The goal of the shop: more finished orders.",
            "Ask a few visitors before anything is built.",
            "This is a demo: a script wrote this card, not a model.",
        ),
    },
    "pl": {
        "Pokaż koszt dostawy już w koszyku.": _said(
            "step_share:buy:cart:order",
            "Wielu odwiedzających porzuca koszyk bez zamówienia.",
            "Pokaż koszt dostawy pod sumą koszyka, przed następnym krokiem.",
            "Więcej odwiedzających kończy zamówienie.",
            "Najpierw dopisz jedno zdanie o dostawie na stronie produktu.",
            "Nikt nie zapytał odwiedzających, dlaczego rezygnują.",
        ),
        "Napisz cieplejsze teksty na potwierdzeniu zamówienia.": _said(
            "none",
            "Potwierdzenie jest krótkie i nie mówi, co będzie dalej.",
            "Podziękuj i napisz prostymi słowami, kiedy paczka wyjdzie.",
            "Odwiedzający bardziej ufają sklepowi.",
            "Zostawić tak, jak jest.",
            "Żadna liczba nie pokazuje, jak czuł się odwiedzający.",
        ),
        "Zapamiętaj koszyk osoby, która wraca.": _said(
            "step_share:buy:product:cart",
            "Niewielu odwiedzających dodaje produkt do koszyka.",
            "Trzymaj koszyk przez tydzień, żeby można było dokończyć później.",
            "Więcej odwiedzających kończy zamówienie.",
            "Napisać, że koszyk działa tylko przy otwartej stronie.",
            "Nie wiadomo, ilu odwiedzających wraca.",
        ),
        "Pokaż trzy przykładowe wyszukiwania, gdy nic nie znaleziono.": _said(
            "step_share:buy:product:order",
            "Wyszukiwanie bez wyniku to ślepa uliczka.",
            "Pod informacją o braku wyników pokaż trzy wyszukiwania, które coś znajdują.",
            "Więcej odwiedzających dociera do produktu i go zamawia.",
            "Najpierw poprawić wyszukiwarkę, żeby znajdowała więcej.",
            "Nie wiadomo, jak często wyszukiwanie nic nie znajduje.",
        ),
        "": _said(
            "step_share:buy:product:order",
            "Żaden pomiar nie przemawia jeszcze za tym pomysłem ani przeciw niemu.",
            "Zbuduj pomysł tak, jak go opisano, najpierw w jednym miejscu.",
            "Cel sklepu: więcej ukończonych zamówień.",
            "Zapytać kilku odwiedzających, zanim cokolwiek powstanie.",
            "To wersja demo: tę kartę napisał skrypt, a nie model.",
        ),
    },
}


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
        "stock.check": (
            "The number of pieces is read from every warehouse, also from one without the product.",
            "A product that one warehouse does not have breaks the count.",
            "Count a missing product as 0 pieces, and add a test for it.",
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
        "stock.check": (
            "Kod czyta liczbę sztuk z każdego magazynu, także z tego, który nie ma produktu.",
            "Produkt, którego brakuje w jednym magazynie, psuje liczenie stanu.",
            "Licz brakujący produkt jako 0 sztuk i dodaj na to test.",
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
        "stock.check": fixed("stock.check", "stock.py", "warehouse[product]", 0.01),
        "thumbnail.make": fixed("thumbnail.make", "thumbnails.py", "resize(item)", 1.5),
    }
