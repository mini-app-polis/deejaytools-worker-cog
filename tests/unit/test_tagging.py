"""A song's and an FX song's tags, written with common-python-utils' AudioTagger into
real (silent) audio bytes."""

from __future__ import annotations

from pathlib import Path

import pytest
from mini_app_polis.mp3.tag import AudioTagger
from mini_app_polis.mp3.tag.models import UnsupportedFile

from deejaytools_worker_cog import tagging
from tests.unit.fakes import mp3_bytes, wav_bytes


def _tags(data: bytes, suffix: str, tmp_path: Path) -> dict[str, str]:
    path = tmp_path / f"read{suffix}"
    path.write_bytes(data)
    snapshot = AudioTagger().read(str(path))
    assert not isinstance(snapshot, UnsupportedFile)
    return snapshot.tags


@pytest.mark.parametrize(
    ("data", "mime", "suffix"),
    [(mp3_bytes(), "audio/mpeg", ".mp3"), (wav_bytes(), "audio/wav", ".wav")],
    ids=["mp3", "wav"],
)
def test_the_fx_tags_are_written_and_the_originals_go_in_the_comment(
    data: bytes, mime: str, suffix: str, tmp_path: Path
) -> None:
    first = tagging.tag_fx_bytes(
        data, title="Air Horn", artist="Stingers", genre="_FX_", mime_type=mime
    )
    assert _tags(first, suffix, tmp_path) == {
        "tracktitle": "Air Horn",
        "artist": "Stingers",
        "genre": "_FX_",
    }
    again = tagging.tag_fx_bytes(
        first,
        title="Big Horn",
        artist="Walk-on - Judge",
        genre="_FX_",
        mime_type=mime,
    )
    assert _tags(again, suffix, tmp_path) == {
        "tracktitle": "Big Horn",
        "artist": "Walk-on - Judge",
        "genre": "_FX_",
        "comment": "title=Air Horn,artist=Stingers",
    }


def test_mp3_is_saved_as_id3v23(tmp_path: Path) -> None:
    from mutagen.id3 import ID3

    path = tmp_path / "x.mp3"
    path.write_bytes(
        tagging.tag_fx_bytes(
            mp3_bytes(), title="t", artist="a", genre="_FX_", mime_type="audio/mpeg"
        )
    )
    assert ID3(str(path)).version == (2, 3, 0)


def test_bytes_that_are_not_audio_come_back_unchanged() -> None:
    data = b"not audio at all, just text"
    out = tagging.tag_fx_bytes(
        data, title="t", artist="a", genre="_FX_", mime_type="audio/mpeg"
    )
    assert out is data


def test_a_tagger_error_returns_the_bytes_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(*_: object, **__: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(tagging.AudioTagger, "write", boom)
    data = mp3_bytes()
    out = tagging.tag_fx_bytes(
        data, title="t", artist="a", genre="_FX_", mime_type="audio/mpeg"
    )
    assert out is data


def test_the_comment_holds_the_non_blank_title_artist_and_album_in_order() -> None:
    assert (
        tagging.provenance({"album": " A ", "tracktitle": "T", "artist": "  "})
        == "title=T,album=A"
    )
    assert tagging.provenance({}) == ""


@pytest.mark.parametrize(
    ("data", "filename", "suffix"),
    [(mp3_bytes(), "Ann & Bob.mp3", ".mp3"), (wav_bytes(), "Ann & Bob.WAV", ".wav")],
    ids=["mp3", "wav"],
)
def test_a_songs_tags_are_written_with_its_year(
    data: bytes, filename: str, suffix: str, tmp_path: Path
) -> None:
    tagged = tagging.tag_song_bytes(
        data,
        title="Ann & Bob",
        artist="Novice | Routine",
        year="2026",
        genre="_Routine_",
        filename=filename,
        mime_type="application/octet-stream",
    )
    tags = _tags(tagged, suffix, tmp_path)
    assert (tags["tracktitle"], tags["artist"], tags["genre"]) == (
        "Ann & Bob",
        "Novice | Routine",
        "_Routine_",
    )
    assert str(tags["year"]).startswith("2026")


def test_a_song_that_is_not_audio_comes_back_unchanged() -> None:
    data = b"not audio"
    out = tagging.tag_song_bytes(
        data,
        title="t",
        artist="a",
        year="2026",
        genre="_Routine_",
        filename="song",
        mime_type="audio/mpeg",
    )
    assert out is data
