"""Slack destination — the v1 reference Destination implementation (issue #3).

Tiered routing, carried over from hq/leads/signals/config.yaml, expressed as the
`routes` list the scaffolded example config already declared:

    destination:
      type: slack
      routes:
        - min_score: 30
          webhook_env: SLACK_LEADS_WEBHOOK_URL
          channel: "#leads"
        - min_score: 10
          webhook_env: SLACK_FIREHOSE_WEBHOOK_URL
          channel: "#leads-firehose"

A signal is delivered to the **highest** route it qualifies for, and only that
one — a hot lead is not also firehosed, because double-posting the best signals
is how you train yourself to ignore a channel.

One route is a perfectly good configuration: that is the single-channel
behaviour most agents here use.

Credentials come from the environment, never from config: a route names its own
env var via `webhook_env` or `bot_token_env`. That keeps live webhooks and
tokens out of git — the failure this repo already had to clean up twice
(issue #7).

A route posts either through an incoming webhook (`webhook_env`) or through
`chat.postMessage` (`bot_token_env` plus `channel_id`), exactly one of the two
(issue #86). The API form is what makes `username` and `icon_emoji` work at
all: a modern incoming webhook ignores both, so two agents sharing one webhook
arrive under the same name however they are configured. A destination-level
`bot_token_env` is the default for every route, so one token can serve several
routes that each name their own `channel_id`.

Slack incoming webhooks are bound to a channel when they are created, so with
`webhook_env` the `channel` key is a label for humans reading the config, not
routing. With `bot_token_env` the routing is `channel_id`, and `channel` stays
the label.

Two per-route keys shape what a message says (issue #64). Both may also be set
once at the top level of the destination block, where they are the default for
every route that does not set its own; the flat single-route form reads them
from the same place it reads `webhook_env`.

    username      the name this route's messages are posted under, and
    icon_emoji    the icon beside them (`:rocket:`, with the colons) or
    icon_url      an image url instead. Unset means Slack uses the webhook's
                  own identity, exactly as before. Several agents post through
                  one webhook, so without these two digests landing seconds
                  apart read as one message (issue #77).
    footer        a string appended verbatim as the last line of every message
                  this route sends, streamed or batched. It exists for standing
                  lines that must appear on every message, so nothing here
                  wraps, truncates or formats it, and no other key can suppress
                  it. Empty (the default) appends nothing.
    show_reasons  render `ScoredSignal.reasons` as a bulleted block under the
                  score. Default true: both scorers fill `reasons` in (the llm
                  scorer puts its rationale and the answering model there), and
                  a lead posted without them is harder to triage. A signal with
                  no reasons renders exactly as it did before this key existed,
                  and so does any signal under `show_reasons: false`.

Message text is Markdown on the way in and mrkdwn on the way out: it goes
through `framework.slack.post_message`, which converts it and splits a message
over the block limit into several, in order (issue #73). That is why the header
here is written `**[42]**` and not `*[42]*` — the text this module builds is
Markdown like everything else it carries, and the one post site renders it.

Sheets/email destinations are explicitly out of scope for v1.

Contract: see docs/PLUGIN-CONTRACT.md — routing and gating are the
destination's job, not the framework's.
"""
from __future__ import annotations

import re
import sys

from framework.interfaces import Destination, ScoredSignal
from framework.drafter import DraftError, Drafter, build_drafter
from framework.llm import LLMError
from framework.registry import register_destination
from framework.slack import (
    SlackIdentity,
    SlackTransport,
    check_footer,
    identity_from_config,
    post_message,
    transport_from_config,
)


class _Route:
    def __init__(
        self,
        transport: SlackTransport,
        min_score: int,
        channel_label: str = "",
        footer: str = "",
        show_reasons: bool = True,
        identity: SlackIdentity | None = None,
        sources: tuple[str, ...] = (),
        draft: bool = True,
    ):
        self.transport = transport
        self.min_score = min_score
        self.channel_label = channel_label
        self.footer = footer
        self.show_reasons = show_reasons
        self.identity = identity or SlackIdentity()
        # Empty means "any source", which is what every route did before this
        # existed and what every route without the key still does.
        self.sources = sources
        self.draft = draft


    def selects_source(self, scored: ScoredSignal) -> bool:
        """Whether this route's selector covers the signal's source.

        Deliberately independent of `min_score`. Drafting is a property of the
        SOURCE -- whether its terms allow a reply we did not write -- while
        `min_score` is about delivery. Tying the two lets a threshold defeat
        the restriction: a `draft: false` route at 80 and a general route at 60
        would draft that source's signals scoring 70, which is the breach this
        route option exists to prevent.
        """
        if not self.sources:
            return True
        meta = scored.signal.meta if isinstance(scored.signal.meta, dict) else {}
        name = str(meta.get("multi_child") or scored.signal.source or "")
        retval = name in self.sources
        return retval

    def takes(self, scored: ScoredSignal) -> bool:
        """Whether this route accepts the signal, by score and by source.

        The source is the multi source's child name when there is one
        (`meta.multi_child`, set by `multi_source._prefixed` alongside the id
        prefix), and otherwise the signal's own `source`. Matching the child
        name is the point: one agent reading several children needs to treat
        them differently, and the child name is the only stable handle on
        which child a signal came from.
        """
        if scored.score < self.min_score:
            return False
        retval = self.selects_source(scored)
        return retval


# Slack's own escapes, plus the Markdown construction `framework/slack.py`
# turns into a link. `](` is broken rather than dropped so the text a human
# reads still says what the page said.
_LITERAL = ((" & ", " &amp; "), ("<", "&lt;"), (">", "&gt;"), ("](", "] ("))

# Emphasis markers are removed rather than escaped, because mrkdwn has no escape
# for them. Left in, a title can echo one of our own labels in our own italics
# and so appear to be a line this agent wrote.
_MARKUP = str.maketrans("", "", "_*`")

# Slack auto-links a bare URL whatever the surrounding markup, so a url in
# source-provided text would be clickable even with every marker escaped. The
# one link in this message is the one built from `parent_url`.
_URL_RE = re.compile(r"\b[a-zA-Z][a-zA-Z0-9+.-]*://\S+")


def _literal(value: object) -> str:
    """Source-provided text, rendered as text and never as markup (issue #151).

    Whitespace is collapsed, because these values sit on a labelled single line
    and a newline would let one pose as a line of our own. Even flattened, a
    value can still echo a label inline, which is why the emphasis markers go
    too: what a reader sees in italics is then only what this agent wrote.
    """
    text = " ".join(str(value or "").split())
    text = _URL_RE.sub("[link removed]", text)
    text = text.translate(_MARKUP)
    for mark, replacement in _LITERAL:
        text = text.replace(mark, replacement)
    retval = text.strip()
    return retval


class SlackDestination:
    def __init__(
        self,
        routes: list[_Route],
        timeout: int = 30,
        mode: str = "stream",
        drafter: Drafter | None = None,
    ):
        if mode not in ("stream", "batch"):
            raise ValueError(f"slack destination: mode must be 'stream' or 'batch', got {mode!r}")
        # Highest bar first, so the first match wins and a hot signal is not
        # also sent to the firehose.
        self._routes = sorted(routes, key=lambda r: r.min_score, reverse=True)
        self._timeout = timeout
        self._mode = mode
        self._drafter = drafter
        self._buffered: dict[int, list[str]] = {}
        # Every source name seen this run, for the dead-selector report.
        self._seen_sources: set[str] = set()

    def _format(self, route: _Route, scored: ScoredSignal, compact: bool = False) -> str:
        """Render one signal.

        Streaming keeps the full `signal.text` — that is what deployed agents
        already post, and changing it would silently alter their output.
        Batching uses `meta.title` when a source provides one, because ten full
        post bodies in a single Slack message is unreadable. Sources without a
        title fall back to the full text either way.

        The reasons block follows the url, in both modes: it is two short lines
        that say why this signal scored what it did, which is exactly what a
        batched list of ten is otherwise missing. It is separated by a blank
        line and set in italics, because it is the one part of the message the
        agent wrote rather than quoted, and a reader skimming a channel has to
        be able to tell those apart without re-reading.
        """
        sig = scored.signal
        meta = sig.meta if isinstance(sig.meta, dict) else {}
        body = sig.text
        if compact and meta.get("title"):
            body = meta["title"]
        text = f"**[{scored.score}]** {body}"
        parent_url = str(meta.get("parent_url") or "").strip()
        if parent_url:
            # A comment-level lead: the signal's own url IS the parent page, so
            # posting it bare would read as the lead's source. See below.
            text += self._comment_context(meta, parent_url)
        elif sig.url:
            text += f"\n{sig.url}"
        if route.show_reasons and scored.reasons:
            # A blank line and italics, because the two halves of this message
            # have different authors. Everything above is the poster's own
            # words; everything below is ours about them. Run together on
            # consecutive lines they read as one block, and an operator
            # skimming a channel cannot tell which sentences to trust as
            # quotation and which to read as judgement.
            text += "\n\n" + "\n".join(f"• _{reason}_" for reason in scored.reasons)
        if self._drafter is not None and not compact and self._drafts(scored):
            text += "\n\n" + self._draft_block(scored)
        return text

    def _draft_block(self, scored: ScoredSignal) -> str:
        """The drafted sections, or a visible note saying why there are none.

        A failed draft never costs the lead. The signal is the thing worth
        having, and dropping a real lead because a second model call misfired
        would be a bad trade -- but a lead that looked complete while silently
        carrying no draft would be worse than either, so the reason is rendered
        exactly where the draft would have been.
        """
        try:
            drafted = self._drafter.draft(scored)
        except (DraftError, LLMError) as exc:
            retval = f"_draft unavailable — {str(exc)[:200]}_"
            return retval
        parts = []
        for name, value in drafted.items():
            label = name.replace("_", " ")
            parts.append(f"*{label}*\n{value}")
        retval = "\n\n".join(parts)
        return retval

    def _post(self, route: _Route, text: str) -> None:
        post_message(
            route.transport,
            text,
            timeout=self._timeout,
            footer=route.footer,
            identity=route.identity,
        )

    def _observe(self, scored: ScoredSignal) -> None:
        """Record which source a signal came from, whatever happens to it next.

        Per source name rather than per route, and before any score or route
        filtering, because the question at flush time is "did anything from
        this name arrive", not "did this route post something". A per-route
        counter cannot answer it: a selector naming two sources, one of them
        misspelled, is satisfied by a single delivery from the valid one and
        the typo stays invisible while that child's leads go nowhere.
        """
        meta = scored.signal.meta if isinstance(scored.signal.meta, dict) else {}
        name = str(meta.get("multi_child") or scored.signal.source or "")
        if name:
            self._seen_sources.add(name)

    def _matching(self, scored: ScoredSignal) -> list[_Route]:
        """Every route that would take this signal, in config order."""
        retval = [route for route in self._routes if route.takes(scored)]
        return retval

    def _route_for(self, scored: ScoredSignal) -> _Route | None:
        """The route that posts this signal: the first one that takes it."""
        matching = self._matching(scored)
        if not matching:
            return None
        retval = matching[0]
        return retval

    def _drafts(self, scored: ScoredSignal) -> bool:
        """Whether this signal may carry a draft.

        The restrictive decision wins: if ANY route whose selector covers this
        signal's SOURCE forbids drafting, it is not drafted, even though only
        the first matching route posts it. A source may be barred from carrying
        AI-written text for reasons that have nothing to do with us -- some
        terms of use require that posts and replies be the member's own, bot or
        AI agent, supervised or not -- and a rule like that cannot be allowed to
        depend on the order routes happen to be listed in.

        Scores are deliberately not consulted here. Asking `takes()` instead
        would mean a `draft: false` route with `min_score: 80`, beside a general
        route at 60, drafted that source's signals scoring 70 -- a routing
        threshold quietly defeating a terms requirement. `min_score` decides
        where a signal is delivered; the source decides whether it may carry a
        draft. A `draft: false` route with no `sources` therefore turns drafting
        off for every source, which is what "no selector means any source"
        already means everywhere else.
        """
        retval = all(
            route.draft for route in self._routes if route.selects_source(scored)
        )
        return retval

    def drafts(self, scored: ScoredSignal) -> bool:
        """The draft decision for this signal, for a caller that drafts elsewhere.

        The `approval` destination's signal mode records a proposal that a
        configured action acts on later, and the `slack-draft` action
        (issue #76) runs the same drafter at that point, from the stored
        payload. That path never sees these routes, so without this method the
        veto held for the inline draft and failed for the button -- the
        no-draft promise broken by approving a lead, which is the one moment an
        operator is least likely to be reading the routing config.

        Public rather than inlined at the call site because the decision must
        be made once, here, where the routes are: a second copy of the rule
        somewhere else is a second thing to get wrong, and the one thing it
        would get wrong is a terms requirement.
        """
        retval = self._drafts(scored)
        return retval

    def _comment_context(self, meta: dict, parent_url: str) -> str:
        """The lines that make a comment-level lead readable (issue #151).

        A signal carrying `parent_url` is a comment under someone else's post
        (issues #138, #147): the comment is the lead and the page is context.
        Rendered as the page's own url -- which is what every other signal's url
        means -- the message reads as though the vendor who wrote the post were
        the lead. So the link is labelled as the post being replied to, and the
        commenter's self-identification is named next to it.

        Two people appear in this message and they are not the same person.
        #138's verification is exactly that a reader can tell them apart, which
        is why the label says "someone else's post" rather than just linking it.

        Keyed on meta, never on a source or a platform: any source setting these
        keys gets this rendering, and a signal without `parent_url` is untouched.

        Every value here is quoted from a page somebody else wrote, so it is
        rendered as literal text rather than as markup. A parent title is a
        natural place for an attacker to put `[click here](https://elsewhere)`:
        `framework/slack.py` turns that into a real Slack link, and it would
        appear under our own "parent post" label, in a message whose whole
        purpose is to tell an operator where a lead came from. The genuine URL
        is the only link this renders, and it is built here rather than taken
        from the text.
        """
        lines = []
        business = _literal(meta.get("business"))
        phrase = _literal(meta.get("phrase"))
        if business:
            lines.append(f"_The commenter:_ {business}")
        elif phrase:
            # The phrase that matched is the evidence of self-identification,
            # and it is what a reader checks first: a lead found by "I own a"
            # is a different claim from one found by "we are a small".
            lines.append(f'_The commenter self-identified with_ "{phrase}"')
        title = _literal(meta.get("parent_title"))
        lines.append(
            f"_Comment under someone else's post:_ {title + ' — ' if title else ''}{parent_url}"
        )
        retval = "\n" + "\n".join(lines)
        return retval

    def accepts(self, scored: ScoredSignal) -> bool:
        """Whether any route would post this signal. No model call, no post.

        For the `approval` destination's signal mode (issue #65), which gates
        on this before it ranks and caps, so the drafter is only asked about
        signals that will actually be proposed.
        """
        self._observe(scored)
        retval = self._route_for(scored) is not None
        return retval

    def render_signal(self, scored: ScoredSignal) -> dict | None:
        """One signal as this destination would stream it, without posting it.

        Returns `{"text", "footer"}` for the route it qualifies for, or None
        when it qualifies for none. The text is exactly the streamed message,
        draft included, so a lead looks the same whether it is posted plainly
        or as a proposal (issue #65); the footer is kept apart because the
        caller posts through its own transport and appends it itself.
        """
        self._observe(scored)
        route = self._route_for(scored)
        if route is None:
            return None
        retval = {"text": self._format(route, scored), "footer": route.footer}
        return retval

    def send(self, scored: ScoredSignal) -> None:
        self._observe(scored)
        route = self._route_for(scored)
        if route is None:
            return
        if self._mode == "stream":
            self._post(route, self._format(route, scored))
            return
        self._buffered.setdefault(id(route), []).append(
            self._format(route, scored, compact=True)
        )

    def report_unseen_sources(self) -> None:
        """Name every configured source that nothing arrived from this run.

        Separate from `flush()` and public because a destination that wraps
        this one may end the run without calling `flush()` at all: the
        `approval` destination's signal mode turns the accepted signals into
        proposals and returns, so the report it needs most -- its routes are
        the ones whose selectors nothing checks at startup -- was the one that
        never ran. Reporting is the whole body of this method, it posts
        nothing, and it is safe to call once per run from either place.
        """
        missing = sorted(
            {
                name
                for route in self._routes
                for name in route.sources
                if name not in self._seen_sources
            }
        )
        if not missing:
            return
        print(
            f"slack destination: no signal arrived from source(s) "
            f"{', '.join(missing)}, named by a route's 'sources'. Either that "
            f"source was quiet this run, or the name is a typo and its signals "
            f"are going nowhere.",
            file=sys.stderr,
        )

    def flush(self) -> None:
        """Emit one message per route in batch mode, and report dead selectors.

        The report runs in both modes, which is why it sits before the batch
        check. A route whose `sources` names something that never arrives takes
        nothing all run and says nothing about it, and this destination cannot
        catch that at startup: it never sees the source's config, so a child
        name is just a string here. Unreported, a typo silently routes one
        child's leads nowhere -- the failure this repo keeps paying for, and
        the reason #135 and #31 exist.
        """
        self.report_unseen_sources()
        if self._mode != "batch":
            return
        for route in self._routes:
            lines = self._buffered.get(id(route))
            if not lines:
                continue
            header = f"**{len(lines)} signal(s)**"
            if route.channel_label:
                header += f" — {route.channel_label}"
            self._post(route, header + "\n\n" + "\n\n".join(lines))
        self._buffered.clear()


_TRANSPORT_KEYS = ("webhook_env", "bot_token_env", "channel_id")


def _transport_cfg(cfg: dict, defaults: dict) -> dict:
    """A route's transport keys, falling back to the destination-level ones.

    One bot token named once at the top, with a `channel_id` per route, is the
    shape a two-tier agent wants; a route naming its own `webhook_env` still
    overrides all of it.
    """
    retval = {key: cfg[key] for key in _TRANSPORT_KEYS if key in cfg}
    if not any(key in retval for key in ("webhook_env", "bot_token_env")):
        retval = {key: defaults[key] for key in _TRANSPORT_KEYS if key in defaults} | retval
    return retval


def _footer(cfg: dict, label: str, default: str) -> str:
    """`footer` for this route, falling back to the destination-level one."""
    value = cfg.get("footer", default)
    if not isinstance(value, str):
        raise ValueError(f"slack destination: {label} 'footer' must be a string, got {value!r}")
    # Here rather than only at post time: a footer too long to leave room for a
    # message is knowable before the run fetches, scores or asks a model
    # anything, and this names the config key that has to change.
    check_footer(value, f"slack destination: {label} 'footer'")
    return value


def _show_reasons(cfg: dict, label: str, default: bool) -> bool:
    """`show_reasons` for this route, falling back to the destination-level one.

    Only a real boolean: a string "false" is a config typo that would otherwise
    turn the block on and read as if the operator had turned it off.
    """
    value = cfg.get("show_reasons", default)
    if not isinstance(value, bool):
        raise ValueError(
            f"slack destination: {label} 'show_reasons' must be true or false, got {value!r}"
        )
    return value


def _build_route(
    cfg: dict,
    label: str,
    footer: str = "",
    show_reasons: bool = True,
    identity: SlackIdentity | None = None,
    timeout: int = 30,
    transport_defaults: dict | None = None,
) -> _Route:
    retval = _Route(
        transport=transport_from_config(
            _transport_cfg(cfg, transport_defaults or {}),
            f"slack destination: {label}",
            timeout,
        ),
        min_score=int(cfg.get("min_score", 0)),
        channel_label=cfg.get("channel", ""),
        footer=_footer(cfg, label, footer),
        show_reasons=_show_reasons(cfg, label, show_reasons),
        identity=identity_from_config(cfg, f"slack destination: {label}", identity),
        sources=_sources(cfg, label),
        draft=_draft(cfg, label),
    )
    return retval


def _sources(cfg: dict, label: str) -> tuple[str, ...]:
    """`sources` for this route: the child names it takes, or () for any."""
    value = cfg.get("sources")
    if value is None:
        return ()
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item.strip() for item in value
    ):
        raise ValueError(
            f"slack destination: {label} 'sources' must be a list of non-empty "
            f"source names, got {value!r}"
        )
    retval = tuple(item.strip() for item in value)
    return retval


def _draft(cfg: dict, label: str) -> bool:
    """`draft` for this route. Only a real boolean, as with `show_reasons`.

    A string "false" would otherwise be truthy and draft exactly the signals an
    operator had just told it not to -- which, where the reason for not
    drafting is somebody's terms of use, is the one kind of typo that publishes
    the breach instead of merely logging it.
    """
    value = cfg.get("draft", True)
    if not isinstance(value, bool):
        raise ValueError(
            f"slack destination: {label} 'draft' must be true or false, got {value!r}"
        )
    return value


_DRAFT_RESERVED = frozenset({"grounding", "max_grounding_chars", "prompt", "fields", "system",
                            "max_signal_chars", "llm", "_comment", "_workspace", "_root"})


def _build_drafter(cfg: dict) -> Drafter | None:
    """The optional `drafter` block (issue #83), or None.

    Only `mode: stream` renders a draft: a batched message is a compact list of
    many signals, and a per-signal draft inside one would be unreadable and
    would cost one model call per line of it.
    """
    block = cfg.get("drafter")
    if block is None:
        return None
    if not isinstance(block, dict):
        raise RuntimeError("slack destination: 'drafter' must be an object")
    if cfg.get("mode", "stream") != "stream":
        raise RuntimeError(
            "slack destination: 'drafter' needs mode 'stream'; a batched message is a "
            "compact list of many signals, and a draft per line would be unreadable"
        )

    retval = build_drafter(block, "slack destination", cfg.get("_workspace"), cfg.get("_root"))
    return retval


@register_destination("slack")
def build(cfg: dict) -> Destination:
    timeout = int(cfg.get("timeout", 30))
    footer = _footer(cfg, "destination", "")
    show_reasons = _show_reasons(cfg, "destination", True)
    identity = identity_from_config(cfg, "slack destination", None)
    declared = cfg.get("routes")
    if isinstance(declared, list) and declared:
        routes = [
            _build_route(
                r,
                r.get("channel") or f"route[{i}]",
                footer,
                show_reasons,
                identity,
                timeout,
                cfg,
            )
            for i, r in enumerate(declared)
        ]
    else:
        # Flat single-route form, for agents that only ever post to one channel.
        routes = [
            _build_route(
                cfg, cfg.get("channel") or "destination", footer, show_reasons, identity, timeout
            )
        ]

    drafter = _build_drafter(cfg)

    retval = SlackDestination(
        routes=routes,
        timeout=timeout,
        mode=cfg.get("mode", "stream"),
        drafter=drafter,
    )
    return retval
