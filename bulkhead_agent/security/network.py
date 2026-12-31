"""
Which hosts this process may contact at all.

Normally any public host is possible (the policy and you decide per request). A locked
profile (config.LOCKED_PROFILES) has a fixed list instead, checked here in code before
the host name is even looked up, so nothing in a policy file or a prompt can widen it.

One exception: installing an OctoHall skill version needs GitHub's raw file host. It's
opened with `extra_host()` only while that command downloads, and only in that thread.
"""

import contextlib
from contextvars import ContextVar

from .. import config

SKILL_HOST = "raw.githubusercontent.com"
_extra: ContextVar[frozenset] = ContextVar("extra_hosts", default=frozenset())


class HostNotAllowed(ValueError):
    pass


def check_host(host: str) -> None:
    """Raise HostNotAllowed unless this profile may contact the host."""
    if config.NET_ALLOW_HOSTS is None:
        return
    if (host or "").lower() not in config.NET_ALLOW_HOSTS | _extra.get():
        raise HostNotAllowed(f"'{host}' is not on the {config.PROFILE or 'current'} profile's host list")


@contextlib.contextmanager
def extra_host(host: str):
    """Allow one more host inside this `with` block (used only by `bulkhead-agent octohall install` and `diff`)."""
    token = _extra.set(_extra.get() | {host})
    try:
        yield
    finally:
        _extra.reset(token)
