"""Signal destination — one scored signal, one Signal message (issue #120).

```json
"destination": {
  "type": "signal-messenger",
  "account_env": "AGENTS_SIGNAL_ACCOUNT",
  "group_id_env": "AGENTS_SIGNAL_GROUP_LEADS",
  "min_score": 10
}
```

The type is `signal-messenger`, not `signal`. The `approval` destination
already has a `mode: "signal"` meaning one proposal per `Signal` — the
dataclass every source emits — and a destination called `signal` would read as
that one, in configs where both appear together.

Deliberately narrow next to the Slack destination:

- **One target, no routes.** Routes exist for the hot/firehose split, which is
  a Slack channel pattern. A Signal group is somebody's phone. `sources` is the
  one selector it does take: the child names of a `multi` source this
  destination accepts, so a `fanout` can give one source a Signal group of its
  own without the others arriving there too.
- **`title_only` for a source whose text may not be copied.** The message is
  the score, `meta.title`, the link and the reasons. A signal with no title
  sends the score and the link and never falls back to `signal.text`: falling
  back would post exactly what the option exists to keep out.
- **Streaming only.** No batch mode, because the digest destination is the
  thing that summarises a run, and sending Signal a digest is a separate piece
  of work — `digest` picks its transport at construction, in Slack's shape.
- **No drafter.** The drafted block belongs to the agent that needs it; this
  renders what it is given.

What it does carry over is `accepts()` and `render_signal()`, so the `approval`
destination's signal mode can wrap it and a lead looks the same whether it is
posted plainly or proposed for approval.
"""
from __future__ import annotations

from framework.interfaces import Destination, ScoredSignal
from framework.registry import register_destination
from framework.signal_messenger import (
    Transport,
    check_footer,
    post_message,
    transport_from_config,
)

_LABEL = "signal-messenger destination"


class SignalDestination:
    def __init__(
        self,
        transport: Transport,
        min_score: int = 0,
        footer: str = "",
        show_reasons: bool = True,
        sources: tuple[str, ...] = (),
        title_only: bool = False,
    ):
        self.transport = transport
        self.min_score = min_score
        self.footer = footer
        self.show_reasons = show_reasons
        self.sources = sources
        self.title_only = title_only

    def _format(self, scored: ScoredSignal) -> str:
        """One signal as Markdown, which the transport renders for Signal.

        The same shape the Slack destination streams, for the same reason: the
        score first because it is what a reader triages on, then the signal's
        own words, then its link, then — set apart and in italics — the
        scorer's reasons, which are ours about them rather than theirs.
        """
        sig = scored.signal
        if self.title_only:
            # The title or nothing. `signal.text` is not a fallback here: a
            # source whose terms bar copying its posts is the reason this
            # option is set, and a missing title must not undo it.
            meta = sig.meta if isinstance(sig.meta, dict) else {}
            title = str(meta.get("title") or "").strip()
            text = f"**[{scored.score}]** {title}".rstrip()
        else:
            text = f"**[{scored.score}]** {sig.text}"
        if sig.url:
            text += f"\n{sig.url}"
        if self.show_reasons and scored.reasons:
            text += "\n\n" + "\n".join(f"- _{reason}_" for reason in scored.reasons)
        retval = text
        return retval

    def accepts(self, scored: ScoredSignal) -> bool:
        """Whether this signal clears the gate. No send, no model call.

        `sources` is matched the way the Slack destination's routes match it:
        against `meta.multi_child`, which a `multi` source sets beside the
        prefixed id, and against `signal.source` for a source used on its own.
        """
        if scored.score < self.min_score:
            return False
        if not self.sources:
            return True
        meta = scored.signal.meta if isinstance(scored.signal.meta, dict) else {}
        name = str(meta.get("multi_child") or scored.signal.source or "")
        retval = name in self.sources
        return retval

    def render_signal(self, scored: ScoredSignal) -> dict | None:
        """The message this would send, without sending it (issue #65).

        The footer is kept apart because the `approval` destination posts
        through its own transport and appends it itself.
        """
        if not self.accepts(scored):
            return None
        retval = {"text": self._format(scored), "footer": self.footer}
        return retval

    def send(self, scored: ScoredSignal) -> None:
        if not self.accepts(scored):
            return
        # The signal's own id as the seed, not the rendered text: a retry
        # re-scores, and `llm_scorer` renders the waterfall rung it landed on
        # into the reasons, so the text moves between runs while the id does
        # not. See `GatewayTransport._key`.
        post_message(
            self.transport,
            self._format(scored),
            footer=self.footer,
            seed=scored.signal.id,
        )


@register_destination("signal-messenger")
def build(cfg: dict) -> Destination:
    # Before the transport: these are typos in a config, knowable without
    # reading a token file or looking for a binary.
    title_only = cfg.get("title_only", False)
    if not isinstance(title_only, bool):
        raise RuntimeError(f"{_LABEL}: 'title_only' must be true or false")

    # Only an absent key means every source. An empty list or a null is what
    # a config is left with when its last source is removed, and reading that
    # as "every source" would open a one-source group to all of them.
    sources = cfg.get("sources", [])
    if "sources" in cfg and (
        not isinstance(sources, list)
        or not sources
        or any(not isinstance(item, str) or not item.strip() for item in sources)
    ):
        raise RuntimeError(
            f"{_LABEL}: 'sources' must be a non-empty list of source names, "
            f"got {sources!r}; leave the key out to accept every source"
        )

    timeout = int(cfg.get("timeout", 120))
    transport = transport_from_config(cfg, _LABEL, timeout)

    show_reasons = cfg.get("show_reasons", True)
    if not isinstance(show_reasons, bool):
        raise RuntimeError(f"{_LABEL}: 'show_reasons' must be true or false")

    footer = cfg.get("footer", "")
    if not isinstance(footer, str):
        raise RuntimeError(f"{_LABEL}: 'footer' must be a string")
    # Here rather than only at send time: a footer too long to leave room for a
    # message is knowable before the run fetches, scores or asks a model
    # anything, and left unchecked it turns one scored signal into thousands of
    # one-character Signal messages. The same guard `slack_destination` makes.
    # Against the transport's own limit, not Signal's: a gateway that puts a
    # label in front of every message has fewer bytes to give the footer, and
    # a check against the constant would pass a footer the run then cannot fit.
    check_footer(footer, f"{_LABEL}: 'footer'", limit=transport.limit)

    retval = SignalDestination(
        transport=transport,
        min_score=int(cfg.get("min_score", 0)),
        footer=footer,
        show_reasons=show_reasons,
        sources=tuple(item.strip() for item in sources),
        title_only=title_only,
    )
    return retval
