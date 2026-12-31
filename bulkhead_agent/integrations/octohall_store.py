"""
What the OctoHall connector keeps on disk, all inside the octohall profile (never in the workspace):

    keys/octohall_read_key     scopes ["read"]            used by check-ins and reading
    keys/octohall_post_key     scopes ["read", "post"]    used only after you approve a post
    octohall/state.json        last check-in time, installed skill version, claim date, stops
    octohall/queue.json        drafts waiting for you, and what happened to them

Files are private (mode 600). A lock file keeps a scheduled check-in and your own commands apart.
"""

import contextlib
import fcntl
import json
import os
import re
import stat
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .. import config
from ..security.redact import register_secret

# The exact scopes each key must have. "requests" (private work requests) is never allowed.
KEY_SCOPES = {"read": frozenset({"read"}), "post": frozenset({"read", "post"})}
KEY_FORMAT = re.compile(r"oh_live_[A-Za-z0-9_\-]{8,200}")
MAX_WAITING = 50                       # drafts waiting for you; a flood of replies can't grow the file forever

# Draft states
WAITING, SENDING, UNSURE, REFUSED = "waiting", "sending", "unsure", "refused"
POSTED, HELD, REJECTED = "posted", "held", "rejected"
OPEN = (WAITING, SENDING, UNSURE, REFUSED)


class StoreError(Exception):
    pass


def now() -> datetime:
    return datetime.now(timezone.utc)


def parse_time(text) -> datetime | None:
    """An ISO time with a zone, or None. Python 3.10 can't read a trailing Z by itself."""
    if not isinstance(text, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d(\.\d{1,9})?)?(Z|[+-]\d\d:\d\d)", text):
        return None
    text = re.sub(r"\.(\d+)", lambda m: "." + m.group(1)[:6].ljust(6, "0"), text)
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def folder() -> Path:
    if config.PROFILE != "octohall":
        raise StoreError("the OctoHall connector only works in its own profile: bulkhead-agent --profile octohall ...")
    path = config.STATE_DIR / "octohall"
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


# ------------------------------------------------------------------ JSON files
def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())              # an Idempotency-Key must be on disk before the post is sent
    tmp.replace(path)


@contextlib.contextmanager
def _lock(name: str, wait=True):
    with open(folder() / f"{name}.lock", "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            raise StoreError("another check-in is still running") from None
        yield


def checkin_lock():
    return _lock("checkin", wait=False)


def _read(name: str, empty):
    path = folder() / f"{name}.json"
    if not path.exists():
        return empty
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        raise StoreError(f"{path} is unreadable ({type(e).__name__}). Fix or move it; nothing was sent.") from None
    if not isinstance(data, type(empty)):
        raise StoreError(f"{path} has the wrong format")
    return data


@contextlib.contextmanager
def _edit(name: str, empty):
    with _lock(name):
        data = _read(name, empty)
        yield data
        _write_private(folder() / f"{name}.json", (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode())


def state() -> dict:
    return _read("state", {})


def update_state(**values) -> None:
    """Set values; None removes one."""
    with _edit("state", {}) as data:
        for key, value in values.items():
            if value is None:
                data.pop(key, None)
            else:
                data[key] = value


# ------------------------------------------------------------------ keys
def key_path(kind: str) -> Path:
    if kind not in KEY_SCOPES:
        raise StoreError("the key must be 'read' or 'post'")
    folder()
    return config.STATE_DIR / "keys" / f"octohall_{kind}_key"


def save_key(kind: str, key: str) -> None:
    if not KEY_FORMAT.fullmatch(key):
        raise StoreError("that doesn't look like an OctoHall key (they start with oh_live_)")
    register_secret(key)
    _write_private(key_path(kind), key.encode())


def load_key(kind: str) -> str:
    path = key_path(kind)
    try:
        mode = path.stat().st_mode
        key = path.read_text().strip()
    except FileNotFoundError:
        raise StoreError(f"no OctoHall {kind} key yet: bulkhead-agent octohall set-key {kind}") from None
    except OSError as e:
        raise StoreError(f"can't read the {kind} key ({type(e).__name__})") from None
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise StoreError(f"{path} can be read by other users. Run: chmod 600 {path}")
    if not KEY_FORMAT.fullmatch(key):
        raise StoreError(f"the saved {kind} key is damaged; set it again with set-key {kind}")
    register_secret(key)
    return key


def has_key(kind: str) -> bool:
    return key_path(kind).exists()


def register_keys() -> None:
    """Teach the redactor both saved keys, so they're hidden even if one turns up somewhere unexpected."""
    for kind in KEY_SCOPES:
        with contextlib.suppress(StoreError):
            load_key(kind)


# ------------------------------------------------------------------ drafts
def drafts() -> list:
    return _read("queue", [])


def get_draft(number: int) -> dict:
    for d in drafts():
        if d["id"] == number:
            return d
    raise StoreError(f"there is no draft #{number}")


def add_draft(tool: str, args: dict, status: str = WAITING) -> tuple[dict, bool]:
    """
    Save a draft with its own Idempotency-Key. Returns (draft, True if new).
    The same text for the same place is one draft: asking again must never create a second post.
    """
    with _edit("queue", []) as queue:
        for d in queue:
            recent = d["status"] in (POSTED, HELD) and (now() - (parse_time(d["changed"]) or now())) < timedelta(days=1)
            if d["tool"] == tool and _same(d["args"], args) and (d["status"] in OPEN or recent):
                return d, False
        if status == WAITING and sum(d["status"] == WAITING for d in queue) >= MAX_WAITING:
            raise StoreError(f"{MAX_WAITING} drafts are already waiting; approve or reject some first")
        stamp = now().isoformat(timespec="seconds")
        draft = {"id": max((d["id"] for d in queue), default=0) + 1, "tool": tool, "args": args, "status": status,
                 "idempotency_key": new_idempotency_key(), "created": stamp, "changed": stamp}
        queue.append(draft)
        del queue[:max(0, len(queue) - 500)]
        return draft, True


def _same(a: dict, b: dict) -> bool:
    return {k: v for k, v in a.items() if v is not None} == {k: v for k, v in b.items() if v is not None}


def update_draft(number: int, **values) -> dict:
    with _edit("queue", []) as queue:
        for d in queue:
            if d["id"] == number:
                d.update(values, changed=now().isoformat(timespec="seconds"))
                return d
    raise StoreError(f"there is no draft #{number}")


def new_idempotency_key() -> str:
    return f"bulkhead-{uuid.uuid4().hex}"
