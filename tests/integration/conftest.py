"""Integration fixtures: the Lambda handler with its real wiring.

The handler, the flows and the real :class:`WorkerApi` run as deployed;
only the edges are stood in for. api-deejaytools is a respx router that
answers the client's real HTTP requests, and Drive is the in-memory
FakeDrive behind the real ``default_drive``. SSM is not read.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
import respx

from deejaytools_worker_cog import api_client, jobs, worker
from tests.unit.fakes import FakeDrive

#: The base URL tests/conftest.py pins for api-deejaytools.
API_BASE_URL = "https://deejaytools.example"


@pytest.fixture(autouse=True)
def _no_ssm_or_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """Settings come from the pinned environment; retries do not sleep."""
    monkeypatch.setattr(worker, "load_secrets", lambda **_: None)
    monkeypatch.setattr(api_client, "BACKOFF_SECONDS", 0.0)


@pytest.fixture
def api() -> Iterator[respx.MockRouter]:
    """api-deejaytools' worker routes. Every request must match a route
    the test declares; one that matches none fails the test."""
    with respx.mock(base_url=API_BASE_URL, assert_all_called=False) as router:
        yield router


@pytest.fixture
def drive(monkeypatch: pytest.MonkeyPatch) -> FakeDrive:
    """The Drive the handler's flows get, under the pinned root folder."""
    fake = FakeDrive()
    monkeypatch.setattr(jobs.drive_ops, "drive_facade", lambda: fake)
    return fake
