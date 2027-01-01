"""Application settings, read from YAML, and the paths that are treated as sensitive."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import time
from decimal import Decimal
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from kazimiesh.core.own import APP_ID, Part, part_of

if TYPE_CHECKING:  # profiles are read with the helpers of this module
    from kazimiesh.core.profiles import Profile


class SettingsError(ValueError):
    """The settings are refused. The message names the key and never its value."""


@dataclass(frozen=True)
class Source:
    host: str
    user: str
    port: int = 22


@dataclass(frozen=True)
class WorkshopSettings:
    """How a fix is written and tested. None in a field: the default of `workshop.paths.RepoRules`."""

    enabled: bool = False
    command: tuple[str, ...] | None = None   # the same as in the settings of the tester
    test_folders: tuple[str, ...] | None = None
    test_names: tuple[str, ...] | None = None


@dataclass(frozen=True)
class ReleaseSettings:
    """Where a finished change goes, and when."""

    enabled: bool = False
    remote: str = ""                         # the shared repository, as git writes it
    branch: str = "main"
    server: Source | None = None             # of deploy, health and rollback; None: the source
    window: tuple[time, time] | None = None  # the hours in which production may change
    zone: str = "UTC"                        # of the window


# When a small change may start to go out unasked, on the clock of `ReleaseSettings.zone`. The end
# leaves time for the merge and the deploy before 16:00.
AUTOMATIC_HOURS = (time(9), time(15, 45))


@dataclass(frozen=True)
class AutomaticSettings:
    """Small fixes that go on without a question. Works only together with autonomy 3."""

    enabled: bool = False
    after_releases: int = 5  # so many good releases in a row come first


@dataclass(frozen=True)
class AppSettings:
    id: str                                  # [a-z][a-z0-9-]{0,39}
    name: str
    source: Source | None                    # None for Kazimiesh itself and for a part without an export
    code_path: str                           # read-only copy of the code; with code_remote the service sets it
    release_by: Literal["version", "date"] = "version"
    expected_codes: tuple[str, ...] = ()     # correct behaviour, such as forbidden
    sensitive_paths: tuple[str, ...] = ()    # added to DEFAULT_SENSITIVE_PATHS
    autonomy: Literal[1, 2, 3] = 1
    code_remote: str = ""                    # the repository, as git writes it, to keep the copy from
    code_tag: str = "v{version}"             # the tag of a version in it
    code_branch: str = ""                    # followed instead of a tag, for an application without versions
    visible_paths: tuple[str, ...] = ()      # when given, a model sees nothing beside these
    hidden_paths: tuple[str, ...] = ()       # kept from every model, beside the names of secrets
    shown_paths: tuple[str, ...] = ()        # files of code that only have the name of a secret
    closed_paths: tuple[str, ...] = ()       # models read them, and no change to them is written or released
    workshop: WorkshopSettings = WorkshopSettings()  # off
    release: ReleaseSettings = ReleaseSettings()     # off
    automatic: AutomaticSettings = AutomaticSettings()  # off
    own: bool = False                        # Kazimiesh itself; see `core.own`
    project: str = ""                        # empty: a project of its own
    connection: Literal["module", "plugin", "connector"] = "module"

    @property
    def project_id(self) -> str:
        return self.project or self.id

    @property
    def has_code(self) -> bool:
        return self.own or bool(self.code_path or self.code_remote)

    @property
    def watched(self) -> bool:
        """Whether there is an export to fetch."""
        return self.own or self.source is not None


@dataclass(frozen=True)
class Settings:
    apps: tuple[AppSettings, ...]
    max_open_cards: int = 5
    problems_per_diagnosis: int = 3
    monthly_limit_usd: Decimal = Decimal("10")
    model: str = "claude-sonnet-5-6"         # used for the diagnosis
    author_model: str | None = None          # writes the fixes; None: `model` does
    reviewer_model: str = "claude-opus-5-6"  # reads what the author wrote, so it must be another one
    idea_author_model: str | None = None     # writes the changes of ideas; None: `model` does
    # The highest price of each model of OpenRouter: dollars per million tokens in and out.
    openrouter_prices: Mapping[str, tuple[Decimal, Decimal]] = field(default_factory=dict)
    night_at: time = time(2, 30)             # UTC, every night
    diagnosis_day: int = 0                   # 0 is Monday
    diagnosis_at: time = time(5, 0)          # UTC
    time_zone: str = "UTC"                   # of the hours in the panel; days are counted in UTC all the same
    language: str = "en"                     # of new cards; set by KAZIMIESH_LANGUAGE, not the file
    profiles: Mapping[str, Profile] = field(default_factory=dict)  # by project id, from files of their own

    @property
    def own_app(self) -> AppSettings | None:
        """Kazimiesh itself, when it watches itself."""
        return next((app for app in self.apps if app.own), None)

    def profile_of(self, app_id: str) -> Profile | None:
        app = next((app for app in self.apps if app.id == app_id), None)
        return None if app is None else self.profiles.get(app.project_id)


DEFAULT_SENSITIVE_PATHS: tuple[str, ...] = (
    "*auth*", "*login*", "*permission*", "*access*", "*secret*", "*credential*", "*.env*",
    "*migration*", "*payment*", "*checkout*", "*price*", "*privacy*",
    # What builds, installs or starts the application steers production.
    "*dockerfile*", "*containerfile*", "*compose*.y*ml", "*deploy*", "*jenkinsfile*", ".circleci/*", ".gitlab-ci*",
    "*.sh", "*.tf", "*makefile", "*requirements*.txt", "*.lock", "*-lock.*", "*package.json", "*pyproject.toml",
    "*go.mod", "*go.sum", "*cargo.toml", "*gemfile", "*composer.json", "*pom.xml", "*.gradle*", "*procfile",
    "*nginx*", "*.htaccess",
    "claude.md", "*/claude.md", "agents.md", "*/agents.md", ".github/*",
)

_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_HOUR = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])")

_GIT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+/-]{0,199}")
_APP_ID = re.compile(r"[a-z][a-z0-9-]{0,39}")
# maker/model. An ending such as ":online" would add paid extras or change the price.
_OPENROUTER_MODEL = re.compile(r"[a-z0-9][a-z0-9-]*/[a-z0-9][a-z0-9._-]*")
# These two become arguments of ssh, so they must not start with "-".
_SSH_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:-]{0,252}")


class _Loader(yaml.SafeLoader):
    """The safe loader, but a repeated key is an error instead of a silent replacement."""

    def construct_mapping(self, node, deep=False):
        keys = [self.construct_object(key, deep=True) for key, _ in node.value]
        if len(set(keys)) != len(keys):
            raise yaml.YAMLError("repeated key")
        return super().construct_mapping(node, deep)


def load_settings(text: str) -> Settings:
    try:
        data = yaml.load(text, Loader=_Loader)
    except (yaml.YAMLError, ValueError, TypeError, OverflowError, RecursionError):
        # The parser's message quotes the file, so it is not passed on.
        raise SettingsError("settings: not valid YAML") from None

    data = _mapping(
        data,
        "settings",
        required=("apps",),
        optional=("max_open_cards", "problems_per_diagnosis", "monthly_limit_usd", "model", "author_model",
                  "reviewer_model", "idea_author_model", "openrouter_prices", "night_at", "diagnosis_at", "time_zone"),
    )
    if not isinstance(data["apps"], list) or not data["apps"]:
        raise SettingsError("apps: expected a list with at least one application")
    apps = tuple(_app(item, f"apps[{index}]") for index, item in enumerate(data["apps"]))
    if len({app.id for app in apps}) != len(apps):
        raise SettingsError("apps: the same id is used twice")
    if any(app.own for app in apps[:-1]):
        raise SettingsError("apps: the application with own: true is one, and stands last")

    values = {}
    for key in ("max_open_cards", "problems_per_diagnosis"):
        if key in data:
            values[key] = _integer(data[key], key, 1)
    if "monthly_limit_usd" in data:
        values["monthly_limit_usd"] = _cost(data["monthly_limit_usd"], "monthly_limit_usd")
    if "openrouter_prices" in data:
        values["openrouter_prices"] = _prices(data["openrouter_prices"])
    for key in ("model", "author_model", "reviewer_model", "idea_author_model"):
        if key in data:
            values[key] = _text(data[key], key)
            if from_openrouter(values[key]) and values[key] not in values.get("openrouter_prices", {}):
                raise SettingsError(f"{key}: a model of OpenRouter needs its highest price in openrouter_prices")
    if "night_at" in data:
        values["night_at"] = _hour(data["night_at"], "night_at")
    if "diagnosis_at" in data:
        day, _, hour = _text(data["diagnosis_at"], "diagnosis_at").partition(" ")
        if day not in _DAYS:
            raise SettingsError('diagnosis_at: expected a day and an hour, as "mon 05:00"')
        values["diagnosis_day"] = _DAYS.index(day)
        values["diagnosis_at"] = _hour(hour, "diagnosis_at")
    if "time_zone" in data:
        values["time_zone"] = _zone(data["time_zone"], "time_zone")
    settings = Settings(apps=apps, **values)
    author = settings.author_model or settings.model
    if any(app.workshop.enabled for app in apps) and _bare(author) == _bare(settings.reviewer_model):
        raise SettingsError("reviewer_model: expected another model than the one that writes the fixes")
    ideas = settings.idea_author_model or settings.model
    if any(app.workshop.enabled and app.release.enabled for app in apps) and _bare(ideas) == _bare(
            settings.reviewer_model):
        raise SettingsError("idea_author_model: expected another model than the one that reviews")
    return settings


def from_openrouter(model: str) -> bool:
    """Whether the name is one of OpenRouter, maker/model."""
    return "/" in model


def _bare(model: str) -> str:
    """The same for one model, whether it is reached directly or through OpenRouter."""
    return model.rpartition("/")[2].replace(".", "-")


def _prices(given: object) -> dict[str, tuple[Decimal, Decimal]]:
    if not isinstance(given, dict):
        raise SettingsError("openrouter_prices: expected a mapping")
    prices = {}
    for name, price in given.items():
        if not isinstance(name, str) or not _OPENROUTER_MODEL.fullmatch(name):
            raise SettingsError("openrouter_prices: expected names such as maker/model-1.0")
        where = f"openrouter_prices.{name}"
        price = _mapping(price, where, required=("input", "output"), optional=())
        prices[name] = (_cost(price["input"], f"{where}.input"), _cost(price["output"], f"{where}.output"))
    return prices


def _hour(value: object, where: str) -> time:
    found = _HOUR.fullmatch(value) if isinstance(value, str) else None
    if found is None:
        raise SettingsError(f'{where}: expected an hour in quotes, as "02:30"')
    return time(int(found[1]), int(found[2]))


def is_sensitive(path: str, app: AppSettings) -> bool:
    name = _normalise(path)
    patterns = DEFAULT_SENSITIVE_PATHS + app.sensitive_paths
    return any(fnmatchcase(name, _normalise(pattern)) for pattern in patterns)


def is_closed(path: str, app: AppSettings) -> bool:
    """Whether no change to this path may be written or released, whoever says yes: for one, because the
    server refuses to deploy it. A pattern fits a whole path from the root, and closes all below it.
    Of Kazimiesh itself all is closed that `core.own` does not open."""
    if app.own:
        return part_of(path) == Part.CLOSED
    parts = _normalise(path).split("/")
    above = ["/".join(parts[:end]) for end in range(1, len(parts) + 1)]
    return any(fnmatchcase(name, _normalise(pattern)) for pattern in app.closed_paths for name in above)


def _normalise(path: str) -> str:
    path = path.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path.lower()


def is_git_name(name: str) -> bool:
    """Say whether git takes this for the name of one tag or branch, and for nothing else."""
    return (_GIT_NAME.fullmatch(name) is not None and ".." not in name and "//" not in name
            and not name.endswith((".", "/", ".lock")))


def _own(data: dict, where: str) -> AppSettings:
    """Kazimiesh itself. Its data and its code are at hand, and nothing about it can be switched on."""
    data = _mapping(data, where, required=("id", "name", "own"), optional=("expected_codes",))
    if data["id"] != APP_ID:
        raise SettingsError(f"{where}.id: expected {APP_ID} beside own: true")
    return AppSettings(
        id=APP_ID, name=_text(data["name"], f"{where}.name"), source=None, code_path="", own=True,
        release_by="date",  # its version is a number made of the code, which nobody knows by heart
        visible_paths=("kazimiesh",),  # beside it stand the packages of others
        expected_codes=_texts(data.get("expected_codes", []), f"{where}.expected_codes"),
    )


def _app(data: object, where: str) -> AppSettings:
    if isinstance(data, dict) and "own" in data:
        if _switch(data["own"], f"{where}.own"):
            return _own(data, where)
        data = {key: value for key, value in data.items() if key != "own"}
    data = _mapping(
        data,
        where,
        required=("id", "name"),
        optional=("source", "project", "connection", "code_path", "code_remote", "code_tag", "code_branch", "visible_paths", "hidden_paths", "shown_paths", "release_by", "expected_codes", "sensitive_paths", "closed_paths", "autonomy", "workshop", "release", "automatic"),
    )
    app_id = _text(data["id"], f"{where}.id")
    if not _APP_ID.fullmatch(app_id):
        raise SettingsError(f"{where}.id: expected [a-z][a-z0-9-]{{0,39}}")

    release_by = data.get("release_by", "version")
    if release_by not in ("version", "date"):
        raise SettingsError(f"{where}.release_by: expected version or date")
    connection = data.get("connection", "module")
    if connection not in ("module", "plugin", "connector"):
        raise SettingsError(f"{where}.connection: expected module, plugin or connector")
    project = _text(data["project"], f"{where}.project") if "project" in data else ""
    if project and not _APP_ID.fullmatch(project):
        raise SettingsError(f"{where}.project: expected [a-z][a-z0-9-]{{0,39}}")
    source = _source(data["source"], f"{where}.source") if "source" in data else None

    if "code_path" in data and "code_remote" in data:
        raise SettingsError(f"{where}: expected code_path or code_remote, not both")
    has_code = "code_path" in data or "code_remote" in data
    if source is not None and not has_code:
        raise SettingsError(f"{where}: missing key code_path")
    remote = _text(data["code_remote"], f"{where}.code_remote") if "code_remote" in data else ""
    if remote.startswith("-"):
        raise SettingsError(f"{where}.code_remote: this name cannot be used with git")
    tag = _text(data.get("code_tag", "v{version}"), f"{where}.code_tag")
    if "{version}" not in tag:
        raise SettingsError(f"{where}.code_tag: expected {{version}} in it")
    branch = _text(data["code_branch"], f"{where}.code_branch") if "code_branch" in data else ""
    if branch and (not remote or "code_tag" in data):
        raise SettingsError(f"{where}.code_branch: expected with code_remote and without code_tag")
    if branch and not is_git_name(branch):
        raise SettingsError(f"{where}.code_branch: expected the name of a branch")
    if remote and source is None and not branch:  # no export names the version that a tag needs
        raise SettingsError(f"{where}: missing key code_branch")
    if "visible_paths" in data and not data["visible_paths"]:
        raise SettingsError(f"{where}.visible_paths: expected at least one path")

    workshop = _workshop(data.get("workshop", {}), f"{where}.workshop")
    release = _release(data.get("release", {}), f"{where}.release")
    if (source is None or not has_code) and (workshop.enabled or release.enabled):
        raise SettingsError(f"{where}: workshop and release cannot be on for a part without a source or code")
    automatic = _automatic(data.get("automatic", {}), f"{where}.automatic")
    if automatic.enabled and release.window and not _overlap(release.window, AUTOMATIC_HOURS):
        raise SettingsError(f"{where}.automatic: release.window has no hour from 09:00 to 15:45")
    if automatic.enabled and "zone" not in data.get("release", {}):
        raise SettingsError(f"{where}.automatic: missing key release.zone")  # or the hours would be those of UTC

    return AppSettings(
        id=app_id,
        name=_text(data["name"], f"{where}.name"),
        source=source,
        code_path=_text(data["code_path"], f"{where}.code_path") if "code_path" in data else "",
        code_remote=remote,
        code_tag=tag,
        code_branch=branch,
        visible_paths=_paths(data.get("visible_paths", []), f"{where}.visible_paths", patterns=False),
        hidden_paths=_paths(data.get("hidden_paths", []), f"{where}.hidden_paths"),
        shown_paths=_paths(data.get("shown_paths", []), f"{where}.shown_paths", patterns=False),
        release_by=release_by,
        expected_codes=_texts(data.get("expected_codes", []), f"{where}.expected_codes"),
        sensitive_paths=_texts(data.get("sensitive_paths", []), f"{where}.sensitive_paths"),
        closed_paths=_closed(data.get("closed_paths", []), f"{where}.closed_paths"),
        autonomy=_integer(data.get("autonomy", 1), f"{where}.autonomy", 1, 3),
        workshop=workshop,
        release=release,
        automatic=automatic,
        project=project,
        connection=connection,
    )


def _source(data: object, where: str) -> Source:
    data = _mapping(data, where, required=("host", "user"), optional=("port",))
    return Source(
        host=_ssh_name(data["host"], f"{where}.host"),
        user=_ssh_name(data["user"], f"{where}.user"),
        port=_integer(data.get("port", 22), f"{where}.port", 1, 65535),
    )


def _workshop(data: object, where: str) -> WorkshopSettings:
    lists = ("command", "test_folders", "test_names")
    data = _mapping(data, where, required=(), optional=("enabled", *lists))
    found = {key: _texts(data[key], f"{where}.{key}") for key in lists if key in data}
    for key, value in found.items():
        if not value:
            raise SettingsError(f"{where}.{key}: expected at least one text")
    return WorkshopSettings(enabled=_switch(data.get("enabled", False), f"{where}.enabled"), **found)


def _release(data: object, where: str) -> ReleaseSettings:
    data = _mapping(data, where, required=(), optional=("enabled", "remote", "branch", "server", "window", "zone"))
    enabled = _switch(data.get("enabled", False), f"{where}.enabled")
    if enabled and "remote" not in data:
        raise SettingsError(f"{where}: missing key remote")
    values = {}
    for key in ("remote", "branch"):
        if key in data:
            values[key] = _text(data[key], f"{where}.{key}")
            if values[key].startswith("-"):
                raise SettingsError(f"{where}.{key}: this name cannot be used with git")
    if "server" in data:
        values["server"] = _source(data["server"], f"{where}.server")
    if "window" in data:
        start, _, end = _text(data["window"], f"{where}.window").partition("-")
        values["window"] = _hour(start, f"{where}.window"), _hour(end, f"{where}.window")
        if values["window"][0] == values["window"][1]:
            raise SettingsError(f"{where}.window: expected two different hours")
    if "zone" in data:
        values["zone"] = _zone(data["zone"], f"{where}.zone")
    return ReleaseSettings(enabled=enabled, **values)


def _automatic(data: object, where: str) -> AutomaticSettings:
    data = _mapping(data, where, required=(), optional=("enabled", "after_releases"))
    return AutomaticSettings(
        enabled=_switch(data.get("enabled", False), f"{where}.enabled"),
        after_releases=_integer(data.get("after_releases", 5), f"{where}.after_releases", 3),
    )


def _overlap(window: tuple[time, time], hours: tuple[time, time]) -> bool:
    """`window` may go over midnight, `hours` do not."""
    start, end = window
    holds_first = start <= hours[0] < end if start < end else hours[0] >= start or hours[0] < end
    return holds_first or hours[0] <= start < hours[1]


def _switch(value: object, where: str) -> bool:
    if type(value) is not bool:
        raise SettingsError(f"{where}: expected true or false")
    return value


def _mapping(data: object, where: str, required: tuple[str, ...], optional: tuple[str, ...]) -> dict:
    if not isinstance(data, dict):
        raise SettingsError(f"{where}: expected a mapping")
    for key in data:
        if key not in required and key not in optional:
            raise SettingsError(f"{where}: unknown key {key}")
    for key in required:
        if key not in data:
            raise SettingsError(f"{where}: missing key {key}")
    return data


def _text(value: object, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SettingsError(f"{where}: expected text")
    return value


def _zone(value: object, where: str) -> str:
    try:
        ZoneInfo(name := _text(value, where))
    except (ZoneInfoNotFoundError, ValueError, OSError):  # a SettingsError is a ValueError
        raise SettingsError(f"{where}: expected a time zone, as Europe/Warsaw") from None
    return name


def _ssh_name(value: object, where: str) -> str:
    text = _text(value, where)
    if not _SSH_NAME.fullmatch(text):
        raise SettingsError(f"{where}: this name cannot be used with ssh")
    return text


def _texts(value: object, where: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise SettingsError(f"{where}: expected a list of texts")
    return tuple(_text(item, where) for item in value)


def _paths(value: object, where: str, *, patterns: bool = True) -> tuple[str, ...]:
    """Paths from the root of the code. One that could never fit would hide nothing, unnoticed."""
    paths = _texts(value, where)
    for path in paths:
        if "\\" in path or any(part in ("", ".", "..") for part in path.split("/")):
            raise SettingsError(f"{where}: expected paths from the root of the code, such as docs/notes")
        if not patterns and any(char in path for char in "*?"):
            raise SettingsError(f"{where}: expected full paths, without patterns")
    return paths


def _closed(value: object, where: str) -> tuple[str, ...]:
    paths = _paths(value, where)
    if any("**" in path for path in paths):  # it would pass over what lies at the root
        raise SettingsError(f"{where}: write *.sql, which fits in every folder, and not **/*.sql")
    return paths


def _integer(value: object, where: str, least: int, most: int | None = None) -> int:
    # type() and not isinstance(): true is not a number here.
    if type(value) is not int or value < least or (most is not None and value > most):
        limits = f"from {least} to {most}" if most is not None else f"of at least {least}"
        raise SettingsError(f"{where}: expected a whole number {limits}")
    return value


def _cost(value: object, where: str) -> Decimal:
    if type(value) in (int, float):
        cost = Decimal(str(value))
        if cost.is_finite() and cost >= 0:
            return cost
    raise SettingsError(f"{where}: expected a number of at least 0")
