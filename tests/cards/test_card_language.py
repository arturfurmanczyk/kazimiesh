from datetime import timedelta

from card_helpers import NOW, draft

from kazimiesh.core.types import CardKind, Decision


def test_a_card_keeps_its_language(cards):
    old = cards.create("demo-shop", draft(1), NOW)
    new = cards.create("demo-shop", draft(2, language="pl"), NOW)
    assert (cards.get(old.id).draft.language, cards.get(new.id).draft.language) == ("en", "pl")


def test_the_work_order_in_polish(cards):
    card = cards.create("demo-shop", draft(1, language="pl"), NOW)
    text = cards.work_order(card.id)
    for part in ("# Zlecenie dla karty 1", "## Co widać", "## Przyczyna i miejsce", "## Obietnica",
                 "## Zakazy", "Nie usuwaj i nie osłabiaj testów.", "Nie scalaj i nie wdrażaj bez właściciela.",
                 "Cel: udział błędów 1% lub mniej. Ocena po co najmniej 14 dniach od wdrożenia.", "aplikacja: demo-shop", "search.query", "shop/search.py:12"):
        assert part in text, part
    for english in ("Work order", "Do not ", "Evidence", "Promise"):
        assert english not in text


def test_the_work_order_for_data_in_polish(cards):
    card = cards.create("demo-shop", draft(1, language="pl", kind=CardKind.NEEDS_DATA, cause=None,
                                           cause_location=None, confidence=None, promise=None), NOW)
    text = cards.work_order(card.id)
    assert "## Co zapisywać" in text and "Nie zapisuj danych osobowych" in text and "Record" not in text


def test_earlier_fixes_do_not_hold_the_card_itself(cards, conn):
    first = cards.create("demo-shop", draft(1, fix="first fix"), NOW)
    cards.decide(first.id, Decision.YES, NOW)
    conn.execute("UPDATE cards SET status = 'closed' WHERE id = ?", (first.id,))
    second = cards.create("demo-shop", draft(1, fix="second fix"), NOW + timedelta(days=30))
    assert [p.fix for p in cards.history(1, before_card=second.id)] == ["first fix"]
    assert list(cards.history(1, before_card=first.id)) == []
    assert [p.fix for p in cards.history(1)] == ["first fix", "second fix"]
