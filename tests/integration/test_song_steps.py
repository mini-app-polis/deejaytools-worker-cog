"""The song steps end to end: an SQS event in, the real client's requests to
api-deejaytools' song routes, the song downloaded from the in-memory Drive
and measured. The FFmpeg runs use the host's ``ffmpeg`` on a short tone
this test writes, and are skipped where it is not installed."""

from __future__ import annotations

import io
import json
import math
import shutil
import subprocess
import wave
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from deejaytools_worker_cog import audio, worker
from tests.unit.fakes import FakeDrive, wav_bytes

NO_FAILURES: dict[str, list[Any]] = {"batchItemFailures": []}
FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
needs_ffmpeg = pytest.mark.skipif(FFMPEG is None, reason="ffmpeg is not installed")


def _event(type_: str, job_type: str) -> dict[str, Any]:
    body = {
        "type": type_,
        "version": 1,
        "payload": {"job_type": job_type, "song_id": "s1"},
    }
    return {
        "Records": [
            {
                "messageId": "m1",
                "body": json.dumps(body),
                "attributes": {"ApproximateReceiveCount": "1"},
            }
        ]
    }


SONG_LENGTH = _event("deejaytools.song-length", "song_length")
AUDIO_CHECK = _event("deejaytools.audio-check", "audio_check")
WAVEFORM = _event("deejaytools.waveform", "waveform")


def _data(value: Any) -> httpx.Response:
    return httpx.Response(200, json={"data": value})


def _claim(**fields: Any) -> dict[str, Any]:
    return {
        "claim_id": "c1",
        "lease_expires_at": 1,
        "song_id": "s1",
        "drive_file_id": "f1",
        **fields,
    }


def _claims(api: respx.MockRouter, step: str, claim: dict[str, Any]) -> respx.Route:
    return api.post(f"/v1/worker/{step}/claim").mock(
        side_effect=[_data({"claim": claim}), _data({"claim": None})]
    )


def _sent(route: respx.Route) -> Any:
    return json.loads(route.calls[0].request.content)


def tone_wav(*, seconds: float = 4.0, rate: int = 48000) -> bytes:
    """A 1 kHz stereo tone at half of full scale, 16-bit WAV."""
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(rate)
        frames = bytearray()
        for i in range(int(seconds * rate)):
            value = int(16384 * math.sin(2 * math.pi * 1000 * i / rate))
            frames += value.to_bytes(2, "little", signed=True) * 2
        w.writeframes(bytes(frames))
    return out.getvalue()


@pytest.fixture
def host_ffmpeg(monkeypatch: pytest.MonkeyPatch) -> str:
    """The host's FFmpeg, as the worker's ``FFMPEG_PATH``."""
    assert FFMPEG is not None
    monkeypatch.setenv("FFMPEG_PATH", FFMPEG)
    return FFMPEG


def test_a_song_length_is_read_from_the_headers_and_completed(
    api: respx.MockRouter, drive: FakeDrive
) -> None:
    drive.add("root", "song.wav", folder=False, id="f1", content=wav_bytes())
    claim = _claims(api, "song-lengths", _claim())
    complete = api.post("/v1/worker/song-lengths/c1/complete").mock(
        return_value=_data({"recorded": True})
    )

    assert worker.lambda_handler(SONG_LENGTH, None) == NO_FAILURES

    assert claim.call_count == 2
    assert _sent(complete) == {"duration_ms": 100}


def test_a_song_whose_file_will_not_download_is_failed(
    api: respx.MockRouter, drive: FakeDrive
) -> None:
    drive.add("root", "song.wav", folder=False, id="f1", content=wav_bytes())
    drive.fail["download_file_bytes"] = RuntimeError("drive 500")
    _claims(api, "song-lengths", _claim())
    fail = api.post("/v1/worker/song-lengths/c1/fail").mock(return_value=_data({}))

    assert worker.lambda_handler(SONG_LENGTH, None) == NO_FAILURES
    assert "drive 500" in _sent(fail)["error"]


def test_a_lost_lease_is_skipped_and_the_message_is_done(
    api: respx.MockRouter, drive: FakeDrive
) -> None:
    drive.add("root", "song.wav", folder=False, id="f1", content=wav_bytes())
    _claims(api, "song-lengths", _claim())
    api.post("/v1/worker/song-lengths/c1/complete").mock(
        return_value=httpx.Response(
            409, json={"error": {"code": "LEASE_LOST", "message": "taken"}}
        )
    )

    assert worker.lambda_handler(SONG_LENGTH, None) == NO_FAILURES


def test_a_step_not_handed_to_the_worker_ends_the_run_quietly(
    api: respx.MockRouter, drive: FakeDrive
) -> None:
    api.post("/v1/worker/waveforms/claim").mock(
        return_value=httpx.Response(
            409, json={"error": {"code": "NOT_HANDED_TO_WORKER", "message": "off"}}
        )
    )

    assert worker.lambda_handler(WAVEFORM, None) == NO_FAILURES
    assert drive.calls == []


def test_an_audio_check_ffmpeg_cannot_run_is_completed_with_its_error(
    api: respx.MockRouter, drive: FakeDrive, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FFMPEG_PATH", "/nonexistent/ffmpeg")
    drive.add("root", "song.wav", folder=False, id="f1", content=wav_bytes())
    _claims(api, "audio-checks", _claim(extension=None, peaks=4))
    complete = api.post("/v1/worker/audio-checks/c1/complete").mock(
        return_value=_data({"recorded": True})
    )

    assert worker.lambda_handler(AUDIO_CHECK, None) == NO_FAILURES

    sent = _sent(complete)
    assert (sent["extension"], sent["error"]) == ("wav", "ffmpeg is not installed")
    assert sent["integrated_lufs"] is None


@needs_ffmpeg
def test_an_audio_check_measures_the_file_with_ffmpeg(
    api: respx.MockRouter, drive: FakeDrive, host_ffmpeg: str
) -> None:
    drive.add("root", "song.wav", folder=False, id="f1", content=tone_wav())
    _claims(api, "audio-checks", _claim(extension="wav", peaks=8))
    complete = api.post("/v1/worker/audio-checks/c1/complete").mock(
        return_value=_data({"recorded": True})
    )

    assert worker.lambda_handler(AUDIO_CHECK, None) == NO_FAILURES

    sent = _sent(complete)
    assert sent["error"] is None
    assert {k: sent[k] for k in ("extension", "codec", "container")} == {
        "extension": "wav",
        "codec": "pcm_s16le",
        "container": "wav",
    }
    assert (sent["sample_rate_hz"], sent["bit_depth"], sent["channels"]) == (
        48000,
        16,
        2,
    )
    assert sent["bitrate_bps"] == 1536000 and sent["duration_s"] == 4.0
    # A sine at half of full scale: about -6 dBTP, and loudness a few LU
    # below that.
    assert -6.5 < sent["true_peak_dbtp"] < -5.5
    assert -12.0 < sent["integrated_lufs"] < -4.0
    assert sent["max_short_term_lufs"] is not None
    assert sent["loudness_range_lu"] is not None
    assert len(sent["waveform_peaks"]) == len(sent["waveform_rms"]) == 8
    assert all(0.45 < p <= 0.55 for p in sent["waveform_peaks"])
    assert all(0.3 < r < 0.4 for r in sent["waveform_rms"])


@needs_ffmpeg
def test_a_waveform_is_drawn_with_ffmpeg(
    api: respx.MockRouter, drive: FakeDrive, host_ffmpeg: str
) -> None:
    drive.add("root", "song.wav", folder=False, id="f1", content=tone_wav())
    _claims(api, "waveforms", _claim(suffix=".wav", peaks=5))
    complete = api.post("/v1/worker/waveforms/c1/complete").mock(
        return_value=_data({"recorded": True})
    )

    assert worker.lambda_handler(WAVEFORM, None) == NO_FAILURES

    sent = _sent(complete)
    assert len(sent["waveform_peaks"]) == len(sent["waveform_rms"]) == 5


@needs_ffmpeg
def test_a_file_ffmpeg_cannot_decode_fails_its_waveform(
    api: respx.MockRouter, drive: FakeDrive, host_ffmpeg: str
) -> None:
    drive.add("root", "song.bin", folder=False, id="f1", content=b"not audio" * 50)
    _claims(api, "waveforms", _claim(suffix=".bin", peaks=5))
    fail = api.post("/v1/worker/waveforms/c1/fail").mock(return_value=_data({}))

    assert worker.lambda_handler(WAVEFORM, None) == NO_FAILURES
    assert _sent(fail) == {"error": "ffmpeg could not decode the file's waveform"}


@pytest.mark.skipif(
    FFMPEG is None or FFPROBE is None, reason="ffmpeg and ffprobe are not installed"
)
@pytest.mark.parametrize(
    ("name", "options"),
    [
        ("song.wav", ["-c:a", "pcm_s24le", "-ar", "48000"]),
        ("song.flac", ["-sample_fmt", "s16"]),
        ("song.mp3", ["-b:a", "320k"]),
        ("song.m4a", ["-c:a", "aac"]),
    ],
)
def test_the_probe_reads_what_ffprobe_gives_the_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    options: list[str],
) -> None:
    """The values ffprobe gives the API, read without ffprobe: equal, but
    for the bitrate (whole kb/s) and the duration (hundredths)."""
    assert FFMPEG is not None and FFPROBE is not None
    monkeypatch.setenv("FFMPEG_PATH", FFMPEG)
    source = tmp_path / "tone.wav"
    source.write_bytes(tone_wav(seconds=1.0))
    path = tmp_path / name
    subprocess.run(
        [FFMPEG, "-v", "error", "-y", "-i", str(source), *options, str(path)],
        check=True,
    )
    probed = json.loads(
        subprocess.run(
            [
                FFPROBE,
                *("-v", "error", "-print_format", "json", "-show_format"),
                *("-show_streams", "-select_streams", "a:0", str(path)),
            ],
            capture_output=True,
            check=True,
        ).stdout
    )
    stream, fmt = probed["streams"][0], probed["format"]
    bits = int(stream.get("bits_per_raw_sample") or 0) or int(
        stream.get("bits_per_sample") or 0
    )
    bitrate = int(stream.get("bit_rate") or 0) or int(fmt.get("bit_rate") or 0)

    measured = audio.probe(path)

    assert (measured.codec, measured.container) == (
        stream["codec_name"],
        fmt["format_name"],
    )
    assert measured.sample_rate_hz == int(stream["sample_rate"])
    assert measured.channels == stream["channels"]
    assert measured.bit_depth == (bits or None)
    assert measured.bitrate_bps == bitrate // 1000 * 1000
    assert measured.duration_s == pytest.approx(float(fmt["duration"]), abs=0.005)
