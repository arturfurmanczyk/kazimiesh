"""Cases found by the security review of the panel."""

import asyncio
import json
import re
from datetime import date
from pathlib import Path
from urllib.parse import urlencode

import pytest
from web_helpers import BASE, PASSWORD

import kazimiesh.web.app as web_app

ACTIONS = [
    ("/cards/1/decision", {"decision": "yes"}),
    ("/cards/1/cause", {"rating": "no"}),
    ("/cards/3/release", {"version": "1.2"}),
]


def untouched(cards):
    return cards.decisions == [(3, "yes", None)] and not cards.ratings and not cards.releases


def held_post(panel, path, fields, meanwhile):
    """Send a POST whose body arrives only after `meanwhile` has happened."""
    cookie = panel.client.cookies["__Host-kazimiesh"]
    body = urlencode({"csrf": panel.csrf(), **fields}).encode()
    sent = []

    async def go():
        waiting, gate = asyncio.Event(), asyncio.Event()
        parts = iter([body[:5], body[5:]])

        async def receive():
            part = next(parts, None)
            if part is None:
                await asyncio.sleep(3600)
            if part == body[5:]:
                waiting.set()
                await gate.wait()
            return {"type": "http.request", "body": part, "more_body": part == body[:5]}

        async def send(message):
            sent.append(message)

        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
            "scheme": "https", "path": path, "raw_path": path.encode(), "root_path": "",
            "query_string": b"", "client": ("127.0.0.1", 1), "server": ("panel", 443),
            "headers": [(b"host", b"panel.demo-shop.invalid"),
                        (b"cookie", f"__Host-kazimiesh={cookie}".encode())],
        }
        request = asyncio.create_task(panel.app(scope, receive, send))
        await waiting.wait()
        await asyncio.to_thread(meanwhile)
        gate.set()
        await asyncio.wait_for(request, 10)

    asyncio.run(go())
    return sent[0]["status"], dict(sent[0]["headers"])


@pytest.mark.parametrize("path, fields", ACTIONS)
@pytest.mark.parametrize("ending", ["sign_out", "12_hours"])
def test_a_held_back_change_does_nothing_after_the_session_ends(panel, path, fields, ending):
    token = panel.csrf()
    end = {
        "sign_out": lambda: panel.client.post("/logout", data={"csrf": token}),
        "12_hours": lambda: panel.clock.pass_time(hours=12),
    }[ending]
    status, headers = held_post(panel, path, fields, end)
    assert status == 303
    assert headers[b"location"].startswith(b"/login?")
    assert untouched(panel.cards)


@pytest.mark.parametrize("path", ["/cards/1/", "/cards/999/", "/login/", "//login", "//evil.invalid/"])
def test_no_redirect_built_from_the_host_name(anonymous, path):
    # The full address: a path that starts with // would be read as a host name.
    answer = anonymous.client.get(BASE + path, headers={"host": "evil.invalid"})
    assert answer.status_code == 404
    assert "location" not in answer.headers


@pytest.mark.parametrize("method, path, status", [
    ("GET", "/nope", 404), ("GET", "/cards/", 404), ("GET", "/cards/1/", 404),
    ("GET", "/cards/1/decision", 405), ("GET", "/logout", 405), ("GET", "/language", 405),
    ("DELETE", "/cards/1", 405), ("PUT", "/nope", 404),
])
@pytest.mark.parametrize("language", ["en", "pl"])
def test_wrong_addresses_show_our_page(anonymous, method, path, status, language):
    answer = anonymous.client.request(method, path, headers={"accept-language": language})
    assert answer.status_code == status
    assert answer.headers["content-type"].startswith("text/html")
    key = "error.no_page" if status == 404 else "error.method"
    locale = Path(web_app.__file__).parent / "locale" / f"{language}.json"
    assert json.loads(locale.read_text(encoding="utf-8"))[key] in answer.text
    assert '<a href="/">' in answer.text
    assert answer.headers["x-frame-options"] == "DENY"


@pytest.mark.parametrize("method, tail", [("GET", "/"), ("GET", "/decision"), ("PUT", "")])
def test_wrong_addresses_do_not_tell_which_cards_exist(anonymous, method, tail):
    there = anonymous.client.request(method, f"/cards/1{tail}")
    missing = anonymous.client.request(method, f"/cards/999{tail}")
    assert (there.status_code, there.text) == (missing.status_code, missing.text)


@pytest.mark.parametrize("path, fields", ACTIONS)
def test_a_change_after_the_session_expired_is_explained(panel, path, fields):
    token = panel.csrf()
    panel.clock.pass_time(hours=12)
    card = path.rsplit("/", 1)[0]
    answer = panel.client.post(path, data={"csrf": token, **fields})
    assert answer.headers["location"] == f"/login?next={card}&lost=1"
    page = panel.client.get(answer.headers["location"])
    assert "was not saved" in page.text
    token = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    answer = panel.client.post(
        "/login", data={"csrf": token, "password": PASSWORD, "next": card})
    assert answer.headers["location"] == card
    assert panel.client.get(card).status_code == 200
    assert untouched(panel.cards)


def test_the_sign_in_page_says_nothing_about_saving_otherwise(anonymous):
    assert "was not saved" not in anonymous.client.get("/login?next=/cards/1").text


def test_a_change_to_a_strange_card_address_leads_nowhere_else(anonymous):
    answer = anonymous.client.post("/cards/abc/decision", data={"decision": "yes"})
    assert answer.headers["location"] == "/login?next=/&lost=1"


@pytest.mark.parametrize("day, accepted", [
    ("0202-03-10", False), ("2025-12-07", False), ("2025-12-08", True), ("2026-02-01", True),
])
def test_a_release_day_at_most_92_days_back(panel, day, accepted):
    # Today is 2026-03-10; a day before the card was created is fine.
    answer = panel.post("/cards/3/release", day=day)
    if accepted:
        assert panel.cards.releases == [(3, None, date.fromisoformat(day))]
    else:
        assert panel.cards.releases == []
        assert "more than 92 days ago" in answer.text
