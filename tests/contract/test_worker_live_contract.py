"""The worker's contract with api-deejaytools, against the development API.

test_worker_contract.py plays the pinned contract offline; this plays it
against the API that is deployed (TEST-016), through the same client the
worker runs, so a route, a request body or a refusal the API changes fails
here rather than in the Lambda.

Nothing it sends changes a job, a song or a lease:

  - every route is called with a key no machine holds, and refuses it with
    401 before the handler. The claim routes are called only this way: with
    the worker's key they would lease real work away from the development
    worker;
  - every pinned report (complete, fail, renew, a staged file) is sent with
    the worker's development key for a job or claim that does not exist. The
    API reads the key, then the body, then answers 409 LEASE_LOST: a moved
    route or a body it no longer accepts answers something else.

What a claim answers on success is therefore not checked here. The pinned
fixture holds both sides to it: api-deejaytools' integration tests against
Postgres, and test_worker_contract.py.

It calls only the hosts in ALLOWED_HOSTS and only with a development key
(``dev_``); anything else stops the run before a request is sent (CD-033).

Configuration, which the pipeline's contract stage and contract.yml set:
    CONTRACT_API_URL         the development API's base URL. Unset (the
                             integration stage, a plain ``uv run pytest``),
                             this module is skipped.
    CONTRACT_SUITE_API_KEY   DEEJAYTOOLS_WORKER_COG_API_KEY's development
                             value. Required once the URL is set.
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest

from deejaytools_worker_cog.api_client import LeaseLost, WorkerApi, WorkerApiError
from tests.contract.test_worker_contract import CONTRACT, _calls

API_URL = os.environ.get("CONTRACT_API_URL", "").strip()
API_KEY = os.environ.get("CONTRACT_SUITE_API_KEY", "").strip()

#: The development API, and an API on this machine. No other host is called.
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1"})
ALLOWED_HOSTS = LOCAL_HOSTS | {"api-dev.deejaytools.com"}

#: What a development key starts with; a production key never does.
DEV_KEY_PREFIX = "dev_"

#: A key no machine holds. Authentication refuses it before the handler.
UNKNOWN_KEY = "dev_contract-suite-not-a-real-key"

READY_DEADLINE_SECONDS = 180.0

#: One interaction per route, for the calls that need no particular body.
ROUTES: dict[str, dict[str, Any]] = {
    i["path"]: i for i in reversed(CONTRACT["interactions"])
}

#: Every pinned call about a job or claim the worker holds.
REPORTS = [i for i in CONTRACT["interactions"] if "{" in i["path"]]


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


@pytest.mark.parametrize(
    ("url", "key"),
    [
        ("https://api.deejaytools.com", "dev_key"),
        ("https://api-dev.deejaytools.com.example.com", "dev_key"),
        ("http://api-dev.deejaytools.com", "dev_key"),
        ("https://api-dev.deejaytools.com", "production-key"),
        ("https://api-dev.deejaytools.com", ""),
        ("", "dev_key"),
    ],
)
def test_the_live_suite_refuses_anything_but_development(url: str, key: str) -> None:
    with pytest.raises(RuntimeError):
        check_target(url, key)


def test_the_live_suite_accepts_development() -> None:
    url = "https://api-dev.deejaytools.com"
    assert check_target(f"{url}/", "dev_key") == url


live = pytest.mark.skipif(
    not API_URL, reason="CONTRACT_API_URL is not set: no development API to call"
)


@pytest.fixture(scope="module")
def base_url() -> str:
    url = check_target(API_URL, API_KEY)
    wait_until_ready(url)
    return url


@pytest.fixture(scope="module")
def worker_api(base_url: str) -> Iterator[WorkerApi]:
    api = WorkerApi(base_url, API_KEY)
    yield api
    api.close()


@pytest.fixture(scope="module")
def stranger_api(base_url: str) -> Iterator[WorkerApi]:
    api = WorkerApi(base_url, UNKNOWN_KEY)
    yield api
    api.close()


@live
@pytest.mark.parametrize("path", sorted(ROUTES))
def test_the_deployed_route_refuses_an_unknown_key(
    stranger_api: WorkerApi, path: str
) -> None:
    call = _calls(ROUTES[path].get("body", {}))[path]
    with pytest.raises(WorkerApiError) as refused:
        call(stranger_api)
    assert (refused.value.status, refused.value.code) == (401, "UNAUTHORIZED")


@live
@pytest.mark.parametrize("interaction", REPORTS, ids=lambda i: i["name"])
def test_the_deployed_api_reads_each_pinned_report(
    worker_api: WorkerApi, interaction: dict[str, Any]
) -> None:
    call = _calls(interaction.get("body", {}))[interaction["path"]]
    with pytest.raises(WorkerApiError) as refused:
        call(worker_api)
    assert type(refused.value) is LeaseLost, (
        f"{refused.value.status} {refused.value.code}: {refused.value}"
    )
