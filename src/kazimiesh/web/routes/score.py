"""How well Kazimiesh does its work."""

from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, date

from fastapi import FastAPI, Request
from starlette.responses import Response

from kazimiesh.analytics.report import ENOUGH, PERIODS, Filters
from kazimiesh.core.words import day as written_day
from kazimiesh.web.config import DEMO_MARK
from kazimiesh.web.panel import KNOWN_STOPS, Panel
from kazimiesh.web.texts import keys, number, text


def add(app: FastAPI, panel: Panel) -> None:
    def filtered(request: Request) -> tuple[Filters, dict]:
        """The numbers as asked for. What is not one of the offered choices is left out."""
        asked = request.query_params
        everything = panel.analytics(Filters())
        versions = [item["version"] for item in everything["versions"]]
        days = next((days for days in PERIODS if asked.get("days") == str(days)), None)
        app_id = asked.get("app") if asked.get("app") in everything["apps"] else None
        version = asked.get("version") if asked.get("version") in versions else None
        return Filters(days, app_id, version), everything

    @app.get("/analytics")
    async def analytics_page(request: Request):
        if panel.session_of(request) is None:
            return panel.redirect("/login?next=/analytics")
        language = panel.language_of(request)
        chosen, everything = filtered(request)
        found = panel.analytics(chosen) if chosen != Filters() else everything
        versions = [item["version"] for item in everything["versions"]]
        pair = [request.query_params.get(name) for name in ("a", "b")]
        compared = None
        if all(version in versions for version in pair):
            compared = [(version, panel.analytics(Filters(chosen.days, chosen.app, version))) for version in pair]
        return panel.page(
            request, "analytics.html", area="score", report=found, chosen=chosen, periods=PERIODS, pair=pair, compared=compared,
            conclusion=f"score.conclusion_{found['progress']['state']}", slots=slots_of(found["progress"]),
            answers=answers_of(language, found, chosen != Filters()), app_name=app_name,
            query=request.url.query, enough=ENOUGH, known=KNOWN_STOPS, repair_reasons=repair_reasons(language),
            count=lambda value: missing(language, value),
            score=lambda value: score_of(language, value),
            usd=lambda value: missing(language, value, " USD"),
            days=lambda value: missing(language, value),
            since=lambda day: written_day(language, date.fromisoformat(day)),
        )

    def app_name(app_id: str) -> str:
        return panel.app_name(app_id) if panel.projects else app_id

    def slots_of(progress: dict) -> list[tuple[str, int]]:
        """The places of the first cards, by what is known of each."""
        return [("right", progress["right"]), ("wrong", progress["rated"] - progress["right"]),
                ("unrated", progress["cards"] - progress["rated"]), ("free", progress["of"] - progress["cards"])]

    def answers_of(language: str, found: dict, narrowed: bool) -> list[dict[str, str]]:
        """The numbers of the report as sentences. The tables below show the same numbers."""
        def say(key: str, **values: object) -> str:
            return text(language, f"score.{key}", **values)

        def counted(*pairs: tuple[str, int]) -> list[str]:
            """What did not happen is left out: a row of zeros tells nothing."""
            return [f"{text(language, key)}: {value}." for key, value in pairs if value]

        cause, worth, helped = [say("no_ratings")], [say("no_cards")], [say("no_verdicts")]
        cost, stops, workshop = [say("no_costs")], [say("no_diagnoses")], [say("no_workshop")]
        if accuracy := found["accuracy"]:
            score = accuracy["all"]
            if score["rated"]:
                cause = [say("right", right=score["right"], rated=score["rated"])]
            if score["share"] is not None:
                cause.append(say("share", share=score["share"]))
            elif score["rated"] and (narrowed or found["progress"]["state"] == "pending"):
                # Once the threshold is decided, the heading is a conclusion: this may not deny it.
                cause.append(say("few"))
            cause += counted(("cause.unknown", accuracy["unknown"]))
        if decisions := found["decisions"]:
            worth = [say("approved", yes=decisions["yes"], cards=decisions["cards"]), *counted(
                ("stats.by_rules", decisions["by_rules"]), ("past.no", decisions["no"]),
                ("past.later", decisions["later"]), ("past.undecided", decisions["waiting"]))]
        if verdicts := found["verdicts"]:
            helped = [say("measured", count=sum(verdicts.values())),
                      *counted(*((f"verdict.{verdict}", value) for verdict, value in verdicts.items()))]
        if costs := found["costs"]:
            cost = [say("spent", amount=number(language, costs["total_usd"])), *(
                say(key, amount=number(language, costs[name]))
                for key, name in (("card_costs", "card_usd"), ("help_costs", "helped_usd")) if costs[name] is not None)]
        if (without := found["stops"]["without_card"]) is not None:
            stops = [say("no_stops")]
            if without:
                reasons = Counter()
                for reason, times in without.items():
                    reasons[f"stats.reason.{reason if reason in KNOWN_STOPS else 'other'}"] += times
                stops = [say("without_card", count=sum(without.values())), *counted(*reasons.most_common())]
            if cut := counted(("stats.interrupted", found["stops"]["interrupted"])):
                stops = [*(stops if without else []), *cut]
        stops += counted(("stats.failed_runs", sum((found["stops"]["failed_runs"] or {}).values())))
        if runs := found["workshop"]:
            workshop = counted(("stats.repair_runs", runs["runs"]), ("score.ready", runs["outcomes"].get("ready", 0)),
                               ("stats.rollbacks", runs["rollbacks"]))
        return [{"name": name, "question": text(language, f"stats.q_{name}"), "words": " ".join(words)}
                for name, words in (("cause", cause), ("worth", worth), ("help", helped), ("cost", cost),
                                    ("stops", stops), ("workshop", workshop))]

    def repair_reasons(language: str) -> set[str]:
        return {key.removeprefix("repair.") for key in keys(language) if key.startswith("repair.")}

    def missing(language: str, value: float | None, unit: str = "") -> str:
        """No data is written as words, so that it never looks like a zero."""
        if value is None:
            return text(language, "stats.no_data")
        return number(language, value) + unit

    def score_of(language: str, score: dict | None) -> str:
        if score is None or not score["rated"]:
            return text(language, "stats.no_data")
        written = text(language, "stats.of", part=score["right"], whole=score["rated"])
        return written if score["share"] is None else f"{written} ({score['share']}%)"

    @app.get("/analytics/export.json")
    async def analytics_export(request: Request):
        if panel.session_of(request) is None:
            return panel.redirect("/login?next=/analytics")
        chosen, everything = filtered(request)
        found = panel.analytics(chosen) if chosen != Filters() else everything
        if panel.config.demo:
            found = {"demo": DEMO_MARK, **found}
        name = f"kazimiesh-numbers-{panel.clock().astimezone(UTC):%Y-%m-%d}.json"
        return Response(
            json.dumps(found, ensure_ascii=False, indent=2), media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="{name}"'},
        )
