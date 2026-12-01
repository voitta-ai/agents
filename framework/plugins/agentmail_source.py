"""AgentMail source — email-inbox Source implementation (issue #12).

Turns messages in an AgentMail inbox into Signals. Email is how several signal
types arrive with no usable API behind them: job-board notifications, community
digests, calendar invitations. Forward them to an inbox and this becomes the
ingestion path.

Credentials come from the environment, never config. The API key's env var is
named by `api_key_env` (default `AGENTMAIL_API_KEY`), matching the way the Slack
destination names its `webhook_env`, so an operator can run two agents against
different credentials without editing plugin code.

## Bodies are not in the list response

Measured against a live inbox, and the reason this plugin is not a thin wrapper:

  - `GET /v0/inboxes/{inbox}/messages` returns `{count, limit, next_page_token,
    messages}`, and each message carries `message_id`, `subject`, `from`, `to`,
    `preview`, `timestamp`, `thread_id`, `labels` — but **no body and no URL**.
    `preview` is capped at 200 characters.
  - `GET /v0/inboxes/{inbox}/messages/{message_id}` additionally returns `text`,
    `html` and `extracted_text`. On a sample message that was 1553 characters of
    text versus a 200-character preview.

Scoring a truncated preview silently changes results — a keyword in paragraph
three simply is not there to match. So `fetch_body` (default on) hydrates each
message that passes the filters with a second request. Filtering happens
*before* hydration, so a shared inbox costs one request plus one per keeper,
not one per message.

Set `fetch_body: false` for high-volume inboxes where the subject line is
genuinely enough.

AgentMail exposes no permalink field, so `Signal.url` is empty; consumers should
render `meta.subject` and `meta.from` instead of relying on a link.

## Trashed messages are hidden by default

The list endpoint omits anything labelled `trash` unless `include_trash=true` is
passed. That label can be applied by something outside this repo — another
client on the same inbox, a provider-side rule — so an inbox can look empty
while holding everything an agent wants. Measured on a live inbox: the default
listing returned 1 message and `include_trash: true` returned 50, 49 of them
labelled `trash`.

`include_trash` (default `false`) is therefore a config key, not a heuristic.
Nothing here guesses that a quiet inbox means trashed mail; an operator seeing
an unexpectedly empty inbox checks the label and sets the key. Trashed messages
keep their labels in `meta.labels`, so a scorer can still tell them apart.

## Splitting one inbox between two agents

`from_contains` / `subject_contains` include; `from_excludes` /
`subject_excludes` exclude, and excludes win (issue #156). That precedence is
what makes the real case expressible in one config: one agent takes two named
senders, another takes everything else from the same domain.

    "from_contains": ["notifications.example"],
    "from_excludes": ["dm-reply@notifications.example"]

Listing the senders to include instead is a list nobody can keep correct -- it
needs editing whenever the sender adds a notification type, and the failure is
silent, because the mail simply stops matching.

**`limit` counts messages that match, not messages that exist.** The filters
are applied while paging rather than to a window of raw mail taken first.
Taking the newest `limit` messages and filtering afterwards means a burst of
mail this agent excludes can fill the window and push everything it wants out
of view — and because each run starts from the newest page again, the eligible
mail stays invisible for as long as the burst continues rather than arriving
late. That is precisely the shape this split creates: one agent deliberately
excludes most of a high-volume sender.

`max_scan` bounds the work, since "page until you find `limit` matches" has no
natural end on an inbox where nothing matches. Reaching it without filling the
limit prints a loud line rather than returning a quietly short run.

**Two agents on one inbox need different `agent` names.** Dedupe state is keyed
per agent, so sharing a name means each marks the other's mail seen and both
see half their mail, intermittently, depending on which ran last.

**The two configs are coupled, and nothing enforces it.** One agent's includes
and the other's excludes describe the same partition from opposite sides, so a
sender added to one must be added to the other in the same change. Miss it and
that sender's mail appears in both agents' output -- scored twice, delivered
twice, and marked seen by each of them independently. A list of senders that
was never verified complete is the usual way this happens: the split looks
right until the sender adds a notification type nobody listed.

**Exclude the senders that carry credentials, even when something upstream
already drops them.** Sign-in codes, password resets and verification links
have no business reaching a scorer, a model, a digest or a channel, and an
upstream mail filter is editable by someone who will not be thinking about this
agent when they edit it. An exclude here costs one config line and fails safe;
relying on the forwarding rule fails open, silently, at the moment someone
widens it.

## One mail, several signals

A notification mail announces something else -- a forum thread, a digest of
them -- and `"parser": "<name>"` hands each matching mail to a function that
returns the signals it announces, with their own ids and URLs (issue #174, and
`framework/mail_parsers/` for the contract and the list). Filters still run
first, while paging. Mail the parser finds nothing in is counted on stderr, and
`max_signals_per_email` (default 20) bounds what one mail may yield.

## Pagination

The listing is paged: a response carries `next_page_token` when more messages
match, and `page_token` continues from it. `fetch()` follows that until it has
`limit` messages or the pages run out, so `limit` bounds the run rather than the
page. Unknown query parameters are ignored by the API rather than rejected,
which is why the token parameter is spelled exactly `page_token`. A response
that is not an object with a `messages` list raises: a source that cannot read
its own API must not report an empty inbox.

Contract: see docs/PLUGIN-CONTRACT.md.
"""
from __future__ import annotations

import os
import sys
from collections.abc import Callable
from urllib.parse import quote

import requests

from framework.interfaces import Signal, Source
from framework.mail_parsers import load as load_mail_parser
from framework.registry import register_source

_API_BASE = "https://api.agentmail.to/v0"


class AgentMailSource:
    def __init__(
        self,
        inbox: str,
        api_key: str,
        limit: int = 50,
        from_contains: list[str] | None = None,
        subject_contains: list[str] | None = None,
        from_excludes: list[str] | None = None,
        subject_excludes: list[str] | None = None,
        fetch_body: bool = True,
        include_trash: bool = False,
        label: str = "agentmail",
        timeout: int = 30,
        page_size: int = 50,
        max_scan: int = 0,
        parser: Callable[[dict], list[Signal]] | None = None,
        parser_name: str = "",
        max_signals_per_email: int = 20,
    ):
        self.inbox = inbox
        self.limit = limit
        self.include_trash = include_trash
        # An inbox is often shared across agents, so filter to what this one
        # cares about. Empty filters accept everything.
        self.from_contains = [s.lower() for s in (from_contains or [])]
        self.subject_contains = [s.lower() for s in (subject_contains or [])]
        # Excludes exist because the includes cannot say "this domain except
        # these two senders", which is how a shared inbox actually gets split:
        # one agent owns a narrow slice, another owns the rest (issue #156).
        # Writing out the senders to include instead is a list nobody can keep
        # correct -- it needs editing whenever the sender adds a notification
        # type, and the failure is silent, because the mail simply stops
        # matching.
        self.from_excludes = [s.lower() for s in (from_excludes or [])]
        self.subject_excludes = [s.lower() for s in (subject_excludes or [])]
        self.fetch_body = fetch_body
        self.label = label
        self.timeout = timeout
        self.page_size = max(1, page_size)
        # Ten pages' worth by default: enough that an ordinary burst of
        # excluded mail does not hide an eligible message, bounded so that an
        # inbox where nothing matches cannot page forever.
        self.max_scan = max_scan if max_scan > 0 else max(self.limit * 10, 200)
        self._api_key = api_key
        self.parser = parser
        self.parser_name = parser_name
        self.max_signals_per_email = max_signals_per_email

    @property
    def _headers(self) -> dict[str, str]:
        retval = {"Authorization": f"Bearer {self._api_key}"}
        return retval

    def _matches(self, sender: str, subject: str) -> bool:
        """Whether this message is for this agent. Excludes win over includes.

        Exclude-last is the only precedence that makes the live case
        expressible in one config -- everything from a domain except two of its
        senders -- and so it is the only one worth having.
        """
        sender_l, subject_l = sender.lower(), subject.lower()
        if self.from_contains and not any(f in sender_l for f in self.from_contains):
            return False
        if self.subject_contains and not any(s in subject_l for s in self.subject_contains):
            return False
        if any(f in sender_l for f in self.from_excludes):
            return False
        if any(s in subject_l for s in self.subject_excludes):
            return False
        return True

    def _list_messages(self) -> list[dict]:
        """Up to `limit` messages that match the filters, paging until found.

        Filtering happens HERE, inside the paging loop, and not in `fetch()`
        afterwards. See the module docstring: filtering a window of raw mail
        taken from the newest page lets excluded mail crowd out everything this
        agent wants, permanently rather than temporarily.
        """
        messages: list[dict] = []
        scanned = 0
        page_token = ""
        while len(messages) < self.limit and scanned < self.max_scan:
            params: dict[str, str] = {
                "limit": str(min(self.page_size, self.max_scan - scanned))
            }
            if self.include_trash:
                params["include_trash"] = "true"
            if page_token:
                params["page_token"] = page_token
            resp = requests.get(
                f"{_API_BASE}/inboxes/{self.inbox}/messages",
                headers=self._headers,
                params=params,
                timeout=self.timeout,
            )
            resp.raise_for_status()
            payload = resp.json()
            # Fail loud on a shape this code cannot read: a silently empty run
            # is the failure mode this repo keeps paying for, and an API that
            # changed shape is exactly when a source stops seeing anything.
            if not isinstance(payload, dict) or not isinstance(payload.get("messages"), list):
                raise RuntimeError(
                    f"agentmail source: unexpected response from the messages endpoint for "
                    f"{self.inbox}: expected an object with a 'messages' list, got "
                    f"{type(payload).__name__} with keys "
                    f"{sorted(payload) if isinstance(payload, dict) else 'n/a'}"
                )
            page = payload["messages"]
            scanned += len(page)
            for message in page:
                if not isinstance(message, dict):
                    continue
                sender = str(message.get("from") or "")
                subject = str(message.get("subject") or "")
                if not self._matches(sender, subject):
                    continue
                messages.append(message)
                if len(messages) >= self.limit:
                    break
            page_token = payload.get("next_page_token") or ""
            if not page_token or not page:
                break

        # Loud, because the alternative is a short run that looks like a quiet
        # inbox -- the failure this source keeps being hardened against.
        if len(messages) < self.limit and scanned >= self.max_scan and page_token:
            print(
                f"agentmail source: stopped after scanning {scanned} message(s) in "
                f"{self.inbox} with {len(messages)} match(es), and more remain. Mail this "
                f"agent wants may be older than that window: raise 'max_scan', or narrow "
                f"the filters.",
                file=sys.stderr,
            )
        retval = messages[: self.limit]
        return retval

    def _message(self, message_id: str) -> dict:
        """One full message. Message ids contain '<', '>' and '@', so they must
        be percent-encoded into the path."""
        resp = requests.get(
            f"{_API_BASE}/inboxes/{self.inbox}/messages/{quote(message_id, safe='')}",
            headers=self._headers,
            timeout=self.timeout,
        )
        resp.raise_for_status()
        retval = resp.json()
        if not isinstance(retval, dict):
            raise RuntimeError("agentmail source: a message response was not an object")
        return retval

    def _body_for(self, message_id: str) -> str:
        """Full text for one message."""
        msg = self._message(message_id)
        retval = msg.get("extracted_text") or msg.get("text") or msg.get("preview") or ""
        return retval

    def _parsed(self) -> list[Signal]:
        """Signals from each matching mail, through the configured parser (issue #174).

        Every matching mail is fetched in full on every run, because the parser
        needs the body to know what the mail announces; dedupe then happens on
        the signals' own ids, in the runner. `limit` therefore bounds the mails
        read per run, and `max_signals_per_email` bounds what one mail may
        yield, since each new signal costs a scoring call. A mail hitting that
        cap is more likely misparsed than rich, so it says so.
        """
        signals: list[Signal] = []
        silent = 0
        for msg in self._list_messages():
            message_id = msg.get("message_id") or msg.get("id")
            if not message_id:
                continue
            found = self.parser(self._message(str(message_id)))
            if not found:
                silent += 1
            if len(found) > self.max_signals_per_email:
                print(
                    f"agentmail source: parser {self.parser_name!r} found {len(found)} signals in one mail; "
                    f"keeping the first {self.max_signals_per_email} (max_signals_per_email). "
                    "A count this high usually means the format was misread.",
                    file=sys.stderr,
                )
                found = found[: self.max_signals_per_email]
            signals.extend(found)
        if silent:
            print(
                f"agentmail source: parser {self.parser_name!r} found nothing in {silent} matching mail(s)",
                file=sys.stderr,
            )
        retval = signals
        return retval

    def fetch(self) -> list[Signal]:
        if self.parser is not None:
            return self._parsed()
        signals: list[Signal] = []
        for msg in self._list_messages():
            message_id = msg.get("message_id") or msg.get("id")
            if not message_id:
                continue
            subject = msg.get("subject", "") or ""
            sender = msg.get("from", "") or ""
            # No _matches() here: _list_messages has already applied it, while
            # paging, so that excluded mail cannot consume the window.
            body = msg.get("preview", "") or ""
            if self.fetch_body:
                body = self._body_for(str(message_id)) or body

            signals.append(
                Signal(
                    id=str(message_id),
                    text=f"{subject}\n\n{body}".strip(),
                    url="",  # AgentMail exposes no permalink
                    source=self.label,
                    meta={
                        "from": sender,
                        "to": msg.get("to", ""),
                        "subject": subject,
                        "timestamp": msg.get("timestamp", ""),
                        "thread_id": msg.get("thread_id", ""),
                        "labels": msg.get("labels", []),
                    },
                )
            )
        retval = signals
        return retval


def _filter_list(cfg: dict, key: str) -> list[str]:
    """One filter list from config, validated.

    Unchecked, two ordinary-looking configurations silently drop mail. A bare
    string is iterable, so `"someone@example.test"` becomes a list of single
    characters and the entry `"@"` then excludes every sender with an address.
    A blank entry is worse: the empty string is a substring of everything, so
    one stray `""` matches every message. Both start cleanly and present as a
    quiet inbox, which is the failure mode this plugin is repeatedly hardened
    against, so both are refused by name instead.
    """
    value = cfg.get(key)
    if value is None:
        return []
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item.strip() for item in value
    ):
        raise RuntimeError(
            f"agentmail source: '{key}' must be a list of non-empty strings. A bare "
            "string would be matched character by character, and a blank entry matches "
            "every message."
        )
    retval = [item.strip() for item in value]
    return retval


@register_source("agentmail")
def build(cfg: dict) -> Source:
    inbox = cfg.get("inbox") or os.environ.get("AGENTMAIL_EMAIL")
    if not inbox:
        raise RuntimeError("agentmail source needs 'inbox' in config or AGENTMAIL_EMAIL in env")

    key_env = cfg.get("api_key_env", "AGENTMAIL_API_KEY")
    api_key = os.environ.get(key_env)
    if not api_key:
        raise RuntimeError(f"agentmail source needs the API key in ${key_env}")

    parser_name = cfg.get("parser", "")
    if not isinstance(parser_name, str):
        raise RuntimeError("agentmail source: 'parser' is the name of a mail parser")
    max_signals = int(cfg.get("max_signals_per_email", 20))
    if max_signals < 1:
        raise RuntimeError("agentmail source: 'max_signals_per_email' is at least 1")
    if parser_name and not cfg.get("fetch_body", True):
        raise RuntimeError("agentmail source: a 'parser' reads the mail body, so 'fetch_body' cannot be false")

    retval = AgentMailSource(
        inbox=inbox,
        api_key=api_key,
        limit=int(cfg.get("limit", 50)),
        from_contains=_filter_list(cfg, "from_contains"),
        subject_contains=_filter_list(cfg, "subject_contains"),
        from_excludes=_filter_list(cfg, "from_excludes"),
        subject_excludes=_filter_list(cfg, "subject_excludes"),
        fetch_body=bool(cfg.get("fetch_body", True)),
        include_trash=bool(cfg.get("include_trash", False)),
        label=cfg.get("label", "agentmail"),
        timeout=int(cfg.get("timeout", 30)),
        page_size=int(cfg.get("page_size", 50)),
        max_scan=int(cfg.get("max_scan", 0)),
        parser=load_mail_parser(parser_name) if parser_name else None,
        parser_name=parser_name,
        max_signals_per_email=max_signals,
    )
    return retval
