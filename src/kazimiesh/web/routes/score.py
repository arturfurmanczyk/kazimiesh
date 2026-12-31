"""How well Kazimiesh does its work."""

from __future__ import annotations

import json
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
            query=request.url.query, enough=ENOUGH, known=KNOWN_STOPS, repair_reasons=repair_reasons(language),
            count=lambda value: missing(language, value),
            score=lambda value: score_of(language, value),
            usd=lambda value: missing(language, value, " USD"),
            days=lambda value: missing(language, value),
            since=lambda day: written_day(language, date.fromisoformat(day)),
        )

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
