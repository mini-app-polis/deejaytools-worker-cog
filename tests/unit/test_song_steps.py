"""The song steps: claim, download, measure, report. FFmpeg is stood in for;
the measurements themselves are tests/unit/test_audio.py's."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from mini_app_polis.deadline import RunDeadlineReached
from mini_app_polis.pipeline_status import RunReport

from deejaytools_worker_cog import audio, jobs, song_steps
from deejaytools_worker_cog.api_client import LeaseLost, NotHandedToWorker
from tests.unit.fakes import (
    FakeApi,
    FakeDrive,
    audio_check_claim,
    mp3_bytes,
    song_build_claim,
    song_claim,
    wav_bytes,
    waveform_claim,
)


def _drive(fake: FakeDrive) -> jobs.Drive:
    return jobs.Drive(facade=lambda: fake, root=lambda: "root", to_trash=False)


def _report() -> RunReport:
    return RunReport(flow_name="f", repo="deejaytools-worker-cog", run_id="r")


def _song_file(content: bytes) -> FakeDrive:
    fake = FakeDrive()
    fake.add("root", "song.mp3", folder=False, id="f1", content=content)
    return fake


def _lost() -> LeaseLost:
    return LeaseLost(409, "LEASE_LOST", "gone")


# --- song lengths ------------------------------------------------------------


def test_a_song_length_is_read_and_completed_until_none_is_due() -> None:
    api = FakeApi(song_claims={"song-lengths": [song_claim(), None]})
    report = _report()

    song_steps.run_song_lengths(api, _drive(_song_file(wav_bytes())), report)

    assert api.calls == [
        ("claim_song", "song-lengths"),
        ("complete_song", "c1", 100),
        ("claim_song", "song-lengths"),
    ]
    assert report.severity == "SUCCESS"


def test_headers_with_no_length_fail_the_song() -> None:
    api = FakeApi(song_claims={"song-lengths": [song_claim()]})
    report = _report()

    song_steps.run_song_lengths(api, _drive(_song_file(b"not audio")), report)

    assert ("fail_song", "song-lengths", "c1", "the file's headers give no length") in (
        api.calls
    )
    assert report.severity != "SUCCESS"


def test_a_download_drive_refuses_fails_the_song() -> None:
    fake = _song_file(mp3_bytes())
    fake.fail["download_file_bytes"] = RuntimeError("drive 500")
    api = FakeApi(song_claims={"song-lengths": [song_claim()]})

    song_steps.run_song_lengths(api, _drive(fake), _report())

    fail = next(c for c in api.calls if c[0] == "fail_song")
    assert fail[:3] == ("fail_song", "song-lengths", "c1")
    assert fail[3].startswith("download failed: ") and "drive 500" in fail[3]


# --- audio checks --------------------------------------------------------------


def _measured(**fields: Any) -> audio.AudioMeasurement:
    values: dict[str, Any] = {
        "codec": "mp3",
        "container": "mp3",
        "sample_rate_hz": 48000,
        "bitrate_bps": 320000,
        "channels": 2,
        "duration_s": 0.52,
        "integrated_lufs": -16.0,
        "true_peak_dbtp": -1.5,
        "max_short_term_lufs": -14.0,
        "loudness_range_lu": 3.0,
        "waveform_peaks": (0.5, 0.25),
        "waveform_rms": (0.3, 0.1),
    }
    return audio.AudioMeasurement(**{**values, **fields})


@pytest.fixture
def measured_files(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, bytes, int]]:
    """Stand in for FFmpeg: record each file measured (its name, bytes and
    the points asked for) and answer with :func:`_measured`."""
    seen: list[tuple[str, bytes, int]] = []

    def measure(path: Path, *, peaks: int = 0) -> audio.AudioMeasurement:
        seen.append((path.name, path.read_bytes(), peaks))
        return _measured()

    monkeypatch.setattr(audio, "measure_file", measure)
    return seen


def test_an_audio_check_is_measured_and_completed_with_every_value(
    measured_files: list[tuple[str, bytes, int]],
) -> None:
    data = mp3_bytes()
    api = FakeApi(song_claims={"audio-checks": [audio_check_claim()]})

    song_steps.run_audio_checks(api, _drive(_song_file(data)), _report())

    assert measured_files == [("song.mp3", data, 2)]
    _, claim_id, result = next(c for c in api.calls if c[0] == "complete_song")
    assert claim_id == "c1"
    assert result.model_dump() == {
        "extension": "mp3",
        "codec": "mp3",
        "container": "mp3",
        "sample_rate_hz": 48000,
        "bit_depth": None,
        "bitrate_bps": 320000,
        "channels": 2,
        "duration_s": 0.52,
        "integrated_lufs": -16.0,
        "true_peak_dbtp": -1.5,
        "max_short_term_lufs": -14.0,
        "loudness_range_lu": 3.0,
        "waveform_peaks": [0.5, 0.25],
        "waveform_rms": [0.3, 0.1],
        "error": None,
    }


def test_the_claims_extension_names_the_file(
    measured_files: list[tuple[str, bytes, int]],
) -> None:
    api = FakeApi(song_claims={"audio-checks": [audio_check_claim(extension="wav")]})
    song_steps.run_audio_checks(api, _drive(_song_file(mp3_bytes())), _report())
    assert measured_files[0][0] == "song.wav"


def test_bytes_of_no_known_format_are_measured_as_bin(
    measured_files: list[tuple[str, bytes, int]],
) -> None:
    api = FakeApi(song_claims={"audio-checks": [audio_check_claim()]})
    song_steps.run_audio_checks(api, _drive(_song_file(b"OggS" + bytes(20))), _report())
    assert measured_files[0][0] == "song.bin"
    result = next(c for c in api.calls if c[0] == "complete_song")[2]
    assert result.extension is None


def test_a_measurement_that_failed_is_completed_with_its_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    failed = audio.AudioMeasurement(
        container="mp4", error="the file has no audio stream"
    )
    monkeypatch.setattr(audio, "measure_file", lambda *_, **__: failed)
    api = FakeApi(song_claims={"audio-checks": [audio_check_claim()]})

    song_steps.run_audio_checks(api, _drive(_song_file(mp3_bytes())), _report())

    result = next(c for c in api.calls if c[0] == "complete_song")[2]
    assert (result.container, result.error) == ("mp4", "the file has no audio stream")
    assert result.waveform_peaks is None
    assert not [c for c in api.calls if c[0] == "fail_song"]


def test_an_audio_check_whose_file_will_not_download_is_failed(
    measured_files: list[tuple[str, bytes, int]],
) -> None:
    fake = _song_file(mp3_bytes())
    fake.fail["download_file_bytes"] = RuntimeError("drive 404")
    api = FakeApi(song_claims={"audio-checks": [audio_check_claim()]})

    song_steps.run_audio_checks(api, _drive(fake), _report())

    assert measured_files == []
    assert [c[:3] for c in api.calls if c[0] == "fail_song"] == [
        ("fail_song", "audio-checks", "c1")
    ]


# --- waveforms ---------------------------------------------------------------


def test_a_waveform_is_drawn_under_the_claims_suffix_and_completed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, int]] = []

    def draw(path: Path, peaks: int) -> audio.Waveform:
        seen.append((path.name, peaks))
        return audio.Waveform(peaks=(0.5, 0.25), rms=(0.35, 0.18))

    monkeypatch.setattr(audio, "measure_waveform", draw)
    api = FakeApi(song_claims={"waveforms": [waveform_claim(suffix=".flac")]})

    song_steps.run_waveforms(api, _drive(_song_file(mp3_bytes())), _report())

    assert seen == [("song.flac", 2)]
    assert ("complete_song", "c1", [0.5, 0.25], [0.35, 0.18]) in api.calls


def test_a_waveform_ffmpeg_cannot_decode_is_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(audio, "measure_waveform", lambda *_: None)
    api = FakeApi(song_claims={"waveforms": [waveform_claim()]})

    song_steps.run_waveforms(api, _drive(_song_file(mp3_bytes())), _report())

    assert (
        "fail_song",
        "waveforms",
        "c1",
        "ffmpeg could not decode the file's waveform",
    ) in api.calls


# --- song builds -------------------------------------------------------------


def test_a_song_build_is_tagged_uploaded_recorded_shared_and_completed() -> None:
    fake = FakeDrive()
    folder = fake.add("root", "Novice", id="d1")
    api = FakeApi(
        song_claims={"song-builds": [song_build_claim(), None]},
        build_bytes={"b1": mp3_bytes()},
    )
    report = _report()

    song_steps.run_song_builds(api, _drive(fake), report)

    uploaded = [i for i, n in fake.nodes.items() if folder in n.parents]
    assert len(uploaded) == 1
    node = fake.nodes[uploaded[0]]
    assert node.name == "Ann & Bob - Novice.mp3"
    assert node.app_properties == {"deejaytools_song_id": "s1"}
    assert node.content != mp3_bytes()
    assert node.permissions == [
        ("ann@example.com", "reader"),
        ("bob@example.com", "reader"),
    ]
    duration = audio.read_duration_ms(mp3_bytes())
    assert duration is not None
    assert api.calls == [
        ("claim_song", "song-builds"),
        ("renew", "b1"),
        ("build_bytes", "b1"),
        ("renew", "b1"),
        ("record_file", "b1", uploaded[0]),
        ("complete_song", "b1", duration),
        ("claim_song", "song-builds"),
    ]
    assert report.severity == "SUCCESS"


def test_a_build_with_its_file_recorded_is_never_uploaded_again() -> None:
    fake = FakeDrive()
    fake.add("root", "song.mp3", folder=False, id="f9")
    api = FakeApi(
        song_claims={"song-builds": [song_build_claim(drive_file_id="f9"), None]}
    )

    song_steps.run_song_builds(api, _drive(fake), _report())

    assert "upload_bytes" not in [c[0] for c in fake.calls]
    assert api.calls[1:3] == [
        ("complete_song", "b1", None),
        ("claim_song", "song-builds"),
    ]
    assert fake.nodes["f9"].permissions == [
        ("ann@example.com", "reader"),
        ("bob@example.com", "reader"),
    ]


def test_a_build_shares_the_file_the_api_kept() -> None:
    fake = FakeDrive()
    fake.add("root", "Novice", id="d1")
    fake.add("root", "kept.mp3", folder=False, id="kept")
    api = FakeApi(
        song_claims={"song-builds": [song_build_claim(share_with=["ann@example.com"])]},
        build_bytes={"b1": mp3_bytes()},
        kept_file="kept",
    )

    song_steps.run_song_builds(api, _drive(fake), _report())

    assert fake.nodes["kept"].permissions == [("ann@example.com", "reader")]


def test_a_refused_share_still_completes_the_build() -> None:
    fake = FakeDrive()
    fake.add("root", "song.mp3", folder=False, id="f9")
    fake.refuse["ann@example.com"] = RuntimeError("invalidSharingRequest")
    api = FakeApi(song_claims={"song-builds": [song_build_claim(drive_file_id="f9")]})
    report = _report()

    song_steps.run_song_builds(api, _drive(fake), report)

    assert ("complete_song", "b1", None) in api.calls
    assert report.severity == "SUCCESS"


def test_an_upload_drive_refuses_fails_the_build_with_its_message() -> None:
    fake = FakeDrive()
    fake.add("root", "Novice", id="d1")
    fake.fail["upload_bytes"] = RuntimeError("drive 503")
    api = FakeApi(
        song_claims={"song-builds": [song_build_claim()]},
        build_bytes={"b1": mp3_bytes()},
    )
    report = _report()

    song_steps.run_song_builds(api, _drive(fake), report)

    assert ("fail_song", "song-builds", "b1", "drive 503") in api.calls
    assert not [c for c in api.calls if c[0] in ("record_file", "complete_song")]
    assert report.severity != "SUCCESS"


def test_a_build_whose_lease_was_lost_before_the_upload_is_skipped() -> None:
    fake = FakeDrive()
    api = FakeApi(
        song_claims={"song-builds": [song_build_claim(), None]},
        raise_on={"renew": _lost()},
    )
    report = _report()

    song_steps.run_song_builds(api, _drive(fake), report)

    assert [c[0] for c in api.calls] == ["claim_song", "renew", "claim_song"]
    assert "upload_bytes" not in [c[0] for c in fake.calls]
    assert report.severity == "SUCCESS"


def test_song_builds_not_handed_to_the_worker_end_quietly() -> None:
    off = NotHandedToWorker(409, "NOT_HANDED_TO_WORKER", "off")
    api = FakeApi(song_claims={"song-builds": [off]})
    report = _report()

    song_steps.run_song_builds(api, _drive(FakeDrive()), report)

    assert api.calls == [("claim_song", "song-builds")]
    assert report.severity == "SUCCESS"


# --- the claim loop ------------------------------------------------------------


def test_a_step_not_handed_to_the_worker_ends_quietly() -> None:
    off = NotHandedToWorker(409, "NOT_HANDED_TO_WORKER", "off")
    api = FakeApi(song_claims={"waveforms": [off]})
    report = _report()

    song_steps.run_waveforms(api, _drive(FakeDrive()), report)

    assert api.calls == [("claim_song", "waveforms")]
    assert report.severity == "SUCCESS"


def test_a_completion_whose_lease_was_lost_is_skipped() -> None:
    api = FakeApi(
        song_claims={"song-lengths": [song_claim(), None]},
        raise_on={"complete_song": _lost()},
    )
    report = _report()

    song_steps.run_song_lengths(api, _drive(_song_file(wav_bytes())), report)

    assert [c[0] for c in api.calls] == ["claim_song", "complete_song", "claim_song"]
    assert report.severity == "SUCCESS"


def test_a_failure_whose_lease_was_lost_is_skipped() -> None:
    api = FakeApi(
        song_claims={"song-lengths": [song_claim()]},
        raise_on={"fail_song": _lost()},
    )
    report = _report()

    song_steps.run_song_lengths(api, _drive(_song_file(b"junk")), report)

    assert report.severity == "SUCCESS"


def test_no_claim_is_made_with_the_run_nearly_out_of_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        jobs, "remaining_seconds", lambda: jobs.CLAIM_RESERVE_SECONDS - 1
    )
    api = FakeApi(song_claims={"song-lengths": [song_claim()]})

    song_steps.run_song_lengths(api, _drive(FakeDrive()), _report())

    assert api.calls == []


def test_running_out_of_time_mid_song_is_not_the_songs_failure() -> None:
    fake = _song_file(wav_bytes())
    fake.fail["download_file_bytes"] = RunDeadlineReached("late")
    api = FakeApi(song_claims={"song-lengths": [song_claim()]})

    with pytest.raises(RunDeadlineReached):
        song_steps.run_song_lengths(api, _drive(fake), _report())

    assert not [c for c in api.calls if c[0] == "fail_song"]
