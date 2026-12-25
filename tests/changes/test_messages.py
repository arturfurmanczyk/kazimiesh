from change_helpers import NOW, database

from kazimiesh.changes.messages import ChangeOwner, Messages
from kazimiesh.release.flow import Event, Owner
from kazimiesh.release.gate import Code


class Phone:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.got = []

    def event(self, event, url):
        self.got.append((event, url))
        return self.answers.pop(0) if self.answers else True


def test_a_message_is_sent_until_it_arrives_and_then_never_again(tmp_path):
    messages = Messages(database(tmp_path), lambda: NOW)
    owner: Owner = ChangeOwner(messages, 5)
    for _ in range(3):
        assert owner.tell("demo-shop", 1, Event.WAITING, Code.REPOSITORY)
    phone = Phone(False)
    assert not messages.send(phone, "https://panel.demo-shop.invalid/")
    assert messages.send(phone, "https://panel.demo-shop.invalid/")
    assert phone.got == [("waiting", "https://panel.demo-shop.invalid/cards/1")] * 2
    owner.tell("demo-shop", 1, Event.WAITING, Code.REPOSITORY)
    messages.send(phone, "https://panel.demo-shop.invalid/")
    assert len(phone.got) == 2
    owner.tell("demo-shop", 1, Event.FAILED, Code.MIGRATION)  # another message
    messages.send(phone, "https://panel.demo-shop.invalid/")
    assert phone.got[-1][0] == "failed"


def test_without_a_phone_nothing_piles_up(tmp_path):
    messages = Messages(database(tmp_path), lambda: NOW)
    messages.write("change 1", 1, "failed")
    assert messages.send(None, "")
    phone = Phone()
    messages.send(phone, "")
    assert phone.got == []
