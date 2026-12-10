"""Dedupe/state persistence between run-and-exit invocations.

The one thing the framework truly owns between runs: what's already been
seen/sent, so a double-fire from cron isn't harmful.

Two shapes of `seen.json` exist and both are read (issue #180):

- **A flat list of ids**, which is what every store written before this change
  contains. An id from a list carries no date, so it is "seen, date unknown".
  It is suppressed forever and never re-raised. The alternative -- treating it
  as seen *now* -- would start a re-raise clock on the entire backlog, which
  fires later for no visible reason and posts hundreds of old items.
- **An object keyed by id**, written from now on, whose value records when the
  id was first raised and when it was last raised.

The format change is safe in both directions, which is why it needs no operator
step. Reading forward is explicit above. Reading *backward* works by accident
worth relying on: the previous implementation did `set(json.loads(...))`, and
`set()` over a JSON object yields its keys, so an older framework pointed at a
new file still recovers exactly the right id set. A downgrade loses the dates
and therefore the re-raising, not the dedupe.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _now() -> datetime:
    retval = datetime.now(timezone.utc)
    return retval


def _parse(stamp: Any) -> datetime | None:
    """A stored timestamp, or None when it is absent or unreadable.

    Unreadable is deliberately not an error. A corrupt or hand-edited date must
    degrade to "date unknown", which suppresses the id, rather than abort a run
    or -- far worse -- read as very old and re-raise.
    """
    if not isinstance(stamp, str) or not stamp:
        return None
    try:
        parsed = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    retval = parsed
    return retval


class SeenStore:
    """Already-processed signal ids, one file per agent, with raise dates.

    `reraise_after_hours` is off by default, and with it off this class behaves
    exactly as it always has: an id that is present is suppressed, full stop. A
    workspace that upgrades the framework and runs without touching its config
    therefore sends precisely what it sent before.
    """

    def __init__(self, path: Path, reraise_after_hours: float | None = None):
        self.path = path
        self.reraise_after_hours = reraise_after_hours
        self._seen: dict[str, dict[str, str] | None] = {}
        if self.path.exists():
            self._seen = self._load(json.loads(self.path.read_text()))

    @staticmethod
    def _load(raw: Any) -> dict[str, dict[str, str] | None]:
        if isinstance(raw, list):
            # Pre-#180 store: ids only, no dates. See the module docstring for
            # why these are "date unknown" and not "seen now".
            retval = {str(signal_id): None for signal_id in raw}
            return retval
        if isinstance(raw, dict):
            loaded: dict[str, dict[str, str] | None] = {}
            for signal_id, record in raw.items():
                loaded[str(signal_id)] = record if isinstance(record, dict) else None
            retval = loaded
            return retval
        # Anything else is not a store this code wrote. Treat it as empty
        # rather than raising: an unreadable store must not wedge the agent.
        retval = {}
        return retval

    def has(self, signal_id: str) -> bool:
        """True when this id must be suppressed on this run.

        Not simply "is it in the store": with `reraise_after_hours` set, an id
        last raised longer ago than that is deliberately *not* suppressed, so
        the caller offers it again.
        """
        if signal_id not in self._seen:
            return False
        if self.reraise_after_hours is None:
            return True
        last = _parse((self._seen.get(signal_id) or {}).get("last"))
        if last is None:
            return True
        age_hours = (_now() - last).total_seconds() / 3600.0
        retval = age_hours < self.reraise_after_hours
        return retval

    def first_seen(self, signal_id: str) -> str | None:
        """When this id was first raised, if the store knows.

        The caller passes this to the destination so a re-raised item can be
        described as the old thing it is. Without it a digest narrates a
        three-day-old thread as though it had just arrived.
        """
        retval = (self._seen.get(signal_id) or {}).get("first")
        return retval

    def mark(self, signal_id: str) -> None:
        """Record that this id was raised now, keeping its original first date.

        `last` moving forward is what makes a re-raise happen at most once per
        interval instead of on every run after it.
        """
        now = _now().isoformat()
        first = (self._seen.get(signal_id) or {}).get("first")
        self._seen[signal_id] = {"first": first or now, "last": now}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        ordered = {key: self._seen[key] for key in sorted(self._seen)}
        self.path.write_text(json.dumps(ordered))

    def __len__(self) -> int:
        # Total dedupe-store size, for the runner's per-run summary line
        # (issue #31) -- lets "seen" grow visibly even on a zero-signal run.
        retval = len(self._seen)
        return retval
