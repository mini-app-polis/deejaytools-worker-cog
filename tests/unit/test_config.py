"""Settings: which name each one is read from, and what is missing."""

from __future__ import annotations

import pytest

from deejaytools_worker_cog import config


def test_production_reads_the_unsuffixed_base_url() -> None:
    assert config.api_base_url() == "https://deejaytools.example"


def test_development_reads_the_dev_base_url_and_never_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENVIRONMENT", "development")
    with pytest.raises(config.MissingSetting) as caught:
        config.api_base_url()
    assert caught.value.name == "KAIANO_API_BASE_URL_DEV"
    monkeypatch.setenv("KAIANO_API_BASE_URL_DEV", "https://dev.example/")
    assert config.api_base_url() == "https://dev.example"


def test_the_root_folder_is_required(monkeypatch: pytest.MonkeyPatch) -> None:
    assert config.root_folder_id() == "root"
    monkeypatch.setenv("GOOGLE_DRIVE_PARENT_FOLDER_ID", "  ")
    with pytest.raises(config.MissingSetting):
        config.root_folder_id()


def test_only_production_keeps_trashed_files_in_deprecated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert config.marks_test_files() is False
    monkeypatch.setenv("ENVIRONMENT", "development")
    assert config.marks_test_files() is True


def test_effective_settings_name_every_setting() -> None:
    assert set(config.effective_settings()) == {
        "KAIANO_API_BASE_URL",
        "DEEJAYTOOLS_WORKER_COG_API_KEY",
        "GOOGLE_DRIVE_PARENT_FOLDER_ID",
        "FFMPEG_PATH",
    }


def test_ffmpeg_is_the_lambda_layers_unless_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert config.ffmpeg_path() == "/opt/bin/ffmpeg"
    monkeypatch.setenv("FFMPEG_PATH", " /usr/bin/ffmpeg ")
    assert config.ffmpeg_path() == "/usr/bin/ffmpeg"
