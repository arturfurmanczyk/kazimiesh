"""A diff as lines to show. The text was written by a model, so it is only data, and signs that cannot be seen are shown as their number."""

from __future__ import annotations

from dataclasses import dataclass, field

from kazimiesh.diagnosis import code


@dataclass
class File:
    name: str
    lines: list[tuple[str, str]] = field(default_factory=list)  # kind (add, del, hunk, same), text
    added: int = 0
    removed: int = 0


def visible(text: str) -> str:
    return code.visible(text, emoji=False)


def visible_text(text: str) -> str:
    """The same for a text of several lines."""
    return "\n".join(map(visible, text.split("\n")))


def parse(diff: str) -> list[File]:
    """Split a diff made by git. Inside a file every line of content begins with a mark, so no content
    can look like the start of another file."""
    files: list[File] = []
    in_head = False
    # Only at line feeds: splitlines() would also split at signs that a file may hold.
    for line in diff.split("\n"):
        if line.startswith("diff --git "):
            files.append(File(visible(line.removeprefix("diff --git ").rpartition(" b/")[2])))
            in_head = True
        elif not files:
            continue
        elif line.startswith("@@"):
            in_head = False
            files[-1].lines.append(("hunk", visible(line)))
        elif in_head:
            # A new mode or a link matters; the names and hashes do not.
            if line.startswith(("new file", "deleted", "old mode", "new mode", "Binary")):
                files[-1].lines.append(("hunk", visible(line)))
        elif line:
            kind = {"+": "add", "-": "del"}.get(line[0], "same")
            files[-1].added += kind == "add"
            files[-1].removed += kind == "del"
            files[-1].lines.append((kind, visible(line)))
    return files
