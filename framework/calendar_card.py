"""Calendar card: the events a digest's items announce, one click each to a calendar.

A community digest reads posts such as a weekly events announcement, and the
prose digest can say that the events exist but cannot hand them over. This is
the second message a `digest` destination posts after its digest when it has a
`calendar_card` block: one row per event, with the event's title linked to its
join URL, its start in the reader's time zone, and an "Add to calendar" button.

The button is a Google Calendar template link, so a click opens the event
prefilled and the reader saves it; nothing is created without that click, and
no listener or OAuth is involved. A link button works through an incoming
webhook. `guests` is a list of addresses the link adds as guests (Google's
`add` parameter), which is how one person puts an event on several of their
own calendars; Google asks whether to send the invitations when the event is
saved. The addresses are posted inside the link, so they are visible to
everyone in the channel the card goes to.

The model extracts and code computes. The model is asked for each event's title,
calendar date, wall-clock start and IANA time zone as written in the post, and
nothing else. The UTC instant, the displayed time and the link are built here,
because a calendar entry an hour off is worse than none, and a model writing a
`dates=` parameter would get one wrong eventually. A post rarely states a year
("Wednesday, December 2"), so each item is shown to the model with the time it
was posted (`meta["posted"]`, when the source sets it). An event the model
returns in an unreadable shape, or dated outside a window around the run
(the sign of a wrong year), is dropped and counted on the card, never guessed. Posts rarely give an end time either, so every event lasts
`duration_minutes` (default 60), and the card says so.

Config, under the digest destination:

    "calendar_card": {
      "timezone": "America/Los_Angeles",
      "duration_minutes": 60,
      "guests": ["<you>@<domain>", "<you>@<other-domain>"],
      "title": "Events"
    }

`from_digest` (default false) limits the card to the events the digest itself
names, and skips any that have already started. The model must quote each
event's name from the digest, and code drops an event whose quote the digest
does not contain. Use it when the digest's prompt
selects among the items, as an event roundup does; leave it off when every
event an item announces belongs on the card.

`timezone` is required: it is the zone the card shows times in, and a default
would silently be someone else's.
"""
from __future__ import annotations

import html
import json
import sys
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from urllib.parse import urlencode, quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from framework.interfaces import ScoredSignal
from framework.llm import LLMClient

_DECODER = json.JSONDecoder()

_SYSTEM = (
    "You extract scheduled events from community posts. Reply with one JSON "
    "object and nothing else -- no code fence, no commentary:\n"
    '{"events": [{"title": "...", "date": "YYYY-MM-DD", "start": "HH:MM", '
    '"timezone": "<IANA zone>", "url": "<join or event link, or empty>"}]}\n'
    "Rules. Only events with a stated calendar date and start time; skip "
    "anything vague (\"next week\", \"soon\"). `start` is the 24-hour wall-clock "
    "time exactly as the post states it, in the zone the post states. "
    "`timezone` is that zone as an IANA name: EST, EDT and ET are "
    "America/New_York; PST, PDT and PT are America/Los_Angeles; CST/CT "
    "America/Chicago; MST/MT America/Denver. When the post gives no year, use "
    "the year that puts the event on or after the date the post was made. Do "
    "not convert times between zones. List an event once even if the post "
    "repeats it. No events: {\"events\": []}."
)

_DIGEST_LEAD = (
    "DIGEST. Extract only events this digest names as dated events. An event "
    "that appears in the source items but not in this digest is not wanted. "
    'Give each event one more field, "quote": the event\'s name copied '
    "character for character from the digest."
)
_ITEMS_LEAD = (
    "SOURCE ITEMS. Use these only to find the date, start time, time zone and "
    "link of the events the digest names."
)

_RETRY_REMINDER = (
    "\n\n---\n\nYour previous reply could not be read. Reply with one JSON object "
    'with an "events" list and nothing else.'
)

# US abbreviations a post writes and a model may hand back despite being asked
# for IANA names. Mapped here rather than trusted to the prompt, because `EST`
# and `MST` are valid zoneinfo keys -- fixed UTC-5 and UTC-7, with no daylight
# time -- so a model that passed "EST" through would put every summer event an
# hour off without any error.
_ABBREVIATIONS = {
    "ET": "America/New_York", "EST": "America/New_York", "EDT": "America/New_York",
    "CT": "America/Chicago", "CST": "America/Chicago", "CDT": "America/Chicago",
    "MT": "America/Denver", "MST": "America/Denver", "MDT": "America/Denver",
    "PT": "America/Los_Angeles", "PST": "America/Los_Angeles", "PDT": "America/Los_Angeles",
}

# The model resolves a year the post does not state, and the card does not
# show one, so an event outside this window around the run is taken as a wrong
# year and dropped rather than filed a year off.
_PAST = timedelta(days=2)
_FUTURE = timedelta(days=180)

# Slack allows 50 blocks per message: the header and the footnote take two.
_MAX_EVENTS = 48
_ITEM_CHARS = 4000


@dataclass
class Event:
    title: str
    start: datetime  # aware
    url: str


def _first_events_object(raw: str) -> dict | None:
    retval = None
    pos = raw.find("{")
    while pos != -1 and retval is None:
        try:
            candidate, _end = _DECODER.raw_decode(raw, pos)
        except ValueError:
            candidate = None
        if isinstance(candidate, dict) and isinstance(candidate.get("events"), list):
            retval = candidate
        pos = raw.find("{", pos + 1)
    return retval


def _squash(text: str) -> str:
    """Lowercased letters and digits only, so Markdown marks, entities' spacing and case do not matter."""
    retval = "".join(ch for ch in html.unescape(text).lower() if ch.isalnum())
    return retval


def _quoted_in(quote: object, digest_md: str) -> bool:
    """Whether `quote` is a name the digest text contains (at least 6 letters or digits of it)."""
    retval = False
    if isinstance(quote, str):
        needle = _squash(quote)
        retval = len(needle) >= 6 and needle in _squash(digest_md)
    return retval


def _event(item: object, now: datetime) -> Event | None:
    """One extracted event, or None if any field is unreadable or its date implausible.

    Title and URL are unescaped: Slack sends `&`, `<` and `>` as entities in
    message text, and the model copies them, so "Q&A" would reach the card
    escaped twice and a link with two query parameters would break.
    """
    retval = None
    if not isinstance(item, dict):
        return retval
    title = item.get("title")
    url = item.get("url") or ""
    if not isinstance(title, str) or not title.strip() or not isinstance(url, str):
        return retval
    zone_name = str(item.get("timezone")).strip()
    zone_name = _ABBREVIATIONS.get(zone_name.upper(), zone_name)
    try:
        day = date.fromisoformat(str(item.get("date")))
        clock = time.fromisoformat(str(item.get("start")))
        zone = ZoneInfo(zone_name)
    except (ValueError, ZoneInfoNotFoundError):
        return retval
    start = datetime.combine(day, clock, tzinfo=zone)
    if not now - _PAST <= start <= now + _FUTURE:
        return retval
    url = html.unescape(url.strip())
    if not url.startswith(("https://", "http://")):
        url = ""
    retval = Event(title=html.unescape(title.strip()), start=start, url=url)
    return retval


def _mrkdwn_escape(text: str) -> str:
    retval = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return retval


class CalendarCard:
    def __init__(
        self,
        llm: LLMClient,
        display_zone: ZoneInfo,
        duration_minutes: int = 60,
        guests: list[str] | None = None,
        title: str = "Events",
        from_digest: bool = False,
    ):
        self.llm = llm
        self.from_digest = from_digest
        self.display_zone = display_zone
        self.duration = timedelta(minutes=duration_minutes)
        self.guests = guests or []
        self.title = title

    def _items(self, buffered: list[ScoredSignal]) -> str:
        parts = []
        for scored in buffered:
            sig = scored.signal
            posted = (sig.meta or {}).get("posted", "")
            head = f"posted: {posted}\n" if posted else ""
            parts.append(f"{head}{sig.text.strip()[:_ITEM_CHARS]}")
        retval = "\n\n---\n\n".join(parts)
        return retval

    def extract(self, buffered: list[ScoredSignal], digest_md: str = "") -> tuple[list[Event], int]:
        """The events the items announce, deduped and in time order, and how many were unreadable.

        With `from_digest`, only events the digest itself names are wanted: the
        digest's model decided what to show, and a card listing what it left out
        contradicts the message above it (#168). The digest text says which
        events; the items still supply the dates, times and links. An event
        that has already started is then skipped too, since a digest told to
        leave out the past must not be followed by a button for yesterday. An
        event whose quoted name is not in the digest text counts as unreadable.
        """
        user = self._items(buffered)
        if self.from_digest:
            user = f"{_DIGEST_LEAD}\n\n{digest_md.strip()}\n\n{_ITEMS_LEAD}\n\n{user}"
        payload = _first_events_object(self.llm.complete(_SYSTEM, user))
        if payload is None:
            payload = _first_events_object(self.llm.complete(_SYSTEM, user + _RETRY_REMINDER))
        if payload is None:
            raise RuntimeError("calendar card: no JSON object with an 'events' list in the model reply, after one retry")
        events: dict[tuple[str, datetime], Event] = {}
        dropped = 0
        now = datetime.now(timezone.utc)
        for item in payload["events"]:
            event = _event(item, now)
            if event is None:
                dropped += 1
                continue
            if self.from_digest:
                # The instruction alone is a request, not a guard: an event is
                # kept only if the digest text really contains the name the
                # model says it took from it.
                if not _quoted_in(item.get("quote"), digest_md):
                    dropped += 1
                    continue
                if event.start < now:
                    continue
            events.setdefault((event.title.lower(), event.start), event)
        retval = (sorted(events.values(), key=lambda e: e.start), dropped)
        return retval

    def add_link(self, event: Event) -> str:
        """A Google Calendar template link for `event`, guests included."""
        start = event.start.astimezone(timezone.utc)
        end = start + self.duration
        params = {
            "action": "TEMPLATE",
            "text": event.title,
            "dates": f"{start:%Y%m%dT%H%M%SZ}/{end:%Y%m%dT%H%M%SZ}",
        }
        if event.url:
            params["details"] = event.url
            params["location"] = event.url
        if self.guests:
            params["add"] = ",".join(self.guests)
        retval = "https://calendar.google.com/calendar/render?" + urlencode(params, safe="/,@:", quote_via=quote)
        return retval

    def blocks(self, events: list[Event], dropped: int) -> list[dict]:
        shown = events[:_MAX_EVENTS]
        retval: list[dict] = [{"type": "header", "text": {"type": "plain_text", "text": self.title[:150]}}]
        for i, event in enumerate(shown):
            local = event.start.astimezone(self.display_zone)
            when = f"{local:%a %b} {local.day}, {local:%I:%M %p %Z}".replace(" 0", " ")
            name = _mrkdwn_escape(event.title)
            label = f"*<{event.url}|{name}>*" if event.url else f"*{name}*"
            retval.append(
                {
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": f"{label}\n{when}"},
                    "accessory": {
                        "type": "button",
                        "action_id": f"calendar-add-{i}",
                        "text": {"type": "plain_text", "text": "Add to calendar"},
                        "url": self.add_link(event),
                    },
                }
            )
        notes = [f"Times in {self.display_zone.key}. Each event is entered as {int(self.duration.total_seconds() // 60)} min."]
        if len(events) > len(shown):
            notes.append(f"{len(events) - len(shown)} more not shown.")
        if dropped:
            notes.append(f"{dropped} event(s) unreadable and left out.")
        retval.append({"type": "context", "elements": [{"type": "mrkdwn", "text": " ".join(notes)}]})
        return retval


def warn(message: str) -> None:
    print(f"calendar card: {message}", file=sys.stderr)


def build_calendar_card(cfg: dict, llm: LLMClient) -> CalendarCard:
    zone_name = cfg.get("timezone")
    if not zone_name:
        raise RuntimeError("digest destination's 'calendar_card' needs a 'timezone' (IANA name) to show times in")
    try:
        zone = ZoneInfo(zone_name)
    except ZoneInfoNotFoundError as exc:
        raise RuntimeError(f"digest destination's 'calendar_card' timezone {zone_name!r} is not an IANA zone") from exc
    guests = cfg.get("guests", [])
    if not isinstance(guests, list) or not all(isinstance(g, str) and "@" in g for g in guests):
        raise RuntimeError("digest destination's 'calendar_card' guests must be a list of email addresses")
    guests = [g.strip() for g in guests]
    duration = int(cfg.get("duration_minutes", 60))
    if duration <= 0:
        raise RuntimeError("digest destination's 'calendar_card' duration_minutes must be positive")
    retval = CalendarCard(
        llm=llm,
        display_zone=zone,
        duration_minutes=duration,
        guests=guests,
        title=cfg.get("title", "Events"),
        from_digest=bool(cfg.get("from_digest", False)),
    )
    return retval

