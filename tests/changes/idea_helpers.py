"""An idea of the invented shop, from the owner's yes on: real git and real tests, scripted models."""

from dataclasses import replace

from automation_helpers import World

from kazimiesh.core.changes import Subject
from kazimiesh.core.settings import WorkshopSettings
from kazimiesh.changes.idea_rules import IdeaAutomatic
from kazimiesh.core.types import Confidence, Risk
from kazimiesh.demo.loop import LocalRunner
from kazimiesh.demo.model import use
from kazimiesh.growth.store import SqliteIdeas
from kazimiesh.growth.types import ChangeKind, IdeaDecision, IdeaDraft, Size
from kazimiesh.release.gate import ChangedFile
from kazimiesh.repairs import repair_next

HINT = 'def hint(found):\n    return "" if found else "Try a shorter word."\n'
HINT_TEST = ("def test_an_empty_search_gives_a_hint():\n    from shop.hints import hint\n\n"
             "    assert hint([]) and not hint([1])\n")
FILES = {"shop/hints.py": HINT}
TESTS = {"tests/test_hints.py": HINT_TEST}


def draft(names=("shop/hints.py",), *, risk=Risk.LOW, change=ChangeKind.TEXT, size=Size.MEDIUM):
    listed = "".join(f"\n- {name} (new)" for name in names)
    proposal = "Say what to try when a search finds nothing."
    if names:
        proposal += f"\n\nFiles named for this change:{listed}"
    return IdeaDraft(
        seen="Some searches find nothing.", proposal=proposal, serves="More orders.", alternative="Do nothing.",
        change=change, size=size, risk=risk, confidence=Confidence.MEDIUM, why_unsure="Unknown.", expected=None,
        language="en", files=tuple(names))


def submit(files=FILES, tests=TESTS):
    listed = lambda given: [{"path": path, "content": content} for path, content in given.items()]
    return use("submit_change", {"edits": [], "files": listed(files), "tests": listed(tests)})


def approval(approve=True, topics=("none",)):
    said = {"approve": approve, "reason": "It does what the card proposes.", "topics": list(topics)}
    return use("verdict", said)


class Scripted:
    """Gives its replies in turn, and the last one from then on; keeps what it was asked."""

    def __init__(self, name, *replies):
        self.name = name
        self.replies = list(replies)
        self.requests = []

    def turn(self, request):
        self.requests.append(request)
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, BaseException):
            raise reply
        reply = reply() if callable(reply) else reply
        # The reviewer of cards is not asked about topics, and one script serves both.
        asked = request.tools[0]["input_schema"]["properties"]
        if reply.calls and reply.calls[0].name == "verdict" and "topics" not in asked:
            given = {key: value for key, value in reply.calls[0].input.items() if key != "topics"}
            return use("verdict", given)
        return reply


class IdeaWorld(World):
    def __init__(self, folder, **options):
        super().__init__(folder, **options)
        self.folder = folder
        self.author = Scripted("claude-sonnet-5-6", submit())
        self.reviewer = Scripted("claude-opus-5-6", approval())

    @property
    def ideas(self):
        return SqliteIdeas(self.conn, self.settings)

    def new_idea(self, card=None, *, decided=True):
        idea = self.ideas.create("demo-shop", "Help people whose search finds nothing.", self.now)
        self.ideas.publish(idea.id, card or draft())
        if decided:
            self.ideas.decide(idea.id, IdeaDecision.YES, self.now)
        return idea.id

    def idea(self, number):
        return self.ideas.get(number)

    def build(self, **passed):
        from datetime import timedelta

        self.now += timedelta(**passed)
        self.shop.pull()
        return repair_next(self.settings, self.conn, self.author, self.reviewer, lambda app: LocalRunner(),
                           self.shop.folder / "work", lambda: self.now)

    def built(self, card=None):
        number = self.new_idea(card)
        assert self.build().reason == "ready"
        return number

    def views(self, number):
        return self.store.of_subject(Subject("idea", number))

    def idea_steps(self, number):
        return [step for step, _ in self.views(number)[0].steps]

    def messages(self, number):
        return [row[0] for row in self.conn.execute(
            "SELECT event FROM messages WHERE idea_id = ? ORDER BY id", (number,))]

    def without_releases(self):
        self.set_app(release=replace(self.app.release, enabled=False),
                     workshop=WorkshopSettings(enabled=True, command=self.app.workshop.command))


PAGE = "shop/templates/search.html"
TEST = "tests/test_page.py"
BUILT = {PAGE: '<p class="hint">Try a shorter word.</p>\n'}
BUILT_TEST = {TEST: "from pathlib import Path\n\n\ndef test_page():\n"
                    "    page = Path(__file__).parent.parent / 'shop' / 'templates' / 'search.html'\n"
                    "    assert 'hint' in page.read_text(encoding='utf-8')\n"}


def started(world, words="Help people whose search finds nothing.", card=None):
    number = world.ideas.create("demo-shop", words, world.now).id
    world.ideas.save_draft(number, card or draft((PAGE,)), alone=world.now)
    return number


def judged(world, number, files=None, patch="+<p>Try a shorter word.</p>\n"):
    (view,) = world.views(number)
    rules = IdeaAutomatic(world.conn, world.app, lambda: world.now, number)
    files = files or [ChangedFile(path, added=True) for path in view.change.files]
    return rules.judge(view.change, files, patch)


def built_alone(world):
    world.author.replies = [submit(BUILT, BUILT_TEST)]
    number = started(world)
    assert world.build().reason == "ready"
    return number


def unmet(world, number):
    import json

    row = world.conn.execute(
        "SELECT rules FROM automatic_decisions WHERE idea_id = ? AND change_id IS NOT NULL ORDER BY id",
        (number,)).fetchone()
    return set() if row is None else {name for name, met in json.loads(row["rules"]).items() if not met}
