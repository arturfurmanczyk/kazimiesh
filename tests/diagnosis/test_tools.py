import pytest

from kazimiesh.diagnosis import tools as module
from kazimiesh.diagnosis.code import CodeReader
from kazimiesh.diagnosis.tools import ReadingTools, ToolError


@pytest.fixture
def tools(tmp_path):
    (tmp_path / "a.py").write_text("one\n\nthree\n", encoding="utf-8")
    return ReadingTools(CodeReader(tmp_path))


def read(tools, first=1, last=3, path="a.py"):
    return tools.run("read_file", {"path": path, "first_line": first, "last_line": last})


def test_read_numbers_the_lines_and_remembers_them(tools):
    assert read(tools) == "a.py, lines 1-3 of 3\n1\tone\n2\t\n3\tthree"
    assert [tools.has_read("a.py", line) for line in range(5)] == [False, True, False, True, False]


def test_the_model_is_told_when_a_result_is_incomplete(tools, monkeypatch):
    ticks = iter(range(0, 1000, 11))
    monkeypatch.setattr("kazimiesh.diagnosis.code.time.monotonic", lambda: next(ticks))
    assert "incomplete" in tools.run("search_code", {"text": "one", "pattern": "*"})


def test_only_read_file_counts_as_reading(tools):
    assert tools.run("search_code", {"text": "one", "pattern": "*"}) == "a.py:1: one"
    assert tools.run("list_files", {"pattern": "*"}) == "a.py"
    assert not tools.has_read("a.py", 1)


@pytest.mark.parametrize("name,arguments", [
    ("read_file", None), ("read_file", {"path": "a.py"}),
    ("read_file", {"path": "a.py", "first_line": True, "last_line": 1}),
    ("read_file", {"path": "a.py", "first_line": "1", "last_line": 1}),
    ("read_file", {"path": ["a.py"], "first_line": 1, "last_line": 1}),
    ("search_code", {"text": "x", "pattern": "*", "more": 1}), ("run_shell", {}),
])
def test_refuses_wrong_calls(tools, name, arguments):
    with pytest.raises(ToolError):
        tools.run(name, arguments)


def test_reading_has_a_total_limit(tools, monkeypatch):
    monkeypatch.setattr(module, "MAX_TOTAL_BYTES", 60)
    small = ReadingTools(tools._reader)
    read(small)
    with pytest.raises(ToolError, match="reading_limit_reached"):
        for _ in range(3):
            read(small)


def test_what_was_not_delivered_was_not_read(tools, monkeypatch):
    monkeypatch.setattr(module, "MAX_RESULT_BYTES", 5)
    with pytest.raises(ToolError, match="result_too_large"):
        read(tools)
    assert not tools.has_read("a.py", 1)
