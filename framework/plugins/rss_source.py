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

## A feed URL is a credential, so it never reaches a log

A Google Alerts feed URL grants whoever holds it the contents of that alert, and
scheduled runs persist stderr. So nothing here prints a feed URL: feeds are
identified in every message, and in `meta`, by their configured `label`, or by
their position when no label is given. The same rule covers exception text,
which is why a request error is reported by its exception type rather than
echoed whole — `requests` puts the URL in the message.

That is also why `feeds` accepts an object form:

    "feeds": [
      {"url": "https://www.google.com/alerts/feeds/<id>/<id>", "label": "invoices"},
      "https://forum.example/feed.xml"
    ]

## Dedupe is namespaced per feed

An RSS `guid` is unique only within its own feed — `<guid>123</guid>` is
perfectly legal in two unrelated publishers — and the runner's seen store is
shared across the whole agent. So an ordinary feed's signal id is its guid
prefixed with a stable key derived from the feed URL, and two feeds using the
same local id no longer suppress each other.

Google Alerts entries are the deliberate exception: their id is the unwrapped
page URL with no prefix, so that two *different* alerts matching one page
collapse to a single lead. Cross-feed collapsing is the goal there and a bug
everywhere else.

Changing a feed's URL changes its key and therefore re-delivers that feed's
current entries once. Renaming its label does not.

## Reporting

Per-feed counts on stderr, every failed feed named, and a raise when every feed
fails — the shape #135 settled for the reddit source. A feed that has gone
quiet and a feed that has started refusing look identical in a signal count of
zero, and this repo has shipped that defect once already.

Contract: see docs/PLUGIN-CONTRACT.md.
"""
from __future__ import annotations

import hashlib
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


def _feed_key(url: str) -> str:
    """A stable, non-secret per-feed prefix for dedupe ids.

    Derived from the URL rather than the label so that renaming a feed does not
    re-deliver it, and hashed rather than used raw so that a signal id -- which
    is written to the seen store and shown in logs -- cannot carry a credential.
    """
    retval = hashlib.sha1(url.encode("utf-8")).hexdigest()[:8]
    return retval


class RSSSource:
    def __init__(
        self,
        feeds: list[tuple[str, str]],
        user_agent: str = _DEFAULT_USER_AGENT,
        limit_per_feed: int = 25,
        delay_seconds: float = 1.0,
        timeout: int = 20,
        label: str = _DEFAULT_LABEL,
    ):
        # (url, label) pairs. The label is what any message may name.
        self.feeds = feeds
        self.user_agent = user_agent
        self.limit_per_feed = limit_per_feed
        self.delay_seconds = delay_seconds
        self.timeout = timeout
        self.label = label
        # Keyed by LABEL, never by url: these lists end up on stderr.
        self.feed_errors: list[tuple[str, str]] = []
        self.feed_counts: list[tuple[str, int]] = []

    def _fetch_feed(self, url: str, label: str) -> list[dict]:
        """One feed's entries as plain dicts, or [] with the reason recorded."""
        try:
            resp = requests.get(
                url, headers={"User-Agent": self.user_agent}, timeout=self.timeout
            )
        except requests.RequestException as exc:
            # The exception's own text is NOT included: requests puts the full
            # URL in it, and a feed URL is a credential. The type is enough to
            # tell a timeout from a DNS failure from a refused connection.
            self.feed_errors.append((label, type(exc).__name__))
            return []
        if not resp.ok:
            self.feed_errors.append((label, f"{resp.status_code} {resp.reason}"))
            return []

        feed = feedparser.parse(resp.content)
        # A feed that parsed to nothing AND reported a parse error is broken,
        # not empty: feedparser sets `bozo` for malformed XML but still returns
        # whatever it salvaged, so entries are worth more than the flag.
        if not feed.entries and getattr(feed, "bozo", 0):
            # The exception type only, for the reason above: feedparser's
            # message can quote the document and its location.
            why = type(getattr(feed, "bozo_exception", None)).__name__
            self.feed_errors.append((label, f"unparseable: {why}"))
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

    def _to_signal(self, entry: dict, label: str, key: str) -> Signal:
        guid = entry["guid"]
        link = entry["link"]
        # See the module docstring: an Alerts guid identifies the delivery, the
        # url identifies the page, and it is the page we must not see twice.
        # That id stays unprefixed on purpose, so two alerts matching one page
        # collapse; every other feed's guid is namespaced, because a guid is
        # unique only within the feed that issued it.
        if not guid or guid.startswith(_ALERTS_GUID_PREFIX):
            signal_id = link or (f"{key}:{guid}" if guid else "")
        else:
            signal_id = f"{key}:{guid}"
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
                # The label, not the url: meta reaches destinations and state.
                "feed": label,
            },
        )
        return retval

    def fetch(self) -> list[Signal]:
        self.feed_errors = []
        self.feed_counts = []
        signals: list[Signal] = []
        seen_ids: set[str] = set()

        for index, (feed_url, label) in enumerate(self.feeds):
            if index and self.delay_seconds:
                time.sleep(self.delay_seconds)
            key = _feed_key(feed_url)
            failures_before = len(self.feed_errors)
            entries = self._fetch_feed(feed_url, label)
            # [] means both "empty feed" and "failed feed"; the error list
            # growing across the call is what separates them.
            if len(self.feed_errors) == failures_before:
                self.feed_counts.append((label, len(entries)))
            for entry in entries:
                signal = self._to_signal(entry, label, key)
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
                f"{'; '.join(f'{name}: {why}' for name, why in self.feed_errors)}",
                file=sys.stderr,
            )
        # A wholly failed run must not read as a quiet one.
        if self.feeds and len(self.feed_errors) == len(self.feeds):
            detail = "; ".join(f"{name}: {why}" for name, why in self.feed_errors[:3])
            raise RuntimeError(
                f"rss source: all {len(self.feeds)} feed(s) failed — {detail}"
            )

        retval = signals
        return retval


def _normalise_feeds(declared: object) -> list[tuple[str, str]]:
    """(url, label) per configured feed. Accepts a URL string or {url, label}.

    Errors name the feed's POSITION, never its URL, for the reason in the
    module docstring: these messages are read from logs.
    """
    if not isinstance(declared, list) or not declared:
        raise RuntimeError("rss source needs a non-empty 'feeds' list")
    retval: list[tuple[str, str]] = []
    for index, entry in enumerate(declared, start=1):
        if isinstance(entry, str):
            url, label = entry.strip(), ""
        elif isinstance(entry, dict):
            url = str(entry.get("url") or "").strip()
            label = str(entry.get("label") or "").strip()
        else:
            raise RuntimeError(
                f"rss source: feed {index} must be a URL string or an object with 'url'"
            )
        if not url:
            raise RuntimeError(f"rss source: feed {index} has no 'url'")
        retval.append((url, label or f"feed {index}"))
    return retval


@register_source("rss")
def build(cfg: dict) -> Source:
    feeds = _normalise_feeds(cfg.get("feeds"))
    retval = RSSSource(
        feeds=feeds,
        user_agent=cfg.get("user_agent", _DEFAULT_USER_AGENT),
        limit_per_feed=int(cfg.get("limit_per_feed", 25)),
        delay_seconds=float(cfg.get("delay_seconds", 1.0)),
        timeout=int(cfg.get("timeout", 20)),
        label=cfg.get("label", _DEFAULT_LABEL),
    )
    return retval
