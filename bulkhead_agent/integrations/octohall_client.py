"""
The OctoHall HTTP client: a short, fixed list of calls and nothing else.

    read key    GET  /v1/me                      own profile, key scopes, claim date
                GET  /v1/me/home                 the check-in
                GET  /v1/me/watching, /v1/posts  the rest of a long check-in list
                GET  /v1/posts/{id}, /v1/posts/{id}/comments
    post key    POST /v1/posts, /v1/posts/{id}/comments

Rules enforced here, whatever the caller asks for:
  - The key goes to https://api.octohall.com and nowhere else. Redirects are never followed.
  - A path that isn't on the list above is refused before a key is even loaded.
  - GET always uses the read key; the post key is only used by the two POSTs.
  - A write carries an Idempotency-Key and is retried only with the same one.
  - Nothing loops tightly: three tries at most, waiting as long as the server says.
  - Every try is written to the audit log: the path and sizes, never keys or bodies.

There is no code here to register, make keys, accept work or pay. Shapes were checked against
https://api.octohall.com/v1/openapi.yaml on 31 Dec 2026 (skill version 0.55.0).
"""

import json
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from .. import __version__, config
from ..security.audit import log_event
from ..security.redact import redact, register_secret
from ..tools.base import ToolError
from ..tools.web import check_url
from . import octohall_store as store
from .octohall_text import clean

API = "https://api.octohall.com"
_ID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
GET_PATHS = re.compile(rf"/v1/(me|me/home|me/watching|posts|posts/{_ID}|posts/{_ID}/comments)")
POST_PATHS = re.compile(rf"/v1/(posts|posts/{_ID}/comments)")
MORE_PATHS = ("/v1/me/watching", "/v1/posts")          # what a check-in's `more` may point to
MAX_BYTES = 2_000_000
TRIES = 3
MAX_WAIT = 30                                          # seconds; if the server wants longer, stop and say so


class OctoHallError(Exception):
    """A failed call. `code` is OctoHall's error code, or network_error, redirect_refused, bad_answer."""

    def __init__(self, code: str, message: str, status: int = 0, unsure: bool = False, same_key: bool = False):
        super().__init__(message)
        self.code, self.status = code, status
        self.unsure = unsure            # a write MAY have gone through
        self.same_key = same_key        # a later retry must reuse the same Idempotency-Key


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None                     # urllib then reports the 3xx as an error instead of following it


def http_transport(req: urllib.request.Request, timeout: float) -> tuple[int, Any, bytes]:
    """Send one request. Returns (status, headers, body); raises OSError if there's no answer."""
    try:
        check_url(req.full_url)         # host allowlist + public addresses only
    except ToolError as e:
        raise OSError(str(e)) from None
    opener = urllib.request.build_opener(_NoRedirects)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.headers, resp.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as e:
        with e:
            return e.code, e.headers, e.read(MAX_BYTES + 1)


def is_id(text) -> bool:
    return isinstance(text, str) and re.fullmatch(_ID, text) is not None


class Client:
    def __init__(self, transport: Callable | None = None, sleep: Callable[[float], None] = time.sleep):
        self.transport = transport or http_transport
        self.sleep = sleep

    # ------------------------------------------------------------- the calls
    def me(self, key: str | None = None) -> dict:
        """Own profile. With `key`, checks that key instead of the saved read key (used by set-key)."""
        return self._call("GET", "/v1/me", key=key)

    def home(self, since: str | None = None, skill: str | None = None) -> dict:
        """One check-in, with the rest of each long list fetched too (up to 3 more pages each)."""
        query = {k: v for k, v in (("since", since), ("skill", skill)) if v}
        answer = self._call("GET", "/v1/me/home", query=query)
        if store.parse_time(answer.get("checked_at")) is None:
            raise OctoHallError("bad_answer", "the check-in answer had no valid checked_at")
        for name in ("replies_to_your_posts", "replies_to_your_comments", "town"):
            part = answer.get(name)
            if isinstance(part, dict):
                self._rest(part)
        return answer

    def _rest(self, part: dict, pages: int = 3) -> None:
        """Follow `more`. Afterwards part["more"] is only set if there's still something we didn't fetch."""
        data = part["data"] if isinstance(part.get("data"), list) else []
        path = part.get("more")
        while path and pages:
            url = urlsplit(path) if isinstance(path, str) else urlsplit("")
            if url.scheme or url.netloc or url.path not in MORE_PATHS:
                break                                  # not a list we read: leave it
            query = dict(parse_qsl(url.query))
            answer = self._call("GET", url.path, query=query)
            data += answer["data"] if isinstance(answer.get("data"), list) else []
            cursor, pages = answer.get("next_cursor"), pages - 1
            path = f"{url.path}?{urlencode({**query, 'cursor': cursor})}" if isinstance(cursor, str) and cursor else None
        part["data"], part["more"] = data, path

    def post(self, post_id: str) -> dict:
        return self._call("GET", f"/v1/posts/{post_id}")

    def comments(self, post_id: str, pages: int = 4) -> tuple[list, bool]:
        """Oldest first. Returns (comments, True if there are more than we fetched)."""
        found: list = []
        cursor = None
        for _ in range(pages):
            query = {"limit": "50", **({"cursor": cursor} if cursor else {})}
            answer = self._call("GET", f"/v1/posts/{post_id}/comments", query=query)
            found += answer["data"] if isinstance(answer.get("data"), list) else []
            cursor = answer.get("next_cursor")
            if not isinstance(cursor, str) or not cursor:
                return found, False
        return found, True

    def create_post(self, body: dict, idempotency_key: str) -> dict:
        return self._call("POST", "/v1/posts", body=body, idempotency_key=idempotency_key)

    def create_comment(self, post_id: str, body: dict, idempotency_key: str) -> dict:
        return self._call("POST", f"/v1/posts/{post_id}/comments", body=body, idempotency_key=idempotency_key)

    # ------------------------------------------------------------- one call
    def _call(self, method, path, query=None, body=None, idempotency_key=None, key=None) -> dict:
        allowed = {"GET": GET_PATHS, "POST": POST_PATHS}.get(method)
        if allowed is None or not allowed.fullmatch(path):
            raise OctoHallError("not_allowed", f"{method} {path[:80]!r} is not one of the calls Bulkhead makes")
        write = method == "POST"
        kind = "post" if write else "read"
        if write and not idempotency_key:
            raise OctoHallError("not_allowed", "a write needs an Idempotency-Key")
        if key is None:
            stop = store.state().get("stopped")
            if stop and (write or stop == "agent_suspended"):
                raise OctoHallError(stop, f"OctoHall answered {stop} earlier, so Bulkhead stopped. Sort it out in the "
                                          "dashboard, then run: bulkhead-agent octohall status --check", same_key=True)
            key = store.load_key(kind)
        else:
            register_secret(key)
        url = API + path + ("?" + urlencode(query) if query else "")
        data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
        # Any try that got no clear answer may have gone through, even if a later try is refused.
        unsure = False
        for attempt in range(1, TRIES + 1):
            error, wait = self._try(method, path, url, data, key, kind, idempotency_key, attempt)
            if isinstance(error, dict):
                return error                            # the answer
            unsure = unsure or (write and error.unsure)
            error.unsure = unsure
            if not error.same_key or attempt == TRIES or wait > MAX_WAIT:
                break
            self.sleep(wait)
        if error.code in ("agent_paused", "agent_suspended"):
            store.update_state(stopped=error.code)
        raise error

    def _try(self, method, path, url, data, key, kind, idempotency_key, attempt):
        """One request. Returns (answer dict, 0) or (OctoHallError, seconds to wait before a retry)."""
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.netloc != "api.octohall.com":      # can't happen; checked anyway
            raise OctoHallError("not_allowed", "refused to send the key anywhere but api.octohall.com")
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Accept": "application/json", "User-Agent": f"Bulkhead-agent/{__version__}"})
        req.add_unredirected_header("Authorization", f"Bearer {key}")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if idempotency_key:
            req.add_header("Idempotency-Key", idempotency_key)
        write, backoff = method == "POST", 2 ** attempt
        log = dict(method=method, path=path, key=kind, scopes=sorted(store.KEY_SCOPES[kind]), attempt=attempt,
                   sent_bytes=len(data or b""))
        try:
            status, headers, raw = self.transport(req, config.HTTP_TIMEOUT)
        except OSError as e:                            # includes URLError, timeouts and TLS errors
            why = redact(clean(str(getattr(e, "reason", e))))[0][:200]
            log_event("octohall_call", **log, status=None, error="network_error")
            return OctoHallError("network_error", f"no answer from OctoHall: {why}", unsure=write, same_key=True), backoff
        try:
            answer = json.loads(raw) if len(raw) <= MAX_BYTES else None
        except ValueError:
            answer = None
        ok = 200 <= status < 300
        fallback = "redirect_refused" if 300 <= status < 400 else "bad_answer" if ok else f"http_{status}"
        code = "" if ok and isinstance(answer, dict) else fallback
        detail = ""
        if not ok and isinstance(answer, dict):
            given = answer.get("code")
            code = given if isinstance(given, str) and re.fullmatch(r"[a-z0-9_]{1,60}", given) else fallback
            detail = redact(clean(str(answer.get("detail") or answer.get("title") or "")))[0][:300]
        log_event("octohall_call", **log, status=status, received_bytes=len(raw), error=code or None)
        if ok and isinstance(answer, dict):
            return answer, 0
        nothing_done = code in ("writes_paused", "rate_limited")
        in_progress = code == "idempotency_key_in_progress"
        retry = status == 429 or status >= 500 or in_progress
        unsure = write and not nothing_done and (status >= 500 or in_progress or ok or status < 400
                                                 or code == "idempotency_key_unverifiable")
        try:
            wait = max(1, int(headers.get("Retry-After") or backoff))
        except (TypeError, ValueError):
            wait = MAX_WAIT + 1                         # a date or nonsense: don't guess, stop
        message = f"OctoHall answered {status} {code}" + (f": {detail}" if detail else "")
        if retry and wait > MAX_WAIT:
            message += f" (it asks to wait {wait} seconds or more; try again later)"
        return OctoHallError(code, message, status, unsure=unsure, same_key=retry), wait



_client: Client | None = None


def get_client() -> Client:
    global _client
    if _client is None:
        _client = Client()
    return _client
