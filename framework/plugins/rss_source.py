"""RSS source: a feed as a source (issue #149).

Every other source in this repo pulls. The reddit source fetches eight feeds a
run and pays in rate limits; the websearch source pays per query in credits.
A feed is the opposite shape: something else watches continuously and publishes
what it found, so a run costs one conditional GET, has no quota and no terms
question, and catches things that happened between runs rather than sampling.

Google Alerts is the case this was written for — Google watches a phrase and
publishes each hit to a per-alert feed — but nothing here is Alerts-specific
beyond one documented unwrapping, and an ordinary blog or forum feed works the
same way.

    "source": {
      "type": "rss",
      "feeds": ["https://www.google.com/alerts/feeds/<alert-id>/<feed-id>"],
      "limit_per_feed": 25
    }

## The two things that are not obvious

**A Google Alerts link is a redirector.** Every entry links to
`google.com/url?...&url=<the real page>&...`, so the page a lead actually lives
on is a query parameter. Left wrapped, two alerts that both matched one page
produce two different urls that no destination can show as the same thing, and
the url that reaches a reader is a Google redirect rather than the page. So a
`google.com/url` link is unwrapped to its `url` parameter, and that is the only
host this module names.

**A Google Alerts guid is per-hit, not per-page.** The entry id is a
`tag:google.com,2013:googlealerts/feed:<n>` serial, unique to that alert's
delivery of that page. Two alerts matching one page therefore carry two guids,
and keying dedupe on the guid delivers the page twice. For those entries the
unwrapped url is the id instead. Every other feed keeps its guid, which is what
a guid is for: a feed that rewrites its links must not re-deliver its backlog.

## Reporting

Per-feed counts on stderr, every failed feed named, and a raise when every feed
fails — the shape #135 settled for the reddit source. A feed that has gone
quiet and a feed that has started refusing look identical in a signal count of
zero, and this repo has shipped that defect once already.

Contract: see docs/PLUGIN-CONTRACT.md.
"""
from __future__ import annotations

import html
import re
import sys
import time
from urllib.parse import parse_qs, urlsplit

import feedparser
import requests

from framework.interfaces import Signal, Source
from framework.registry import register_source

_DEFAULT_USER_AGENT = "voitta-agents:rss-source/1.0 (+https://github.com/voitta-ai/agents)"
_DEFAULT_LABEL = "rss"

# The one host this module names, and why: see the module docstring.
_REDIRECT_HOSTS = ("google.com", "www.google.com")
_ALERTS_GUID_PREFIX = "tag:google.com,2013:googlealerts"

_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")


def _plain_text(raw: str) -> str:
    """Feed text as prose: tags dropped, entities resolved, whitespace collapsed.

    Feed summaries are HTML written for a browser — Google Alerts wraps the
    matched phrase in `<b>`, and a forum feed will send a whole styled excerpt.
    Left alone it reaches a scorer as markup to match against and a reader as
    literal angle brackets.

    Entities are resolved BEFORE tags are stripped, which is the opposite order
    to the reddit source's cleaner and is load-bearing. Feed markup arrives
    escaped a varying number of times: an Atom `content type="html"` body is
    escaped once by XML, feedparser resolves that, and a feed that escaped its
    own HTML before publishing leaves a second layer behind. Strip first and
    `&lt;b&gt;` survives as a literal `<b>` in the text a scorer matches
    against and a reader reads. Unescape first and both layers come off.

    The cost of that order is that text deliberately displaying `&lt;b&gt;` to
    a reader loses it. In a feed of leads that is a rounding error; markup
    reaching the scorer is the failure actually observed.

    Deliberately simpler than the reddit source's `_clean_html`, which also
    strips Reddit's own SC_OFF markers and its "submitted by" footer. Those are
    artefacts of that transport, not of feeds in general. If a third consumer
    turns up, the two belong in one shared module; two is not yet a pattern.
    """
    if not raw:
        return ""
    text = html.unescape(raw)
    text = _TAG.sub(" ", text)
    # One more pass: an entity that was escaped twice is now a bare entity.
    text = html.unescape(text)
    retval = _WS.sub(" ", text).strip()
    return retval


def _unwrap(url: str) -> str:
    """A redirector's target, or the url unchanged.

    Only `google.com/url?...&url=<target>` is unwrapped, and only when the
    parameter is there to take. An unrecognised link is returned as it came:
    guessing at a redirector's shape would silently rewrite links this module
    does not understand.
    """
    if not url:
        return ""
    parts = urlsplit(url)
    if parts.netloc.lower() not in _REDIRECT_HOSTS or parts.path != "/url":
        return url
    target = parse_qs(parts.query).get("url") or []
    retval = target[0].strip() if target and target[0].strip() else url
    return retval


class RSSSource:
    def __init__(
        self,
        feeds: list[str],
        user_agent: str = _DEFAULT_USER_AGENT,
        limit_per_feed: int = 25,
        delay_seconds: float = 1.0,
        timeout: int = 20,
        label: str = _DEFAULT_LABEL,
    ):
        self.feeds = feeds
        self.user_agent = user_agent
        self.limit_per_feed = limit_per_feed
        self.delay_seconds = delay_seconds
        self.timeout = timeout
        self.label = label
        self.feed_errors: list[tuple[str, str]] = []
        self.feed_counts: list[tuple[str, int]] = []

    def _fetch_feed(self, url: str) -> list[dict]:
        """One feed's entries as plain dicts, or [] with the reason recorded."""
        try:
            resp = requests.get(
                url, headers={"User-Agent": self.user_agent}, timeout=self.timeout
            )
        except requests.RequestException as exc:
            self.feed_errors.append((url, f"{type(exc).__name__}: {exc}"))
            return []
        if not resp.ok:
            self.feed_errors.append((url, f"{resp.status_code} {resp.reason}"))
            return []

        feed = feedparser.parse(resp.content)
        # A feed that parsed to nothing AND reported a parse error is broken,
        # not empty: feedparser sets `bozo` for malformed XML but still returns
        # whatever it salvaged, so entries are worth more than the flag.
        if not feed.entries and getattr(feed, "bozo", 0):
            why = getattr(feed, "bozo_exception", "unparseable feed")
            self.feed_errors.append((url, f"unparseable: {why}"))
            return []

        entries = []
        for entry in feed.entries[: self.limit_per_feed]:
            link = _unwrap(str(entry.get("link") or "").strip())
            guid = str(entry.get("id") or "").strip()
            entries.append(
                {
                    "guid": guid,
                    "link": link,
                    "title": _plain_text(str(entry.get("title") or "")),
                    "summary": _plain_text(str(entry.get("summary") or "")),
                    "author": str(entry.get("author") or ""),
                    "published": str(entry.get("published") or ""),
                }
            )
        return entries

    def _to_signal(self, entry: dict, feed_url: str) -> Signal:
        guid = entry["guid"]
        link = entry["link"]
        # See the module docstring: an Alerts guid identifies the delivery, the
        # url identifies the page, and it is the page we must not see twice.
        if not guid or guid.startswith(_ALERTS_GUID_PREFIX):
            signal_id = link or guid
        else:
            signal_id = guid
        title = entry["title"]
        summary = entry["summary"]
        retval = Signal(
            id=signal_id,
            text=f"{title}\n\n{summary}".strip(),
            url=link,
            source=self.label,
            meta={
                "title": title,
                "author": entry["author"],
                "published": entry["published"],
                "feed": feed_url,
            },
        )
        return retval

    def fetch(self) -> list[Signal]:
        self.feed_errors = []
        self.feed_counts = []
        signals: list[Signal] = []
        seen_ids: set[str] = set()

        for index, feed_url in enumerate(self.feeds):
            if index and self.delay_seconds:
                time.sleep(self.delay_seconds)
            failures_before = len(self.feed_errors)
            entries = self._fetch_feed(feed_url)
            # [] means both "empty feed" and "failed feed"; the error list
            # growing across the call is what separates them.
            if len(self.feed_errors) == failures_before:
                self.feed_counts.append((feed_url, len(entries)))
            for entry in entries:
                signal = self._to_signal(entry, feed_url)
                # Two alerts on one page, or one page in two feeds, is one lead.
                if not signal.id or signal.id in seen_ids:
                    continue
                seen_ids.add(signal.id)
                signals.append(signal)

        if self.feeds:
            got = sum(n for _, n in self.feed_counts)
            print(
                f"rss source: {len(self.feed_counts)}/{len(self.feeds)} feed(s) answered "
                f"with {got} entry/entries, {len(signals)} after dedupe",
                file=sys.stderr,
            )
        if self.feed_errors:
            print(
                f"rss source: {len(self.feed_errors)} of {len(self.feeds)} feed(s) failed "
                f"and their entries are missing from this run — "
                f"{'; '.join(f'{url}: {why}' for url, why in self.feed_errors)}",
                file=sys.stderr,
            )
        # A wholly failed run must not read as a quiet one.
        if self.feeds and len(self.feed_errors) == len(self.feeds):
            detail = "; ".join(f"{url}: {why}" for url, why in self.feed_errors[:3])
            raise RuntimeError(
                f"rss source: all {len(self.feeds)} feed(s) failed — {detail}"
            )

        retval = signals
        return retval


@register_source("rss")
def build(cfg: dict) -> Source:
    feeds = cfg.get("feeds")
    if not isinstance(feeds, list) or not feeds:
        raise RuntimeError("rss source needs a non-empty 'feeds' list")
    bad = [f for f in feeds if not isinstance(f, str) or not f.strip()]
    if bad:
        raise RuntimeError("rss source: every entry in 'feeds' must be a non-empty URL")
    retval = RSSSource(
        feeds=[f.strip() for f in feeds],
        user_agent=cfg.get("user_agent", _DEFAULT_USER_AGENT),
        limit_per_feed=int(cfg.get("limit_per_feed", 25)),
        delay_seconds=float(cfg.get("delay_seconds", 1.0)),
        timeout=int(cfg.get("timeout", 20)),
        label=cfg.get("label", _DEFAULT_LABEL),
    )
    return retval
