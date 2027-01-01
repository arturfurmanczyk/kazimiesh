import pytest

from kazimiesh.diagnosis.risk import names_sensitive_words


@pytest.mark.parametrize("text", [
    # prices and payments
    "Show the price next to the button", "A cheaper pricing table", "Offer a discount", "Pay later",
    "Faster payments", "Send the invoice", "Refund in one click", "Yearly subscription", "Add the VAT rate",
    "Pokaż ceny przy przycisku", "Nowy cennik", "Szybsza płatność", "platnosc bez konta", "Zapłać później",
    "Wyślij fakturę", "Dodaj opłatę za dostawę", "Przelew po zakupie",
    # personal data, consent and permissions
    "Keep personal data shorter", "GDPR notice", "Change the privacy text", "Ask for consent", "Reset the password",
    "Cookie banner", "New permissions for editors", "Admin panel for staff",
    "Formularz z danymi osobowymi", "Lista danych klientów", "Zgody przy zapisie", "Nowe hasło do konta",
    "Uprawnienia redaktora", "Baner o ciasteczkach",
    # legal texts
    "Rewrite the terms of use", "A clearer legal notice", "Show the licence", "Longer warranty",
    "Skróć regulamin", "Zapis prawny w stopce", "Nowa umowa dla partnerów", "Polityka prywatności",
    # deleting
    "Delete old drafts", "Remove the account", "Erase history", "Usuń konto", "Usuwanie starych plików",
    "Skasować koszyk", "delete_account",
])
def test_words_about_money_people_law_and_deleting_are_caught(text):
    assert names_sensitive_words(["An idea.", text])


@pytest.mark.parametrize("text", [
    "Show three example searches on the empty page.", "A feed of news", "A better place for the search box",
    "Load the payload faster", "Make the centre of the page calmer", "Percentages in the chart", "Feel at home",
    "Pokaż trzy przykłady na pustej stronie", "Przenieś przycisk do centrum ekranu", "Ustawienia widoku",
    "Zrób to zgodnie z opisem", "Plac zabaw na mapie", "Po prawej stronie", "Lepsze rolety w sklepie",
    "Możliwość umówić wizytę", "Docenić klienta", "Wyszukiwarka w sklepie", "",
])
def test_ordinary_words_are_not_caught(text):
    assert not names_sensitive_words([text])
