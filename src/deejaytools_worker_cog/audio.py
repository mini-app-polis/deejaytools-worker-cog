"""Measuring a song file: its length, its audio check and its waveform, as
api-deejaytools measures them (its ``services/song_lengths.py``,
``services/audio_checks.py`` and docs/AUDIO-CHECKS.md).

- **Length**: the file's own headers, read by mutagen, not a decode
  (:func:`read_duration_ms`).
- **Audio check**: the format and first audio stream, then one pass of
  FFmpeg's ``ebur128`` filter with ``peak=true`` for loudness and true peak
  (ITU-R BS.1770, EBU Tech 3342), whose second output writes the audio as
  8 kHz mono PCM for the waveform (:func:`measure_file`).
- **Waveform**: only that PCM output, with no loudness filter
  (:func:`measure_waveform`).

The loudness pass, the PCM output and the waveform's arithmetic are the
API's own. The format and stream differ in one way: the API reads them with
``ffprobe``, and the worker's Lambda layer has ``ffmpeg`` only, so
:func:`probe` reads the same values from the input summary ``ffmpeg -i``
prints. Codec, container, sample rate and channel count come out the same.
Two are rounded by that summary: the bitrate to whole kb/s (truncated, so
a rule "at least N kb/s" judges it as ffprobe's would) and the duration to
hundredths of a second. Bit depth is the summary's ``(N bit)`` where it
prints one, else the size a PCM codec names or a FLAC or ALAC stream's
sample format, which is where ffprobe has one; lossy codecs have none.

Whether the values meet the standard is not decided here: the API judges a
check when it is read (ADR-0019). FFmpeg runs on a file on disk, so a
caller writes the song to a temporary file first. Nothing here raises for
one bad file: a file FFmpeg cannot read, or FFmpeg missing or too slow,
gives a result with ``error`` set and whatever was measured before it
failed.
"""

from __future__ import annotations

import io
import math
import re
import subprocess
from array import array
from dataclasses import dataclass, replace
from pathlib import Path

from mutagen import File as MutagenFile

from deejaytools_worker_cog import config

PROBE_TIMEOUT_S = 60
"""Reading the input summary reads headers only; a minute is far more than
any file needs."""

LOUDNESS_TIMEOUT_S = 600
"""The ebur128 pass decodes the whole file: a 110 MB WAV takes seconds, so
ten minutes means FFmpeg is stuck, not slow."""

ERROR_MAX = 500
"""How much of FFmpeg's error output an error result keeps (the API's
limit on a check's ``error``)."""

PEAK_SAMPLE_RATE_HZ = 8000
"""The rate the waveform's PCM is written at, as the API writes it."""

_PEAK_PCM = [
    "-map",
    "0:a:0",
    "-ac",
    "1",
    "-ar",
    str(PEAK_SAMPLE_RATE_HZ),
    "-c:a",
    "pcm_s16le",
    "-f",
    "s16le",
    "pipe:1",
]
"""The output that writes the first audio stream to stdout as the PCM
:func:`waveform` reads."""

_SUMMARY_I = re.compile(r"Integrated loudness:\s*\n\s*I:\s*(-?[\d.]+|-inf) LUFS")
_SUMMARY_LRA = re.compile(r"Loudness range:\s*\n\s*LRA:\s*(-?[\d.]+|-inf) LU")
_SUMMARY_PEAK = re.compile(r"True peak:\s*\n\s*Peak:\s*(-?[\d.]+|-inf) dBFS")
_FRAME_S = re.compile(r"\bS:\s*(-?[\d.]+|-inf)\b")

_INPUT = re.compile(r"^Input #0, (.+?), from '", re.MULTILINE)
_DURATION = re.compile(
    r"^  Duration: (?:(\d+):(\d+):(\d+(?:\.\d+)?)|N/A)", re.MULTILINE
)
_FORMAT_BITRATE = re.compile(r"^  Duration: .*?bitrate: (\d+) kb/s", re.MULTILINE)
_AUDIO_STREAM = re.compile(r"^  Stream #0:\d+\S*: Audio: (.*)$", re.MULTILINE)
_CODEC = re.compile(r"^([^\s,(]+)")
_RATE_LAYOUT_FORMAT = re.compile(r"(\d+) Hz, ([^,]+)(?:, ([a-z0-9]+))?")
_STREAM_BITRATE = re.compile(r"(\d+) kb/s")
_RAW_BITS = re.compile(r"\((\d+) bit\)")
_PCM_BITS = re.compile(r"^pcm_[a-z]*?(\d+)")

#: FFmpeg's named channel layouts, by channel count; any other prints as
#: ``N channels``.
_LAYOUT_CHANNELS = {
    "mono": 1,
    "stereo": 2,
    "downmix": 2,
    "2.1": 3,
    "3.0": 3,
    "3.1": 4,
    "4.0": 4,
    "quad": 4,
    "4.1": 5,
    "5.0": 5,
    "5.1": 6,
    "6.0": 6,
    "hexagonal": 6,
    "6.1": 7,
    "7.0": 7,
    "7.1": 8,
    "octagonal": 8,
    "cube": 8,
    "hexadecagonal": 16,
    "22.2": 24,
}

#: Lossless codecs whose stream gives its bit depth as its sample format
#: when the summary prints no ``(N bit)``.
_SAMPLE_FORMAT_DEPTH_CODECS = frozenset({"flac", "alac"})
_SAMPLE_FORMAT_BITS = {"u8": 8, "s16": 16, "s32": 32, "s64": 64}


@dataclass(frozen=True, slots=True)
class AudioMeasurement:
    """What was measured of one file; ``None`` where it was not measured.

    ``bit_depth`` is set only where the stream has one (PCM, FLAC, ALAC):
    lossy codecs report none. ``bitrate_bps`` is the audio stream's, or the
    file's where the stream gives none.
    """

    codec: str | None = None
    container: str | None = None
    sample_rate_hz: int | None = None
    bit_depth: int | None = None
    bitrate_bps: int | None = None
    channels: int | None = None
    duration_s: float | None = None
    integrated_lufs: float | None = None
    true_peak_dbtp: float | None = None
    max_short_term_lufs: float | None = None
    loudness_range_lu: float | None = None
    waveform_peaks: tuple[float, ...] | None = None
    waveform_rms: tuple[float, ...] | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class Waveform:
    """A song's waveform: ``peaks`` and ``rms``, one value each per stretch."""

    peaks: tuple[float, ...]
    rms: tuple[float, ...]


def read_duration_ms(data: bytes) -> int | None:
    """How long ``data`` plays, in whole milliseconds, from its headers, or
    None when its format is not recognised or its headers give no length."""
    try:
        audio = MutagenFile(io.BytesIO(data))
    except Exception:  # noqa: BLE001 - any parse failure means "unknown"
        return None
    length = getattr(getattr(audio, "info", None), "length", None)
    if not isinstance(length, int | float) or length <= 0:
        return None
    return round(length * 1000)


#: The extension a file of each format the API detects is stored with.
_EXTENSIONS = {"mp3": "mp3", "wav": "wav", "flac": "flac", "m4a": "m4a"}


def detect_extension(data: bytes) -> str | None:
    """The extension the API gives ``data`` from its first bytes (its
    ``audio_format``): ``ID3`` or an MPEG frame sync is mp3, ``RIFF`` with
    ``WAVE`` wav, ``fLaC`` flac, ``ftyp`` at 4 m4a; None for anything else
    or fewer than 12 bytes."""
    if len(data) < 12:
        return None
    if data[:3] == b"ID3" or (data[0] == 0xFF and data[1] & 0xE0 == 0xE0):
        return _EXTENSIONS["mp3"]
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return _EXTENSIONS["wav"]
    if data[:4] == b"fLaC":
        return _EXTENSIONS["flac"]
    if data[4:8] == b"ftyp":
        return _EXTENSIONS["m4a"]
    return None


def _level(text: str) -> float | None:
    """A level FFmpeg printed; ``-inf`` (silence) as ``None``."""
    return None if text == "-inf" else float(text)


def _error(kind: str, detail: str | bytes | None) -> str:
    if isinstance(detail, bytes):
        detail = detail.decode("utf-8", "replace")
    detail = (detail or "").strip()
    message = f"{kind}: {detail}" if detail else kind
    return message[:ERROR_MAX]


def _run(args: list[str], timeout: int) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(args, capture_output=True, timeout=timeout, check=False)


def _stretches(pcm: bytes, count: int) -> list[array[int]]:
    """Mono 16-bit little-endian ``pcm`` cut into ``count`` equal stretches
    in play order: fewer when there are fewer samples, none when there are
    none."""
    samples = array("h")
    samples.frombytes(pcm[: len(pcm) - len(pcm) % 2])
    if not samples or count < 1:
        return []
    total = len(samples)
    count = min(count, total)
    return [
        samples[i * total // count : (i + 1) * total // count] for i in range(count)
    ]


def _fraction(value: float) -> float:
    """A level as a fraction of full scale, at most 1, to three places."""
    return round(min(value / 32767, 1.0), 3)


def waveform(pcm: bytes, count: int) -> Waveform | None:
    """The waveform of mono 16-bit little-endian ``pcm``: for ``count``
    equal stretches in play order, each one's largest absolute sample
    (``peaks``) and RMS level (``rms``), as fractions of full scale, linear,
    to three places, not normalised. Fewer stretches when there are fewer
    samples; None when there is no whole sample."""
    stretches = _stretches(pcm, count)
    if not stretches:
        return None
    return Waveform(
        peaks=tuple(_fraction(max(max(s), -min(s))) for s in stretches),
        rms=tuple(_fraction(math.sqrt(math.sumprod(s, s) / len(s))) for s in stretches),
    )


def _channels(layout: str) -> int | None:
    """The channel count of a layout FFmpeg printed (``stereo``,
    ``5.1(side)``, ``2 channels``)."""
    layout = layout.strip()
    counted = re.match(r"^(\d+) channels", layout)
    if counted:
        return int(counted.group(1)) or None
    return _LAYOUT_CHANNELS.get(layout.split("(", 1)[0])


def _bit_depth(codec: str, stream: str, sample_format: str | None) -> int | None:
    """The stream's bit depth where ffprobe would give one: the summary's
    ``(N bit)``, a PCM codec's size, or a FLAC or ALAC stream's sample
    format; None for a lossy codec."""
    raw = _RAW_BITS.search(stream)
    if raw:
        return int(raw.group(1)) or None
    pcm = _PCM_BITS.match(codec)
    if pcm:
        return int(pcm.group(1)) or None
    if codec in _SAMPLE_FORMAT_DEPTH_CODECS and sample_format:
        return _SAMPLE_FORMAT_BITS.get(sample_format.rstrip("p"))
    return None


def parse_input_summary(text: str) -> AudioMeasurement:
    """The format and first audio stream from the input summary ``ffmpeg -i``
    prints: the values ffprobe gives the API. ``error`` set when there is no
    summary (FFmpeg could not read the file) or no audio stream."""
    # Only the input's summary: a run with outputs lists their streams after.
    text = re.split(r"^(?:Stream mapping:|Output #0)", text, maxsplit=1, flags=re.M)[0]
    found = _INPUT.search(text)
    if found is None:
        return AudioMeasurement(
            error=_error("ffmpeg could not read the file", text[-ERROR_MAX:])
        )
    container = found.group(1)
    stream = _AUDIO_STREAM.search(text)
    if stream is None:
        return AudioMeasurement(
            container=container, error=_error("the file has no audio stream", None)
        )
    line = stream.group(1)
    codec_match = _CODEC.match(line)
    codec = codec_match.group(1) if codec_match else None
    rate_layout = _RATE_LAYOUT_FORMAT.search(line)
    sample_format = rate_layout.group(3) if rate_layout else None
    stream_bitrate = _STREAM_BITRATE.search(line)
    format_bitrate = _FORMAT_BITRATE.search(text)
    bitrate = stream_bitrate or format_bitrate
    duration = _DURATION.search(text)
    duration_s = None
    if duration and duration.group(1) is not None:
        hours, minutes, seconds = duration.groups()
        duration_s = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    return AudioMeasurement(
        codec=codec,
        container=container,
        sample_rate_hz=(int(rate_layout.group(1)) or None) if rate_layout else None,
        bit_depth=_bit_depth(codec, line, sample_format) if codec else None,
        bitrate_bps=(int(bitrate.group(1)) * 1000 or None) if bitrate else None,
        channels=_channels(rate_layout.group(2)) if rate_layout else None,
        duration_s=duration_s,
    )


def probe(path: Path) -> AudioMeasurement:
    """The format and first audio stream of the file at ``path``, from the
    input summary of one ``ffmpeg -i`` call (which names no output, so
    FFmpeg exits non-zero after printing it: the summary decides)."""
    try:
        result = _run(
            [config.ffmpeg_path(), "-nostdin", "-hide_banner", "-i", str(path)],
            PROBE_TIMEOUT_S,
        )
    except FileNotFoundError:
        return AudioMeasurement(error=_error("ffmpeg is not installed", None))
    except subprocess.TimeoutExpired:
        return AudioMeasurement(error=_error("ffmpeg timed out reading the file", None))
    return parse_input_summary(result.stderr.decode("utf-8", "replace"))


def parse_loudness(log: str, pcm: bytes, peaks: int) -> AudioMeasurement:
    """Integrated loudness, true peak and loudness range from the ebur128
    summary in ``log``, the maximum short-term loudness from its per-frame
    ``S:`` lines, and, with ``peaks``, the waveform of ``pcm``. ``error``
    set when the summary is missing."""
    summary = log[log.rfind("Summary:") :] if "Summary:" in log else ""
    integrated = _SUMMARY_I.search(summary)
    lra = _SUMMARY_LRA.search(summary)
    peak = _SUMMARY_PEAK.search(summary)
    short_terms = [
        v for v in (_level(m) for m in _FRAME_S.findall(log)) if v is not None
    ]
    if integrated is None or peak is None:
        return AudioMeasurement(
            error=_error("ffmpeg printed no loudness summary", log[-ERROR_MAX:])
        )
    drawn = waveform(pcm, peaks) if peaks > 0 else None
    return AudioMeasurement(
        integrated_lufs=_level(integrated.group(1)),
        true_peak_dbtp=_level(peak.group(1)),
        loudness_range_lu=_level(lra.group(1)) if lra else None,
        max_short_term_lufs=max(short_terms) if short_terms else None,
        waveform_peaks=drawn.peaks if drawn else None,
        waveform_rms=drawn.rms if drawn else None,
    )


def measure_loudness(path: Path, *, peaks: int = 0) -> AudioMeasurement:
    """Integrated loudness, true peak, loudness range and the maximum
    short-term loudness, from one ebur128 pass over the first audio stream;
    with ``peaks``, the waveform from a second output of the same decode."""
    try:
        result = _run(
            [
                config.ffmpeg_path(),
                "-nostdin",
                "-nostats",
                "-hide_banner",
                "-i",
                str(path),
                "-map",
                "0:a:0",
                "-af",
                "ebur128=peak=true",
                "-f",
                "null",
                "-",
                *(_PEAK_PCM if peaks > 0 else []),
            ],
            LOUDNESS_TIMEOUT_S,
        )
    except FileNotFoundError:
        return AudioMeasurement(error=_error("ffmpeg is not installed", None))
    except subprocess.TimeoutExpired:
        return AudioMeasurement(
            error=_error("ffmpeg timed out measuring loudness", None)
        )
    log = result.stderr.decode("utf-8", "replace")
    if result.returncode != 0:
        return AudioMeasurement(
            error=_error("ffmpeg could not measure loudness", log[-ERROR_MAX:])
        )
    return parse_loudness(log, result.stdout, peaks)


def measure_file(path: Path, *, peaks: int = 0) -> AudioMeasurement:
    """Every measurement of the file at ``path``, with ``peaks`` waveform
    points when asked for. The loudness pass runs only once the probe has
    found an audio stream. Blocks; never raises."""
    probed = probe(path)
    if probed.error is not None:
        return probed
    loudness = measure_loudness(path, peaks=peaks)
    return replace(
        probed,
        integrated_lufs=loudness.integrated_lufs,
        true_peak_dbtp=loudness.true_peak_dbtp,
        max_short_term_lufs=loudness.max_short_term_lufs,
        loudness_range_lu=loudness.loudness_range_lu,
        waveform_peaks=loudness.waveform_peaks,
        waveform_rms=loudness.waveform_rms,
        error=loudness.error,
    )


def measure_waveform(path: Path, peaks: int) -> Waveform | None:
    """Only the waveform of the file at ``path``: one decode, with no
    loudness filter. None when FFmpeg cannot read it. Blocks; never raises."""
    try:
        result = _run(
            [
                config.ffmpeg_path(),
                "-nostdin",
                "-nostats",
                "-hide_banner",
                "-i",
                str(path),
                *_PEAK_PCM,
            ],
            LOUDNESS_TIMEOUT_S,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return waveform(result.stdout, peaks)
