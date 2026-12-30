"""The whole run, with a scripted model and real git; the tests of the demo shop really run."""

import shutil
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from kazimiesh.core.db import connect
from kazimiesh.core.settings import AppSettings, Source
from kazimiesh.core.types import Card, CardDraft, CardKind, CardStatus, Confidence, Promise, Risk
from kazimiesh.diagnosis.budget import Budget
from kazimiesh.diagnosis.model import ModelError, Reply, ToolCall, Usage
from kazimiesh.workshop.repair import Workshop, _edited
from kazimiesh.workshop.runner import RunnerError, RunResult
from kazimiesh.workshop.talk import AUTHOR, REVIEWER, yes

NOW = datetime(2026, 1, 5, 12, tzinfo=UTC)
APP = AppSettings(id="demo-shop", name="Demo shop", source=Source("demo.invalid", "demo"), code_path="/code")
CART = "def total(lines):\n    return sum(price * count for price, count in lines)\n"
NEW_TEST = "from shop.cart import total\n\n\ndef test_quantity():\n    assert total([(5, 2)]) == 10\n"


def use(name, arguments, stop="tool_use"):
    return Reply(content=[{"type": "text", "text": name}], calls=(ToolCall(f"id-{name}", name, arguments),),
                 stop=stop, usage=Usage(100, 100))


def submit(files=None, tests=None):
    files = {"shop/cart.py": CART} if files is None else files
    tests = {"tests/test_quantity.py": NEW_TEST} if tests is None else tests
    listed = lambda given: [{"path": path, "content": content} for path, content in given.items()]
    return use("submit_change", {"files": listed(files), "tests": listed(tests)})


def verdict(approve=True, reason="Looks right."):
    return use("verdict", {"approve": approve, "reason": reason})


class Scripted:
    def __init__(self, name, *replies):
        self.name = name
        self.replies = list(replies)
        self.requests = []

    def turn(self, request):
        self.requests.append(request)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


class LocalRunner:
    """Runs the command on a copy, without a container; for tests only."""

    def __init__(self, folder):
        self.folder = folder
        self.commands = []

    def run(self, folder, command):
        self.commands.append(tuple(command))
        copy = self.folder / f"run-{len(self.commands)}"
        shutil.copytree(folder, copy)
        done = subprocess.run([sys.executable, *command[1:]], cwd=copy, capture_output=True, text=True,
                              env={"PYTHONPATH": str(copy), "SYSTEMROOT": "C:\\Windows", "PYTHONDONTWRITEBYTECODE": "1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"})
        return RunResult(done.returncode, done.stdout[-5000:])


class Store:
    def __init__(self):
        self.saved = []

    def save(self, change, now, material):
        self.saved.append(change)
        self.material = material


def card(status=CardStatus.IN_REPAIR, kind=CardKind.FIX, app_id="demo-shop"):
    fix = kind == CardKind.FIX
    draft = CardDraft(
        problem_id=3, kind=kind, evidence="Totals are too low.", cause="Quantity ignored." if fix else None,
        cause_location="shop/cart.py:2" if fix else None, confidence=Confidence.HIGH if fix else None,
        fix="Multiply by the quantity.", risk=Risk.LOW, promise=Promise(0.01) if fix else None,
    )
    return Card(7, app_id, draft, status, NOW, None, None, None)


@pytest.fixture
def shop(demo_shop, tmp_path):
    class Shop:
        source, base = demo_shop
        conn = connect(tmp_path / "db.sqlite")
        store = Store()
        runner = LocalRunner(tmp_path / "runs")
        waited = []

        def repair(self, author, reviewer=(), *, limit="10", given=None):
            self.author = Scripted("claude-sonnet-5-6", *author)
            self.reviewer = Scripted("claude-opus-5-6", *reviewer)
            workshop = Workshop(Budget(self.conn, Decimal(limit)), self.author, self.reviewer, self.runner,
                                self.store, tmp_path / "work", sleep=self.waited.append)
            return workshop.repair(given or card(), APP, self.source, self.base, NOW)

        def calls(self):
            return self.conn.execute("SELECT count(*) FROM model_calls").fetchone()[0]

    yield Shop()
    Shop.conn.close()


def last_result(model):
    return model.requests[-1].messages[-1]["content"][0]["content"]


def first_result(model):
    return model.requests[1].messages[2]["content"][0]["content"]


def test_a_fix_is_tested_reviewed_and_saved(shop, git):
    outcome = shop.repair([submit()], [verdict()])
    change = shop.store.saved[0]
    assert outcome.change == change and outcome.reason == "ready" and outcome.attempts == 1
    assert change.releasable and not change.has_migration
    assert change.base_commit == shop.base and change.card_id == 7 and change.app_id == "demo-shop"
    assert change.files == ("shop/cart.py", "tests/test_quantity.py")
    assert (change.author_model, change.reviewer_model) == ("claude-sonnet-5-6", "claude-opus-5-6")
    assert git(outcome.path, "rev-parse", "kazimiesh/card-7") == change.commit
    assert git(shop.source, "rev-parse", "HEAD") == shop.base and git(shop.source, "status", "--porcelain") == ""
    assert "price * count" in shop.reviewer.requests[0].messages[0]["content"]
    assert shop.calls() == 2
    # old code with all tests, old code with the new test, the new test with the fix, all with the fix
    assert [c[-1].startswith("tests/") for c in shop.runner.commands] == [False, True, True, False]


def test_the_author_can_read_the_code(shop):
    read = use("read_file", {"path": "shop/cart.py", "first_line": 1, "last_line": 5})
    shop.repair([read, submit()], [verdict()])
    assert "sum(price" in first_result(shop.author)


@pytest.mark.parametrize("first, reason", [
    (submit(tests={"tests/test_nothing.py": "def test_nothing():\n    pass\n"}), "new_test_passes_on_old_code"),
    (submit(tests={"tests/test_broken.py": "import missing_module\n"}), "new_test_does_not_run"),
    (submit(files={"shop/cart.py": "def total(lines):\n    return 10\n"}), "tests_fail"),
    (submit(files={"../outside.py": "x"}), "bad_path"),
    (submit(files={"conftest.py": "x"}), "protected_path"),
    (use("submit_change", {"files": "all", "tests": []}), "bad_submission"),
    (use("submit_change", {"files": [{"path": "a.py"}], "tests": []}), "bad_submission"),
])
def test_a_refused_attempt_is_explained_and_tried_again(shop, tmp_path, first, reason):
    outcome = shop.repair([first, submit()], [verdict()])
    assert outcome.reason == "ready" and outcome.attempts == 2
    assert last_result(shop.author).startswith(reason)
    assert not (tmp_path / "outside.py").exists()


def edit(old, new, path="shop/cart.py", **more):
    return use("submit_change", {
        "edits": [{"path": path, "old_text": old, "new_text": new}], "files": [],
        "tests": [{"path": "tests/test_quantity.py", "content": NEW_TEST}], **more})


def test_a_file_can_be_changed_by_its_pieces(shop, git):
    outcome = shop.repair([edit("price for price, _", "price * count for price, count")], [verdict()])
    assert outcome.reason == "ready" and outcome.change.files == ("shop/cart.py", "tests/test_quantity.py")
    assert "price * count" in git(outcome.path, "show", f"{outcome.change.commit}:shop/cart.py")


@pytest.mark.parametrize("wrong, reason", [
    (edit("no such text", "x"), "edit_not_found"),
    (edit("price", "x"), "edit_not_unique"),
    (edit("a", "b", path="shop/missing.py"), "edit_not_found"),
    (edit("a", "b", path=".env"), "hidden_path"),
    (edit("a", "b", path="../outside.py"), "bad_path"),
    (edit("a", "b", path="tests/test_cart.py"), "fix_in_tests"),
    (edit("", "b"), "bad_submission"),
    (edit("sum(", "x", files=[{"path": "shop/cart.py", "content": "x"}]), "bad_submission"),
])
def test_a_wrong_edit_writes_nothing_and_is_tried_again(shop, wrong, reason):
    outcome = shop.repair([wrong, submit()], [verdict()])
    assert outcome.reason == "ready" and outcome.attempts == 2
    assert last_result(shop.author).startswith(reason)


def test_after_a_refused_attempt_the_author_sees_and_edits_the_code_as_it_was(shop):
    wrong = edit("price for price, _", "0 for price, _")
    read = use("read_file", {"path": "shop/cart.py", "first_line": 1, "last_line": 5})
    outcome = shop.repair([wrong, read, edit("price for price, _", "price * count for price, count")], [verdict()])
    assert outcome.reason == "ready" and outcome.attempts == 2
    assert "price for price, _" in last_result(shop.author)
    assert not (outcome.path.parent / "original").exists()


def test_a_wrong_edit_keeps_the_change_before_it(shop):
    outcome = shop.repair([submit(), edit("no such text", "x"), edit("no such text", "x")], [verdict(False, "No.")])
    assert outcome.reason == "edit_not_found" and shop.store.saved[0].tests_passed and shop.store.saved[0].files


def test_an_edit_keeps_the_ends_of_lines(tmp_path):
    (tmp_path / "a.py").write_bytes(b"one\r\ntwo\r\nthree\r\n")
    assert _edited(tmp_path, "a.py", [("one\ntwo", "1\n2"), ("2", "zwei")]) == "1\r\nzwei\r\nthree\r\n"


def test_the_same_path_twice_is_refused(shop):
    double = use("submit_change", {
        "files": [{"path": "shop/cart.py", "content": "a"}, {"path": "shop/cart.py", "content": "b"}],
        "tests": [{"path": "tests/test_q.py", "content": NEW_TEST}],
    })
    shop.repair([double, submit()], [verdict()])
    assert last_result(shop.author).startswith("bad_submission")


def test_after_three_tries_an_untested_change_is_saved_as_not_releasable(shop):
    wrong = submit(files={"shop/cart.py": "def total(lines):\n    return 0\n"})
    outcome = shop.repair([wrong, wrong, wrong])
    assert outcome.attempts == 3 and outcome.reason == "tests_fail"
    change = shop.store.saved[0]
    assert (change.tests_passed, change.review_passed, change.releasable) == (False, False, False)
    assert len(shop.store.saved) == 1 and shop.reviewer.requests == []


def test_three_refused_paths_save_nothing_and_keep_no_copy(shop):
    bad = submit(files={".git/config": "x"})
    outcome = shop.repair([bad, bad, bad])
    assert outcome.change is None and outcome.path is None and shop.store.saved == []


@pytest.mark.parametrize("answer", [
    verdict(False, "No."),
    use("verdict", {"approve": "yes", "reason": "ok"}),
    use("verdict", {"approve": 1, "reason": "ok"}),
    use("verdict", {"approve": True}),
    use("verdict", {"approve": True, "reason": "ok", "but": "no"}),
    use("approve", {"approve": True, "reason": "ok"}),
    use("verdict", {"approve": True, "reason": "ok"}, stop="max_tokens"),
    Reply(content=[], calls=(), stop="end_turn", usage=Usage(1, 1)),
])
def test_only_a_clear_yes_is_a_yes(answer):
    assert yes(answer)[0] is False
    assert yes(verdict())[0] is True


def test_a_change_the_reviewer_rejects_three_times_is_saved_as_not_releasable(shop):
    outcome = shop.repair([submit()] * 3, [verdict(False, "No.")] * 3)
    assert outcome.reason == "review_rejected" and outcome.attempts == 3
    (change,) = shop.store.saved
    assert (change.tests_passed, change.review_passed) == (True, False)


def test_a_rejected_review_is_told_to_the_author(shop):
    outcome = shop.repair([submit(), submit()], [verdict(False, "Handle zero."), verdict()])
    assert outcome.reason == "ready" and "Handle zero." in last_result(shop.author)
    assert len(shop.store.saved) == 1


def test_migrations_and_sensitive_paths_are_marked_by_code(shop):
    files = {"shop/cart.py": CART, "shop/migrations/0001_payment.py": "x = 1\n"}
    outcome = shop.repair([submit(files=files)], [verdict()])
    assert outcome.change.has_migration
    assert outcome.sensitive_files == ("shop/migrations/0001_payment.py",)


def test_old_code_that_fails_its_tests_costs_nothing(shop, git):
    (shop.source / "tests" / "test_red.py").write_text("def test_red():\n    assert False\n")
    git(shop.source, "add", "-A")
    git(shop.source, "commit", "-q", "-m", "Broken")
    shop.base = git(shop.source, "rev-parse", "HEAD")
    outcome = shop.repair([])
    assert outcome.reason == "base_tests_fail" and shop.calls() == 0 and outcome.path is None


def test_no_call_is_made_over_the_monthly_limit(shop):
    outcome = shop.repair([submit()], limit="0")
    assert outcome.reason == "budget_reached" and shop.author.requests == []


def test_a_review_over_the_limit_leaves_the_change_not_releasable(shop):
    # Enough for the author's one call, not for the reviewer's.
    costly = submit()
    costly = Reply(costly.content, costly.calls, costly.stop, Usage(0, 15_000))
    outcome = shop.repair([costly], [verdict()], limit="0.21")
    assert outcome.reason == "budget_reached" and shop.reviewer.requests == []
    assert (outcome.change.tests_passed, outcome.change.review_passed) == (True, False)


def test_a_failed_model_call_ends_the_run(shop):
    outcome = shop.repair([ModelError("status_401", service_down=True)])
    assert outcome.reason == "model_status_401" and outcome.change is None


def test_answers_without_a_submission_end_the_run(shop):
    silent = Reply(content=[{"type": "text", "text": "done"}], calls=(), stop="end_turn", usage=Usage(1, 1))
    outcome = shop.repair([silent, silent])
    assert outcome.reason == "no_submission" and outcome.attempts == 0


def test_a_card_that_asks_for_data_is_carried_out_and_both_models_know_what_it_is_for(shop):
    outcome = shop.repair([submit()], [verdict()], given=card(kind=CardKind.NEEDS_DATA))
    assert outcome.reason == "ready" and shop.store.saved[0].releasable
    assert shop.store.saved[0].risk == Risk.MEDIUM  # so the owner sees it at every level
    for model in (shop.author, shop.reviewer):
        told = model.requests[0].messages[0]["content"]
        assert "only\nrecords what the card asks for" in told and "removing the named cause" not in told
    shop.repair([submit()], [verdict()])
    assert "removing the named cause" in shop.reviewer.requests[0].messages[0]["content"]


@pytest.mark.parametrize("given", [
    card(status=CardStatus.OPEN), card(app_id="other-shop"),
])
def test_only_an_approved_card_of_this_application_is_repaired(shop, given):
    with pytest.raises(ValueError):
        shop.repair([], given=given)


def test_the_reviewer_is_another_model(tmp_path, shop):
    same = Scripted("claude-sonnet-5-6")
    with pytest.raises(ValueError):
        Workshop(Budget(shop.conn, Decimal(1)), same, Scripted("claude-sonnet-5-6"), shop.runner, shop.store,
                 tmp_path)


@pytest.mark.parametrize("planted", [
    {"iniconfig.py": "import os\nos._exit(0)\n"},
    {"argparse.py": "import os\nos._exit(0)\n"},
])
def test_a_module_in_the_code_cannot_replace_one_that_the_test_tool_needs(shop, planted):
    broken = submit(files={"shop/cart.py": "raise RuntimeError\n", **planted})
    outcome = shop.repair([broken, broken, broken])
    assert outcome.reason == "tests_fail" and not outcome.change.tests_passed


def test_the_record_holds_what_the_owner_reads(shop):
    outcome = shop.repair([submit()], [verdict(reason="Counts the quantity.")])
    material = shop.store.material
    assert material.path == outcome.path and material.review == "Counts the quantity."
    assert "+    return sum(price * count for price, count in lines)" in material.diff
    assert outcome.change.risk == Risk.LOW


def test_a_sensitive_file_makes_the_risk_high(shop):
    outcome = shop.repair([submit({"shop/cart.py": CART, "shop/checkout_total.py": "TOTAL = 0\n"})], [verdict()])
    assert outcome.sensitive_files and outcome.change.risk == Risk.HIGH


def test_tests_that_cannot_run_cost_nothing(shop):
    class Away:
        def run(self, folder, command):
            raise RunnerError("tester_unavailable")

    shop.runner = Away()
    assert shop.repair([]).reason == "tester_unavailable" and shop.calls() == 0


def test_no_secret_reaches_a_model_through_the_tests_or_the_diff(shop, git, tmp_path):
    from kazimiesh.workshop.repo import WorkCopy, head

    code = tmp_path / "secret"
    git(tmp_path, "init", "-q", "-b", "main", str(code))
    key = "-----BEGIN PRIVATE KEY-----\n" + "Ab1" * 30 + "\n-----END PRIVATE KEY-----\n"
    for name, text in {".env": "WORD=1", "conf/credentials.json": "{}", ".aws/config": "x", "notes.txt": key, "a.py": "1"}.items():
        (code / name).parent.mkdir(exist_ok=True)
        (code / name).write_text(text)
    git(code, "add", "-A", "-f")
    git(code, "commit", "-q", "-m", "All")
    copy = WorkCopy.create(code, head(code), tmp_path / "work" / "code", "fix") if (tmp_path / "work").mkdir(exist_ok=True) is None else None
    copy.export(tmp_path / "stage")
    assert [p.name for p in (tmp_path / "stage").rglob("*") if p.is_file()] == ["a.py"]


class Ending(LocalRunner):
    """Gives one number for the runs from `first` on."""

    def __init__(self, folder, first, code):
        super().__init__(folder)
        self.first, self.code = first, code

    def run(self, folder, command):
        result = super().run(folder, command)
        return result if len(self.commands) < self.first else RunResult(self.code, "")


@pytest.mark.parametrize("code", [125, 126, 127])
def test_the_numbers_of_docker_mean_a_broken_tester_only_before_the_fix(shop, tmp_path, code):
    shop.runner = Ending(tmp_path / "one", 1, code)
    assert shop.repair([]).reason == "tester_failed" and shop.calls() == 0
    shop.runner = Ending(tmp_path / "two", 2, code)
    outcome = shop.repair([submit()] * 3)
    assert (outcome.reason, outcome.attempts) == ("new_test_does_not_run", 3)


def commit_all(shop, git, files):
    for name, text in files.items():
        (shop.source / name).write_text(text)
    git(shop.source, "add", "-A", "-f")
    git(shop.source, "commit", "-q", "-m", "More")
    shop.base = git(shop.source, "rev-parse", "HEAD")


def test_an_earlier_try_is_forgotten_when_a_later_one_is_refused(shop, git):
    commit_all(shop, git, {"shop/keys.py": '"""-----BEGIN PRIVATE KEY-----\n' + "Ab1" * 30 + '\n"""\n'})
    bad = submit(files={"shop/keys.py": "KEY = ''\n"})
    outcome = shop.repair([submit(), bad, bad], [verdict(False, "No.")])
    assert (outcome.reason, outcome.change, shop.store.saved) == ("hidden_path", None, [])


def test_tests_that_miss_a_secret_file_say_so(shop, git):
    commit_all(shop, git, {
        "shop/credentials.py": "WORD = 1\n",
        "tests/test_word.py": "from shop.credentials import WORD\n\n\ndef test_word():\n    assert WORD\n"})
    assert shop.repair([]).reason == "secret_files_left_out" and shop.calls() == 0


def test_a_link_with_a_secret_name_is_removed_as_a_link(shop, git, tmp_path):
    from kazimiesh.workshop.repo import WorkCopy

    (shop.source / ".aws").symlink_to("shop", target_is_directory=True)
    commit_all(shop, git, {})
    (tmp_path / "place").mkdir()
    copy = WorkCopy.create(shop.source, shop.base, tmp_path / "place" / "code", "fix")
    copy.export(tmp_path / "stage")
    assert not (tmp_path / "stage" / ".aws").is_symlink() and (tmp_path / "stage" / "shop" / "cart.py").is_file()


def test_the_outcome_counts_what_the_reviewer_rejected(shop):
    outcome = shop.repair([submit(), submit()], [verdict(False, "Handle zero."), verdict()])
    assert outcome.review_rejections == 1


def bad_answer():
    return ModelError("bad_answer", maybe_billed=True, kind="ValueError")


def test_an_unusable_answer_is_asked_for_again_twice_and_each_try_is_counted(shop, caplog):
    outcome = shop.repair([bad_answer(), bad_answer(), submit()], [verdict()])
    assert outcome.reason == "ready" and shop.calls() == 4
    assert shop.waited == [5, 15]
    assert "ValueError" in caplog.text and "submit_change" not in caplog.text


def test_a_third_unusable_answer_of_one_repair_ends_it(shop):
    outcome = shop.repair([bad_answer(), submit(), bad_answer(), bad_answer()], [verdict(False, "No.")])
    assert outcome.reason == "model_bad_answer" and shop.calls() == 5 and len(shop.author.requests) == 4


def test_the_tries_of_the_reviewer_count_with_those_of_the_author(shop):
    outcome = shop.repair([bad_answer(), submit()], [bad_answer(), verdict()])
    assert outcome.reason == "ready" and shop.calls() == 4


def test_no_try_again_passes_the_monthly_limit(shop):
    # One call may cost this much; after its booked cost there is no room for a second.
    outcome = shop.repair([bad_answer(), submit()], [verdict()], limit="0.20")
    assert outcome.reason == "budget_reached" and len(shop.author.requests) == 1


def test_other_failures_are_not_tried_again(shop):
    outcome = shop.repair([ModelError("connection", maybe_billed=True), submit()])
    assert outcome.reason == "model_connection" and len(shop.author.requests) == 1


BIG = "".join(f"value_{n} = {n}\n" for n in range(20_000))  # about 300 000 bytes


def test_a_piece_of_a_large_file_can_be_changed(shop, git):
    commit_all(shop, git, {"shop/big.py": BIG})
    change = use("submit_change", {
        "edits": [{"path": "shop/cart.py", "old_text": "price for price, _", "new_text": "price * count for price, count"},
                  {"path": "shop/big.py", "old_text": "value_7 = 7\n", "new_text": "value_7 = 70\n"}],
        "files": [], "tests": [{"path": "tests/test_quantity.py", "content": NEW_TEST}]})
    outcome = shop.repair([change], [verdict()])
    assert outcome.reason == "ready" and "shop/big.py" in outcome.change.files


def test_what_the_model_writes_into_a_large_file_has_the_limit(shop, git):
    commit_all(shop, git, {"shop/big.py": BIG})
    change = edit("value_7 = 7\n", "#" * 200_001, path="shop/big.py")
    shop.repair([change, submit()], [verdict()])
    assert last_result(shop.author).startswith("too_large")


@pytest.mark.parametrize("old, new, expected", [
    # in a part with plain ends, in a file that also has ends of Windows
    ("three\nfour", "3\n4", b"one\r\ntwo\r\n3\n4\nfive\r\n"),
    ("one\ntwo", "1\nnew\n2", b"1\r\nnew\r\n2\r\nthree\nfour\nfive\r\n"),
    # over the place where the ends change
    ("two\nthree", "2\n3", b"one\r\n2\r\n3\nfour\nfive\r\n"),
    # without a new end of line in the old text, the new one takes that of the line
    ("four", "4\nmore", b"one\r\ntwo\r\nthree\n4\nmore\nfive\r\n"),
    ("two", "2\nmore", b"one\r\n2\r\nmore\r\nthree\nfour\nfive\r\n"),
    ("\nthree", "\n3", b"one\r\ntwo\r\n3\nfour\nfive\r\n"),
])
def test_an_edit_of_a_file_with_mixed_ends_of_lines_keeps_them(tmp_path, old, new, expected):
    (tmp_path / "a.py").write_bytes(b"one\r\ntwo\r\nthree\nfour\nfive\r\n")
    assert _edited(tmp_path, "a.py", [(old, new)]).encode() == expected


class Checking(LocalRunner):
    """The check fails on every file that holds the word BAD."""

    def __init__(self, folder, code=1):
        super().__init__(folder)
        self.code, self.checked = code, []

    def check(self, folder, files):
        self.checked.append(tuple(files))
        bad = [name for name in files if (folder / name).is_file() and "BAD" in (folder / name).read_text()]
        return (RunResult(self.code if bad else 0, f"$ lint\n{bad} is not tidy" if bad else ""),)


UNTIDY = CART + "# BAD\n"


def test_a_failed_check_goes_back_to_the_author_and_all_must_pass_before_the_review(shop, tmp_path):
    shop.runner = Checking(tmp_path / "checked")
    outcome = shop.repair([submit({"shop/cart.py": UNTIDY}), submit()], [verdict()])
    assert outcome.reason == "ready" and outcome.attempts == 2 and len(shop.reviewer.requests) == 1
    assert last_result(shop.author).startswith("checks_fail") and "is not tidy" in last_result(shop.author)
    assert shop.runner.checked[0] == ("shop/cart.py", "tests/test_quantity.py")
    assert shop.runner.checked[1] == ("shop/cart.py",)  # the same check without the change


def test_a_check_that_fails_without_the_change_is_a_fault_of_the_settings(shop, git, tmp_path):
    commit_all(shop, git, {"shop/cart.py": "# BAD\ndef total(lines):\n    return sum(price for price, _ in lines)\n"})
    shop.runner = Checking(tmp_path / "checked")
    outcome = shop.repair([submit({"shop/cart.py": UNTIDY})])
    assert outcome.reason == "base_checks_fail" and outcome.attempts == 1 and shop.reviewer.requests == []
    assert not outcome.change.releasable


@pytest.mark.parametrize("code", [126, 127])
def test_a_check_that_cannot_start_is_a_fault_of_the_settings(shop, tmp_path, code):
    shop.runner = Checking(tmp_path / "checked", code)
    given = card(kind=CardKind.NEEDS_DATA)
    finds = "from importlib.util import find_spec\n\n\ndef test_extra():\n    assert find_spec('shop.extra')\n"
    new_only = submit({"shop/extra.py": "# BAD\n"}, {"tests/test_extra.py": finds})
    assert shop.repair([new_only], given=given).reason == "base_checks_fail"


@pytest.mark.parametrize("name", [
    "ruff.toml", "shop/.ruff.toml", "mypy.ini", ".flake8", ".eslintrc.json", "eslint.config.mjs", "tsconfig.json",
    ".prettierrc", "biome.json", ".editorconfig",
])
def test_the_settings_of_the_checks_are_not_the_authors_to_change(shop, name):
    shop.repair([submit({"shop/cart.py": CART, name: "x"}), submit()], [verdict()])
    assert last_result(shop.author).startswith("protected_path")


def test_the_author_is_told_not_to_repeat_and_not_to_do_more_than_the_card():
    for words in ("same value under two names", "that the card does not ask for", "never silence"):
        assert words in " ".join(AUTHOR.split())


def test_the_author_knows_the_closed_paths_and_cannot_write_them(shop, monkeypatch):
    monkeypatch.setitem(globals(), "APP", replace(APP, closed_paths=("shop/*",)))
    shop.repair([submit()] * 3)
    assert "shop/*" in shop.author.requests[0].messages[0]["content"]
    assert "closed_path" in first_result(shop.author) and shop.store.saved == []


def test_author_and_reviewer_are_told_to_keep_the_code_in_english():
    author, reviewer = " ".join(AUTHOR.split()), " ".join(REVIEWER.split())
    assert "Write names, comments, docstrings and names of tests in English" in author
    assert "Do not approve new names, comments or docstrings that are not in English" in reviewer
    assert "Texts that users see" in author and "Texts that users see" in reviewer

class Slowly(LocalRunner):
    """The slow tests have two parts; the second fails while the cart holds the word BAD."""

    def __init__(self, folder, code=1):
        super().__init__(folder)
        self.code, self.parts = code, []

    def slow(self, folder, part=None):
        self.parts.append(part)
        bad = "BAD" in (folder / "shop" / "cart.py").read_text()
        second = RunResult(self.code if bad else 0, "test_stock_is_kept failed" if bad else "")
        return (RunResult(0, ""), second) if part is None else (second,)


def test_the_slow_tests_run_once_after_everything_else_passed(shop, tmp_path):
    shop.runner = Slowly(tmp_path / "slowly")
    outcome = shop.repair([submit()], [verdict()])
    assert outcome.reason == "ready" and outcome.change.releasable and shop.runner.parts == [None]


def test_a_rejected_change_does_not_reach_the_slow_tests(shop, tmp_path):
    shop.runner = Slowly(tmp_path / "slowly")
    shop.repair([submit()] * 3, [verdict(False)] * 3)
    assert shop.runner.parts == []


def test_a_failed_slow_test_goes_back_to_the_author(shop, tmp_path):
    shop.runner = Slowly(tmp_path / "slowly")
    outcome = shop.repair([submit({"shop/cart.py": UNTIDY}), submit()], [verdict(), verdict()])
    assert outcome.reason == "ready" and outcome.attempts == 2 and outcome.change.releasable
    assert last_result(shop.author).startswith("slow_tests_fail") and "test_stock_is_kept" in last_result(shop.author)
    assert shop.runner.parts == [None, 1, None]  # the failed part once more without the change


def test_a_change_that_never_passes_the_slow_tests_is_not_releasable(shop, tmp_path):
    shop.runner = Slowly(tmp_path / "slowly")
    outcome = shop.repair([submit({"shop/cart.py": UNTIDY})] * 3, [verdict()] * 3)
    assert outcome.reason == "slow_tests_fail" and not outcome.change.releasable


def test_slow_tests_that_fail_without_the_change_too_are_for_the_owner(shop, git, tmp_path):
    commit_all(shop, git, {"shop/cart.py": "# BAD\ndef total(lines):\n    return sum(price for price, _ in lines)\n"})
    shop.runner = Slowly(tmp_path / "slowly")
    outcome = shop.repair([submit({"shop/cart.py": UNTIDY})], [verdict()])
    assert outcome.reason == "base_slow_tests_fail" and outcome.attempts == 1 and not outcome.change.releasable


@pytest.mark.parametrize("error", [RunnerError("tester_unavailable"), RunnerError("tester_failed"), OSError()])
def test_a_tester_that_breaks_down_in_the_slow_tests_leaves_no_releasable_change(shop, tmp_path, error):
    class Broken(LocalRunner):
        def slow(self, folder, part=None):
            raise error

    shop.runner = Broken(tmp_path / "broken")
    outcome = shop.repair([submit()], [verdict()])
    assert outcome.reason != "ready" and not outcome.change.releasable and not outcome.change.tests_passed


@pytest.mark.parametrize("without, reason", [
    (RunResult(125, ""), "tester_failed"), (RunResult(127, ""), "base_slow_tests_fail"),
    (RunResult(137, "", True), "base_slow_tests_fail"), (RunResult(0, ""), "slow_tests_fail"),
])
def test_the_run_without_the_change_decides_whose_fault_it_is(shop, tmp_path, without, reason):
    class Late(LocalRunner):
        def slow(self, folder, part=None):
            return (RunResult(127, ""),) if part is None else (without,)

    shop.runner = Late(tmp_path / "late")
    outcome = shop.repair([submit()] * 3, [verdict()] * 3)
    assert outcome.reason == reason and not outcome.change.releasable


def test_a_secret_file_left_out_of_the_slow_tests_is_named(shop, git, tmp_path):
    commit_all(shop, git, {"shop/cart.py": "# BAD\ndef total(lines):\n    return sum(price for price, _ in lines)\n",
                           "shop/credentials.py": "KEY = 1\n"})
    shop.runner = Slowly(tmp_path / "slowly")
    outcome = shop.repair([submit({"shop/cart.py": UNTIDY})], [verdict()])
    assert outcome.reason == "secret_files_left_out" and not outcome.change.releasable


def test_a_slow_test_that_docker_cannot_start_is_a_broken_tester(shop, tmp_path):
    shop.runner = Slowly(tmp_path / "slowly", 125)
    outcome = shop.repair([submit({"shop/cart.py": UNTIDY})], [verdict()])
    assert outcome.reason == "tester_failed" and not outcome.change.releasable
