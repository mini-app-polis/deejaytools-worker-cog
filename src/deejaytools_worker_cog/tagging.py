"""An FX song's tags, as api-deejaytools writes them (its
docs/AUDIO-TAGGING.md, "FX"): title, the category as artist, the genre
``_FX_``, and a comment recording the tags the original arrived with
(``title=…,artist=…,album=…``, the non-blank ones).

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


def tag_fx_bytes(
    data: bytes, *, title: str, artist: str, genre: str, mime_type: str | None
) -> bytes:
    """``data`` with the FX tags written in; ``data`` itself, unchanged, when
    it cannot be tagged."""
    tagger = AudioTagger()
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"fx{_SUFFIXES.get(mime_type or '', '')}"
        path.write_bytes(data)
        try:
            snapshot = tagger.read(str(path))
            if isinstance(snapshot, UnsupportedFile):
                log.warning(
                    "fx_tagger_unsupported mime=%s bytes=%d reason=%s",
                    mime_type,
                    len(data),
                    snapshot.reason,
                )
                return data
            metadata = {
                "title": title,
                "artist": artist,
                "genre": genre,
                "comment": provenance(snapshot.tags),
            }
            tagger.write(str(path), metadata, ensure_virtualdj_compat=True)
            return path.read_bytes()
        except Exception as exc:  # noqa: BLE001 — tagging never fails the job
            log.warning(
                "fx_tagger_failed mime=%s bytes=%d error=%s: %s",
                mime_type,
                len(data),
                type(exc).__name__,
                exc,
            )
            return data
