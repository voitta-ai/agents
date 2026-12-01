"""ContractorTalk new-thread notifications (issue #174).

The forum (XenForo, hosted by Fora) mails one message per new thread in a
followed forum. Measured on a real one, 2026-12-01:

    Subject: <author> posted a new discussion "<title>" in watched forum "<forum>"

    ****** <author> (<profile url>)
         posted a new discussion "<title> (<post url>) to a forum you are following ******

        <the opening post, cut at about 300 characters and ended with "...">

        View Discussion (https://www.contractortalk.com/threads/<slug>.<id>/unread?<tracking>)
        View All Following (...)

The text part carries direct links; the HTML part's are click-tracker
redirects, so only the text part is read. The excerpt is all there is: the
thread itself is never fetched.

Account mail comes from the same sender (confirmation, welcome, a private
message from the forum's admin). None of it has this subject, so it yields
nothing.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from framework.interfaces import Signal
from framework.mail_parsers import MailParseError

_HOST = "www.contractortalk.com"
_SENDER_DOMAIN = "contractortalk.com"
_SUBJECT = re.compile(
    r'^(?P<author>.+?) posted a new discussion "(?P<title>.+)" in watched forum "(?P<forum>.+)"\s*$',
    re.DOTALL,
)
_THREAD_PATH = re.compile(r"^/threads/(?:[^/]*\.)?(?P<id>\d+)(?:/|$)")
# The header's closing words and the footer's two lines, matched whole. A title
# or a post may contain "View Discussion", "******" or a link to another
# thread; only the furniture has these exact shapes, and the footer is the
# last thing in the mail, so the last match is taken.
_HEADER_END = "to a forum you are following ******"
_FOOTER = re.compile(r"View Discussion \((?P<url>https?://[^\s()<>\"]+)\)\s*\n\s*View All Following")


def _split(text: str) -> tuple[str, str]:
    """(excerpt, raw thread link) from the mail's own structure."""
    footers = list(_FOOTER.finditer(text))
    if not footers:
        raise MailParseError("contractortalk: a new-discussion mail has no 'View Discussion (link)' footer")
    footer = footers[-1]
    head = text.find(_HEADER_END, 0, footer.start())
    if head == -1:
        raise MailParseError("contractortalk: a new-discussion mail has no announcement header before its footer")
    body = text[head + len(_HEADER_END):footer.start()]
    excerpt = "\n".join(line.strip() for line in body.splitlines()).strip()
    retval = (excerpt, footer.group("url"))
    return retval


def _thread(raw: str) -> tuple[str, str]:
    """(thread id, clean thread URL) from the footer's link, which must be on the forum's host."""
    parts = urlsplit(raw)
    match = _THREAD_PATH.match(parts.path)
    if parts.hostname != _HOST or not match:
        raise MailParseError("contractortalk: the 'View Discussion' link is not a thread on the forum's host")
    # Rebuilt from the matched path alone: no query, no fragment, and no
    # trailing "unread" segment.
    slug = parts.path.split("/")[2]
    retval = (match.group("id"), f"https://{_HOST}/threads/{slug}/")
    return retval


def parse(message: dict) -> list[Signal]:
    retval: list[Signal] = []
    subject = " ".join(str(message.get("subject") or "").split())
    sender = str(message.get("from") or "").lower()
    match = _SUBJECT.match(subject)
    # The sender is checked as well as the subject: the subject is free text
    # anyone can put on a mail, and the links below are trusted as the forum's.
    address = sender.rstrip("> ").rsplit("<", 1)[-1]
    domain = address.rsplit("@", 1)[-1]
    if match and (domain == _SENDER_DOMAIN or domain.endswith("." + _SENDER_DOMAIN)):
        text = str(message.get("text") or "")
        excerpt, link = _split(text)
        thread_id, url = _thread(link)
        retval.append(
            Signal(
                id=f"contractortalk-thread-{thread_id}",
                text=excerpt,
                url=url,
                source="contractortalk",
                meta={
                    "title": match.group("title"),
                    "author": match.group("author"),
                    "forum": match.group("forum"),
                    "published": message.get("timestamp", ""),
                    # The mail cuts the post short; a scorer or a reader should
                    # know the text is an opening, not the whole post.
                    "excerpt": True,
                },
            )
        )
    return retval
