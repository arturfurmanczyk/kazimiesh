import json
import logging
import sys
from pathlib import Path

import pytest

from kazimiesh.core.settings import Source
from kazimiesh.core.types import ConnectorCommand as Command
from kazimiesh.release.connector import ConnectorError, Health, NotNow, SshConnector
from kazimiesh.signals.collect import FetchError, fetch

COMMIT = "b" * 40
KEYS = {Command.DEPLOY: Path("/keys/deploy"), Command.HEALTH: Path("/keys/health"),
        Command.ROLLBACK: Path("/keys/rollback")}
SOURCE = Source("shop.invalid", "deployer", 2222)


class Run:
    def __init__(self, answer=""):
        self.answer, self.calls = answer, []

    def __call__(self, command, **limits):
        self.calls.append((command, limits))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def connector(run, keys=KEYS):
    return SshConnector(SOURCE, keys, Path("/keys/hosts"), run=run)


@pytest.mark.parametrize("call, key, words", [
    (lambda c: c.deploy(COMMIT), "/keys/deploy", ["deploy", COMMIT]),
    (lambda c: c.rollback(COMMIT), "/keys/rollback", ["rollback", COMMIT]),
    (lambda c: c.health(), "/keys/health", ["health"]),
])
def test_every_command_has_its_own_key_and_a_time_limit(call, key, words):
    run = Run()
    call(connector(run))
    [(command, limits)] = run.calls
    assert command[command.index("-i") + 1] == key
    assert command[command.index("--") + 1:] == ["deployer@shop.invalid", *words]
    assert "StrictHostKeyChecking=yes" in command and 0 < limits["timeout_s"] <= 1800


@pytest.mark.parametrize("wrong", ["main", "b" * 39, "B" * 40, COMMIT + "\n", COMMIT + ";id", "-" + "b" * 39, "", None])
def test_only_a_full_commit_id_is_an_argument(wrong):
    run = Run()
    for call in (connector(run).deploy, connector(run).rollback):
        with pytest.raises(ValueError):
            call(wrong)
    assert run.calls == []


@pytest.mark.parametrize("keys", [
    {**KEYS, Command.HEALTH: KEYS[Command.DEPLOY]},
    {**KEYS, Command.EXPORT: Path("/keys/export")},
    {Command.DEPLOY: Path("/keys/deploy")},
])
def test_a_shared_missing_or_foreign_key_is_refused(keys):
    with pytest.raises(ValueError):
        connector(Run(), keys)


def test_a_failure_says_only_a_code(caplog):
    caplog.set_level(logging.DEBUG)
    with pytest.raises(ConnectorError) as error:
        connector(Run(FetchError("exit_3"))).deploy(COMMIT)
    assert str(error.value) == "exit_3"
    assert "deploy" in caplog.text and "exit_3" in caplog.text
    assert "shop.invalid" not in caplog.text and "/keys" not in caplog.text


def test_a_deploy_that_the_server_puts_off_has_one_answer_of_its_own():
    with pytest.raises(NotNow):
        connector(Run(FetchError("exit_75"))).deploy(COMMIT)
    assert not issubclass(NotNow, ConnectorError)  # nobody may take the one for the other


@pytest.mark.parametrize("code", ["exit_1", "exit_74", "exit_76", "exit_255", "exit_-9", "timeout", "not_started", "too_large", "not_utf8"])
def test_every_other_answer_to_a_deploy_is_a_failure(code):
    with pytest.raises(ConnectorError, match=f"^{code}$"):
        connector(Run(FetchError(code))).deploy(COMMIT)


def test_only_a_deploy_can_be_put_off():
    later = connector(Run(FetchError("exit_75")))
    with pytest.raises(ConnectorError, match="^exit_75$"):
        later.rollback(COMMIT)
    assert later.health() == Health(False, None)


def test_health():
    good = json.dumps({"status": "ok", "version": COMMIT})
    assert connector(Run(good + "\n")).health() == Health(True, COMMIT)
    assert connector(Run(good.replace("ok", "failing"))).health() == Health(False, COMMIT)


@pytest.mark.parametrize("answer", [
    FetchError("timeout"), "", "ok", "[]", "null", "[" * 100_000, '{"status": "ok"}', '{"status": true, "version": "%s"}' % COMMIT,
    '{"status": "ok", "version": "main"}', '{"status": "ok", "version": null}', '{"status": "OK", "version": "%s"}' % COMMIT,
    '{"status": "ok", "version": "%s", "warning": "x"}' % COMMIT,
    '{"status": "failing", "status": "ok", "version": "%s"}' % COMMIT,
    '{"status": "ok", "version": "%s"}\n{}' % COMMIT,
])
def test_an_unclear_health_is_not_healthy(answer):
    assert connector(Run(answer)).health() == Health(False, None)


def test_a_real_process(tmp_path, caplog):
    script = tmp_path / "ssh.py"
    script.write_text("import json, sys\n"
                      "print('secret', file=sys.stderr)\n"
                      "if sys.argv[-1] != 'health': sys.exit(4)\n"
                      f"print(json.dumps({{'status': 'ok', 'version': '{COMMIT}'}}))\n")

    def run(command, **limits):
        assert command[0] == "ssh"
        return fetch([sys.executable, str(script), *command[1:]], **limits)
    real = connector(run)
    assert real.health() == Health(True, COMMIT)
    with pytest.raises(ConnectorError, match="^exit_4$"):
        real.deploy(COMMIT)
    assert "secret" not in caplog.text
