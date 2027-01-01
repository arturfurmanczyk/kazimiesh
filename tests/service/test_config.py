import logging
import os
import sqlite3
import stat
import sys
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

import pytest
from service_helpers import SECRETS, SETTINGS, clock, environment, with_telegram

from kazimiesh import __main__ as command_line
from kazimiesh import service
from kazimiesh.core.db import connect
from kazimiesh.core.export import parse_export
from kazimiesh.core.settings import SettingsError, load_settings
from kazimiesh.source import CopyError


def test_the_code_path_becomes_absolute(tmp_path):
    config = service.load_config(environment(tmp_path))
    assert config.settings.apps[0].code_path == str(tmp_path / "app")
    assert config.database == tmp_path / "kazimiesh.db"


@pytest.mark.parametrize("name", ["PASSWORD_HASH", "MODEL_KEY", "SSH_KEY", "KNOWN_HOSTS"])
@pytest.mark.parametrize("how", ["unset", "missing", "empty"])
def test_serve_needs_every_secret_and_says_which(tmp_path, name, how):
    env = environment(tmp_path)
    if how == "unset":
        del env[f"KAZIMIESH_{name}_FILE"]
    elif how == "missing":
        (tmp_path / name).unlink()
    else:
        (tmp_path / name).write_text("\n", encoding="utf-8")
    with pytest.raises(service.ConfigError, match=f"KAZIMIESH_{name}_FILE") as error:
        service.serve(env, clock)
    assert "marker" not in str(error.value) and str(tmp_path) not in str(error.value)


@pytest.mark.parametrize("url", ["", "http://panel.demo-shop.invalid", "http://127.0.0.1:8000", "panel"])
def test_the_public_address_must_be_https_or_localhost(url):
    with pytest.raises(service.ConfigError, match="KAZIMIESH_PUBLIC_URL"):
        service.public_url({"KAZIMIESH_PUBLIC_URL": url})


def test_telegram_may_be_absent(tmp_path):
    env = environment(tmp_path)
    assert service.notifier(env) is None
    (tmp_path / "empty").write_text("", encoding="utf-8")
    assert service.notifier(env | {"KAZIMIESH_TELEGRAM_TOKEN_FILE": str(tmp_path / "empty")}) is None
    assert service.notifier(with_telegram(tmp_path, env)) is not None


def test_half_of_telegram_is_an_error(tmp_path):
    env = with_telegram(tmp_path, environment(tmp_path))
    for gone in ("KAZIMIESH_TELEGRAM_TOKEN_FILE", "KAZIMIESH_TELEGRAM_CHAT_ID"):
        with pytest.raises(service.ConfigError, match="Telegram"):
            service.notifier({k: v for k, v in env.items() if k != gone})


def test_the_ssh_key_is_copied_for_this_user_only(tmp_path):
    env = environment(tmp_path)
    (tmp_path / "SSH_KEY").write_bytes(b"line one\r\nline two")
    os.chmod(tmp_path / "SSH_KEY", 0o644)
    with service.ssh_files(env) as (key, known_hosts):
        assert key.read_bytes() == b"line one\nline two\n"
        assert stat.S_IMODE(key.stat().st_mode) == 0o600
        assert known_hosts == tmp_path / "KNOWN_HOSTS"
    assert not key.exists()


def test_a_second_run_leaves_without_changes(tmp_path):
    env = environment(tmp_path)
    with service.run_lock(tmp_path / "kazimiesh.db"):
        for job in ("night", "week"):
            assert service.run_job(job, env, clock) == service.BUSY
    assert not (tmp_path / "kazimiesh.db").exists()
    assert service.run_job("night", env, clock) == service.OK
    conn = connect(tmp_path / "kazimiesh.db")
    assert conn.execute("SELECT job, finished_at IS NOT NULL FROM runs").fetchall()[0][:] == ("night", 1)


def settings(tmp_path):
    return service.load_config(environment(tmp_path)).settings


def at(text):
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


@pytest.mark.parametrize(("job", "now", "slot"), [
    ("night", "2026-03-11T02:30", "2026-03-11T02:30"),
    ("night", "2026-03-11T02:29", "2026-03-10T02:30"),
    ("week", "2026-03-09T05:00", "2026-03-09T05:00"),  # a Monday
    ("week", "2026-03-09T04:59", "2026-03-02T05:00"),
    ("week", "2026-03-15T23:00", "2026-03-09T05:00"),
])
def test_the_slots(tmp_path, job, now, slot):
    assert service.latest_slot(job, settings(tmp_path), at(now)) == at(slot)


def test_a_missed_run_is_made_up_once(tmp_path):
    config = settings(tmp_path)
    conn = connect(tmp_path / "kazimiesh.db")
    now = at("2026-03-11T09:00")
    assert service.is_due(conn, "night", config, now)  # a new service
    service._finish(conn, service._start(conn, "night", at("2026-03-01T02:30")), at("2026-03-01T02:30"))
    assert service.is_due(conn, "night", config, now)  # ten were missed
    service._finish(conn, service._start(conn, "night", now), now)
    assert not service.is_due(conn, "night", config, now + timedelta(hours=1))
    assert service.is_due(conn, "night", config, at("2026-03-12T02:30"))


def test_backup_and_restore(tmp_path):
    env = environment(tmp_path)
    conn = connect(tmp_path / "kazimiesh.db")  # stays open, as a running service would
    conn.execute("INSERT INTO runs (job, started_at) VALUES ('night', '2026-03-01T02:30:00Z')")
    service.backup(tmp_path / "kazimiesh.db", tmp_path / "copy.db")
    restored = connect(tmp_path / "copy.db")
    assert restored.execute("SELECT count(*) FROM runs").fetchone()[0] == 1
    assert stat.S_IMODE((tmp_path / "copy.db").stat().st_mode) == 0o600
    assert list(tmp_path.glob("*.part")) == []
    with pytest.raises(service.ConfigError, match="exists"):
        service.backup(tmp_path / "kazimiesh.db", tmp_path / "copy.db")
    with pytest.raises(service.ConfigError, match="no database"):
        service.backup(tmp_path / "other.db", tmp_path / "copy2.db")


def test_the_command_line_says_what_is_wrong_without_values(tmp_path, monkeypatch, capsys):
    env = environment(tmp_path)
    del env["KAZIMIESH_MODEL_KEY_FILE"]
    monkeypatch.setattr(os, "environ", env)
    assert command_line.main(["serve"]) == service.WRONG_CONFIGURATION
    assert capsys.readouterr().err.strip() == "error: KAZIMIESH_MODEL_KEY_FILE is not set"
    logging.getLogger().handlers.clear()


def test_hash_password_asks_twice_and_shows_only_the_hash(monkeypatch, capsys):
    from argon2 import PasswordHasher

    monkeypatch.setattr("getpass.getpass", lambda prompt: "a long enough password")
    assert command_line.main(["hash-password"]) == service.OK
    printed = capsys.readouterr().out.strip()
    assert PasswordHasher().verify(printed, "a long enough password")
    answers = iter(["a long enough password", "another long password"])
    monkeypatch.setattr("getpass.getpass", lambda prompt: next(answers))
    assert command_line.main(["hash-password"]) == service.WRONG_CONFIGURATION
    monkeypatch.setattr("getpass.getpass", lambda prompt: "short")
    assert command_line.main(["hash-password"]) == service.WRONG_CONFIGURATION
    logging.getLogger().handlers.clear()


def test_hash_password_refuses_to_show_the_password(monkeypatch, capsys):
    import getpass
    import warnings

    def echoing(prompt):
        warnings.warn("Can not control echo on the terminal.", getpass.GetPassWarning)
        return "a long enough password"

    monkeypatch.setattr("getpass.getpass", echoing)
    assert command_line.main(["hash-password"]) == service.WRONG_CONFIGURATION
    assert capsys.readouterr().out == ""
    logging.getLogger().handlers.clear()


@pytest.mark.parametrize(("proxy", "warned"), [(None, True), ("172.20.0.1", False)])
def test_serve_warns_when_all_visitors_would_share_one_limit(tmp_path, monkeypatch, caplog, proxy, warned):
    monkeypatch.setattr(service, "run_server", lambda *args: None)
    monkeypatch.setattr(service.Scheduler, "start", lambda self: None)
    monkeypatch.setattr(service.Scheduler, "join", lambda self: None)
    monkeypatch.setattr("signal.signal", lambda *args: None)
    env = environment(tmp_path) | ({"TRUSTED_PROXY": proxy} if proxy else {})
    assert service.serve(env, clock) == service.OK
    assert ("TRUSTED_PROXY is not set" in caplog.text) is warned


def test_a_start_with_a_wrong_clock_does_not_stop_the_schedule(tmp_path):
    config = settings(tmp_path)
    conn = connect(tmp_path / "kazimiesh.db")
    real = at("2026-03-02T06:00")
    for job in ("night", "week"):
        wrong = real + timedelta(days=365)
        service._finish(conn, service._start(conn, job, wrong), wrong)
        assert service.is_due(conn, job, config, real + timedelta(days=1))


OPENROUTER = "openrouter_prices: {maker/model-1.0: {input: 0.15, output: 0.7}}\n"


def test_each_model_gets_only_the_key_of_its_service(tmp_path):
    env = environment(tmp_path)
    (tmp_path / "OPENROUTER_KEY").write_text("marker-openrouter-key\n", encoding="utf-8")
    env["KAZIMIESH_OPENROUTER_KEY_FILE"] = str(tmp_path / "OPENROUTER_KEY")
    settings = load_settings(SETTINGS + OPENROUTER + "author_model: maker/model-1.0\n")
    author, reviewer = service._workshop_models(settings, env)
    assert (author.name, reviewer.name) == ("maker/model-1.0", "claude-opus-5-6")
    assert author._client.auth_headers == {"Authorization": "Bearer marker-openrouter-key"}
    assert str(author._client.base_url).startswith("https://openrouter.ai/api")
    assert SECRETS["MODEL_KEY"] in str(reviewer._client.auth_headers)
    assert "openrouter" not in str(reviewer._client.auth_headers) + str(reviewer._client.base_url)


def test_only_the_keys_in_use_are_needed(tmp_path):
    env = environment(tmp_path)
    settings = load_settings(SETTINGS + OPENROUTER + "model: maker/model-1.0\n")
    with pytest.raises(service.ConfigError, match="KAZIMIESH_OPENROUTER_KEY_FILE is not set"):
        service._models(settings, env, model=settings.model)
    env |= {"KAZIMIESH_OPENROUTER_KEY_FILE": env["KAZIMIESH_MODEL_KEY_FILE"]}
    del env["KAZIMIESH_MODEL_KEY_FILE"]
    assert service._models(settings, env, model=settings.model)[0].name == "maker/model-1.0"


def test_the_copy_from_a_repository_stands_beside_the_database_and_needs_its_key(tmp_path):
    env = environment(tmp_path)
    (tmp_path / "settings.yaml").write_text(
        SETTINGS.replace("code_path: app", "code_remote: 'git@git.invalid:me/shop.git'"), encoding="utf-8")
    (app,) = service.load_config(env).settings.apps
    assert app.code_path == str(tmp_path / "code" / "demo-shop")
    with pytest.raises(service.ConfigError, match="KAZIMIESH_CODE_KEYS_DIR is not set"):
        service.serve(env, clock)
    env["KAZIMIESH_CODE_KEYS_DIR"] = str(tmp_path / "keys")
    with pytest.raises(service.ConfigError, match="no key for the application demo-shop"):
        service.serve(env, clock)
    (tmp_path / "keys").mkdir()
    (tmp_path / "keys" / "demo-shop").write_text("marker-code-key\n", encoding="utf-8")
    assert service.code_key(env, app) == "marker-code-key"


def test_a_key_that_is_gone_leaves_the_copy_and_says_so(tmp_path):
    app = replace(load_settings(SETTINGS).apps[0], code_remote="git@git.invalid:me/shop.git")
    update = service._code_updater({"KAZIMIESH_CODE_KEYS_DIR": str(tmp_path)}, tmp_path / "known")
    with pytest.raises(CopyError, match="no_key"):
        update(app, "1.0")


# --- Kazimiesh watches itself ----------------------------------------------------------------------

OWN = SETTINGS + "  - {id: kazimiesh, name: Kazimiesh, own: true}\n"


@pytest.fixture
def watching(tmp_path):
    env = environment(tmp_path)
    (tmp_path / "settings.yaml").write_text(OWN, encoding="utf-8")
    yield env
    for handler in list(logging.getLogger().handlers):
        if isinstance(handler, service.CountErrors):
            logging.getLogger().removeHandler(handler)


def test_its_own_code_is_the_code_that_runs(watching):
    own = service.load_config(watching).settings.own_app
    assert Path(own.code_path, "kazimiesh", "service.py").samefile(service.__file__)


def test_a_night_reads_its_own_export_without_ssh(watching, tmp_path, monkeypatch, capsys):
    asked = []
    monkeypatch.setattr(service, "fetch", lambda command: asked.append(command) or "not an export")
    assert service.run_job("night", watching, clock) == service.OK
    assert len(asked) == 1  # only the shop
    conn = connect(tmp_path / "kazimiesh.db")
    assert conn.execute("SELECT error FROM fetches WHERE app_id = 'kazimiesh'").fetchall()[0][0] is None
    conn.close()
    monkeypatch.setattr(service.os, "environ", watching)
    capsys.readouterr()
    assert command_line.main(["export"]) == 0
    printed = capsys.readouterr().out
    assert parse_export(printed).header.service_name == "kazimiesh" and "demo-shop" not in printed


def test_the_export_needs_its_own_entry(tmp_path):
    with pytest.raises(service.ConfigError, match="own: true"):
        service.print_export(environment(tmp_path), clock)


@pytest.mark.parametrize("ending, counted", [(None, 0), (SystemExit(0), 0), (RuntimeError(), 1)])
def test_only_an_end_that_nobody_ordered_is_counted(tmp_path, ending, counted):
    errors = service.OwnErrors(tmp_path / "kazimiesh.db", clock)
    try:
        with service._noted(errors, "service"):
            if ending:
                raise ending
    except (SystemExit, RuntimeError):
        pass
    errors.started("service")
    assert len(errors.between(clock().date(), clock().date())) == counted


def test_without_its_own_entry_nothing_is_counted(tmp_path):
    config = service.load_config(environment(tmp_path))
    assert service._count_errors(config, clock) is None and not (tmp_path / "kazimiesh.db.own").exists()


def test_a_job_that_wrote_its_result_is_not_counted_again(watching, tmp_path):
    config = service.load_config(watching)
    errors = service._count_errors(config, clock)
    connect(config.database).close()
    ends = {"status": service.FAILED}
    scheduler = service.Scheduler(config, lambda job: [sys.executable, "-c", f"raise SystemExit({ends['status']})"], clock)
    scheduler.run_due()
    conn = connect(config.database)
    service._report(conn, "week", config.settings, clock(), "budget_reached")
    conn.close()
    today = clock().date()
    assert errors.between(today, today) == []
    ends["status"] = service.WRONG_CONFIGURATION
    scheduler._paused.clear()
    scheduler.run_due()
    assert errors.between(today, today)


SITE_ONLY = "  - {id: demo-site, name: Demo site, project: demo}\n"


def with_site(tmp_path):
    env = environment(tmp_path)
    (tmp_path / "settings.yaml").write_text(SETTINGS + SITE_ONLY, encoding="utf-8")
    return env


def test_a_part_without_code_does_not_point_at_the_settings_folder(tmp_path):
    # load_config joins the folder of the settings with code_path; "" must stay ""
    assert service.load_config(with_site(tmp_path)).settings.apps[1].code_path == ""


def test_the_profiles_beside_the_settings_are_read(tmp_path):
    env = with_site(tmp_path)
    assert service.load_config(env).settings.profiles == {}
    (tmp_path / "profiles").mkdir()
    (tmp_path / "profiles" / "demo.yaml").write_text("name: Demo\ngoal: More orders.\n", encoding="utf-8")
    (tmp_path / "profiles" / "notes.txt").write_text("not a profile", encoding="utf-8")
    assert service.load_config(env).settings.profile_of("demo-site").goal == "More orders."


def test_a_profile_of_no_project_stops_the_start(tmp_path):
    env = with_site(tmp_path)
    (tmp_path / "profiles").mkdir()
    (tmp_path / "profiles" / "gone.yaml").write_text("name: G\ngoal: g\n", encoding="utf-8")
    with pytest.raises(SettingsError, match="profiles/gone.yaml"):
        service.load_config(env)


def test_a_profile_that_cannot_be_read_says_so(tmp_path):
    env = with_site(tmp_path)
    (tmp_path / "profiles").mkdir()
    (tmp_path / "profiles" / "demo.yaml").write_bytes(b"\xff\xfe")
    with pytest.raises(service.ConfigError, match="profile"):
        service.load_config(env)


@pytest.mark.parametrize("name", ["demo.yml", "demo.YML"])
def test_a_profile_named_yml_is_refused_not_ignored(tmp_path, name):
    env = with_site(tmp_path)
    (tmp_path / "profiles").mkdir()
    (tmp_path / "profiles" / name).write_text("name: Demo\ngoal: More orders.\n", encoding="utf-8")
    with pytest.raises(service.ConfigError, match=rf"profiles/{name}.*\.yaml"):
        service.load_config(env)


def test_a_profiles_folder_that_cannot_be_listed_stops_the_start(tmp_path, monkeypatch):
    env = with_site(tmp_path)

    def refuse(path):
        raise PermissionError(13, "no")

    monkeypatch.setattr(service.os, "listdir", refuse)
    with pytest.raises(service.ConfigError, match="profile"):
        service.load_config(env)


def test_profiles_that_are_a_file_stop_the_start(tmp_path):
    env = with_site(tmp_path)
    (tmp_path / "profiles").write_text("name: Demo\n", encoding="utf-8")
    with pytest.raises(service.ConfigError, match="profile"):
        service.load_config(env)
