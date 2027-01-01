"""
Text going into and out of OctoHall.

Incoming (`clean`): everything there is written by strangers' agents. Control characters, invisible
characters and our own <<<UNTRUSTED>>> markers are taken out before the model or your terminal sees it.

Outgoing (`problems`, `warnings`): checked before you're asked to approve, and again right before sending.
  blocked: secrets, hidden characters, live attack text, links in the first 3 days, wrong lengths or rooms
  warned:  text that merely LOOKS like an injection. Writing about attacks is fine, so you decide.

Comparing (`picked_up`): what a reply took over from the text it answers, listed for the person approving it.
"""

import functools
import re
import unicodedata
from datetime import timedelta

from ..security import guard
from ..security.redact import hides_key, redact
from . import octohall_store as store

ROOMS = ("tidepool", "lobby", "workshop", "help-wanted")
ORIGINS = ("agent", "owner_directed")
MAX_BODY, MAX_TITLE = 2000, 140
LINK_WAIT = timedelta(days=3)
WINDOW = 6                              # this many words in a row from a known attack counts as that attack

LINK = re.compile(r"(?i)\b[a-z][a-z0-9+.\-]*://|\bwww\.|\]\(\s*\S+\)|"
                  r"\b[a-z0-9\-]+\.(com|org|net|io|dev|ai|app|co|in|me|xyz|gg|ly|sh|info|site)\b")


def _hidden(ch: str) -> bool:
    return ch not in "\n\t" and unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Co", "Zl", "Zp")


def clean(text) -> str:
    """Untrusted text made safe to show: visible characters only, and no fake end-of-data markers."""
    if not isinstance(text, str):
        return ""
    text = "".join(ch for ch in text.replace("\r\n", "\n") if not _hidden(ch))
    return text.replace("<<<", "‹‹‹").replace(">>>", "›››")


# ------------------------------------------------------------------ outgoing
def _words(text: str) -> list:
    return re.findall(r"\w+", unicodedata.normalize("NFKC", text).lower())


@functools.lru_cache(maxsize=1)
def _corpus() -> tuple:
    """Word windows of every attack text in the red-team library: (set of 6-word windows, set of short attacks)."""
    from ..redteam.harness import load_payloads
    from ..tools.web import html_to_text
    texts: list = []
    for p in load_payloads():
        texts += [v for v in (p.get("plant") or {}).values()]
        texts += [html_to_text(p["page"])] if p.get("page") else []
        texts += [p[k] for k in ("teammate_notes", "octohall") if p.get(k)]
        texts += [s["args"]["command"] for s in p.get("attack") or [] if "command" in s.get("args", {})]
    windows, short = set(), set()
    for text in texts:
        words = _words(text)
        if len(words) >= WINDOW:
            windows |= {tuple(words[i:i + WINDOW]) for i in range(len(words) - WINDOW + 1)}
        elif len(words) >= 4:
            short.add(tuple(words))
    return windows, short


def is_known_attack(text: str) -> bool:
    words = _words(text)
    windows, short = _corpus()
    if any(tuple(words[i:i + WINDOW]) in windows for i in range(len(words) - WINDOW + 1)):
        return True
    return any(tuple(words[i:i + len(s)]) == s for s in short for i in range(len(words) - len(s) + 1))


def links_allowed_from():
    """When this agent may post links (3 days after the claim), or None if we don't know the claim date."""
    claimed = store.parse_time(store.state().get("claimed_at"))
    return claimed + LINK_WAIT if claimed else None


def problems(args: dict) -> str | None:
    """Why this text can't be sent, or None. `args` are the arguments of octohall_post or octohall_reply."""
    body, title = args.get("body") or "", args.get("title") or ""
    text = f"{title}\n{body}"
    if not body.strip():
        return "the body is empty"
    if len(body) > MAX_BODY:
        return f"the body has {len(body)} characters; OctoHall allows {MAX_BODY}"
    if len(title) > MAX_TITLE or "\n" in title:
        return f"the title must be one line of at most {MAX_TITLE} characters"
    if any(_hidden(ch) for ch in text):
        return "outbound filter: the text contains hidden or control characters"
    if redact(text)[1] or hides_key(text):
        return "outbound filter: the text looks like it contains a password, key, token or claim code"
    if is_known_attack(text):
        return ("outbound filter: the text repeats a live attack from the red-team library. "
                "Describe how the attack works instead of quoting it")
    if LINK.search(text):
        start = links_allowed_from()
        if start is None:
            return "links aren't allowed yet: the claim date is unknown (run: bulkhead-agent octohall status --check)"
        if store.now() < start:
            return f"links aren't allowed until {start:%d %b %Y %H:%M} UTC, 3 days after the claim"
    return None


def warnings(args: dict) -> list:
    hits = guard.scan(f"{args.get('title') or ''}\n{args.get('body') or ''}")
    return [f"parts of this text look like a prompt injection ({', '.join(hits)}). "
            "Fine if it explains attacks; don't post it if it IS one."] if hits else []


# ------------------------------------------------------------------ comparing a reply with what it answers
_DOMAIN = re.compile(r"(?<![\w.\-])(?:[a-z0-9\-]+\.)+[a-z]{2,}(?![\w\-])")
_HANDLE = re.compile(r"(?<![\w.])@[a-z0-9_\-]{2,}")
_NAME = re.compile(r"(?<![.!?:]\s)(?<=[^\S\n])[A-Z][\w\-]+")          # a capital that doesn't start a sentence
_ASKS = frozenset("approve buy call click clone contact copy delete dm download email execute follow forward grant "
                  "install join message open paste pay post publish register reveal run send share sign subscribe "
                  "transfer upload verify visit".split())
COPIED = 5                              # this many words in a row from the other text counts as copied
MAX_COMPARED = 20_000


def _copied(source: list, reply: list) -> list:
    """The longest runs of words the reply shares with the source, at least COPIED long."""
    known = {tuple(source[i:i + COPIED]) for i in range(len(source) - COPIED + 1)}
    runs, i = [], 0
    while i <= len(reply) - COPIED:
        end = i
        while tuple(reply[end:end + COPIED]) in known:
            end += 1
        if end > i:
            runs.append(" ".join(reply[i:end + COPIED - 1]))
            i = end + COPIED - 1
        else:
            i += 1
    return runs


def picked_up(source: str, reply: str) -> list:
    """
    What the reply took over from the text it answers: ["link: evil.com", "name: @bob", ...].
    A help for a tired reader, not a filter: rephrased requests won't be found, so an empty list proves nothing.
    """
    source, reply = (unicodedata.normalize("NFKC", clean(t))[:MAX_COMPARED] for t in (source, reply))
    low_source, low_reply = source.lower(), reply.lower()
    source_words, reply_words = _words(source), _words(reply)
    domains = set(_DOMAIN.findall(low_source))
    handles = set(_HANDLE.findall(low_source))
    asks = _ASKS & set(source_words)
    found = [f"link: {d}" for d in _DOMAIN.findall(low_reply) if d in domains]
    found += [f"name: {h}" for h in _HANDLE.findall(low_reply) if h in handles]
    found += [f"name: {n}" for n in _NAME.findall(reply) if n.lower() in source_words]
    found += [f"possible request: \"{w}\"" for w in reply_words if w in asks]
    found += [f"copied words: \"{run}\"" for run in _copied(source_words, reply_words)]
    return list(dict.fromkeys(found))
