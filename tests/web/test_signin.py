import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.routing import APIRoute

from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from kazimiesh.web.app import WebConfig
from kazimiesh.web.security import Attempts

HASH = PasswordHasher(time_cost=1, memory_cost=64, parallelism=1).hash("x")

OPEN_PATHS = {"/health", "/login", "/language", "/static/style.css", "/static/fonts/{name}"}
CHANGE = f"/cards/1/changes/{'b' * 40}"
IDEA_CHANGE = f"/ideas/1/changes/{'b' * 40}"
PAGES = ["/", "/history", CHANGE, f"{CHANGE}/patch", IDEA_CHANGE, f"{IDEA_CHANGE}/patch", "/cards/1", "/cards/999", "/cards/abc", "/cards/1/work-order", "/cards/3/work-order"]
ACTIONS = ["/cards/1/decision", "/cards/1/cause", "/cards/3/release", "/logout",
           "/cards/1/again", f"{CHANGE}/decision", f"{IDEA_CHANGE}/decision"]


def routes(app, method):
    return {r.path for r in app.routes if isinstance(r, APIRoute) and method in r.methods}


def test_the_lists_here_name_every_route(anonymous):
    fill = lambda paths: {p.replace("{card_id}", "1").replace("{idea_id}", "1").replace("{commit}", "b" * 40) for p in paths}
    assert fill(routes(anonymous.app, "GET")) - OPEN_PATHS <= set(PAGES)
    posted = {p.replace("{card_id}", "3" if "release" in p else "1").replace("{idea_id}", "1").replace("{commit}", "b" * 40)
              for p in routes(anonymous.app, "POST")}
    assert posted - OPEN_PATHS == set(ACTIONS)
    assert all(isinstance(r, APIRoute) for r in anonymous.app.routes)


@pytest.mark.parametrize("path", PAGES)
def test_every_page_needs_signing_in(anonymous, path):
    answer = anonymous.client.get(path)
    assert answer.status_code == 303
    assert answer.headers["location"].startswith("/login")
    assert "search" not in answer.text


@pytest.mark.parametrize("path", ACTIONS)
def test_every_change_needs_signing_in(anonymous, path):
    token = anonymous.csrf("/login")
    answer = anonymous.client.post(path, data={"csrf": token, "decision": "yes",
                                               "rating": "no", "version": "1.2"})
    assert answer.status_code == 303
    assert answer.headers["location"].split("?")[0] == "/login"
    assert anonymous.cards.decisions == [(3, "yes", None)]
    assert anonymous.cards.ratings == [] and anonymous.cards.releases == []


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_there_are_no_api_pages(anonymous, path):
    assert anonymous.client.get(path).status_code == 404


def test_health_answers_without_signing_in_and_shows_nothing_else(anonymous):
    answer = anonymous.client.get("/health")
    assert answer.status_code == 200
    assert answer.json() == {"status": "ok"}
    assert "set-cookie" not in answer.headers


def test_sign_in_gives_a_new_session_and_a_careful_cookie(anonymous):
    anonymous.client.get("/login")
    before = anonymous.client.cookies["__Host-kazimiesh-signin"]
    answer = anonymous.sign_in()
    assert answer.status_code == 303 and answer.headers["location"] == "/"
    after = anonymous.client.cookies["__Host-kazimiesh"]
    assert after != before
    assert "__Host-kazimiesh-signin" not in anonymous.client.cookies
    cookie = answer.headers["set-cookie"].lower()
    for part in ("httponly", "secure", "samesite=strict", "max-age=43200", "path=/"):
        assert part in cookie
    assert "domain=" not in cookie
    assert anonymous.client.get("/").status_code == 200


def test_the_cookie_from_before_signing_in_opens_nothing(anonymous):
    anonymous.client.get("/login")
    before = anonymous.client.cookies["__Host-kazimiesh-signin"]
    anonymous.sign_in()
    anonymous.client.cookies.clear()
    anonymous.client.cookies.set("__Host-kazimiesh", before)
    assert anonymous.client.get("/").status_code == 303


def test_signing_in_again_ends_the_old_session(panel):
    old = panel.client.cookies["__Host-kazimiesh"]
    panel.client.post("/login", data={"csrf": panel.csrf(), "password": "only-for-tests"})
    panel.client.cookies.clear()
    panel.client.cookies.set("__Host-kazimiesh", old)
    assert panel.client.get("/").status_code == 303


def test_a_session_lasts_12_hours(panel):
    panel.clock.pass_time(hours=11, minutes=59)
    assert panel.client.get("/").status_code == 200
    panel.clock.pass_time(minutes=1)
    assert panel.client.get("/").status_code == 303


def test_sign_out_ends_the_session_on_the_server(panel):
    cookie = panel.client.cookies["__Host-kazimiesh"]
    answer = panel.client.post("/logout", data={"csrf": panel.csrf()})
    assert answer.status_code == 303 and answer.headers["location"] == "/login"
    panel.client.cookies.clear()
    panel.client.cookies.set("__Host-kazimiesh", cookie)
    assert panel.client.get("/").status_code == 303


def test_a_wrong_password(anonymous):
    answer = anonymous.sign_in("guess")
    assert answer.status_code == 401
    assert "Wrong password" in answer.text
    assert "guess" not in answer.text
    assert anonymous.client.get("/").status_code == 303


def test_after_5_wrong_attempts_there_is_a_pause(anonymous):
    for _ in range(5):
        assert anonymous.sign_in("guess").status_code == 401
        anonymous.clock.pass_time(minutes=1)
    answer = anonymous.sign_in()
    assert answer.status_code == 429
    assert "Try again in 10 min" in answer.text
    anonymous.clock.pass_time(minutes=9, seconds=59)
    assert anonymous.sign_in().status_code == 429
    anonymous.clock.pass_time(seconds=1)
    assert anonymous.sign_in("guess").status_code == 401
    # The window still holds 5 wrong attempts.
    assert anonymous.sign_in().status_code == 429
    anonymous.clock.pass_time(minutes=1)
    assert anonymous.sign_in().status_code == 303


def test_good_sign_ins_are_not_counted(anonymous):
    for _ in range(8):
        assert anonymous.sign_in().status_code == 303


def test_attempts_at_the_same_time_cannot_pass_the_limit(anonymous):
    token = anonymous.csrf("/login")
    cookie = anonymous.client.cookies["__Host-kazimiesh-signin"]
    start = threading.Barrier(12)

    def attempt(_):
        client = TestClient(anonymous.app, base_url="https://panel.demo-shop.invalid")
        client.cookies.set("__Host-kazimiesh-signin", cookie)
        start.wait()
        return client.post("/login", data={"csrf": token, "password": "guess"}).status_code

    with ThreadPoolExecutor(12) as pool:
        codes = sorted(pool.map(attempt, range(12)))
    assert codes == [401] * 5 + [429] * 7


@pytest.mark.parametrize("token", [None, "", "wrong", "zażółć"])
@pytest.mark.parametrize("path", ACTIONS + ["/login", "/language"])
def test_every_change_needs_the_token(panel, path, token):
    data = {"decision": "yes", "rating": "no", "version": "1.2", "password": "only-for-tests",
            "lang": "pl"}
    if token is not None:
        data["csrf"] = token
    cookie = panel.client.cookies["__Host-kazimiesh"]
    answer = panel.client.post(path, data=data)
    assert answer.status_code == 403
    assert "set-cookie" not in answer.headers
    assert panel.cards.decisions == [(3, "yes", None)]
    assert panel.cards.ratings == [] and panel.cards.releases == []
    assert panel.client.cookies["__Host-kazimiesh"] == cookie
    assert panel.client.get("/").status_code == 200


def test_the_token_of_another_session_is_refused(panel, make_panel):
    other = make_panel()
    other.sign_in()
    answer = panel.client.post("/cards/1/decision", data={"csrf": other.csrf(), "decision": "yes"})
    assert answer.status_code == 403


def test_signing_in_without_a_cookie_is_refused(anonymous):
    token = anonymous.csrf("/login")
    anonymous.client.cookies.clear()
    answer = anonymous.client.post("/login", data={"csrf": token, "password": "only-for-tests"})
    assert answer.status_code == 403


def test_a_too_large_form_is_refused(anonymous):
    answer = anonymous.client.post("/login", data={"csrf": "x", "password": "a" * 20000})
    assert answer.status_code == 413


@pytest.mark.parametrize("path", ["/", "/login", "/cards/1", "/health", "/static/style.css", "/nope"])
def test_headers_against_framing_and_foreign_scripts(panel, path):
    headers = panel.client.get(path).headers
    policy = headers["content-security-policy"]
    for part in ("default-src 'none'", "style-src 'self'", "font-src 'self'", "frame-ancestors 'none'",
                 "form-action 'self'", "base-uri 'none'"):
        assert part in policy
    assert "script-src" not in policy and "unsafe" not in policy
    assert headers["x-frame-options"] == "DENY"
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["referrer-policy"] == "same-origin"
    assert headers["strict-transport-security"].startswith("max-age=")
    if not path.startswith("/static"):
        assert headers["cache-control"] == "no-store"


def test_after_signing_in_you_return_to_the_card(anonymous):
    location = anonymous.client.get("/cards/1").headers["location"]
    assert location == "/login?next=/cards/1"
    assert 'name="next" value="/cards/1"' in anonymous.client.get(location).text
    assert anonymous.sign_in(next="/cards/1").headers["location"] == "/cards/1"


@pytest.mark.parametrize("target", [
    "https://elsewhere.invalid/", "//elsewhere.invalid", "/\\elsewhere.invalid",
    "/cards/1\r\nX-Bad: 1", "/cards/1?x=//elsewhere.invalid", "javascript:alert(1)", "",
    "/history?app=//elsewhere.invalid", "/history?app=demo-shop&next=//elsewhere.invalid",
    "/history?before=elsewhere", "/projects/demo-shop/elsewhere", "/projects/demo-shop/costs?app=elsewhere",
])
def test_no_open_redirect(anonymous, target):
    page = anonymous.client.get("/login", params={"next": target})
    assert "elsewhere" not in page.text and "javascript:" not in page.text
    assert anonymous.sign_in(next=target).headers["location"] == "/"
    answer = anonymous.client.post("/language",
                                   data={"csrf": anonymous.csrf(), "lang": "pl", "next": target})
    assert answer.headers["location"] == "/"


@pytest.mark.parametrize("url", ["https://panel.demo-shop.invalid", "http://panel.demo-shop.invalid",
                                 "http://localhost.elsewhere.invalid", "http://elsewhere.invalid/localhost"])
def test_secure_cookies_cannot_be_switched_off_elsewhere(url):
    with pytest.raises(ValueError):
        WebConfig(password_hash=HASH, public_url=url, secure_cookies=False)


@pytest.mark.parametrize("value", ["", "only-for-tests", "$2b$12$abcdefghijklmnopqrstuv"])
def test_the_password_must_be_an_argon2_hash(value):
    with pytest.raises(ValueError) as error:
        WebConfig(password_hash=value, public_url="https://panel.demo-shop.invalid")
    assert not value or value not in str(error.value)


def test_the_config_does_not_print_the_hash():
    value = HASH
    assert value not in repr(WebConfig(password_hash=value, public_url="https://x.invalid"))


def test_on_localhost_the_cookie_may_be_plain(make_panel):
    local = make_panel(base="http://localhost:8000", secure_cookies=False)
    answer = local.sign_in()
    cookie = answer.headers["set-cookie"].lower()
    assert cookie.startswith("kazimiesh=") and "secure" not in cookie
    assert "httponly" in cookie and "samesite=strict" in cookie
    assert "strict-transport-security" not in answer.headers
    assert local.client.get("/").status_code == 200


def test_without_secure_cookies_other_host_names_are_refused(make_panel):
    local = make_panel(base="http://localhost:8000", secure_cookies=False)
    answer = local.client.get("/login", headers={"host": "panel.demo-shop.invalid"})
    assert answer.status_code == 403
    assert "set-cookie" not in answer.headers
    assert local.client.get("/health", headers={"host": "127.0.0.1"}).status_code == 200


def test_an_unexpected_error_shows_and_logs_only_its_kind(panel, caplog):
    def broken(card_id):
        raise RuntimeError("secret card text")
    panel.cards.get = broken
    answer = panel.client.get("/cards/1")
    assert answer.status_code == 500
    assert "secret" not in answer.text and "secret" not in caplog.text
    assert "web_error code=RuntimeError" in caplog.text
    assert answer.headers["x-frame-options"] == "DENY"


def test_the_sign_in_page_never_replaces_the_session_cookie(panel):
    # A link followed from another site arrives without a Strict cookie.
    session = panel.client.cookies["__Host-kazimiesh"]
    panel.client.cookies.clear()
    answer = panel.client.get("/login")
    assert "__Host-kazimiesh-signin" in panel.client.cookies
    assert "__Host-kazimiesh=" not in answer.headers["set-cookie"]
    # The browser sends both cookies with the form, which is on our own site.
    token = re.search(r'name="csrf" value="([^"]+)"', answer.text).group(1)
    panel.client.cookies.set("__Host-kazimiesh", session)
    answer = panel.client.post("/login", data={"csrf": token, "password": "only-for-tests"})
    assert answer.status_code == 303


def test_a_wrong_password_while_signed_in_leaves_a_usable_form(panel):
    answer = panel.client.post("/login", data={"csrf": panel.csrf(), "password": "guess"})
    token = re.search(r'name="csrf" value="([^"]+)"', answer.text).group(1)
    answer = panel.client.post("/login", data={"csrf": token, "password": "only-for-tests"})
    assert answer.status_code == 303


def test_a_very_long_password_is_simply_wrong(anonymous):
    assert anonymous.sign_in("a" * 2000).status_code == 401


def test_attempts_from_a_wrong_clock_do_not_lock_an_address_out():
    attempts = Attempts()
    real = datetime(2026, 3, 2, 6, tzinfo=UTC)
    for _ in range(5):
        attempts.reserve(real + timedelta(days=365), "192.0.2.1")
    assert attempts.reserve(real, "192.0.2.1") == 0
    # Attempts made a moment apart, but counted out of order, still add up.
    for second in (4, 3, 2, 1):
        assert attempts.reserve(real - timedelta(seconds=second), "192.0.2.1") == 0
    assert attempts.reserve(real - timedelta(seconds=5), "192.0.2.1") > 0
