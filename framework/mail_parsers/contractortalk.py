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
_URL = re.compile(r"https?://[^\s()<>\"]+")
_THREAD_PATH = re.compile(r"^/threads/(?:[^/]*\.)?(?P<id>\d+)(?:/|$)")
_HEADER_END = "******"
_FOOTER = "View Discussion"


def _thread_url(text: str) -> tuple[str, str]:
    """(thread id, clean thread URL) from the first thread link on the forum's own host."""
    retval = None
    for raw in _URL.findall(text):
        parts = urlsplit(raw)
        match = _THREAD_PATH.match(parts.path)
        if parts.hostname == _HOST and match:
            thread_id = match.group("id")
            # Rebuilt from the matched path alone: no query, no fragment, and
            # no trailing "unread" segment.
            slug = parts.path.split("/")[2]
            retval = (thread_id, f"https://{_HOST}/threads/{slug}/")
            break
    if retval is None:
        raise MailParseError("contractortalk: a new-discussion mail carries no thread link on the forum's host")
    return retval


def _excerpt(text: str) -> str:
    """The post's words: what lies between the announcement header and the footer links."""
    head_end = text.rfind(_HEADER_END, 0, text.find(_FOOTER) if _FOOTER in text else len(text))
    foot = text.find(_FOOTER)
    if head_end == -1 or foot == -1 or foot < head_end:
        raise MailParseError("contractortalk: a new-discussion mail has no header or no 'View Discussion' line")
    body = text[head_end + len(_HEADER_END):foot]
    lines = [line.strip() for line in body.splitlines()]
    retval = "\n".join(lines).strip()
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
        thread_id, url = _thread_url(text)
        retval.append(
            Signal(
                id=f"contractortalk-thread-{thread_id}",
                text=_excerpt(text),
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
