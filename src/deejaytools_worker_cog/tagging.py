"""A song's and an FX song's tags, as api-deejaytools writes them (its
docs/AUDIO-TAGGING.md): a built song's title, artist, year and genre, as
its claim gives them; an FX song's title, the category as artist and the
genre ``_FX_``. Both get a comment recording the tags the file arrived
with (``title=…,artist=…,album=…``, the non-blank ones).

The tags are written by common-python-utils' ``AudioTagger``
(``mini_app_polis.mp3``), which works on a file: the bytes go through a
temporary file. MP3 is saved as ID3v2.3, as DJ software reads it.

Tagging never fails a job: an unsupported file or any error logs a warning
and the bytes come back unchanged, as the API's tagger does.
"""

from __future__ import annotations

import tempfile
from collections.abc import Mapping
from pathlib import Path

from mini_app_polis import logger as logger_mod
from mini_app_polis.mp3.tag import AudioTagger
from mini_app_polis.mp3.tag.models import UnsupportedFile

log = logger_mod.get_logger()

#: The suffix the temporary file takes for each format the API detects, so
#: the tagger saves MP3 as ID3v2.3.
_SUFFIXES = {
    "audio/mpeg": ".mp3",
    "audio/wav": ".wav",
    "audio/flac": ".flac",
    "audio/mp4": ".m4a",
}

#: The comment's fields, and the snapshot keys they are read from.
_PROVENANCE_FIELDS = (("title", "tracktitle"), ("artist", "artist"), ("album", "album"))


def provenance(tags: Mapping[str, str]) -> str:
    """``key=value`` for each of the original's title, artist and album that
    is not blank, in that order."""
    pairs = (
        (key, (tags.get(source) or "").strip()) for key, source in _PROVENANCE_FIELDS
    )
    return ",".join(f"{key}={value}" for key, value in pairs if value)


def _tag_bytes(
    data: bytes, metadata: Mapping[str, str], *, suffix: str, kind: str
) -> bytes:
    """``data`` with ``metadata`` and the provenance comment written in;
    ``data`` itself, unchanged, when it cannot be tagged."""
    tagger = AudioTagger()
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"{kind}{suffix}"
        path.write_bytes(data)
        try:
            snapshot = tagger.read(str(path))
            if isinstance(snapshot, UnsupportedFile):
                log.warning(
                    "%s_tagger_unsupported suffix=%s bytes=%d reason=%s",
                    kind,
                    suffix,
                    len(data),
                    snapshot.reason,
                )
                return data
            tagger.write(
                str(path),
                {**metadata, "comment": provenance(snapshot.tags)},
                ensure_virtualdj_compat=True,
            )
            return path.read_bytes()
        except Exception as exc:  # noqa: BLE001 — tagging never fails the job
            log.warning(
                "%s_tagger_failed suffix=%s bytes=%d error=%s: %s",
                kind,
                suffix,
                len(data),
                type(exc).__name__,
                exc,
            )
            return data


def tag_fx_bytes(
    data: bytes, *, title: str, artist: str, genre: str, mime_type: str | None
) -> bytes:
    """``data`` with the FX tags written in; ``data`` itself, unchanged, when
    it cannot be tagged."""
    return _tag_bytes(
        data,
        {"title": title, "artist": artist, "genre": genre},
        suffix=_SUFFIXES.get(mime_type or "", ""),
        kind="fx",
    )


def tag_song_bytes(
    data: bytes,
    *,
    title: str,
    artist: str,
    year: str,
    genre: str,
    filename: str,
    mime_type: str | None,
) -> bytes:
    """``data`` with a built song's tags written in; ``data`` itself,
    unchanged, when it cannot be tagged. The temporary file takes the
    reserved filename's extension (the MIME type's when it has none)."""
    suffix = Path(filename).suffix.lower() or _SUFFIXES.get(mime_type or "", "")
    return _tag_bytes(
        data,
        {"title": title, "artist": artist, "year": year, "genre": genre},
        suffix=suffix,
        kind="song",
    )
