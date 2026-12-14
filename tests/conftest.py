"""Shared test setup: no test reaches SSM, Drive or a real API."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _pinned_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the settings so assertions do not depend on the host shell.

    Production by default, as the Lambda runs; tests that want the
    development path set ENVIRONMENT themselves.
    """
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("KAIANO_API_BASE_URL", "https://deejaytools.example")
    monkeypatch.setenv("DEEJAYTOOLS_WORKER_COG_API_KEY", "worker-key")
    monkeypatch.setenv("GOOGLE_DRIVE_PARENT_FOLDER_ID", "root")
    for name in (
        "SSM_PARAMETERS",
        "SSM_OPTIONAL_PARAMETERS",
        "KAIANO_API_BASE_URL_DEV",
        "FFMPEG_PATH",
    ):
        monkeypatch.delenv(name, raising=False)
