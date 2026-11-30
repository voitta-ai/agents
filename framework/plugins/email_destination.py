"""Email destination: one run, one mail (issue #148).

Mail is the one surface a person reads without being in a workspace. Everything
else this repo can deliver to — Slack, Signal — asks the reader to be somewhere
already.

    "destination": {
      "type": "email",
      "to": ["someone@example.test"],
      "subject": "Leads",
      "min_score": 60,
      "show_reasons": true,
      "footer": "Verify by hand before any contact."
    }

Sent through AgentMail, whose key `agentmail_source` already reads: there is one
mail layer in this deployment, not two. The inbox comes from `inbox` or
`$AGENTMAIL_EMAIL`, and the key only ever from the environment.

## One mail per run, structurally

`send()` buffers and `flush()` sends. There is no streaming mode, unlike the
Slack destination, and that is deliberate rather than unfinished: an agent that
mails per signal is a spam cannon pointed at its owner, and a busy fetch would
empty a mailbox of anything else. `flush()` exists for exactly this (#26/#27).

A run with nothing above the gate sends **nothing at all**. An empty digest
teaches its reader to ignore the sender, and a daily "no leads" mail is how a
channel that matters becomes one that does not.

## A failed send fails the run

`requests` is given no quiet path here. A non-2xx reply raises, which fails the
run, which means the runner does not mark those signals seen — so they go out
on the next good run instead of being burned. Mail that silently drops is worse
than mail that errors precisely because the dedupe state has already moved on.

The send carries an `Idempotency-Key` derived from the signal ids in the batch,
so a retry after a timeout that the server actually accepted does not deliver
the same mail twice. **A 409 is therefore success, not failure.** AgentMail
answers 409 when that key has already been accepted with a different payload,
which is exactly what the retry of an ambiguous send looks like: the runner
never marked those signals seen, so the next run re-scored them, and a score or
a reason moved. Treating it as an error would wedge the agent permanently --
every subsequent run rebuilding the same batch, re-deriving the same key, and
failing on it again -- while the mail the operator is waiting for has in fact
been delivered.

What that leaves is the framework's documented at-least-once guarantee, not a
stronger one. If a *new* signal joins the batch before the retry, the key
changes with the membership, and the signals already delivered go out a second
time inside the new digest. Closing that needs a durable record of the pending
delivery, which destinations have no state of their own to hold; the README's
"at-least-once, not durable queueing" section is the same property seen from
the runner's side.

Contract: see docs/PLUGIN-CONTRACT.md.
"""
from __future__ import annotations

import hashlib
import os
import sys

import requests

from framework.interfaces import Destination, ScoredSignal
from framework.registry import register_destination

_API_BASE = "https://api.agentmail.to/v0"
_LABEL = "email destination"
# AgentMail's reply when this idempotency key has already been accepted.
_ALREADY_ACCEPTED = 409


class EmailDestination:
    def __init__(
        self,
        api_key: str,
        inbox: str,
        to: list[str],
        subject: str = "",
        min_score: int = 0,
        footer: str = "",
        show_reasons: bool = True,
        timeout: int = 30,
    ):
        self.api_key = api_key
        self.inbox = inbox
        self.to = to
        self.subject = subject
        self.min_score = min_score
        self.footer = footer
        self.show_reasons = show_reasons
        self.timeout = timeout
        self._buffered: list[str] = []
        self._ids: list[str] = []

    def _format(self, scored: ScoredSignal) -> str:
        """One signal, in the shape the Slack and Signal destinations stream.

        Score first because it is what a reader triages on, then the signal's
        own words, then its link, then the scorer's reasons set apart — ours
        about them rather than theirs. Plain text: this is the `text` part of
        the mail, and a reader's client decides the typography.
        """
        sig = scored.signal
        text = f"[{scored.score}] {sig.text}"
        if sig.url:
            text += f"\n{sig.url}"
        if self.show_reasons and scored.reasons:
            text += "\n\n" + "\n".join(f"- {reason}" for reason in scored.reasons)
        retval = text
        return retval

    def accepts(self, scored: ScoredSignal) -> bool:
        """Whether this signal clears the gate. No send, no model call."""
        retval = scored.score >= self.min_score
        return retval

    def render_signal(self, scored: ScoredSignal) -> dict | None:
        """The text this would carry, without sending it (issue #65).

        The footer is kept apart, as in every other destination, because the
        `approval` destination posts through its own transport and appends it.
        """
        if not self.accepts(scored):
            return None
        retval = {"text": self._format(scored), "footer": self.footer}
        return retval

    def send(self, scored: ScoredSignal) -> None:
        """Buffer. Nothing leaves until `flush()`; see the module docstring."""
        if not self.accepts(scored):
            return
        self._buffered.append(self._format(scored))
        self._ids.append(scored.signal.id)

    def _body(self) -> str:
        count = len(self._buffered)
        header = f"{count} signal(s)"
        parts = [header, ""] + ["\n\n---\n\n".join(self._buffered)]
        if self.footer:
            parts += ["", "---", "", self.footer]
        retval = "\n".join(parts)
        return retval

    def _idempotency_key(self) -> str:
        """Stable for the same batch, different for a different one.

        The signal ids, not the rendered text: a retry re-scores, and the llm
        scorer renders the rung it landed on into the reasons, so the text
        moves between runs while the ids do not. The same reasoning as
        `SignalDestination.send`'s seed.
        """
        seed = "\n".join(sorted(self._ids))
        retval = hashlib.sha1(seed.encode("utf-8")).hexdigest()
        return retval

    def flush(self) -> None:
        """Send one mail, or none at all."""
        if not self._buffered:
            return
        subject = f"{self.subject} — {len(self._buffered)} signal(s)".strip(" —")
        payload = {"to": self.to, "subject": subject, "text": self._body()}
        url = f"{_API_BASE}/inboxes/{self.inbox}/messages/send"
        resp = requests.post(
            url,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "Idempotency-Key": self._idempotency_key(),
            },
            json=payload,
            timeout=self.timeout,
        )
        if resp.status_code == _ALREADY_ACCEPTED:
            # Delivered under this key by an earlier attempt whose reply we
            # never saw. See the module docstring: raising here would wedge the
            # agent on a batch that has already arrived.
            print(
                f"{_LABEL}: this batch was already accepted under its idempotency key, "
                f"so an earlier send reached the inbox and this one did not repeat it. "
                f"Treating {len(self._buffered)} signal(s) as delivered.",
                file=sys.stderr,
            )
        elif not resp.ok:
            # The body carries AgentMail's own `name`/`message`, which says
            # whether this was a rejected recipient, a bad inbox or a bad key.
            # Truncated because an HTML error page would otherwise fill the log.
            detail = (resp.text or "")[:500]
            raise RuntimeError(
                f"{_LABEL}: send to inbox {self.inbox} returned "
                f"{resp.status_code} {resp.reason} — {detail}"
            )
        # Only on success, so a retry of a failed run re-sends the same batch
        # under the same idempotency key rather than a shorter one.
        self._buffered = []
        self._ids = []


@register_destination("email")
def build(cfg: dict) -> Destination:
    key_env = cfg.get("api_key_env", "AGENTMAIL_API_KEY")
    api_key = os.environ.get(key_env) or ""
    if not api_key:
        raise RuntimeError(
            f"{_LABEL} needs the AgentMail API key in ${key_env} — it is a secret, "
            "so it is never accepted from config"
        )

    inbox = cfg.get("inbox") or os.environ.get("AGENTMAIL_EMAIL") or ""
    if not inbox:
        raise RuntimeError(
            f"{_LABEL} needs 'inbox' in config or AGENTMAIL_EMAIL in the environment"
        )

    to = cfg.get("to")
    if not isinstance(to, list) or not to:
        raise RuntimeError(f"{_LABEL} needs a non-empty 'to' list")
    if any(not isinstance(address, str) or "@" not in address for address in to):
        raise RuntimeError(
            f"{_LABEL}: every entry in 'to' must be an address containing '@'"
        )

    show_reasons = cfg.get("show_reasons", True)
    if not isinstance(show_reasons, bool):
        raise RuntimeError(f"{_LABEL}: 'show_reasons' must be true or false")

    footer = cfg.get("footer", "")
    if not isinstance(footer, str):
        raise RuntimeError(f"{_LABEL}: 'footer' must be a string")

    subject = cfg.get("subject", "")
    if not isinstance(subject, str):
        raise RuntimeError(f"{_LABEL}: 'subject' must be a string")

    retval = EmailDestination(
        api_key=api_key,
        inbox=str(inbox),
        to=[address.strip() for address in to],
        subject=subject,
        min_score=int(cfg.get("min_score", 0)),
        footer=footer,
        show_reasons=show_reasons,
        timeout=int(cfg.get("timeout", 30)),
    )
    return retval
