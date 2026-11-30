"""Reddit source — the v1 reference Source implementation (issue #2).

Ported from hq/leads/signals/reddit_monitor.py. Two transports, chosen by
`auth`:

  - `auth` absent or `"none"` — the public RSS feeds, no credential. Each
    configured subreddit contributes its newest posts, optionally narrowed by
    per-subreddit search terms. This was the whole of v1.
  - `auth: "oauth"` — the authenticated JSON API, app-only. Needs a Reddit app's
    client id and secret, named by `client_id_env` / `client_secret_env` and
    read from the environment. No password, no user context, no PRAW.

Two things carried over from the reference because both were learned the hard
way:

  - **Reddit 403s browser-spoofing User-Agents.** Their API policy wants a
    descriptive bot UA, so send one. A Chrome-lookalike UA gets blocked.
  - **Search RSS feeds have been 403ing since roughly March 2026.** A subreddit
    with no `searches` (plain `/new.rss`) is the reliable configuration.

Measured while porting, and worse than the reference implies: **`/new.rss`
itself now rate-limits hard**, returning 429 after only a couple of requests
from one IP. Two consequences shape this implementation:

  - Retry with backoff, honouring `Retry-After` when Reddit sends it.
  - A feed that still fails is recorded in `feed_errors` and the run continues,
    but the failure is *not* swallowed. The reference wrapped everything in
    `except Exception: return []`, so a fully rate-limited run looked exactly
    like a quiet day on Reddit. If every feed fails, `fetch()` raises rather
    than reporting a cheerful zero.

The rate limiting did prove permanent. From 2026-11-17 every `/new.rss` request
from one particular address returned 404 or 429, the two codes shuffling across
subreddits that were demonstrably live — so the status code described the
caller, not the subreddit — and the leads agent failed 77 consecutive runs
without fetching anything. That is what `auth: "oauth"` is for.

It also fixes the rules fetch. `about/rules.json` has 403ed unauthenticated
since about 2026-10 (issue #105), which made every draft treat self-promotion as
forbidden; `oauth.reddit.com/r/<sub>/about/rules` serves the same payload to a
credentialed caller.

Missing credentials under `auth: "oauth"` raise at build time rather than
falling back to RSS. A silent fallback would turn a credential problem into
exactly the 404/429 run this transport exists to escape.

Scoring deliberately does **not** live here, unlike the reference script, which
scored inline. Under the plugin contract a Source only produces Signals; the
Scorer decides what they are worth.

Contract: see docs/PLUGIN-CONTRACT.md.
"""
from __future__ import annotations

import html
import os
import re
import sys
import time
from datetime import datetime, timezone
from urllib.parse import quote

import feedparser
import requests

from framework.interfaces import Signal, Source
from framework.registry import register_source

_DEFAULT_USER_AGENT = "voitta-agents:reddit-source/1.0 (+https://github.com/voitta-ai/agents)"
_SUBREDDIT_RE = re.compile(r"/r/(\w+)/")

# Reddit wraps post bodies in its own markers and appends a fixed footer that
# carries no signal: "submitted by /u/x [link] [comments]".
_SC_MARKERS = re.compile(r"<!--\s*SC_O(FF|N)\s*-->")
_RSS_FOOTER = re.compile(
    r"\s*submitted by\s*/?u?/?\S*\s*(\[link\])?\s*(\[comments\])?\s*$",
    re.IGNORECASE | re.DOTALL,
)
_BLOCK_END = re.compile(r"</(p|div|li|h[1-6]|blockquote)>|<br\s*/?>", re.IGNORECASE)
_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"[ \t]+")
_BLANKS = re.compile(r"\n{3,}")


def _clean_html(raw: str) -> str:
    """Reddit's RSS `summary` is HTML, not text.

    Left alone it reaches Slack as literal `<div class="md">`, `<br />` and
    `&#32;`, and the scorer matches against markup instead of prose. Both are
    fixed here rather than at the destination: markup is an artefact of this
    source's transport, and every consumer downstream wants it gone.

    Deliberately not a Markdown converter — the text is scored, and bold markers
    would just be more noise to match against. Block-level tags become newlines
    so paragraphs survive; everything else is dropped.
    """
    if not raw:
        return ""
    text = _SC_MARKERS.sub("", raw)
    text = _BLOCK_END.sub("\n", text)
    text = _TAG.sub("", text)
    text = html.unescape(text)
    # &#32; unescapes to a space, so collapse only after unescaping.
    text = _WS.sub(" ", text)
    text = "\n".join(line.strip() for line in text.splitlines())
    text = _RSS_FOOTER.sub("", text)
    retval = _BLANKS.sub("\n\n", text).strip()
    return retval


def _new_url(subreddit: str) -> str:
    retval = f"https://www.reddit.com/r/{subreddit}/new.rss"
    return retval


def _iso(created_utc: object) -> str:
    """Reddit's epoch `created_utc` as the ISO string the RSS path already yields.

    The two transports feed the same Signal, so a consumer must not be able to
    tell which one produced it.
    """
    try:
        stamp = float(created_utc)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return ""
    retval = datetime.fromtimestamp(stamp, tz=timezone.utc).isoformat()
    return retval


def _search_url(subreddit: str, search: str) -> str:
    retval = (
        f"https://old.reddit.com/r/{subreddit}/search.rss"
        f"?q={quote(search)}&restrict_sr=1&sort=new"
    )
    return retval


def _extract_subreddit(url: str) -> str:
    match = _SUBREDDIT_RE.search(url or "")
    retval = match.group(1) if match else ""
    return retval


class RedditSource:
    def __init__(
        self,
        subreddits: dict[str, dict],
        user_agent: str = _DEFAULT_USER_AGENT,
        delay_seconds: float = 2.0,
        timeout: int = 15,
        limit_per_feed: int = 25,
        max_retries: int = 2,
        include_rules: bool = False,
        auth: str = "none",
        client_id: str = "",
        client_secret: str = "",
    ):
        self.subreddits = subreddits
        self.user_agent = user_agent
        self.delay_seconds = delay_seconds
        self.timeout = timeout
        self.limit_per_feed = limit_per_feed
        self.max_retries = max_retries
        self.include_rules = include_rules
        self.auth = auth
        self.client_id = client_id
        self.client_secret = client_secret
        # Fetched on first use and reused for the rest of the run. Reddit's
        # app-only tokens last about a day; a run lasts seconds.
        self._token = ""
        self.feed_errors: list[tuple[str, str]] = []
        # One (subreddit, url, posts) row per feed that answered, so a run can
        # say how much of its configured supply it actually got.
        self.feed_counts: list[tuple[str, str, int]] = []
        # Rules that could not be read. Separate from feed_errors because they
        # degrade a lead rather than losing one, and must not count toward the
        # all-feeds-failed check that turns a dead run into a raise.
        self.rule_errors: list[tuple[str, str]] = []

    def _access_token(self) -> str:
        """An app-only bearer token, fetched once per run and cached.

        `client_credentials` is the grant for a confidential client, which is
        what Reddit calls a "script" app, and it yields app-only access with no
        user context — all a public listing needs. Deliberately not the
        `password` grant: that would put an account password in the agent's
        environment to read posts that need no account at all.
        """
        if self._token:
            return self._token
        resp = requests.post(
            _OAUTH_TOKEN_URL,
            auth=(self.client_id, self.client_secret),
            data={"grant_type": "client_credentials"},
            headers={"User-Agent": self.user_agent},
            timeout=self.timeout,
        )
        if not resp.ok:
            raise RuntimeError(
                f"reddit source: token request returned {resp.status_code} {resp.reason}. "
                "Check the client id and secret, and that the app's type is 'script'."
            )
        try:
            payload = resp.json()
        except ValueError as exc:
            raise RuntimeError(f"reddit source: token reply was not JSON: {exc}") from exc
        token = str((payload or {}).get("access_token") or "")
        if not token:
            raise RuntimeError("reddit source: token reply carried no access_token")
        self._token = token
        return token

    def _headers(self) -> dict[str, str]:
        """Request headers for whichever transport is configured.

        Reddit 403s browser-spoofing User-Agents on both transports, so the
        descriptive UA is not optional on either.
        """
        headers = {"User-Agent": self.user_agent}
        if self.auth == "oauth":
            headers["Authorization"] = f"bearer {self._access_token()}"
        retval = headers
        return retval

    def _get(self, url: str, params: dict | None = None) -> requests.Response | None:
        """GET with backoff on 429. Returns None if the feed stays unavailable.

        Shared by both transports so that the retry policy, the error recording
        and the all-failed accounting cannot drift apart between them.
        """
        delay = self.delay_seconds
        for attempt in range(self.max_retries + 1):
            time.sleep(delay)
            resp = requests.get(
                url, headers=self._headers(), params=params, timeout=self.timeout
            )
            if resp.status_code == 429:
                if attempt == self.max_retries:
                    self.feed_errors.append((url, "429 rate limited"))
                    return None
                retry_after = resp.headers.get("Retry-After")
                delay = float(retry_after) if retry_after and retry_after.isdigit() else delay * 4
                continue
            if resp.status_code == 403:
                why = (
                    "403 forbidden (token lacks access, or the subreddit is private)"
                    if self.auth == "oauth"
                    else "403 blocked (search feeds are blocked)"
                )
                self.feed_errors.append((url, why))
                return None
            if not resp.ok:
                self.feed_errors.append((url, f"{resp.status_code} {resp.reason}"))
                return None
            return resp
        return None

    def _fetch_feed(self, url: str) -> list[dict]:
        resp = self._get(url)
        if resp is None:
            return []

        feed = feedparser.parse(resp.content)
        entries = []
        for entry in feed.entries[: self.limit_per_feed]:
            entries.append(
                {
                    "id": entry.get("id", ""),
                    "title": entry.get("title", ""),
                    "content": _clean_html(entry.get("summary", "")),
                    "author": entry.get("author", ""),
                    "url": entry.get("link", ""),
                    "published": entry.get("published", ""),
                }
            )
        return entries

    def _fetch_listing(self, subreddit: str) -> list[dict]:
        """One subreddit's newest posts over the authenticated JSON API.

        Returns the same post dicts as `_fetch_feed`, and records failures the
        same way, so everything downstream is transport-blind.
        """
        url = _OAUTH_NEW_URL.format(sub=subreddit)
        resp = self._get(url, params={"limit": self.limit_per_feed})
        if resp is None:
            return []
        try:
            payload = resp.json()
        except ValueError as exc:
            self.feed_errors.append((url, f"reply was not JSON: {exc}"))
            return []

        # A 2xx carrying something that is not a listing is a failed feed, not
        # an empty one. Without this, `{}` reads as "no new posts" and counts
        # toward a healthy run -- so every feed could answer that way and the
        # all-failed raise would never fire. A JSON array, meanwhile, used to
        # raise AttributeError straight out of fetch(), losing the posts other
        # feeds had already returned.
        data = payload.get("data") if isinstance(payload, dict) else None
        children = data.get("children") if isinstance(data, dict) else None
        if not isinstance(children, list):
            self.feed_errors.append(
                (url, "reply was not a listing (no 'data.children' list)")
            )
            return []

        entries = []
        malformed = 0
        for child in children[: self.limit_per_feed]:
            post = child.get("data") if isinstance(child, dict) else None
            if not isinstance(post, dict):
                # One bad row must not lose the good rows beside it.
                malformed += 1
                continue
            permalink = str(post.get("permalink") or "")
            entries.append(
                {
                    # `name` is the fullname ("t3_1abcde") that Reddit's own
                    # Atom feed puts in <id>, and so is what the dedupe state
                    # has been keyed on all along: 12453 of the 12497 ids in
                    # the deployment's state are exactly that shape. Keying on
                    # anything else here — the permalink, say — would make
                    # every post ever seen look new, and the first
                    # authenticated run would re-send years of leads to every
                    # destination at once.
                    "id": str(post.get("name") or ""),
                    "title": str(post.get("title") or ""),
                    # selftext is Markdown, not HTML, so it needs no _clean_html.
                    "content": str(post.get("selftext") or ""),
                    "author": str(post.get("author") or ""),
                    "url": (
                        f"https://www.reddit.com{permalink}"
                        if permalink
                        else str(post.get("url") or "")
                    ),
                    "published": _iso(post.get("created_utc")),
                }
            )
        if malformed:
            print(
                f"reddit source: r/{subreddit} returned {malformed} unreadable "
                f"entry/entries, which are missing from this run",
                file=sys.stderr,
            )
        retval = entries
        return retval

    def _to_signal(self, post: dict, subreddit: str) -> Signal:
        title = post.get("title", "")
        content = post.get("content", "")
        retval = Signal(
            # Reddit's RSS id is already stable and globally unique; fall back to
            # the permalink so a feed without ids still dedupes sanely.
            id=post.get("id") or post.get("url", ""),
            text=f"{title}\n\n{content}".strip(),
            url=post.get("url", ""),
            source="reddit",
            meta={
                "title": title,
                "author": post.get("author", ""),
                "published": post.get("published", ""),
                "subreddit": _extract_subreddit(post.get("url", "")) or subreddit,
            },
        )
        return retval

    def _rules_for(self, subreddit: str, cfg: dict) -> str:
        """The rules text to attach to this subreddit's signals ("" for none).

        Hand-kept `rules` in the subreddit's config win and are used verbatim,
        with no request: since about 2026-10 Reddit 403s every unauthenticated
        JSON endpoint, rules.json included, while the RSS feeds still work
        (issue #105). Without them, and with `include_rules` on, the rules are
        fetched; a fetch that fails attaches _RULES_UNREADABLE rather than
        nothing, because a draft that sees no rule includes the promotional
        line, and a rule we could not read is not a rule that allows it.
        """
        configured = cfg.get("rules")
        if isinstance(configured, str) and configured.strip():
            return configured.strip()
        if not self.include_rules:
            return ""
        fetched = self._fetch_rules(subreddit)
        if fetched is None:
            retval = _RULES_UNREADABLE.format(why=self.rule_errors[-1][1])
            return retval
        return fetched

    def _fetch_rules(self, subreddit: str) -> str | None:
        """One subreddit's self-promotion rules, or None if they cannot be read.

        Deliberately NOT a run-failing error, unlike a failed feed. A feed that
        fails means no leads; rules that fail to load mean a degraded lead
        rather than a missing one. The failure is recorded in `rule_errors`.

        Under `auth: "oauth"` this reads `oauth.reddit.com/r/<sub>/about/rules`,
        which is the whole reason the 403 on the unauthenticated endpoint stops
        mattering.
        """
        url = (_OAUTH_RULES_URL if self.auth == "oauth" else _RULES_URL).format(sub=subreddit)
        try:
            resp = requests.get(url, headers=self._headers(), timeout=self.timeout)
        except requests.RequestException as exc:
            self.rule_errors.append((subreddit, f"{type(exc).__name__}: {exc}"))
            return None
        if not resp.ok:
            self.rule_errors.append((subreddit, f"{resp.status_code} {resp.reason}"))
            return None
        try:
            payload = resp.json()
        except ValueError as exc:
            self.rule_errors.append((subreddit, f"reply was not JSON: {exc}"))
            return None
        retval = _promo_rules(payload)
        return retval

    def fetch(self) -> list[Signal]:
        self.feed_errors = []
        self.feed_counts = []
        self.rule_errors = []
        signals: list[Signal] = []
        seen_ids: set[str] = set()
        attempted = 0

        rules_by_sub: dict[str, str] = {}

        for subreddit, cfg in self.subreddits.items():
            rules_by_sub[subreddit] = self._rules_for(subreddit, cfg or {})
            searches = (cfg or {}).get("searches") or []
            if self.auth == "oauth":
                urls = [_OAUTH_NEW_URL.format(sub=subreddit)]
            else:
                urls = [_search_url(subreddit, s) for s in searches] or [_new_url(subreddit)]
            for url in urls:
                attempted += 1
                # `_fetch_feed` returns [] both for a feed that failed and for
                # one that is genuinely empty, and those are opposite facts.
                # The error list growing across the call is what separates
                # them, so a feed counted here is one that actually answered.
                failures_before = len(self.feed_errors)
                posts = (
                    self._fetch_listing(subreddit)
                    if self.auth == "oauth"
                    else self._fetch_feed(url)
                )
                if len(self.feed_errors) == failures_before:
                    self.feed_counts.append((subreddit, url, len(posts)))
                for post in posts:
                    signal = self._to_signal(post, subreddit)
                    # The same post can surface under several search terms.
                    if not signal.id or signal.id in seen_ids:
                        continue
                    seen_ids.add(signal.id)
                    rules = rules_by_sub.get(subreddit)
                    if rules:
                        signal.meta["subreddit_rules"] = rules
                    signals.append(signal)

        # Neither must a half-failed one. Until this line existed, a feed that
        # 404ed or stayed rate-limited was recorded in `feed_errors` and then
        # never mentioned again unless *every* feed failed, so the usual case
        # -- some feeds through, some not -- was silent. It is not a rare case:
        # across 285 runs of the leads agent the fetched count never once
        # reached the configured 8 x 25, and its three most common values sat
        # one, two and three whole feeds short. Roughly 40% of the configured
        # supply had been going missing since the agent was first deployed,
        # with nothing in any log to say so.
        if attempted:
            got = sum(n for _, _, n in self.feed_counts)
            per_sub: dict[str, int] = {}
            for subreddit, _, n in self.feed_counts:
                per_sub[subreddit] = per_sub.get(subreddit, 0) + n
            detail = " ".join(f"{sub}={n}" for sub, n in per_sub.items())
            print(
                f"reddit source: {len(self.feed_counts)}/{attempted} feed(s) answered "
                f"with {got} post(s) — {detail or 'none'}",
                file=sys.stderr,
            )
        # Unconditional on feed_errors, including the all-failed case below:
        # the raise quotes only the first three, and the reason the other five
        # failed is worth having.
        if self.feed_errors:
            print(
                f"reddit source: {len(self.feed_errors)} of {attempted} feed(s) failed and "
                f"their posts are missing from this run — "
                f"{'; '.join(f'{url}: {why}' for url, why in self.feed_errors)}",
                file=sys.stderr,
            )

        # A totally failed run must not masquerade as a quiet one.
        if attempted and len(self.feed_errors) == attempted:
            detail = "; ".join(f"{url}: {why}" for url, why in self.feed_errors[:3])
            raise RuntimeError(f"reddit source: all {attempted} feed(s) failed — {detail}")
        if self.rule_errors:
            print(
                f"reddit source: rules unreadable for {len(self.rule_errors)} subreddit(s), "
                f"their leads treat self-promotion as forbidden — "
                f"{'; '.join(f'{sub}: {why}' for sub, why in self.rule_errors)}",
                file=sys.stderr,
            )

        retval = signals
        return retval


_RULES_URL = "https://www.reddit.com/r/{sub}/about/rules.json"
_OAUTH_TOKEN_URL = "https://www.reddit.com/api/v1/access_token"
_OAUTH_NEW_URL = "https://oauth.reddit.com/r/{sub}/new"
_OAUTH_RULES_URL = "https://oauth.reddit.com/r/{sub}/about/rules"
_RULES_UNREADABLE = (
    "This subreddit's rules could not be read ({why}). Treat self-promotion as "
    "forbidden here: no line about who we are, no offer."
)
# Rule text that bears on whether we may mention ourselves at all. Matching on
# the rule's own words rather than its number, because numbering differs per
# subreddit and the relevant rule is rarely rule 1.
_PROMO_WORDS = ("promot", "advertis", "solicit", "spam", "self-post", "selfpromo", "referral", "vendor")


def _promo_rules(payload: dict) -> str:
    """The self-promotion rules from an `about/rules` payload, as text.

    The draft that goes under a lead has to obey the community's own rule rather
    than a generalisation about what communities usually allow. Both transports
    return the same payload shape, so this parses either.

    Returns every rule whose title or description mentions promotion; if none
    match, the short titles of all of them, because "this subreddit has rules and
    none of them obviously covers this" is still better than silence for a human
    about to post.
    """
    rules = payload.get("rules") or []
    hits, titles = [], []
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        short = str(rule.get("short_name") or "").strip()
        desc = str(rule.get("description") or "").strip()
        titles.append(short)
        haystack = f"{short} {desc}".lower()
        if any(word in haystack for word in _PROMO_WORDS):
            hits.append(f"{short}: {desc}" if desc else short)
    if hits:
        retval = "\n".join(hits)
        return retval
    retval = ("no rule mentions promotion; all rules: " + "; ".join(t for t in titles if t)) if titles else ""
    return retval


def _normalize_subreddits(declared: object) -> dict[str, dict]:
    """Accept either the plain list form or the mapping form.

        subreddits: [construction, smallbusiness]

        subreddits:
          construction:
            searches: [paperwork, invoicing]
          smallbusiness:
            rules: "No self-promotion: ..."   # hand-kept, attached verbatim

    The list form fetches /new.rss, which is the reliable path now that search
    feeds 403.
    """
    if isinstance(declared, dict):
        retval = {name: (cfg or {}) for name, cfg in declared.items()}
    elif isinstance(declared, list):
        retval = {name: {} for name in declared}
    else:
        retval = {}
    return retval


def _credentials(cfg: dict, subreddits: dict[str, dict]) -> tuple[str, str]:
    """The OAuth client id and secret, from the environment variables cfg names.

    Raises rather than returning blanks: see the note on silent fallback in the
    module docstring. The values themselves never appear in config, in a log or
    in an error message — only the names of the variables that should hold them.
    """
    declared_searches = [name for name, sub in subreddits.items() if (sub or {}).get("searches")]
    if declared_searches:
        raise RuntimeError(
            "reddit source: 'searches' is not supported with auth 'oauth' "
            f"(declared for {', '.join(declared_searches)}). Drop them, or use the RSS transport."
        )
    id_env = str(cfg.get("client_id_env", "REDDIT_CLIENT_ID"))
    secret_env = str(cfg.get("client_secret_env", "REDDIT_CLIENT_SECRET"))
    client_id = os.environ.get(id_env, "").strip()
    client_secret = os.environ.get(secret_env, "").strip()
    missing = [
        name for name, value in ((id_env, client_id), (secret_env, client_secret)) if not value
    ]
    if missing:
        raise RuntimeError(
            f"reddit source: auth 'oauth' needs {' and '.join(missing)} in the environment. "
            "Not falling back to the public RSS feeds: that is the outage this transport "
            "exists to escape, and a quiet fallback would hide a credential problem inside it."
        )
    retval = (client_id, client_secret)
    return retval


@register_source("reddit")
def build(cfg: dict) -> Source:
    subreddits = _normalize_subreddits(cfg.get("subreddits"))
    if not subreddits:
        raise RuntimeError("reddit source needs a non-empty 'subreddits' list or mapping")
    auth = (str(cfg.get("auth") or "none")).strip().lower()
    if auth not in ("none", "oauth"):
        raise RuntimeError(f"reddit source: unknown auth {auth!r} (expected 'none' or 'oauth')")
    client_id, client_secret = _credentials(cfg, subreddits) if auth == "oauth" else ("", "")
    retval = RedditSource(
        subreddits=subreddits,
        user_agent=cfg.get("user_agent", _DEFAULT_USER_AGENT),
        delay_seconds=float(cfg.get("delay_seconds", 2.0)),
        timeout=int(cfg.get("timeout", 15)),
        limit_per_feed=int(cfg.get("limit_per_feed", 25)),
        max_retries=int(cfg.get("max_retries", 2)),
        include_rules=bool(cfg.get("include_rules", False)),
        auth=auth,
        client_id=client_id,
        client_secret=client_secret,
    )
    return retval
