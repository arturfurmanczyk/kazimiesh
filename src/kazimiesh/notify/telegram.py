"""A Telegram message that says how many cards wait, and nothing about them."""

from __future__ import annotations

import logging
import re

import httpx

log = logging.getLogger(__name__)

_TEXTS = {
    "cards": {
        "en": "Cards waiting for your decision: {count}",
        "pl": "Karty czekające na Twoją decyzję: {count}",
    },
    "releases": {
        "en": "Approved cards still waiting for a release: {count}",
        "pl": "Zatwierdzone karty wciąż czekające na wdrożenie: {count}",
    },
}
_EVENTS = {
    "change_ready": {
        "en": "A finished change waits for your decision.",
        "pl": "Gotowa zmiana czeka na Twoją decyzję.",
    },
    "not_repaired": {
        "en": "The workshop did not manage to write a fix.",
        "pl": "Warsztat nie zdołał przygotować poprawki.",
    },
    "not_built": {
        "en": "The workshop did not manage to build your idea.",
        "pl": "Warsztat nie zdołał zbudować Twojego pomysłu.",
    },
    "too_dear": {
        "en": "Your idea costs more to build than the limit allows. Building has stopped.",
        "pl": "Budowa Twojego pomysłu kosztuje więcej, niż pozwala limit. Budowę zatrzymano.",
    },
    "idea_started": {
        "en": "Kazimiesh started to build your small idea. You can stop it in the panel.",
        "pl": "Kazimiesh zaczął budować Twój drobny pomysł. Możesz to zatrzymać w panelu.",
    },
    "released": {
        "en": "A small change was released. You can take it back in the panel.",
        "pl": "Drobna zmiana została wdrożona. Możesz ją cofnąć w panelu.",
    },
    "rolled_back": {
        "en": "A change was taken back. The version from before it is running.",
        "pl": "Zmiana została cofnięta. Działa wersja sprzed zmiany.",
    },
    "failed": {
        "en": "URGENT: a release stopped halfway. Look at it yourself.",
        "pl": "PILNE: wdrożenie zatrzymało się w połowie. Sprawdź je osobiście.",
    },
    "waiting": {
        "en": "A release cannot go on yet. It is tried again by itself.",
        "pl": "Wdrożenie na razie stoi. Próba powtarza się sama.",
    },
    "rollback_blocked": {
        "en": "A change made things worse and could not be taken back.",
        "pl": "Zmiana pogorszyła sytuację i nie dało się jej cofnąć.",
    },
    "rollback_proposed": {
        "en": "A released change made things worse. Decide whether to take it back.",
        "pl": "Wdrożona zmiana pogorszyła sytuację. Zdecyduj, czy ją cofnąć.",
    },
    "keys_missing": {
        "en": "A finished change cannot go out: the release keys of this application are missing or incomplete.",
        "pl": "Gotowa zmiana nie może zostać wdrożona: brakuje kluczy wdrożeniowych tej aplikacji lub są niepełne.",
    },
    "keys_missing_rollback": {
        "en": "Taking a change back waits: the release keys of this application are missing or incomplete.",
        "pl": "Cofnięcie zmiany czeka: brakuje kluczy wdrożeniowych tej aplikacji lub są niepełne.",
    },
    "keys_missing_worse": {
        "en": "A released change made things worse. It cannot be taken back until the release keys of this application are complete.",
        "pl": "Wdrożona zmiana pogorszyła sytuację. Nie da się jej cofnąć, dopóki klucze wdrożeniowe tej aplikacji nie będą kompletne.",
    },
    "card_passed": {
        "en": "The rules approved a small fix without asking you. The workshop writes it now.",
        "pl": "Reguły zatwierdziły drobną poprawkę bez pytania. Warsztat teraz ją pisze.",
    },
    "automation_off": {
        "en": "A release failed or was taken back by itself, so every fix waits for you again until you switch the automation on.",
        "pl": "Wdrożenie się nie udało albo cofnęło się samo, więc każda poprawka znów czeka na Ciebie, aż ponownie włączysz automat.",
    },
}
# The token is part of the address, so it may hold nothing that changes the address.
_TOKEN = re.compile(r"[A-Za-z0-9_:-]+")


class _HideTokens(logging.Filter):
    """The HTTP library logs request addresses, and ours contain the token."""

    def __init__(self) -> None:
        super().__init__()
        self.tokens: set[str] = set()

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        return not any(token in message for token in self.tokens)


_hide = _HideTokens()
# A filter on a parent logger does not see the records of its children, so each is named.
for _name in ("httpx", "httpcore.connection", "httpcore.http11", "httpcore.http2",
              "httpcore.proxy", "httpcore.socks"):
    logging.getLogger(_name).addFilter(_hide)


class Telegram:
    """Implements `Notifier`."""

    def __init__(self, token: str, chat_id: str, http: httpx.Client, *, language: str = "en") -> None:
        if not _TOKEN.fullmatch(token):
            raise ValueError("the Telegram token has an unexpected form")
        _hide.tokens.add(token)
        self._token = token
        self._chat_id = chat_id
        self._http = http
        self._texts = {kind: texts[language] for kind, texts in _TEXTS.items()}
        self._events = {event: texts[language] for event, texts in _EVENTS.items()}

    def cards_waiting(self, count: int, panel_url: str) -> bool:
        return self._send("cards", count, panel_url)

    def releases_waiting(self, count: int, panel_url: str) -> bool:
        return self._send("releases", count, panel_url)

    def _send(self, kind: str, count: int, panel_url: str) -> bool:
        if count < 1:
            return False
        return self._post(f"{self._texts[kind].format(count=count)}\n{panel_url}")

    def event(self, event: str, card_url: str) -> bool:
        """Tell what happened to a change, without a word about its content."""
        return self._post(f"{self._events[event]}\n{card_url}")

    def _post(self, message: str) -> bool:
        """Say whether Telegram took the message."""
        try:
            response = self._http.post(
                f"https://api.telegram.org/bot{self._token}/sendMessage",
                json={
                    "chat_id": self._chat_id,
                    "text": message,
                    "link_preview_options": {"is_disabled": True},
                },
                timeout=20,
                follow_redirects=False,
            )
        except Exception as error:  # a message that cannot be sent must not stop the run
            # Only the class name: the message of an HTTP error quotes the address.
            log.warning("telegram_failed code=%s", type(error).__name__)
            return False
        if response.status_code != 200:
            log.warning("telegram_failed code=http_%d", response.status_code)
            return False
        return True
