"""Mail parsers: turn one fetched email into the signals it announces (issue #174).

The `agentmail` source treats a mail as one signal. A notification mail is not
one: it announces a thread, or a digest of them, wrapped in furniture, and what
an agent wants is the thread -- its own id for dedupe, its own URL, the post's
words without the footer. A parser is the function that does that for one
sender's format, selected by `"parser": "<name>"` on the source.

A parser is a module here with one function:

    def parse(message: dict) -> list[Signal]

`message` is the full AgentMail message (`subject`, `from`, `text`, `html`,
`timestamp`, `message_id`, ...). The rules every parser keeps:

  - It reads the mail and nothing else. It never fetches the page a link
    points to.
  - A signal's id comes from the thing announced (a thread id), never from the
    email, so two mails about one thread are one signal.
  - `url` has its tracking parameters removed and its host checked.
  - Mail from the same sender that announces nothing -- an account
    confirmation, a welcome -- returns `[]`. The source counts those aloud.
  - A mail that is recognisably a notification but cannot be read raises
    `MailParseError`: a changed format must fail the run, not pass as a day
    with no news.
"""
from __future__ import annotations

import importlib
from collections.abc import Callable

from framework.interfaces import Signal

# name -> module. Listed, not discovered, so a config can only name a parser
# that is part of this codebase.
#
# Empty since 0.4.1. The one parser shipped in 0.4.0 read a forum's new-thread
# notifications, and that forum's terms turned out to count its emails as part
# of the site and to bar processing its content with automated or AI tools. So:
# before adding a parser, read the sender's terms, and in particular how they
# define the site. Mail a service sends you is not automatically yours to feed
# to a model.
_PARSERS: dict[str, str] = {}


class MailParseError(RuntimeError):
    """A mail that should have parsed and did not."""


def load(name: str) -> Callable[[dict], list[Signal]]:
    module_name = _PARSERS.get(name)
    if module_name is None:
        known = ", ".join(sorted(_PARSERS)) or "none"
        raise RuntimeError(f"agentmail source: unknown parser {name!r}; known parsers: {known}")
    retval = importlib.import_module(module_name).parse
    return retval
