import json
import logging

import httpx
import pytest

from kazimiesh.core.contracts import Notifier
from kazimiesh.notify.telegram import Telegram

TOKEN = "123456:TEST-token_not_real"
URL = "https://panel.demo-shop.invalid/"


def client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def sent_by(language="en", count=3):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"ok": True})

    Telegram(TOKEN, "42", client(handler), language=language).cards_waiting(count, URL)
    return requests


def test_is_a_notifier():
    assert isinstance(Telegram(TOKEN, "42", httpx.Client()), Notifier)


@pytest.mark.parametrize("language, line", [
    ("en", "Cards waiting for your decision: 3"),
    ("pl", "Karty czekające na Twoją decyzję: 3"),
])
def test_message_has_only_the_number_and_the_link(language, line):
    [request] = sent_by(language)
    assert str(request.url) == f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    body = json.loads(request.content)
    assert body["chat_id"] == "42"
    assert body["text"] == f"{line}\n{URL}"
    assert set(body) == {"chat_id", "text", "link_preview_options"}
    assert body["link_preview_options"] == {"is_disabled": True}


def test_nothing_is_sent_when_no_card_waits():
    assert sent_by(count=0) == []


def raising(error):
    def handler(request):
        raise error(f"cannot reach {request.url}", request=request)
    return handler


def answering(status, **kwargs):
    return lambda request: httpx.Response(status, **kwargs)


@pytest.mark.parametrize("handler, code", [
    (raising(httpx.ConnectError), "ConnectError"),
    (raising(httpx.ReadTimeout), "ReadTimeout"),
    (answering(401, json={"description": "bad " + TOKEN}), "http_401"),
    (answering(500, text="broken"), "http_500"),
    (answering(302, headers={"location": "https://elsewhere.invalid/"}), "http_302"),
])
def test_failure_is_quiet_and_logs_only_a_code(handler, code, caplog):
    caplog.set_level(logging.DEBUG)
    assert Telegram(TOKEN, "42", client(handler)).cards_waiting(1, URL) is False
    assert f"telegram_failed code={code}" in caplog.text
    assert TOKEN not in caplog.text


def test_token_stays_out_of_the_log_of_the_http_library(caplog):
    caplog.set_level(logging.DEBUG)
    sent_by()
    assert TOKEN not in caplog.text


def test_a_closed_client_does_not_raise(caplog):
    http = client(answering(200))
    http.close()
    Telegram(TOKEN, "42", http).cards_waiting(1, URL)
    assert "telegram_failed" in caplog.text
    assert TOKEN not in caplog.text


@pytest.mark.parametrize("token", ["", "with space", "a/../b", "line\nbreak", "q?x=1"])
def test_a_strange_token_is_refused_without_showing_it(token):
    with pytest.raises(ValueError) as error:
        Telegram(token, "42", httpx.Client())
    assert not token or token not in str(error.value)


@pytest.mark.parametrize(("language", "start"), [("en", "Approved cards still waiting"), ("pl", "Zatwierdzone karty")])
def test_the_reminder_has_its_own_words(language, start):
    sent = []

    def handler(request):
        sent.append(json.loads(request.content)["text"])
        return httpx.Response(200)

    Telegram(TOKEN, "42", client(handler), language=language).releases_waiting(2, URL)
    assert sent[0].startswith(start) and sent[0].endswith(f": 2\n{URL}")


@pytest.mark.parametrize(("status", "sent"), [(200, True), (500, False)])
def test_it_says_whether_the_message_was_sent(status, sent):
    telegram = Telegram(TOKEN, "42", client(lambda request: httpx.Response(status)))
    assert telegram.cards_waiting(1, URL) is sent and telegram.releases_waiting(1, URL) is sent


def test_every_event_has_a_text_without_content():
    from kazimiesh.changes import messages
    from kazimiesh.notify.telegram import _EVENTS
    from kazimiesh.release.flow import Event

    assert set(_EVENTS) == {*map(str, Event), messages.READY, messages.NOT_REPAIRED, messages.ROLLBACK_PROPOSED,
                            messages.CARD_PASSED, messages.AUTOMATION_OFF, messages.NOT_BUILT,
                            messages.TOO_DEAR, messages.IDEA_STARTED, messages.KEYS_MISSING,
                            messages.KEYS_MISSING_ROLLBACK, messages.KEYS_MISSING_WORSE}
    for texts in _EVENTS.values():
        assert set(texts) == {"en", "pl"} and "{" not in "".join(texts.values())
