"""The hours in which an application may be changed, on its own clock."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


@dataclass(frozen=True)
class Window:
    start: time  # included
    end: time  # not included; before `start` when the window goes over midnight
    zone: str  # as "Europe/Warsaw"

    def __post_init__(self) -> None:
        if self.start == self.end or self.start.tzinfo or self.end.tzinfo:
            raise ValueError("a window needs two different local hours")
        try:
            ZoneInfo(self.zone)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            raise ValueError("a window needs a known time zone") from None


def in_window(now: datetime, window: Window) -> bool:
    if now.utcoffset() is None:
        raise ValueError("the time needs a zone")
    local = now.astimezone(ZoneInfo(window.zone)).time()
    if window.start < window.end:
        return window.start <= local < window.end
    return local >= window.start or local < window.end
