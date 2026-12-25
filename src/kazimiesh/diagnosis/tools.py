"""Runs the reading tools for the model and remembers which lines it has seen."""

from typing import Any

from kazimiesh.diagnosis.code import CodeError, CodeReader

# All that one diagnosis may read, in bytes of UTF-8. This is what limits its cost.
MAX_TOTAL_BYTES = 200_000
MAX_RESULT_BYTES = 60_000


class ToolError(ValueError):
    """The call is refused; str() is a reason code for the model."""


class ReadingTools:
    def __init__(self, reader: CodeReader):
        self._reader = reader
        self._room = MAX_TOTAL_BYTES
        self._seen: set[tuple[str, int]] = set()

    def has_read(self, path: str, line: int) -> bool:
        """Say whether this line, with something on it, was given to the model by read_file."""
        return (path, line) in self._seen

    def run(self, name: str, arguments: Any) -> str:
        """Return the text for the model, or raise ToolError."""
        seen: set[tuple[str, int]] = set()
        try:
            if name == "list_files":
                pattern = _arguments(arguments, pattern=str)
                files = self._reader.list_files(*pattern)
                text = "\n".join(files.paths) or "No files."
                more = files.more
            elif name == "search_code":
                result = self._reader.search(*_arguments(arguments, text=str, pattern=str))
                text = "\n".join(f"{hit.path}:{hit.line}: {hit.text}" for hit in result.hits) or "Not found."
                more = result.more
            elif name == "read_file":
                excerpt = self._reader.read(*_arguments(arguments, path=str, first_line=int, last_line=int))
                numbered = list(enumerate(excerpt.lines, excerpt.first_line))
                last = excerpt.first_line + len(numbered) - 1
                text = f"{excerpt.path}, lines {excerpt.first_line}-{last} of {excerpt.total}\n"
                text += "\n".join(f"{number}\t{line}" for number, line in numbered)
                seen = {(excerpt.path, number) for number, line in numbered if line.strip()}
                more = False
            else:
                raise ToolError("unknown_tool")
        except CodeError as error:
            raise ToolError(str(error)) from None
        if more:
            text += "\nThis result is incomplete: a limit was reached. Use a narrower pattern."
        size = len(text.encode("utf-8"))
        if size > MAX_RESULT_BYTES:
            raise ToolError("result_too_large")
        if size > self._room:
            raise ToolError("reading_limit_reached: give your answer now")
        self._room -= size
        self._seen |= seen
        return text


def _arguments(given: Any, **types: type) -> list:
    if not isinstance(given, dict) or given.keys() != types.keys():
        raise ToolError("wrong_arguments")
    for name, expected in types.items():
        if type(given[name]) is not expected:  # not isinstance(): True is not a line number
            raise ToolError("wrong_arguments")
    return [given[name] for name in types]
