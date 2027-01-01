"""The panel with ideas, over a real database, with an invented project."""

import html
import re
from dataclasses import replace
from datetime import timedelta

from projects_helpers import Screen, app_settings, settings

from kazimiesh.core.profiles import with_profiles
from kazimiesh.core.types import Confidence, Risk, Verdict
from kazimiesh.growth.types import (
    ChangeKind,
    Expected,
    IdeaDecision,
    IdeaDraft,
    IdeaReject,
    IdeaStatus,
    Judged,
    Measure,
    MeasureKind,
    Size,
    Stage,
)

PROFILE = """\
name: Demo shop
goal: More visitors finish an order, at least 5 of 100.
target: {app: demo-shop, path: buy, from: product, to: order, value: 0.05}
paths:
  buy: {app: demo-shop, steps: [product, cart, order]}
actions: {demo-shop: [add-to-cart]}
metrics:
  load-time: {app: demo-shop, better: lower, areas: [home, product]}
"""

SHARE = Expected(Measure(MeasureKind.STEP_SHARE, "buy", "product", "order"), 0.05)
USE = Expected(Measure(MeasureKind.ACTION_USE, "add-to-cart"), 5)


def configured(**more):
    apps = (app_settings("demo-shop", "Demo shop", project="demo"), app_settings("my-app", "My app"))
    return with_profiles(settings(apps=apps, **more), {"demo": PROFILE})


def draft(**more):
    values = dict(
        seen="Most visitors leave on the product page.", proposal="Show three example searches.",
        serves="More visitors finish an order.", alternative="Ask five visitors first.", change=ChangeKind.LAYOUT,
        size=Size.MEDIUM, risk=Risk.LOW, confidence=Confidence.LOW, why_unsure="Nobody knows why they leave.",
        expected=SHARE, language="en",
    )
    return IdeaDraft(**{**values, **more})


class Ideas(Screen):
    def __init__(self, tmp_path, **more):
        super().__init__(tmp_path, configured(**more), ideas=True)
        self.sign_in()

    # Ideas made straight in the store, in the state a test needs.

    def waiting(self, words="Show example searches.", app_id="demo-shop"):
        return self.ideas.create(app_id, words, self.clock()).id

    def drafted(self, **more):
        idea_id = self.waiting()
        self.ideas.save_draft(idea_id, draft(**more))
        return idea_id

    def opened(self, words="Show example searches.", app_id="demo-shop", **more):
        idea_id = self.waiting(words, app_id)
        self.ideas.publish(idea_id, draft(**more))
        return idea_id

    def talking(self, **more):
        idea_id = self.opened(**more)
        self.ideas.decide(idea_id, IdeaDecision.TALK, self.clock())
        return idea_id

    def building(self, **more):
        idea_id = self.opened(**more)
        self.ideas.decide(idea_id, IdeaDecision.YES, self.clock())
        return idea_id

    def measuring(self, **more):
        idea_id = self.building(**more)
        self.ideas.start_measuring(idea_id, self.clock().date() - timedelta(days=30))
        return idea_id

    def closed(self, verdict=Verdict.HELPED, before=0.04, after=0.06, **more):
        idea_id = self.measuring(**more)
        day = self.clock().date()
        self.ideas.close(idea_id, Judged(verdict, before, after), day - timedelta(days=58), day, self.clock())
        return idea_id

    def refused(self, idea_id):
        self.ideas.decide(idea_id, IdeaDecision.NO, self.clock(), IdeaReject.TOO_EXPENSIVE)
        return idea_id

    # What a browser does.

    def csrf(self):
        return re.search(r'name="csrf" value="([^"]+)"', self.client.get("/").text).group(1)

    def post(self, path, **fields):
        if path.endswith("/publish") and "shown" not in fields:
            # As the form of a page drawn just now would send it.
            idea = self.ideas.get(int(path.split("/")[2]))
            fields["shown"] = str(idea.status)
        return self.client.post(path, data={"csrf": self.csrf(), **fields}, headers={"accept-language": "en"})

    def text(self, path, language="en"):
        """The page as it reads: without the entities of HTML."""
        return html.unescape(self.page(path, language))

    def status(self, idea_id):
        return self.ideas.get(idea_id).status

    def count(self, table):
        return self.conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    def card_fields(self, **more):
        return {
            "seen": "Seen by me.", "proposal": "Add example searches.", "serves": "The goal.",
            "alternative": "Do nothing.", "why_unsure": "Not much is known.", "change": "layout",
            "confidence": "medium", "measure": "none", "target": "", **more,
        }


__all__ = ["Ideas", "IdeaStatus", "Stage", "USE", "SHARE", "configured", "draft", "replace"]
