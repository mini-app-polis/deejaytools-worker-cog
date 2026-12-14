"""Measuring a song file: FFmpeg's printed output read into the values the
API stores, the waveform's arithmetic, and the length from the headers.
FFmpeg itself is never run here (tests/integration runs it)."""

from __future__ import annotations

import subprocess
from array import array
from pathlib import Path
from typing import Any

import pytest

from deejaytools_worker_cog import audio
from tests.unit.fakes import mp3_bytes, wav_bytes

MP3_SUMMARY = """\
Input #0, mp3, from 'song.mp3':
  Metadata:
    encoder         : Lavf60.16.100
  Duration: 00:03:12.35, start: 0.025057, bitrate: 322 kb/s
  Stream #0:0: Audio: mp3, 44100 Hz, stereo, fltp, 320 kb/s
    Metadata:
      encoder         : Lavc60.31
  Stream #0:1: Video: mjpeg (Baseline), yuvj420p, 500x500, 90k tbr (attached pic)
At least one output file must be specified
"""

M4A_SUMMARY = """\
Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'song.m4a':
  Metadata:
    major_brand     : M4A
  Duration: 00:00:03.00, start: 0.000000, bitrate: 221 kb/s
  Stream #0:0[0x1](und): Audio: aac (LC) (mp4a / 0x6134706D), 48000 Hz, stereo, fltp, 216 kb/s (default)
At least one output file must be specified
"""

WAV24_SUMMARY = """\
Input #0, wav, from 'song.wav':
  Duration: 00:00:12.00, bitrate: 2304 kb/s
  Stream #0:0: Audio: pcm_s24le ([1][0][0][0] / 0x0001), 48000 Hz, stereo, s32 (24 bit), 2304 kb/s
At least one output file must be specified
"""

WAV16_SUMMARY = """\
Input #0, wav, from 'song.wav':
  Duration: 00:00:03.00, bitrate: 4233 kb/s
  Stream #0:0: Audio: pcm_s16le ([1][0][0][0] / 0x0001), 44100 Hz, 5.1(side), s16, 4233 kb/s
"""

FLAC_SUMMARY = """\
Input #0, flac, from 'song.flac':
  Duration: N/A, bitrate: N/A
  Stream #0:0: Audio: flac, 44100 Hz, 2 channels, s16
"""

LOUDNESS_LOG = """\
Input #0, wav, from 'song.wav':
  Duration: 00:00:12.00, bitrate: 2304 kb/s
  Stream #0:0: Audio: pcm_s24le, 48000 Hz, stereo, s32 (24 bit), 2304 kb/s
Output #0, null, to 'pipe:':
  Stream #0:0: Audio: pcm_s16le, 48000 Hz, stereo, s16, 1536 kb/s
[Parsed_ebur128_0 @ 0x1] t: 0.1  TARGET:-23 LUFS    M:-120.7 S:-inf     I: -70.0 LUFS
[Parsed_ebur128_0 @ 0x1] t: 3.0  TARGET:-23 LUFS    M: -16.1 S: -15.8   I: -16.0 LUFS
[Parsed_ebur128_0 @ 0x1] t: 3.1  TARGET:-23 LUFS    M: -16.3 S: -16.4   I: -16.0 LUFS
[Parsed_ebur128_0 @ 0x1] Summary:

  Integrated loudness:
    I:         -16.0 LUFS
    Threshold: -26.0 LUFS

  Loudness range:
    LRA:         0.1 LU
    Threshold: -36.0 LUFS

  True peak:
    Peak:      -12.5 dBFS
"""


def _pcm(*samples: int) -> bytes:
    return array("h", samples).tobytes()


def test_an_mp3s_summary_reads_as_ffprobe_gives_it() -> None:
    measured = audio.parse_input_summary(MP3_SUMMARY)
    assert measured == audio.AudioMeasurement(
        codec="mp3",
        container="mp3",
        sample_rate_hz=44100,
        bit_depth=None,
        bitrate_bps=320000,
        channels=2,
        duration_s=192.35,
    )


def test_an_m4as_container_is_ffprobes_format_name() -> None:
    measured = audio.parse_input_summary(M4A_SUMMARY)
    assert (measured.codec, measured.container) == ("aac", "mov,mp4,m4a,3gp,3g2,mj2")
    assert (measured.sample_rate_hz, measured.bitrate_bps) == (48000, 216000)
    assert measured.bit_depth is None and measured.duration_s == 3.0


@pytest.mark.parametrize(
    ("summary", "bit_depth", "channels"),
    [
        (WAV24_SUMMARY, 24, 2),
        (WAV16_SUMMARY, 16, 6),
        (FLAC_SUMMARY, 16, 2),
    ],
)
def test_a_lossless_streams_bit_depth_and_channels(
    summary: str, bit_depth: int, channels: int
) -> None:
    measured = audio.parse_input_summary(summary)
    assert (measured.bit_depth, measured.channels) == (bit_depth, channels)
    assert measured.error is None


def test_no_duration_or_bitrate_reads_as_unmeasured() -> None:
    measured = audio.parse_input_summary(FLAC_SUMMARY)
    assert (measured.duration_s, measured.bitrate_bps) == (None, None)


def test_the_bitrate_falls_back_to_the_files() -> None:
    summary = FLAC_SUMMARY.replace("bitrate: N/A", "bitrate: 446 kb/s")
    assert audio.parse_input_summary(summary).bitrate_bps == 446000


def test_an_outputs_streams_are_not_read_as_the_inputs() -> None:
    measured = audio.parse_input_summary(LOUDNESS_LOG)
    assert (measured.codec, measured.sample_rate_hz) == ("pcm_s24le", 48000)


def test_no_summary_is_a_file_ffmpeg_could_not_read() -> None:
    measured = audio.parse_input_summary(
        "song.bin: Invalid data found when processing input\n"
    )
    assert measured.error is not None
    assert measured.error.startswith("ffmpeg could not read the file: ")
    assert "Invalid data" in measured.error


def test_no_audio_stream_keeps_the_container() -> None:
    summary = (
        "Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'song.mp4':\n"
        "  Duration: 00:00:01.00, start: 0.000000, bitrate: 31 kb/s\n"
        "  Stream #0:0[0x1](und): Video: mpeg4, yuv420p, 64x64, 25 fps\n"
    )
    measured = audio.parse_input_summary(summary)
    assert measured.container == "mov,mp4,m4a,3gp,3g2,mj2"
    assert measured.error == "the file has no audio stream"


def test_the_loudness_summary_and_the_loudest_short_term() -> None:
    measured = audio.parse_loudness(LOUDNESS_LOG, b"", 0)
    assert measured == audio.AudioMeasurement(
        integrated_lufs=-16.0,
        true_peak_dbtp=-12.5,
        loudness_range_lu=0.1,
        max_short_term_lufs=-15.8,
    )


def test_silence_reads_as_unmeasured_levels() -> None:
    log = LOUDNESS_LOG.replace("-16.0 LUFS\n    Threshold", "-inf LUFS\n    Threshold")
    assert audio.parse_loudness(log, b"", 0).integrated_lufs is None


def test_a_log_with_no_summary_is_an_error() -> None:
    measured = audio.parse_loudness("[ebur128] t: 0.1 S: -20.0\n", b"", 0)
    assert measured.error is not None
    assert measured.error.startswith("ffmpeg printed no loudness summary")
    assert measured.integrated_lufs is None


def test_the_loudness_pass_also_gives_the_waveform() -> None:
    measured = audio.parse_loudness(LOUDNESS_LOG, _pcm(0, 32767, -16384, 0), 2)
    assert measured.waveform_peaks == (1.0, 0.5)
    assert measured.waveform_rms == (0.707, 0.354)


def test_a_waveform_cuts_the_song_into_equal_stretches() -> None:
    drawn = audio.waveform(_pcm(100, -200, 300, -400, 500, -600), 3)
    assert drawn == audio.Waveform(
        peaks=(0.006, 0.012, 0.018), rms=(0.005, 0.011, 0.017)
    )


def test_a_waveform_has_no_more_points_than_samples() -> None:
    drawn = audio.waveform(_pcm(32767, 32767), 5)
    assert drawn is not None and drawn.peaks == (1.0, 1.0)


@pytest.mark.parametrize("pcm", [b"", b"\x01"])
def test_no_whole_sample_draws_no_waveform(pcm: bytes) -> None:
    assert audio.waveform(pcm, 4) is None


def test_the_length_comes_from_the_headers() -> None:
    assert audio.read_duration_ms(wav_bytes()) == 100
    assert audio.read_duration_ms(mp3_bytes()) == 521


def test_a_file_mutagen_cannot_read_has_no_length() -> None:
    assert audio.read_duration_ms(b"not audio at all") is None


@pytest.mark.parametrize(
    ("data", "extension"),
    [
        (b"ID3" + bytes(9), "mp3"),
        (bytes([0xFF, 0xFB]) + bytes(10), "mp3"),
        (b"RIFF" + bytes(4) + b"WAVE", "wav"),
        (b"fLaC" + bytes(8), "flac"),
        (bytes(4) + b"ftypM4A ", "m4a"),
        (b"OggS" + bytes(8), None),
        (b"ID3", None),
    ],
)
def test_the_extension_comes_from_the_first_bytes(
    data: bytes, extension: str | None
) -> None:
    assert audio.detect_extension(data) == extension


class _Ran:
    """Stand-in for subprocess.run: records the arguments and answers."""

    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.args: list[list[str]] = []

    def __call__(self, args: list[str], _timeout: int) -> Any:
        self.args.append(args)
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


def _done(stderr: str, *, returncode: int = 0, stdout: bytes = b"") -> Any:
    return subprocess.CompletedProcess([], returncode, stdout, stderr.encode())


def test_the_probe_runs_the_configured_ffmpeg_and_reads_its_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran = _Ran(_done(WAV24_SUMMARY, returncode=1))
    monkeypatch.setattr(audio, "_run", ran)
    monkeypatch.setenv("FFMPEG_PATH", "/usr/bin/ffmpeg")
    measured = audio.probe(Path("/tmp/song.wav"))
    assert ran.args == [
        ["/usr/bin/ffmpeg", "-nostdin", "-hide_banner", "-i", "/tmp/song.wav"]
    ]
    assert measured.codec == "pcm_s24le" and measured.error is None


@pytest.mark.parametrize(
    ("raised", "error"),
    [
        (FileNotFoundError(), "ffmpeg is not installed"),
        (subprocess.TimeoutExpired("ffmpeg", 60), "ffmpeg timed out reading the file"),
    ],
)
def test_the_probe_never_raises(
    monkeypatch: pytest.MonkeyPatch, raised: BaseException, error: str
) -> None:
    monkeypatch.setattr(audio, "_run", _Ran(raised))
    assert audio.probe(Path("song.wav")).error == error


def test_the_loudness_pass_is_the_apis(monkeypatch: pytest.MonkeyPatch) -> None:
    ran = _Ran(_done(LOUDNESS_LOG, stdout=_pcm(16384, 16384)))
    monkeypatch.setattr(audio, "_run", ran)
    measured = audio.measure_loudness(Path("song.wav"), peaks=1)
    assert ran.args[0][1:] == [
        "-nostdin",
        "-nostats",
        "-hide_banner",
        "-i",
        "song.wav",
        "-map",
        "0:a:0",
        "-af",
        "ebur128=peak=true",
        "-f",
        "null",
        "-",
        "-map",
        "0:a:0",
        "-ac",
        "1",
        "-ar",
        "8000",
        "-c:a",
        "pcm_s16le",
        "-f",
        "s16le",
        "pipe:1",
    ]
    assert ran.args[0][0] == "/opt/bin/ffmpeg"
    assert measured.integrated_lufs == -16.0 and measured.waveform_peaks == (0.5,)


def test_a_failed_loudness_pass_keeps_ffmpegs_last_words(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(audio, "_run", _Ran(_done("x" * 900 + "boom", returncode=1)))
    measured = audio.measure_loudness(Path("song.wav"))
    assert measured.error is not None
    assert measured.error.startswith("ffmpeg could not measure loudness: ")
    assert measured.error.endswith("x") and len(measured.error) == audio.ERROR_MAX


@pytest.mark.parametrize(
    ("raised", "error"),
    [
        (FileNotFoundError(), "ffmpeg is not installed"),
        (
            subprocess.TimeoutExpired("ffmpeg", 600),
            "ffmpeg timed out measuring loudness",
        ),
    ],
)
def test_the_loudness_pass_never_raises(
    monkeypatch: pytest.MonkeyPatch, raised: BaseException, error: str
) -> None:
    monkeypatch.setattr(audio, "_run", _Ran(raised))
    assert audio.measure_loudness(Path("song.wav")).error == error


def test_a_file_is_probed_then_measured(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = iter(
        [_done(WAV24_SUMMARY, returncode=1), _done(LOUDNESS_LOG, stdout=_pcm(1, 2))]
    )
    monkeypatch.setattr(audio, "_run", lambda *_: next(answers))
    measured = audio.measure_file(Path("song.wav"), peaks=2)
    assert (measured.codec, measured.bit_depth) == ("pcm_s24le", 24)
    assert (measured.integrated_lufs, measured.true_peak_dbtp) == (-16.0, -12.5)
    assert measured.waveform_peaks == (0.0, 0.0) and measured.error is None


def test_a_file_with_no_audio_is_not_measured_for_loudness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran = _Ran(_done("garbage", returncode=1))
    monkeypatch.setattr(audio, "_run", ran)
    measured = audio.measure_file(Path("song.bin"))
    assert measured.error is not None and len(ran.args) == 1


def test_a_waveform_alone_has_no_loudness_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran = _Ran(_done("", stdout=_pcm(32767, 0)))
    monkeypatch.setattr(audio, "_run", ran)
    drawn = audio.measure_waveform(Path("song.mp3"), 2)
    assert drawn == audio.Waveform(peaks=(1.0, 0.0), rms=(1.0, 0.0))
    assert "ebur128=peak=true" not in ran.args[0]


@pytest.mark.parametrize(
    "answer",
    [
        FileNotFoundError(),
        subprocess.TimeoutExpired("ffmpeg", 600),
        _done("bad", returncode=1),
    ],
)
def test_a_waveform_ffmpeg_cannot_draw_is_none(
    monkeypatch: pytest.MonkeyPatch, answer: Any
) -> None:
    monkeypatch.setattr(audio, "_run", _Ran(answer))
    assert audio.measure_waveform(Path("song.mp3"), 2) is None
