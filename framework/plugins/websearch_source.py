"""Websearch source: a search engine as a source (issue #57).

Runs a list of queries against the Brave Search API and emits one Signal per
result. This is the generic primitive issue #30 anticipated while rescoping the
LinkedIn work: the missing piece was never a LinkedIn connector, it was
search-engine-as-source. A `site:linkedin.com/posts` query and a
`"<city> chamber mixer"` query are the same plugin.

    "source": {
      "type": "websearch",
      "api_key_env": "BRAVE_API_KEY",
      "queries": ["<city> small business networking", "site:eventbrite.com <city>"],
      "count": 10,
      "freshness": "pw",
      "fetch_page": true
    }

## One signal per self-identifying passage (issue #138)

By default this source emits one Signal per *result page*. With
`self_identification` set it emits one Signal per **passage inside the page that
contains one of those phrases**, which is what the comment-level funnel needs:

    "source": {
      "type": "websearch",
      "backend": "firecrawl",
      "queries": ["\"I own a\" invoices paperwork"],
      "fetch_page": true,
      "self_identification": ["I own a", "I run a", "we are a small"],
      "passage_chars": 600
    }

The funnel exists because the post-level one was measured dead: two search
backends each put zero posts at the scoring gate, and a 1,417-post corpus
yielded 2 with real buyer pain, 1,184 of them written by vendors. What that work
found alive was a different shape — a business owner identifying themselves in a
*comment* under someone else's post, where the post itself is vendor copy. So
the lead is the passage, the page is only its context.

Three consequences, each deliberate:

  - **The scorer sees the passage alone.** `Signal.text` is the passage; the
    page's title and URL ride in `meta` as `parent_title` / `parent_url` for the
    destination to render. Scoring the whole page would score the vendor's post
    instead of the owner's comment, which is the defect this mode exists to fix.
  - **A window, not a DOM query.** The passage is `passage_chars` of visible
    text centred on the matched phrase. This source refuses to depend on a
    page's markup holding still — the retired LinkedIn scraper broke silently
    against a changed DOM while still reporting successful runs — and a comment
    container has no stable shape across sites. The cost is that a window can
    straddle two comments; a person reads the lead either way.
  - **The id is content-addressed**, `<page>#p=<hash>`, because flat text has no
    comment permalink to key on. An edited comment is therefore a new signal.
    That is the right way round: re-reading an edited comment is cheap, and
    missing one is a lost lead.

`self_identification` requires `fetch_page`. A phrase found in a search snippet
is not a comment: snippets run about 150 characters, which was measured too
short to carry a job, a workaround or a budget.

## Pages are fetched directly, on purpose

`_page_text` makes its own HTTP request to the result URL, with this module's
own User-Agent, and parses the HTML with the standard library. It does not go
through Firecrawl's scrape endpoint or any other fetching service, and it must
not be changed to.

The reason is not performance. Firecrawl's scrape chooses a provider by itself:
a plain scrape of a public post URL came back on 2026-11-30 with
`provider.id: "scrapecreators"` in its response metadata, without that provider
being asked for. So routing page fetches through it would quietly make this
source a client of a third-party scraping service — the exact route ruled out
for Reddit on 2026-11-30, after the pain-points study had independently
concluded the same thing on 2026-11-12. The search backends are a different
matter and stay as they are: they return titles, snippets and URLs, and no
`scrapeOptions` is ever sent, so nothing fetches a page on this source's behalf.

The pressure to change this is real and will come from one place. `_page_text`
fails with `no visible text (page is probably rendered by JavaScript)` on pages
a scraping service would render, and swapping in a scrape call is a two-line
change that makes that error disappear. If that trade is ever worth making, it
is a decision to record here, not a refactor to slip in: check `provider.id` on
every response and refuse anything served by a third-party provider.

Why a search API rather than a scraped SERP: it is documented and takes a key,
so nothing here depends on a page's markup holding still. The retired LinkedIn
scraper broke silently against a changed DOM while still reporting successful
runs, and that failure mode is what this plugin exists not to repeat.

## Two backends, and when the second one matters

`backend` is `brave` (the default, unchanged) or `firecrawl`:

    "source": {
      "type": "websearch",
      "backend": "firecrawl",
      "firecrawl_api_key_env": "FIRECRAWL_API_KEY",
      "api_key_env": "BRAVE_API_KEY",
      "queries": ["\"I own a\" plumbing business"],
      "count": 10
    }

`freshness` and `country` are Brave's parameters and have no verified Firecrawl
equivalent, so combining either with `backend: "firecrawl"` is refused at build
time rather than accepted and dropped. Asking for the past week and silently
getting everything is the kind of quiet wrongness this plugin exists to avoid,
and guessing at a translation would be worse: the config would then look
honoured while meaning something nobody checked. Whoever needs it can add the
mapping against a real reply.

The difference that justifies the second one is **quoted phrases**. A query that
finds a business owner identifying themselves is recognisable by its
construction rather than its topic -- `"I own a"`, `"I run a small"` -- so the
engine has to honour the quotes. Firecrawl does. Brave mostly does (measured
2026-11-12: 72-100% of on-site snippets contained the quoted phrase) and honours
`site:`, but returns nothing at all for `site:reddit.com/r/<sub>`.

With `backend: "firecrawl"` each query goes to Firecrawl, and once Firecrawl
answers 402 (credits exhausted) the rest of the run uses Brave -- including the
query that hit the 402, which is retried there immediately. Exhaustion is sticky
for the run and announced on stderr once, not once per query. If there is no
Brave key to fall back to, the 402 is recorded as that query's error and the
run carries on under the whole-run guard below.

**Only a 402 falls back.** A Firecrawl 429 or 500 is recorded as a query error
like any other and is *not* answered by Brave. Credits running out is a
permanent condition for the rest of the run, and continuing is strictly better
than stopping; a transient error is not, and quietly swapping the engine
mid-run would change what a quoted phrase means with nothing in the log saying
so. `meta["backend"]` on every signal names the engine that returned it, so a
run that straddles the switch can still be read.

## Snippets, `fetch_page`, and the honest limit

A search result is a title, a URL and a short description. For the meetups
agent that is usually not enough — a listing's date, venue and cost live on the
page, not in the snippet — so `fetch_page: true` does a plain GET of each result
and appends the page's visible text.

**It is a plain GET. No JavaScript runs.** An event page rendered entirely by a
client-side framework yields nothing useful, and that is recorded rather than
hidden: `meta["page_fetched"]` is False and `meta["page_error"]` says why, so a
digest built on thin text can be explained instead of merely being disappointing.
The signal is still emitted with its snippet, because a title and URL the
operator can click is worth more than a dropped row.

Text extraction is stdlib `html.parser`, not a DOM library: this needs "the
words on the page, roughly, minus script and style", and a dependency whose
absence would take the plugin out of `load_plugins()` (issue #39) is a poor
trade for tidier whitespace.

## The dedupe id is the normalised URL

Two queries legitimately return the same page — that is what overlapping queries
are for — and the same page arrives with a tracking parameter attached, or with
and without a trailing slash, often enough to matter. So the id is the URL with
its fragment dropped, its `utm_*`/`fbclid`-class parameters stripped, its host
lowercased and a bare trailing slash removed. Without that, one event is two
signals and the digest lists it twice.

Normalisation is deliberately conservative: query parameters that are not known
tracking junk are kept, because on plenty of event sites the id *is* a query
parameter (`?event_id=123`), and stripping it would collapse every event on the
site into one signal — a silent loss, which is worse than a duplicate.

### When the page is a calendar: `"dedupe": false`

Keying on the URL assumes a page is one item. A chamber's events page is not: its
URL never changes while the events on it do, so once it has been sent it is
marked seen and its later events are never read. A weekly digest built on such
pages sees only the few URLs that are new that week, and reports an empty week
while the calendars it already knows are full.

`"dedupe": false` makes the runner skip the seen store for this source, as it
does for the `ics` source: every run scores and delivers everything the queries
return. Use it for a digest of what is on now, where repetition is prevented by
events passing and not by marking pages seen. The cost is that every run scores
every page again, so it suits a weekly schedule and not an hourly one. Under a
`multi` source one child with `dedupe: false` turns dedupe off for the whole run.

## Failures

Per-query, mirroring the reddit source's `feed_errors`: a query that fails is
recorded in `query_errors` and the run continues on the others, but **if every
query fails, `fetch()` raises** rather than reporting a cheerful zero. A rate
limit that takes out the whole run must not read as "no events this week".

A failed *page* fetch under `fetch_page` is not a failed query — the result is
still a real result — so it degrades to the snippet and is recorded in meta.

Brave's free tier is one request per second, so queries are spaced by
`delay_seconds` (default 1.1). A 429 is recorded for that query rather than
retried: at a weekly cadence, and with the whole-run guard above, failing loudly
beats sitting in a retry loop inside a cron job.

Contract: see docs/PLUGIN-CONTRACT.md.
"""
from __future__ import annotations

import hashlib
import os
import re
import sys
import time
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests

from framework.interfaces import Signal, Source
from framework.registry import register_source

_BRAVE_ENDPOINT = "https://api.search.brave.com/res/v1/web/search"
_FIRECRAWL_ENDPOINT = "https://api.firecrawl.dev/v2/search"
_BACKENDS = ("brave", "firecrawl")
_DEFAULT_LABEL = "websearch"
_DEFAULT_PAGE_CHARS = 4000

# Query parameters that identify a campaign, not a document. Stripped so the
# same page reached from two places dedupes as one signal. Anything not on this
# list is kept: on many event sites the id is a query parameter, and dropping
# unknown ones would collapse a whole site into a single signal.
_TRACKING_PARAMS = frozenset(
    {
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "utm_term",
        "utm_content",
        "utm_id",
        "fbclid",
        "gclid",
        "mc_cid",
        "mc_eid",
        "ref",
        "ref_src",
        "_ga",
    }
)

# Wide enough to carry a comment's own sentences, short enough that a window
# rarely swallows the next comment whole. Measured against nothing: it is a
# starting value to tune once a real sweep has been read.
# Sent on every page fetch, not only when configured. A client that sets no
# User-Agent gets whatever its HTTP library supplies -- `python-requests/2.x`
# here -- and Cloudflare answers that with 403 "error code: 1010" on sites that
# sit behind it, which is most forums. Measured 2026-11-30 against a site this
# source is meant to read. The failure is hard to read from the outside: every
# page comes back 403 and the run looks like the fetch is broken rather than
# like a missing header. The reddit and rss sources have carried a descriptive
# UA since they were written; this one was overlooked.
_DEFAULT_USER_AGENT = "voitta-agents:websearch-source/1.0 (+https://github.com/voitta-ai/agents)"

_DEFAULT_PASSAGE_CHARS = 600

# How close two matches must be to count as one person speaking. About a
# sentence or two: "I own a bakery and I run a second shop downtown" is one
# lead, while a reply three hundred characters later is somebody else.
_DEFAULT_SAME_COMMENT_CHARS = 200

# A sentence ending between two matches means two speakers, near enough. Kept
# deliberately crude: anything cleverer would be parsing prose, and the cost of
# a wrong split is one extra lead for a person to read rather than a lost one.
_SENTENCE_END = re.compile(r"[.!?]")

# Elements whose contents are code or styling, never prose.
_SKIP_TAGS = frozenset({"script", "style", "noscript", "template", "svg"})


class _TextExtractor(HTMLParser):
    """Visible text of an HTML document, roughly. See the module docstring on
    why this is stdlib rather than a DOM library."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP_TAGS:
            self._skip_depth += 1

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS and self._skip_depth:
            self._skip_depth -= 1

    def handle_data(self, data):
        if self._skip_depth:
            return
        text = data.strip()
        if text:
            self._parts.append(text)

    def text(self) -> str:
        retval = " ".join(self._parts)
        return retval


def _visible_text(html: str) -> str:
    parser = _TextExtractor()
    # A malformed page must not fail the run: whatever was parsed before the
    # error is still worth scoring.
    try:
        parser.feed(html)
    except Exception:
        pass
    retval = " ".join(parser.text().split())
    return retval


def _passages(
    text: str, phrases: list[str], width: int, limit: int, same_comment: int
) -> list[tuple[str, str]]:
    """(phrase, passage) for each self-identifying phrase found in `text`.

    A passage is `width` characters of context around the match, trimmed to
    whitespace at both ends so a lead does not begin or end mid-word.

    Two matches collapse into one passage only when nothing ends a sentence
    between them AND they are within `same_comment` characters -- that is, when
    they read as one person's sentence, as in "I own a bakery and I run a second
    shop". The sentence test is the load-bearing half: distance alone is too
    blunt, because two short comments by different people can sit ninety
    characters apart while one person's clause runs twenty. They do NOT collapse
    merely because the second falls inside the first's window.
    That was the original rule and it suppressed real leads: the window runs
    hundreds of characters past its match, so a vendor's post or an earlier
    commenter using a configured phrase would swallow the next commenter
    entirely, and that next commenter is exactly who this mode exists to find.
    Passages may therefore overlap. Two owners talking in the same thread are
    two leads even when their words sit close together, and the phrase that
    anchored each one travels with it so a reader can tell them apart.

    The window is weighted *after* the match rather than centred on it, by about
    seven to one. "I own a ..." introduces the problem rather than concluding
    it, so the sentences that follow are the lead, while the sentences before it
    usually belong to whatever the commenter was replying to. A centred window
    measurably reached back into the vendor copy above the comment, which is
    exactly how a vendor's own words would flow into the text the scorer judges.
    """
    lowered = text.lower()
    spans: list[tuple[int, int, str]] = []
    for phrase in phrases:
        needle = phrase.lower().strip()
        if not needle:
            continue
        start = lowered.find(needle)
        while start != -1:
            spans.append((start, start + len(needle), phrase))
            start = lowered.find(needle, start + len(needle))
    spans.sort()

    retval: list[tuple[str, str]] = []
    last_start: int | None = None
    for start, end, phrase in spans:
        if (
            last_start is not None
            and start - last_start < same_comment
            and not _SENTENCE_END.search(text[last_start:start])
        ):
            continue
        room = max(0, width - (end - start))
        lead_in = room // 8
        left = max(0, start - lead_in)
        right = min(len(text), end + (room - lead_in))
        # Trim to whitespace so the passage starts and ends on whole words.
        if left:
            space = text.find(" ", left)
            left = space + 1 if 0 <= space < start else left
        if right < len(text):
            space = text.rfind(" ", end, right)
            right = space if space > end else right
        passage = text[left:right].strip()
        if passage:
            retval.append((phrase, passage))
            last_start = start
        if len(retval) >= limit:
            break
    return retval


def normalise_url(url: str) -> str:
    """The dedupe id for a result. See the module docstring for what is and is
    not stripped, and why the conservative choice is the safe one."""
    parts = urlsplit(url.strip())
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if k.lower() not in _TRACKING_PARAMS]
    # Trailing slashes are dropped, the bare root included: `https://host/` and
    # `https://host` are one page, and urlsplit gives them different paths ("/"
    # and ""), so leaving the root alone would make them two ids.
    path = parts.path.rstrip("/")
    retval = urlunsplit(
        (parts.scheme.lower(), parts.netloc.lower(), path, urlencode(query), "")
    )
    return retval


class WebSearchSource:
    def __init__(
        self,
        api_key: str,
        queries: list[str],
        backend: str = "brave",
        firecrawl_api_key: str = "",
        count: int = 10,
        freshness: str = "",
        fetch_page: bool = False,
        page_chars: int = _DEFAULT_PAGE_CHARS,
        label: str = _DEFAULT_LABEL,
        country: str = "",
        delay_seconds: float = 1.1,
        timeout: int = 30,
        page_timeout: int = 20,
        user_agent: str = _DEFAULT_USER_AGENT,
        self_identification: list[str] | None = None,
        passage_chars: int = _DEFAULT_PASSAGE_CHARS,
        max_passages_per_page: int = 5,
        same_comment_chars: int = _DEFAULT_SAME_COMMENT_CHARS,
        dedupe: bool = True,
    ):
        # Read by the runner through getattr, like the ics source's: False makes
        # it skip the SeenStore for this source's signals. The id is the page's
        # URL, which is right when a page is one item (a post, a listing) and
        # wrong when the page is a calendar: the URL stays the same while the
        # events on it change, so a calendar seen once is never read again.
        self.dedupe = dedupe
        self.api_key = api_key
        self.queries = queries
        self.backend = backend
        self.firecrawl_api_key = firecrawl_api_key
        self.count = count
        self.freshness = freshness
        self.fetch_page = fetch_page
        self.page_chars = page_chars
        self.label = label
        self.country = country
        self.delay_seconds = delay_seconds
        self.timeout = timeout
        self.page_timeout = page_timeout
        self.user_agent = user_agent
        self.self_identification = list(self_identification or [])
        self.passage_chars = passage_chars
        self.max_passages_per_page = max_passages_per_page
        self.same_comment_chars = same_comment_chars
        self.query_errors: list[tuple[str, str]] = []
        # Page-level accounting for the comment-level mode, so that "no leads"
        # and "every page refused us" are distinguishable (issues #135, #31).
        self.page_errors: list[tuple[str, str]] = []
        self.pages_fetched = 0
        self.passages_found = 0
        # Sticky for the run: once Firecrawl says the credits are gone, asking
        # it again on every remaining query only wastes the run's time.
        self._firecrawl_exhausted = False

    def _search(self, query: str) -> list[dict]:
        """The configured backend's results, falling back to Brave on a 402."""
        if self.backend != "firecrawl" or self._firecrawl_exhausted:
            return self._search_brave(query)

        results, exhausted = self._search_firecrawl(query)
        if not exhausted:
            return results

        self._firecrawl_exhausted = True
        print(
            "websearch source: firecrawl credits exhausted; the rest of this run "
            f"{'uses brave' if self.api_key else 'has no backend left'}",
            file=sys.stderr,
        )
        return self._search_brave(query)

    def _search_firecrawl(self, query: str) -> tuple[list[dict], bool]:
        """(results, credits_exhausted).

        The flag is separate from an empty list because the two mean opposite
        things: no results for this query, versus no results for any query from
        here on. Only the second is worth switching engines over.
        """
        body = {"query": query, "limit": self.count, "sources": ["web"]}
        headers = {"Authorization": f"Bearer {self.firecrawl_api_key}"}
        try:
            resp = requests.post(
                _FIRECRAWL_ENDPOINT, json=body, headers=headers, timeout=self.timeout
            )
        except requests.RequestException as exc:
            self.query_errors.append((query, f"firecrawl {type(exc).__name__}: {exc}"))
            return ([], False)
        if resp.status_code == 402:
            return ([], True)
        if not resp.ok:
            self.query_errors.append((query, f"firecrawl {resp.status_code} {resp.reason}"))
            return ([], False)
        try:
            payload = resp.json()
        except ValueError as exc:
            self.query_errors.append((query, f"firecrawl reply was not JSON: {exc}"))
            return ([], False)
        if not payload.get("success", True):
            self.query_errors.append((query, f"firecrawl: {payload.get('error')}"))
            return ([], False)
        data = payload.get("data") or {}
        rows = data.get("web") if isinstance(data, dict) else data
        if not isinstance(rows, list):
            self.query_errors.append((query, "firecrawl data.web was not a list"))
            return ([], False)
        # Normalised to the shape `_to_signal` already reads, so one code path
        # builds the Signal whichever engine answered. Firecrawl reports no age
        # for a result; the keys stay absent rather than being faked.
        results = [
            {
                "url": row.get("url", ""),
                "title": row.get("title", ""),
                "description": row.get("description", ""),
                "backend": "firecrawl",
            }
            for row in rows
            if isinstance(row, dict)
        ]
        return (results, False)

    def _search_brave(self, query: str) -> list[dict]:
        # Reachable with no key only after a Firecrawl 402, since `build()`
        # requires the key when Brave is the configured backend. Checked here
        # rather than at the fallback because it has to hold for *every*
        # remaining query, not just the one that hit the 402: sending them with
        # an empty token would spend the rest of the run collecting 401s.
        if not self.api_key:
            self.query_errors.append(
                (query, "402 firecrawl credits exhausted, and no Brave key to fall back to")
            )
            return []

        params: dict[str, object] = {"q": query, "count": self.count}
        if self.freshness:
            params["freshness"] = self.freshness
        if self.country:
            params["country"] = self.country
        headers = {
            "Accept": "application/json",
            "X-Subscription-Token": self.api_key,
        }
        try:
            resp = requests.get(
                _BRAVE_ENDPOINT, params=params, headers=headers, timeout=self.timeout
            )
        except requests.RequestException as exc:
            self.query_errors.append((query, f"{type(exc).__name__}: {exc}"))
            return []
        if resp.status_code == 429:
            self.query_errors.append((query, "429 rate limited"))
            return []
        if not resp.ok:
            self.query_errors.append((query, f"{resp.status_code} {resp.reason}"))
            return []
        try:
            payload = resp.json()
        except ValueError as exc:
            self.query_errors.append((query, f"reply was not JSON: {exc}"))
            return []
        results = ((payload.get("web") or {}).get("results")) or []
        if not isinstance(results, list):
            self.query_errors.append((query, "web.results was not a list"))
            return []
        for result in results:
            if isinstance(result, dict):
                result["backend"] = "brave"
        return results

    def _page_text(self, url: str) -> tuple[str, str]:
        """(text, error). A failed page fetch is not a failed query — the result
        is still real — so this reports rather than raises."""
        headers = {"User-Agent": self.user_agent or _DEFAULT_USER_AGENT}
        try:
            resp = requests.get(url, headers=headers, timeout=self.page_timeout)
        except requests.RequestException as exc:
            return ("", f"{type(exc).__name__}: {exc}")
        if not resp.ok:
            return ("", f"{resp.status_code} {resp.reason}")
        content_type = resp.headers.get("Content-Type", "")
        if "html" not in content_type.lower() and content_type:
            return ("", f"not HTML (Content-Type: {content_type})")
        text = _visible_text(resp.text)
        if not text:
            return ("", "no visible text (page is probably rendered by JavaScript)")
        return (text[: self.page_chars], "")

    def fetch(self) -> list[Signal]:
        self.query_errors = []
        self.page_errors = []
        self.pages_fetched = 0
        self.passages_found = 0
        self._firecrawl_exhausted = False
        signals: list[Signal] = []
        seen_ids: set[str] = set()
        pages_attempted = 0

        for index, query in enumerate(self.queries):
            if index and self.delay_seconds:
                time.sleep(self.delay_seconds)
            for result in self._search(query):
                url = str(result.get("url") or "").strip()
                if not url:
                    continue
                signal_id = normalise_url(url)
                # Overlapping queries returning the same page is expected, and
                # the point of normalising: one event, one signal.
                if signal_id in seen_ids:
                    continue
                seen_ids.add(signal_id)
                if self.self_identification:
                    pages_attempted += 1
                    signals.extend(
                        self._to_passage_signals(result, url, signal_id, query)
                    )
                else:
                    signals.append(self._to_signal(result, url, signal_id, query))

        # Said on every run of this mode, because "nothing matched" and "nothing
        # could be read" look identical in a signal count of zero, and the
        # retired scraper's whole failure mode was the second wearing the
        # first's clothes.
        if self.self_identification and pages_attempted:
            print(
                f"websearch source: {self.pages_fetched}/{pages_attempted} page(s) read, "
                f"{self.passages_found} self-identifying passage(s) found",
                file=sys.stderr,
            )
            if self.page_errors:
                print(
                    f"websearch source: {len(self.page_errors)} page(s) could not be read "
                    f"and their passages are missing from this run — "
                    f"{'; '.join(f'{u}: {why}' for u, why in self.page_errors)}",
                    file=sys.stderr,
                )
            # Every page refusing us is a broken funnel, not a quiet day.
            if self.pages_fetched == 0:
                detail = "; ".join(f"{u}: {why}" for u, why in self.page_errors[:3])
                raise RuntimeError(
                    f"websearch source: all {pages_attempted} page(s) failed to read — "
                    f"{detail}"
                )

        if self.queries and len(self.query_errors) == len(self.queries):
            detail = "; ".join(f"{q}: {why}" for q, why in self.query_errors[:3])
            raise RuntimeError(
                f"websearch source: all {len(self.queries)} query(ies) failed — {detail}"
            )
        if self.query_errors:
            print(
                f"websearch source: {len(self.query_errors)} of {len(self.queries)} "
                f"query(ies) failed — {'; '.join(q for q, _ in self.query_errors)}",
                file=sys.stderr,
            )

        retval = signals
        return retval

    def _to_passage_signals(
        self, result: dict, url: str, page_id: str, query: str
    ) -> list[Signal]:
        """One Signal per self-identifying passage on this page (issue #138).

        A page that cannot be fetched yields nothing and is recorded in
        `page_errors`: in this mode the page is not the lead, so there is no
        half-signal worth emitting from a title and a snippet.
        """
        page_text, page_error = self._page_text(url)
        if not page_text:
            self.page_errors.append((url, page_error))
            return []
        self.pages_fetched += 1

        title = str(result.get("title") or "").strip()
        found = _passages(
            page_text,
            self.self_identification,
            self.passage_chars,
            self.max_passages_per_page,
            self.same_comment_chars,
        )
        signals: list[Signal] = []
        for phrase, passage in found:
            digest = hashlib.sha1(passage.encode("utf-8")).hexdigest()[:12]
            signals.append(
                Signal(
                    # The passage is the lead, so the passage is the text. The
                    # page is context and stays in meta; see the docstring.
                    id=f"{page_id}#p={digest}",
                    text=passage,
                    url=url,
                    source=self.label,
                    meta={
                        "parent_title": title,
                        "parent_url": url,
                        "phrase": phrase,
                        "query": query,
                        "backend": str(result.get("backend") or ""),
                        "page_fetched": True,
                        "page_error": "",
                    },
                )
            )
        self.passages_found += len(signals)
        return signals

    def _to_signal(self, result: dict, url: str, signal_id: str, query: str) -> Signal:
        title = str(result.get("title") or "").strip()
        snippet = str(result.get("description") or "").strip()
        meta = {
            "title": title,
            "snippet": snippet,
            "query": query,
            "backend": str(result.get("backend") or ""),
            "age": str(result.get("age") or ""),
            "page_age": str(result.get("page_age") or ""),
            "page_fetched": False,
            "page_error": "",
        }
        text = f"{title}. {snippet}".strip()
        if self.fetch_page:
            page_text, page_error = self._page_text(url)
            if page_text:
                meta["page_fetched"] = True
                text = f"{text}\n\n{page_text}".strip()
            else:
                meta["page_error"] = page_error
        retval = Signal(id=signal_id, text=text, url=url, source=self.label, meta=meta)
        return retval


@register_source("websearch")
def build(cfg: dict) -> Source:
    backend = str(cfg.get("backend", "brave") or "brave").strip().lower()
    if backend not in _BACKENDS:
        raise RuntimeError(
            f"websearch source: 'backend' must be one of {', '.join(_BACKENDS)}, "
            f"not {backend!r}"
        )

    api_key_env = cfg.get("api_key_env", "BRAVE_API_KEY")
    api_key = os.environ.get(api_key_env) or ""
    firecrawl_api_key_env = cfg.get("firecrawl_api_key_env", "FIRECRAWL_API_KEY")
    firecrawl_api_key = ""

    if backend == "firecrawl":
        firecrawl_api_key = os.environ.get(firecrawl_api_key_env) or ""
        if not firecrawl_api_key:
            raise RuntimeError(
                f"websearch source needs the Firecrawl API key in "
                f"${firecrawl_api_key_env} — it is a secret, so it is never "
                "accepted from config"
            )
        # The Brave key stays optional here: it is only the 402 fallback, and
        # refusing to start without it would make the backend that needs no
        # fallback impossible to configure.
    elif not api_key:
        raise RuntimeError(
            f"websearch source needs the Brave Search API key in ${api_key_env} — "
            "it is a secret, so it is never accepted from config"
        )

    if backend == "firecrawl":
        brave_only = [k for k in ("freshness", "country") if cfg.get(k)]
        if brave_only:
            raise RuntimeError(
                "websearch source: "
                f"{', '.join(brave_only)} {'is' if len(brave_only) == 1 else 'are'} "
                "Brave-only and would be silently ignored by the firecrawl "
                "backend — drop it, or use backend 'brave'"
            )

    queries = cfg.get("queries")
    if not isinstance(queries, list) or not queries:
        raise RuntimeError("websearch source needs a non-empty 'queries' list")
    bad = [q for q in queries if not isinstance(q, str) or not q.strip()]
    if bad:
        raise RuntimeError("websearch source: every entry in 'queries' must be a non-empty string")

    self_identification = cfg.get("self_identification") or []
    if self_identification:
        if not isinstance(self_identification, list) or any(
            not isinstance(p, str) or not p.strip() for p in self_identification
        ):
            raise RuntimeError(
                "websearch source: 'self_identification' must be a list of non-empty strings"
            )
        if not cfg.get("fetch_page"):
            raise RuntimeError(
                "websearch source: 'self_identification' needs 'fetch_page': true. A phrase "
                "found in a search snippet is not a comment — snippets run about 150 "
                "characters, too short to carry a job, a workaround or a budget."
            )
        self_identification = [p.strip() for p in self_identification]

    dedupe = cfg.get("dedupe", True)
    if not isinstance(dedupe, bool):
        raise RuntimeError("websearch source: 'dedupe' must be true or false")

    retval = WebSearchSource(
        api_key=api_key,
        queries=[q.strip() for q in queries],
        backend=backend,
        firecrawl_api_key=firecrawl_api_key,
        count=int(cfg.get("count", 10)),
        freshness=str(cfg.get("freshness", "") or ""),
        fetch_page=bool(cfg.get("fetch_page", False)),
        page_chars=int(cfg.get("page_chars", _DEFAULT_PAGE_CHARS)),
        label=cfg.get("label", _DEFAULT_LABEL),
        country=str(cfg.get("country", "") or ""),
        delay_seconds=float(cfg.get("delay_seconds", 1.1)),
        timeout=int(cfg.get("timeout", 30)),
        page_timeout=int(cfg.get("page_timeout", 20)),
        user_agent=str(cfg.get("user_agent") or _DEFAULT_USER_AGENT),
        self_identification=self_identification,
        passage_chars=int(cfg.get("passage_chars", _DEFAULT_PASSAGE_CHARS)),
        max_passages_per_page=int(cfg.get("max_passages_per_page", 5)),
        same_comment_chars=int(
            cfg.get("same_comment_chars", _DEFAULT_SAME_COMMENT_CHARS)
        ),
        dedupe=dedupe,
    )
    return retval
