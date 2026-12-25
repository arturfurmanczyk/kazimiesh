"""A whole simulated month with everything that can go wrong: no secret and no card text is logged."""

import asyncio
import logging
from io import StringIO

import httpx
from loop_helpers import MARKER, URL, Calendar, search_fix
from service_helpers import HASH, PASSWORD, SECRETS

from kazimiesh import service
from kazimiesh.cards.store import load_problem
from kazimiesh.core.types import CardStatus
from kazimiesh.demo.model import ScriptedModel
from kazimiesh.diagnosis.model import ModelError
from kazimiesh.notify.telegram import Telegram
from kazimiesh.signals.collect import FetchError
from kazimiesh.web.app import WebConfig, create_app


class Troubled:
    """A model that fails in every way before it answers, and names card text in its errors."""

    name = "claude-sonnet-5-6"

    def __init__(self):
        self.failures = [RuntimeError(f"{MARKER} unknown"), ModelError("status_400")]
        self.good = ScriptedModel({"search.query": search_fix()})

    def turn(self, request):
        if self.failures:
            raise self.failures.pop(0)
        return self.good.turn(request)


def telegram_answering(*statuses):
    answers = list(statuses)

    def handler(request):
        status = answers.pop(0) if answers else 200
        if status is None:
            raise httpx.ConnectError(f"cannot reach {request.url}")
        return httpx.Response(status)

    return Telegram(SECRETS["TELEGRAM_TOKEN"], "42", httpx.Client(transport=httpx.MockTransport(handler)))


async def visit(app, waiting):
    """A wrong password every day; the owner approves what waits."""

    async def csrf(browser, path):
        page = await browser.get(path)
        return page.text.split('name="csrf" value="')[1].split('"')[0]

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=URL) as browser:
        token = await csrf(browser, "/login")
        await browser.post("/login", data={"csrf": token, "password": f"wrong {PASSWORD}"})
        for card_id in waiting:
            await browser.post("/login", data={"csrf": token, "password": PASSWORD})
            token = await csrf(browser, f"/cards/{card_id}")
            await browser.post(f"/cards/{card_id}/decision", data={"csrf": token, "decision": "yes"})
            assert (await browser.get(f"/cards/{card_id}/work-order")).status_code == 200


def test_a_month_leaves_no_secret_and_no_card_text_in_the_logs(tmp_path):
    root = logging.getLogger()
    old_handlers, old_level = root.handlers[:], root.level
    written = StringIO()
    try:
        service.setup_logging()
        handler = logging.StreamHandler(written)
        root.addHandler(handler)
        calendar = Calendar(tmp_path, notifier=telegram_answering(None, 500), model=Troubled())
        healthy = calendar.fetch_of(None)

        def fetch():
            if calendar.today.day % 9 == 0:
                raise FetchError("exit_255")
            if calendar.today.day % 11 == 0:
                raise RuntimeError(f"{SECRETS['SSH_KEY']} {MARKER}")
            if calendar.today.day % 13 == 0:
                return f'{{"{MARKER}": 1}}'
            return healthy()

        calendar.fetch_of = lambda app: fetch

        app = create_app(calendar.cards, WebConfig(HASH, URL), lambda: calendar.at(12),
                         problem_of=lambda i: load_problem(calendar.conn, i))
        for _ in range(35):
            calendar.pass_days(1)
            # In this thread, which opened the database, as the server does.
            asyncio.run(visit(app, [card.id for card in calendar.cards.list(CardStatus.OPEN)]))
    finally:
        root.handlers[:] = old_handlers
        root.setLevel(old_level)
    log = written.getvalue()
    # The month really happened.
    assert calendar.cards.list() and "telegram_failed" in log and "web_sign_in_failed" in log
    assert "web_error" not in log
    assert "collect failed" in log and "night failed" in log and "diagnosis failed" in log
    for secret in (MARKER, "marker", PASSWORD, HASH, "argon2", "return an empty list"):
        assert secret not in log, secret
