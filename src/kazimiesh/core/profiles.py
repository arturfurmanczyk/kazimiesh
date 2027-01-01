"""The profile of a project: what it is for, what to watch and what to guard.

A profile is a file of the owner beside the settings. It may only make the rules stricter: it adds
sensitive paths and lowers a limit, and it reaches no part of another project.
"""

import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Literal

import yaml

from kazimiesh.core.settings import (
    Settings,
    SettingsError,
    _cost,
    _Loader,
    _mapping,
    _text,
    _texts,
)
from kazimiesh.growth.types import Expected, Measure, MeasureKind

GROWTH_LIMIT_USD = Decimal("3")  # of the monthly limit, for ideas

_ID = re.compile(r"[a-z][a-z0-9-]{0,39}")
_ID_FORM = "[a-z][a-z0-9-]{0,39}"


@dataclass(frozen=True)
class PathOf:
    id: str
    app_id: str
    steps: tuple[str, ...]


@dataclass(frozen=True)
class MetricOf:
    id: str
    app_id: str
    better: Literal["lower", "higher"]
    areas: tuple[str, ...]


@dataclass(frozen=True)
class Profile:
    id: str  # of the project
    name: str
    goal: str
    target: Expected | None
    target_app: str | None
    paths: tuple[PathOf, ...]
    actions: tuple[tuple[str, str], ...]  # (app id, action)
    metrics: tuple[MetricOf, ...]
    feedback: tuple[str, ...]
    sensitive_paths: Mapping[str, tuple[str, ...]]  # by app id
    monthly_limit_usd: Decimal = GROWTH_LIMIT_USD


def with_profiles(settings: Settings, texts: Mapping[str, str]) -> Settings:
    """Read the profile of each project; `texts` are the files by project id."""
    parts: dict[str, set[str]] = {}
    for app in settings.apps:
        parts.setdefault(app.project_id, set()).add(app.id)
    profiles = {}
    for project, text in texts.items():
        if not _ID.fullmatch(project):  # the name is not quoted: it is whatever somebody called a file
            raise SettingsError("profiles: expected files named after a project")
        where = f"profiles/{project}.yaml"
        if project not in parts:
            raise SettingsError(f"{where}: no application has this project")
        profiles[project] = _profile(project, text, parts[project], where)
    apps = tuple(
        replace(app, sensitive_paths=app.sensitive_paths + profiles[app.project_id].sensitive_paths.get(app.id, ()))
        if app.project_id in profiles else app
        for app in settings.apps
    )
    return replace(settings, apps=apps, profiles=profiles)


def _profile(project: str, text: str, parts: set[str], where: str) -> Profile:
    try:
        data = yaml.load(text, Loader=_Loader)
    except (yaml.YAMLError, ValueError, TypeError, OverflowError, RecursionError):
        raise SettingsError(f"{where}: not valid YAML") from None
    data = _mapping(
        data, where, required=("name", "goal"),
        optional=("target", "paths", "actions", "metrics", "feedback", "sensitive_paths", "monthly_limit_usd"),
    )
    paths = tuple(
        _path(key, value, parts, f"{where}: paths.{key}")
        for key, value in _named(data.get("paths", {}), f"{where}: paths").items()
    )
    metrics = tuple(
        _metric(key, value, parts, f"{where}: metrics.{key}")
        for key, value in _named(data.get("metrics", {}), f"{where}: metrics").items()
    )
    actions = tuple(
        (app_id, action)
        for app_id, names in _by_part(data.get("actions", {}), parts, f"{where}: actions").items()
        for action in _ids(names, f"{where}: actions")
    )
    sensitive = {
        app_id: _texts(patterns, f"{where}: sensitive_paths")
        for app_id, patterns in _by_part(data.get("sensitive_paths", {}), parts, f"{where}: sensitive_paths").items()
    }
    limit = GROWTH_LIMIT_USD
    if "monthly_limit_usd" in data:
        limit = _cost(data["monthly_limit_usd"], f"{where}: monthly_limit_usd")
        if limit > GROWTH_LIMIT_USD:
            raise SettingsError(f"{where}: monthly_limit_usd: expected at most {GROWTH_LIMIT_USD}")
    target, target_app = (None, None)
    if "target" in data:
        target, target_app = _target(data["target"], paths, metrics, parts, f"{where}: target")
    return Profile(
        id=project, name=_text(data["name"], f"{where}: name"), goal=_text(data["goal"], f"{where}: goal"),
        target=target, target_app=target_app, paths=paths, actions=actions, metrics=metrics,
        feedback=_ids(data.get("feedback", []), f"{where}: feedback"), sensitive_paths=sensitive,
        monthly_limit_usd=limit,
    )


def _path(key: str, data: object, parts: set[str], where: str) -> PathOf:
    data = _mapping(data, where, required=("app", "steps"), optional=())
    steps = _ids(data["steps"], f"{where}.steps")
    if len(steps) < 2:
        raise SettingsError(f"{where}.steps: expected at least two steps")
    return PathOf(key, _part(data["app"], parts, f"{where}.app"), steps)


def _metric(key: str, data: object, parts: set[str], where: str) -> MetricOf:
    data = _mapping(data, where, required=("app", "better"), optional=("areas",))
    if data["better"] not in ("lower", "higher"):
        raise SettingsError(f"{where}.better: expected lower or higher")
    return MetricOf(key, _part(data["app"], parts, f"{where}.app"), data["better"],
                    _ids(data.get("areas", []), f"{where}.areas"))


def _target(data: object, paths: tuple[PathOf, ...], metrics: tuple[MetricOf, ...], parts: set[str],
            where: str) -> tuple[Expected, str]:
    """The goal in numbers: a metric, or the share of those who get from one step of a path to a later one."""
    if isinstance(data, dict) and "metric" in data:
        return _metric_target(data, metrics, parts, where)
    data = _mapping(data, where, required=("app", "path", "from", "to", "value"), optional=())
    app_id = _part(data["app"], parts, f"{where}.app")
    path = next((path for path in paths if path.id == data["path"] and path.app_id == app_id), None)
    if path is None:
        raise SettingsError(f"{where}.path: expected a path of this application")
    first, last = data["from"], data["to"]
    if first not in path.steps or last not in path.steps or path.steps.index(first) >= path.steps.index(last):
        raise SettingsError(f"{where}: expected from and to among the steps, in their order")
    value = data["value"]
    if type(value) not in (int, float) or not 0 < value <= 1:
        raise SettingsError(f"{where}.value: expected a share above 0 and at most 1")
    return Expected(Measure(MeasureKind.STEP_SHARE, path.id, first, last), float(value)), app_id


def _metric_target(data: dict, metrics: tuple[MetricOf, ...], parts: set[str], where: str) -> tuple[Expected, str]:
    data = _mapping(data, where, required=("app", "metric", "value"), optional=())
    app_id = _part(data["app"], parts, f"{where}.app")
    metric = next((m for m in metrics if m.id == data["metric"] and m.app_id == app_id), None)
    if metric is None:
        raise SettingsError(f"{where}.metric: expected a metric of this application")
    value = data["value"]
    # The upper bound also keeps out a whole number too large for float().
    if type(value) not in (int, float) or not 0 <= value <= sys.float_info.max:
        raise SettingsError(f"{where}.value: expected a number of at least 0")
    return Expected(Measure(MeasureKind.METRIC, metric.id), float(value)), app_id


def _named(data: object, where: str) -> dict:
    """A mapping from names that go into files and addresses."""
    if not isinstance(data, dict) or not all(isinstance(key, str) and _ID.fullmatch(key) for key in data):
        raise SettingsError(f"{where}: expected a mapping from names such as {_ID_FORM}")
    return data


def _by_part(data: object, parts: set[str], where: str) -> dict:
    if not isinstance(data, dict) or not set(data) <= parts:
        raise SettingsError(f"{where}: expected a mapping from applications of this project")
    return data


def _part(value: object, parts: set[str], where: str) -> str:
    if not isinstance(value, str) or value not in parts:
        raise SettingsError(f"{where}: expected an application of this project")
    return value


def _ids(value: object, where: str) -> tuple[str, ...]:
    names = _texts(value, where)
    if not all(_ID.fullmatch(name) for name in names) or len(set(names)) != len(names):
        raise SettingsError(f"{where}: expected different names such as {_ID_FORM}")
    return names
