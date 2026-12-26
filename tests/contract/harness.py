"""Plumbing for the live contract suite: the guards that keep it on the
development API, and the wait for that API to wake."""

from __future__ import annotations

import time
from urllib.parse import urlsplit

import httpx

#: The development API, and an API on this machine. No other host is called.
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1"})
ALLOWED_HOSTS = LOCAL_HOSTS | {"api-dev.deejaytools.com"}

#: What a development key starts with; a production key never does.
DEV_KEY_PREFIX = "dev_"

READY_DEADLINE_SECONDS = 180.0


def check_target(url: str, key: str) -> str:
    """The API's base URL, once the host and the key are both development's."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if host not in ALLOWED_HOSTS:
        raise RuntimeError(
            f"Refusing to run against {host or url!r}: the live contract suite "
            f"calls only {', '.join(sorted(ALLOWED_HOSTS))}."
        )
    if parts.scheme != "https" and host not in LOCAL_HOSTS:
        raise RuntimeError(f"CONTRACT_API_URL must be https, got {parts.scheme!r}.")
    if not key.startswith(DEV_KEY_PREFIX):
        raise RuntimeError(
            "CONTRACT_SUITE_API_KEY is not a development key "
            f"({DEV_KEY_PREFIX}…); refusing to run."
        )
    return f"{parts.scheme}://{parts.netloc}"


def wait_until_ready(base_url: str) -> None:
    """Wait for the development API, which sleeps when idle: the first
    requests after a wake can hang or answer 5xx."""
    give_up_at = time.monotonic() + READY_DEADLINE_SECONDS
    delay = 1.0
    while True:
        try:
            response = httpx.get(f"{base_url}/health", timeout=30.0)
        except httpx.TransportError as exc:
            last = f"{type(exc).__name__}: {exc}"
        else:
            if response.status_code < 500:
                return
            last = f"HTTP {response.status_code}"
        if time.monotonic() + delay > give_up_at:
            raise RuntimeError(f"{base_url} was not ready (last: {last})")
        time.sleep(delay)
        delay = min(delay * 2, 15.0)
