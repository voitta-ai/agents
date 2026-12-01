"""BiggerPockets source: new forum topics through the official MCP (issue #162).

BiggerPockets runs an MCP server at `https://www.biggerpockets.com/mcp`, signed
into with the member's own account over OAuth. Its terms forbid scraping, and
the MCP is the sanctioned way in. They also forbid any bot or AI from posting,
replying or messaging, supervised or not, so this module reads and never
writes, and a job that drafts replies must not draft for its signals (#161).

    "source": {
      "type": "biggerpockets",
      "forums": [80, 899, 52],
      "token_file": "<workspace>/biggerpockets-oauth.json",
      "first_run_hours": 48,
      "max_items": 30
    }

Each topic created since the last delivered run becomes one signal: `id` is the
bare topic id (a `multi` parent adds its child prefix), `url` the topic page,
`text` the opening post in full, `meta` the title, forum and creation time.

## Read-only by construction

The server also offers `vote_on_post` and saved-search writes. `_ALLOWED_TOOLS`
names the two read tools this module uses and `_call_tool` refuses anything
else, so a later edit cannot reach a write by passing a different name.

## `newest` is last-reply order, and the window is on `created_at`

`list_forum_topics(sort="newest")` orders by the latest reply, not by creation:
a reply bumps a month-old thread to the top. Listing it and keeping the first
page would therefore ingest old threads and, in a busy forum, push a topic
created an hour ago off the page. So the window is a `created_at` high-water
mark kept in `<state_dir>/biggerpockets.json`:

- A topic's last reply is never earlier than its creation, so once a page's
  `last_reply_at` falls below the mark, nothing further down can be new and
  paging stops.
- Topics bumped by a reply but created before the mark are skipped on the
  listing alone, without a `get_forum_topic_thread` call. That call is the
  per-item cost; the runner's dedupe happens after `fetch()` and cannot save it.
- The mark advances only in `commit()`, which the runner calls after a
  delivered run (the github-releases pattern), so a failed run re-reads its
  window.
- Every mark is a server timestamp, never the local clock: the newest
  `last_reply_at` or `created_at` the listing showed, or, when the cap fired,
  the last emitted topic's `created_at` (topics tied with it are emitted with
  it, and the window excludes the mark itself). With no clock skew to absorb
  there is no overlap. An overlap would be worse than useless under the cap: already-seen
  topics inside it would take cap slots, and with enough of them every run would
  re-emit the same batch, SeenStore would drop it, and the mark would never move.
- A listing whose `topics` or `pagination` is not the expected shape raises.
  Read as "no more topics", it would let the mark move past what was unread.

## Failure policy

Every forum is tried, and the run raises when any failed, naming each one. A
stream source can afford to report a failed feed and carry on; this one cannot,
because its single mark covers every forum, and finishing the run would move
the mark past the failed forum's window. Pinned rows (`is_sticky`,
`is_featured`) sort above reply order, so they never end paging.

## The item cap

`max_items` bounds signals per run, and with them model calls. When it fires,
the oldest topics go first and the mark moves only to the last one emitted, so
the rest arrive next run rather than being skipped. It prints a line when it
fires: a full cap is more often a misconfigured window than a busy forum.

## Tokens

`login` registers an OAuth client (dynamic registration), opens one browser
consent and writes `token_file`. Each run refreshes the access token when it is
within a minute of expiry. The file is written mode 0600, through a temporary
file and rename, and lives wherever `token_file` says. Keep it outside the
workspace `state/` directory and outside any git checkout; both `login` and the
source refuse such a path. No token value is ever printed, put into a signal,
or included in an exception.

    python -m framework.plugins.biggerpockets_source login --token-file PATH

## User-Agent

Cloudflare in front of biggerpockets.com answers default client User-Agents
(`python-requests`, `Python-urllib`, `python-httpx`) with 403 `error code:
1010` on every endpoint, OAuth included. That reads like an auth refusal and is
not one. Every request here sends `_USER_AGENT`.

Contract: see docs/PLUGIN-CONTRACT.md.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import http.server
import json
import os
import re
import secrets
import sys
import tempfile
import threading
import time
import urllib.parse
import webbrowser
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from framework.interfaces import Signal, Source
from framework.registry import register_source

_BASE = "https://www.biggerpockets.com"
_MCP_URL = _BASE + "/mcp"
_TOKEN_URL = _BASE + "/oauth/token"
_AUTHORIZE_URL = _BASE + "/oauth/authorize"
_REGISTRATION_URL = _BASE + "/oauth/registration"
_SCOPE = "mcp:tools"
_USER_AGENT = "voitta-agents:biggerpockets-source/1.0 (+https://github.com/voitta-ai/agents)"
_PROTOCOL_VERSION = "2025-03-26"

_ALLOWED_TOOLS = frozenset({"list_forum_topics", "get_forum_topic_thread"})

STATE_FILENAME = "biggerpockets.json"
_SOURCE_NAME = "biggerpockets"
DEFAULT_FIRST_RUN_HOURS = 48
DEFAULT_MAX_ITEMS = 30
_PER_PAGE = 50
_MAX_PAGES = 10
_REFRESH_MARGIN_SECONDS = 60
_TIMEOUT = 30.0

_UNTRUSTED = re.compile(r"<untrusted_content_([0-9a-f]+)>(.*)</untrusted_content_\1>", re.DOTALL)


def _untrusted(value: Any) -> str:
    """The member-written text inside one `untrusted_content_<id>` wrapper.

    The server wraps every member-written string, each in a tag with a fresh
    id, and only the closing tag with that id ends it. Each JSON value is one
    wrapped string, so the match is anchored on the whole value; anything
    unwrapped is returned as is.
    """
    text = "" if value is None else str(value)
    match = _UNTRUSTED.fullmatch(text.strip())
    retval = match.group(2) if match else text
    return retval


def _parse_time(raw: str) -> datetime:
    retval = datetime.fromisoformat(raw)
    if retval.tzinfo is None:
        retval = retval.replace(tzinfo=timezone.utc)
    return retval


def _write_private(path: Path, data: dict) -> None:
    """Write `data` as JSON at mode 0600, via a temp file renamed into place."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(data, handle)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


class _Tokens:
    """The OAuth token file: read, refresh when near expiry, persist."""

    def __init__(self, path: Path) -> None:
        self.path = path
        try:
            data = json.loads(path.read_text())
        except FileNotFoundError:
            raise RuntimeError(
                f"biggerpockets: no token file at {path}. Run once, interactively: "
                f"python -m framework.plugins.biggerpockets_source login --token-file {path}"
            ) from None
        except ValueError:
            raise RuntimeError(f"biggerpockets: token file {path} is not JSON") from None
        missing = [k for k in ("client_id", "client_secret", "refresh_token") if not data.get(k)]
        if missing:
            raise RuntimeError(f"biggerpockets: token file {path} lacks {', '.join(missing)}; run login again")
        self.data = data

    def access_token(self, client: httpx.Client) -> str:
        expires_at = float(self.data.get("created_at") or 0) + float(self.data.get("expires_in") or 0)
        if not self.data.get("access_token") or time.time() > expires_at - _REFRESH_MARGIN_SECONDS:
            self.refresh(client)
        retval = str(self.data["access_token"])
        return retval

    def refresh(self, client: httpx.Client) -> None:
        response = client.post(
            _TOKEN_URL,
            data={"grant_type": "refresh_token", "refresh_token": self.data["refresh_token"]},
            auth=(self.data["client_id"], self.data["client_secret"]),
        )
        if response.status_code != 200:
            # The body may echo request details; report the OAuth error code only.
            error = _json_field(response, "error")
            raise RuntimeError(
                f"biggerpockets: token refresh failed: http {response.status_code}"
                + (f" ({error})" if error else "")
                + f". If the grant was revoked, run login again for {self.path}"
            )
        fresh = response.json()
        if not fresh.get("created_at"):
            fresh["created_at"] = int(time.time())
        self.data.update(fresh)
        try:
            _write_private(self.path, self.data)
        except OSError as exc:
            # Tolerated on purpose: BiggerPockets rotates the refresh token on
            # use but does not revoke the previous one (verified 2026-11-30), so
            # the token still on disk keeps working and the next run refreshes
            # from it. Raising here would fail a run that can still succeed.
            # Do not turn this into a raise without re-checking that behaviour.
            print(
                f"biggerpockets: could not save the refreshed token to {self.path} "
                f"({type(exc).__name__}); continuing with the one in memory",
                file=sys.stderr,
            )


def _json_field(response: httpx.Response, key: str) -> str | None:
    try:
        body = response.json()
    except ValueError:
        return None
    retval = body.get(key) if isinstance(body, dict) else None
    return retval


class _Mcp:
    """A minimal MCP Streamable HTTP client: initialize once, then tools/call."""

    def __init__(self, client: httpx.Client, access_token: str) -> None:
        self.client = client
        self.headers = {
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {access_token}",
        }
        self._next_id = 1
        self._rpc("initialize", {
            "protocolVersion": _PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "voitta-agents-biggerpockets", "version": "1"},
        }, capture_session=True)

    def _rpc(self, method: str, params: dict, capture_session: bool = False) -> dict:
        request_id = self._next_id
        self._next_id += 1
        response = self.client.post(
            _MCP_URL,
            json={"jsonrpc": "2.0", "id": request_id, "method": method, "params": params},
            headers=self.headers,
        )
        if response.status_code != 200:
            raise RuntimeError(f"biggerpockets: MCP {method} failed: http {response.status_code}")
        if capture_session:
            session = response.headers.get("mcp-session-id")
            if session:
                self.headers["mcp-session-id"] = session
        frame = _last_frame(response.text)
        if frame.get("error"):
            message = frame["error"].get("message") if isinstance(frame["error"], dict) else None
            raise RuntimeError(f"biggerpockets: MCP {method} error: {message or 'no detail'}")
        retval = frame.get("result") or {}
        return retval

    def call_tool(self, name: str, arguments: dict) -> dict:
        if name not in _ALLOWED_TOOLS:
            raise RuntimeError(f"biggerpockets: tool {name!r} is not one this read-only source may call")
        result = self._rpc("tools/call", {"name": name, "arguments": arguments})
        if result.get("isError"):
            raise RuntimeError(f"biggerpockets: {name} returned an error: {_content_text(result)[:200]}")
        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            retval = structured
        else:
            try:
                retval = json.loads(_content_text(result))
            except ValueError:
                raise RuntimeError(f"biggerpockets: {name} returned no JSON") from None
        return retval


def _last_frame(body: str) -> dict:
    """The JSON-RPC response from an SSE or plain-JSON body: the last `data:` frame."""
    frame: Any = None
    for line in body.splitlines():
        if line.startswith("data:"):
            raw = line[5:].strip()
            if raw and raw != "[DONE]":
                try:
                    frame = json.loads(raw)
                except ValueError:
                    pass
    if frame is None:
        try:
            frame = json.loads(body)
        except ValueError:
            raise RuntimeError("biggerpockets: MCP response was neither SSE nor JSON") from None
    retval = frame if isinstance(frame, dict) else {}
    return retval


def _content_text(result: dict) -> str:
    retval = "\n".join(
        part.get("text", "") for part in (result.get("content") or []) if part.get("type") == "text"
    )
    return retval


class BiggerPocketsSource:
    def __init__(
        self,
        forums: list[int],
        token_path: Path,
        state_path: Path,
        first_run_hours: int,
        max_items: int,
    ) -> None:
        self.forums = forums
        self.token_path = token_path
        self.state_path = state_path
        self.first_run_hours = first_run_hours
        self.max_items = max_items
        # This run's new mark, promoted to the state file by commit().
        self._pending: datetime | None = None

    def _read_state(self) -> dict:
        try:
            data = json.loads(self.state_path.read_text())
        except FileNotFoundError:
            return {}
        if not isinstance(data, dict):
            raise RuntimeError(f"biggerpockets: {self.state_path} is not a JSON object")
        return data

    def _mark(self) -> datetime:
        raw = self._read_state().get("created_after")
        if raw:
            retval = _parse_time(str(raw))
        else:
            retval = datetime.now(timezone.utc) - timedelta(hours=self.first_run_hours)
        return retval

    def commit(self) -> None:
        """Advance the `created_at` mark. The runner calls this after seen.save()."""
        if self._pending is None:
            return
        state = self._read_state()
        state["created_after"] = self._pending.isoformat()
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state, indent=2) + "\n")
        os.replace(tmp, self.state_path)

    def _new_topics(self, mcp: _Mcp, forum: int, since: datetime) -> tuple[list[dict], datetime | None]:
        """Topics created after `since`, and the newest server time seen."""
        found: list[dict] = []
        newest: datetime | None = None
        for page in range(1, _MAX_PAGES + 1):
            listing = mcp.call_tool("list_forum_topics", {
                "forum_id": forum, "sort": "newest", "page": page, "per_page": _PER_PAGE,
            })
            topics = listing.get("topics")
            pagination = listing.get("pagination")
            if not isinstance(topics, list) or not isinstance(pagination, dict) or not isinstance(
                pagination.get("has_next_page"), bool
            ):
                raise RuntimeError(f"forum {forum} page {page}: listing is not the expected shape")
            reached_old = False
            for topic in topics:
                created = _parse_time(str(topic["created_at"]))
                last_reply = _parse_time(str(topic.get("last_reply_at") or topic["created_at"]))
                latest = max(created, last_reply)
                newest = latest if newest is None or latest > newest else newest
                if created > since and not topic.get("is_external_link"):
                    found.append(topic)
                # Pinned rows sort above reply order (forum 12 lists two stickies,
                # weeks stale, before today's topics), so only an unpinned row can
                # show that the rest of the listing is older than the mark.
                pinned = topic.get("is_sticky") or topic.get("is_featured")
                if last_reply < since and not pinned:
                    reached_old = True
                    break
            more = pagination["has_next_page"]
            if reached_old or not more:
                break
        else:
            # Raise rather than skip: the mark is shared by every forum, so a
            # forum read only partly would lose its unread topics for good once
            # commit() moved the mark past them.
            raise RuntimeError(
                f"forum {forum} still had topics newer than the mark after {_MAX_PAGES} "
                f"pages of {_PER_PAGE}; lower first_run_hours or remove the state file's mark"
            )
        return found, newest

    def _signal(self, mcp: _Mcp, topic: dict) -> Signal:
        thread = mcp.call_tool("get_forum_topic_thread", {"topic_id": int(topic["id"]), "limit": 1})
        posts = thread.get("posts") or []
        opening = _untrusted(posts[0].get("body")) if posts else ""
        title = _untrusted(topic.get("title"))
        forum = (topic.get("forum") or {}).get("name") or ""
        retval = Signal(
            id=str(topic["id"]),
            text=opening or _untrusted(topic.get("body_preview")),
            url=str(topic["url"]),
            source=_SOURCE_NAME,
            meta={"title": title, "forum": forum, "published": str(topic["created_at"])},
        )
        return retval

    def fetch(self) -> list[Signal]:
        since = self._mark()
        newest_seen: datetime | None = None
        with httpx.Client(timeout=_TIMEOUT, headers={"User-Agent": _USER_AGENT}) as client:
            tokens = _Tokens(self.token_path)
            mcp = _Mcp(client, tokens.access_token(client))
            candidates: dict[int, dict] = {}
            errors: list[str] = []
            for forum in self.forums:
                try:
                    topics, newest = self._new_topics(mcp, forum, since)
                except (RuntimeError, httpx.HTTPError, KeyError, ValueError) as exc:
                    errors.append(f"forum {forum}: {type(exc).__name__}: {str(exc)[:200]}")
                    print(f"biggerpockets: {errors[-1]}", file=sys.stderr)
                    continue
                print(f"biggerpockets: forum {forum}: {len(topics)} new", file=sys.stderr)
                for topic in topics:
                    candidates[int(topic["id"])] = topic
                if newest is not None and (newest_seen is None or newest > newest_seen):
                    newest_seen = newest
            # Any failed forum fails the run, after every forum has been tried so
            # the error names them all. Unlike a stream source, this one keeps
            # one mark for all forums: finishing the run would advance it past
            # the failed forum's window, and those topics would never be read.
            if errors:
                raise RuntimeError(
                    f"biggerpockets: {len(errors)} of {len(self.forums)} forums failed; "
                    f"{'; '.join(errors[:3])}"
                )

            ordered = sorted(candidates.values(), key=lambda t: _parse_time(str(t["created_at"])))
            if len(ordered) > self.max_items:
                print(
                    f"biggerpockets: max_items={self.max_items} reached with {len(ordered)} new "
                    "topics; emitting the oldest, the rest wait for the next run. A full cap more "
                    "often means a window problem than a busy forum.",
                    file=sys.stderr,
                )
                # The window is exclusive, so a cut between two topics created in
                # the same second would lose the second one: keep every tie.
                cut = _parse_time(str(ordered[self.max_items - 1]["created_at"]))
                ordered = [t for t in ordered if _parse_time(str(t["created_at"])) <= cut]
                self._pending = cut
            else:
                # A quiet run keeps the mark where it was, which can only cost
                # a little more paging next time, never a missed topic.
                self._pending = max(since, newest_seen) if newest_seen else None
            signals = [self._signal(mcp, topic) for topic in ordered]
        retval = signals
        return retval


@register_source("biggerpockets")
def build(cfg: dict) -> Source:
    forums = cfg.get("forums")
    if not isinstance(forums, list) or not forums or not all(
        isinstance(f, int) and not isinstance(f, bool) for f in forums
    ):
        raise RuntimeError(
            "biggerpockets source needs 'forums': a non-empty list of integer forum ids "
            "(the MCP's list_forums tool lists them)"
        )
    token_file = cfg.get("token_file")
    if not token_file:
        raise RuntimeError(
            "biggerpockets source needs 'token_file': a path outside the workspace state "
            "directory and outside any git checkout"
        )
    state_dir = cfg.get("state_dir")
    if not state_dir:
        raise RuntimeError("biggerpockets source needs 'state_dir' (`agent run` injects <workspace>/state)")
    token_path = Path(str(token_file)).expanduser()
    state_path = Path(str(state_dir)).expanduser() / STATE_FILENAME
    _check_token_path(token_path, state_path.parent)
    first_run_hours = cfg.get("first_run_hours", DEFAULT_FIRST_RUN_HOURS)
    max_items = cfg.get("max_items", DEFAULT_MAX_ITEMS)
    for key, value in (("first_run_hours", first_run_hours), ("max_items", max_items)):
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise RuntimeError(f"biggerpockets: '{key}' must be a positive integer, got {value!r}")
    retval = BiggerPocketsSource(
        forums=list(forums),
        token_path=token_path,
        state_path=state_path,
        first_run_hours=first_run_hours,
        max_items=max_items,
    )
    return retval


def _check_token_path(token_path: Path, state_dir: Path | None) -> None:
    """Refuse a token path under the state directory or inside a git work tree.

    State gets copied by hand (`seen.json.bak-...`), and a checkout gets
    staged and pushed; either would multiply a credential that, because old
    refresh tokens are never revoked, stays live for as long as any copy does.
    """
    resolved = token_path.expanduser().resolve()
    if state_dir is not None and resolved.is_relative_to(state_dir.expanduser().resolve()):
        raise RuntimeError(f"biggerpockets: token_file {token_path} is under the state directory")
    for parent in resolved.parents:
        if (parent / ".git").exists():
            raise RuntimeError(f"biggerpockets: token_file {token_path} is inside a git work tree ({parent})")


def _login(token_path: Path, port: int) -> None:
    """Register a client, run one browser consent, and write the token file."""
    try:
        _check_token_path(token_path, None)
    except RuntimeError as exc:
        raise SystemExit(f"login: {exc}") from None
    redirect = f"http://127.0.0.1:{port}/callback"
    with httpx.Client(timeout=_TIMEOUT, headers={"User-Agent": _USER_AGENT}) as client:
        registered = client.post(_REGISTRATION_URL, json={
            "client_name": "voitta-agents biggerpockets source (read-only)",
            "redirect_uris": [redirect],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "scope": _SCOPE,
        })
        if registered.status_code not in (200, 201):
            raise SystemExit(f"login: client registration failed: http {registered.status_code}")
        reg = registered.json()
        client_id, client_secret = reg.get("client_id"), reg.get("client_secret")
        if not client_id or not client_secret:
            raise SystemExit("login: registration returned no client credentials")

        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        nonce = secrets.token_urlsafe(16)
        received: dict[str, str] = {}

        class _Callback(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                received.update({k: v[0] for k, v in query.items()})
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"Authorized. You can close this tab.")

            def log_message(self, format: str, *args: Any) -> None:
                pass

        server = http.server.HTTPServer(("127.0.0.1", port), _Callback)
        waiter = threading.Thread(target=server.handle_request)
        waiter.start()
        url = _AUTHORIZE_URL + "?" + urllib.parse.urlencode({
            "response_type": "code", "client_id": client_id, "redirect_uri": redirect,
            "scope": _SCOPE, "state": nonce, "code_challenge": challenge,
            "code_challenge_method": "S256",
        })
        print(f"login: approve access in the browser (or open this URL):\n{url}", file=sys.stderr)
        webbrowser.open(url)
        waiter.join(timeout=600)
        server.server_close()
        if received.get("state") != nonce or "code" not in received:
            raise SystemExit(f"login: no authorization code received ({received.get('error') or 'timed out'})")

        exchanged = client.post(_TOKEN_URL, data={
            "grant_type": "authorization_code", "code": received["code"],
            "redirect_uri": redirect, "code_verifier": verifier,
        }, auth=(client_id, client_secret))
        if exchanged.status_code != 200:
            raise SystemExit(f"login: code exchange failed: http {exchanged.status_code}")
        tokens = exchanged.json()
        if not tokens.get("refresh_token"):
            raise SystemExit("login: no refresh token issued; unattended runs are impossible")
        if not tokens.get("created_at"):
            tokens["created_at"] = int(time.time())
        _write_private(token_path, {"client_id": client_id, "client_secret": client_secret, **tokens})
    print(f"login: wrote {token_path} (mode 0600)", file=sys.stderr)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m framework.plugins.biggerpockets_source")
    commands = parser.add_subparsers(dest="command", required=True)
    login = commands.add_parser("login", help="authorize once and write the token file")
    login.add_argument("--token-file", required=True, type=Path)
    login.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)
    if args.command == "login":
        _login(args.token_file.expanduser(), args.port)


if __name__ == "__main__":
    main()
