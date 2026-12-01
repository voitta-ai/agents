"""Today's date, as a line a model can read.

A model is never told the date, so a prompt that says "leave out anything
already past" cannot be obeyed: an event page from two years ago reads the same
as next month's. The `llm` scorer and the `digest` destination take an optional
`today` setting, an IANA time zone, and then append this line to what the model
reads. The zone is required because "today" differs by zone, and a default
would silently be someone else's. The date is computed on every call, so a
long-lived process never reports the day it started.
"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def today_zone(cfg: dict, what: str) -> ZoneInfo | None:
    """The zone named by `cfg["today"]`, or None when the option is absent."""
    retval = None
    name = cfg.get("today")
    if name is not None:
        if not isinstance(name, str) or not name.strip():
            raise RuntimeError(f"{what}: 'today' is an IANA time zone such as America/Los_Angeles")
        try:
            retval = ZoneInfo(name.strip())
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise RuntimeError(f"{what}: 'today' names an unknown time zone {name!r}") from exc
    return retval


def today_line(zone: ZoneInfo) -> str:
    now = datetime.now(zone)
    retval = f"Today is {now:%A}, {now:%Y-%m-%d} ({zone.key})."
    return retval
