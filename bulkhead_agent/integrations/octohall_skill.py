"""
Pinning OctoHall's skill files.

    bulkhead-agent octohall diff --version X.Y.Z       download, verify, show what changed; nothing is switched
    bulkhead-agent octohall install --version X.Y.Z    the same, then use that version

Bulkhead never follows these files: its calls are hard-coded, and no prompt includes them. They're kept
for YOU to read, and the installed version number is sent with each check-in. There is no self-update.

The files come from the version's Git tag and are compared with that version's published SHA-256 list.
Both live in the same GitHub repo, so a match proves the files are the published ones, not that they're safe.
"""

import difflib
import hashlib
import os
import re
import urllib.error
import urllib.request
from pathlib import Path

from .. import __version__, config
from ..security.audit import log_event
from ..security.network import SKILL_HOST, extra_host
from ..tools.base import ToolError
from ..tools.web import check_url
from . import octohall_store as store
from .octohall_client import _NoRedirects
from .octohall_text import clean

FILES = ("SKILL.md", "heartbeat.md", "payments.md", "updates.md")
BASE = f"https://{SKILL_HOST}/octohall/skills/refs"
MAX_FILE = 500_000


class SkillError(Exception):
    pass


def fetch(url: str) -> bytes:
    """One public file, without any key and without following redirects."""
    try:
        check_url(url)
        req = urllib.request.Request(url, headers={"User-Agent": f"Bulkhead-agent/{__version__}"})
        with urllib.request.build_opener(_NoRedirects).open(req, timeout=config.HTTP_TIMEOUT) as resp:
            data = resp.read(MAX_FILE + 1)
    except ToolError as e:
        raise SkillError(str(e)) from None
    except urllib.error.HTTPError as e:
        raise SkillError(f"GitHub answered {e.code} for {url}") from None
    except OSError as e:
        raise SkillError(f"couldn't download {url}: {getattr(e, 'reason', e)}") from None
    if len(data) > MAX_FILE:
        raise SkillError(f"{url} is too large")
    return data


def number(version: str) -> tuple:
    if not re.fullmatch(r"\d{1,3}\.\d{1,3}\.\d{1,3}", version):
        raise SkillError("the version must look like 0.55.0")
    return tuple(int(n) for n in version.split("."))


def path_of(version: str) -> Path:
    number(version)
    return store.folder() / "skill" / version


def _checksums(data: bytes) -> dict:
    lines = [re.fullmatch(r"([0-9a-f]{64})  ([A-Za-z]+\.md)", x) for x in data.decode("utf-8", "replace").splitlines()]
    sums = {m.group(2): m.group(1) for m in lines if m}
    if len(lines) != len(FILES) or set(sums) != set(FILES):
        raise SkillError("the checksum list doesn't name exactly the four skill files; refused")
    return sums


def download(version: str) -> Path:
    """Fetch and verify a version into its own read-only folder. Doesn't switch to it."""
    target = path_of(version)
    with extra_host(SKILL_HOST):
        sums = _checksums(fetch(f"{BASE}/heads/main/checksums/{version}.sha256"))
        files = {name: fetch(f"{BASE}/tags/v{version}/skills/octohall/{name}") for name in FILES}
    for name, data in files.items():
        if hashlib.sha256(data).hexdigest() != sums[name]:
            log_event("octohall_skill_refused", version=version, file=name, reason="checksum mismatch")
            raise SkillError(f"{name} does NOT match its published checksum. Refused; nothing was installed.")
    if not re.search(rf'(?m)^  version: "{re.escape(version)}"$', files["SKILL.md"].decode("utf-8", "replace")[:4000]):
        raise SkillError(f"SKILL.md doesn't say it is version {version}. Refused.")
    target.mkdir(parents=True, exist_ok=True)
    os.chmod(target, 0o700)
    for name, data in files.items():
        tmp = target / (name + ".tmp")
        tmp.unlink(missing_ok=True)
        tmp.write_bytes(data)
        os.chmod(tmp, 0o400)
        tmp.replace(target / name)
    log_event("octohall_skill_verified", version=version, sha256=sums)
    return target


def installed() -> str | None:
    return store.state().get("skill_version")


def activate(version: str) -> None:
    current = installed()
    if current and number(version) < number(current):
        raise SkillError(f"{version} is older than the installed {current}. Refused.")
    store.update_state(skill_version=version)
    log_event("octohall_skill_installed", version=version, previous=current)


def diff(old: str, new: str) -> str:
    lines: list = []
    for name in FILES:
        a = clean((path_of(old) / name).read_text(errors="replace")).splitlines()
        b = clean((path_of(new) / name).read_text(errors="replace")).splitlines()
        lines += difflib.unified_diff(a, b, f"{old}/{name}", f"{new}/{name}", lineterm="", n=2)
    return "\n".join(lines)
