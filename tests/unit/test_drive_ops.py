"""The Drive work, against an in-memory Drive (no Google calls)."""

from __future__ import annotations

import pytest
from mini_app_polis.google.drive import FOLDER_CACHE

from deejaytools_worker_cog import drive_ops
from tests.unit.fakes import FakeDrive


def test_soft_delete_in_production_moves_the_file_to_deprecated() -> None:
    drive = FakeDrive()
    song = drive.add(drive.path("2026", "Novice"), "song.mp3", folder=False, id="f1")
    drive_ops.soft_delete(drive, "root", song, to_trash=False)
    deprecated = drive.path("_deprecated")
    assert drive.nodes["f1"].parents == {deprecated}
    assert not drive.nodes["f1"].trashed


def test_soft_delete_reuses_an_existing_deprecated_folder() -> None:
    drive = FakeDrive()
    deprecated = drive.path("_deprecated")
    drive.add("root", "a.mp3", folder=False, id="f1")
    drive_ops.soft_delete(drive, "root", "f1", to_trash=False)
    assert drive.nodes["f1"].parents == {deprecated}
    assert [n for n in drive.nodes.values() if n.name == "_deprecated"].__len__() == 1


def test_soft_delete_outside_production_trashes_the_file() -> None:
    drive = FakeDrive()
    drive.add("root", "a.mp3", folder=False, id="f1")
    drive_ops.soft_delete(drive, "root", "f1", to_trash=True)
    assert drive.nodes["f1"].trashed
    assert not any(name == "ensure_folder" for name, _ in drive.calls)


def test_list_event_folders_returns_only_event_folders() -> None:
    drive = FakeDrive()
    a = drive.path("2026", "Events", "Swing Fling")
    b = drive.path("2025", "Events", "Open")
    drive.path("2026", "Novice")  # an upload folder
    drive.path("_deprecated")
    found = {
        (f.folder_id, f.season, f.name)
        for f in drive_ops.list_event_folders(drive, "root")
    }
    assert found == {(a, "2026", "Swing Fling"), (b, "2025", "Open")}


def test_list_event_folders_with_nothing_there_is_empty() -> None:
    assert drive_ops.list_event_folders(FakeDrive(), "root") == []


def test_an_empty_tree_is_returned_deepest_first() -> None:
    drive = FakeDrive()
    event = drive.path("2026", "Events", "Fling")
    division = drive.add(event, "Novice")
    finals = drive.add(division, "Finals")
    assert drive_ops.empty_folder_tree(drive, event) == [finals, division, event]


def test_a_tree_holding_any_file_is_kept() -> None:
    drive = FakeDrive()
    event = drive.path("2026", "Events", "Fling")
    division = drive.add(event, "Novice")
    drive.add(division, "database.xml", folder=False)  # a DJ's VirtualDJ file
    assert drive_ops.empty_folder_tree(drive, event) is None


def test_trash_folders_trashes_in_order_and_drops_them_from_the_cache() -> None:
    drive = FakeDrive()
    a, b = drive.add("root", "a"), drive.add("root", "b")
    FOLDER_CACHE.update({"root/a": a, "root/b": b, "root/keep": "other"})
    try:
        drive_ops.trash_folders(drive, [a, b])
        assert [args for name, args in drive.calls if name == "trash_file"] == [
            (a,),
            (b,),
        ]
        assert "root/a" not in FOLDER_CACHE and "root/b" not in FOLDER_CACHE
        assert FOLDER_CACHE["root/keep"] == "other"
    finally:
        FOLDER_CACHE.pop("root/keep", None)


def test_trash_folders_stopped_by_an_error_drops_only_what_it_trashed() -> None:
    drive = FakeDrive()
    a, b = drive.add("root", "a"), drive.add("root", "b")
    drive.fail["trash_file"] = RuntimeError("drive 500")
    drive.fail_after["trash_file"] = 1
    FOLDER_CACHE.update({"root/a": a, "root/b": b})
    try:
        with pytest.raises(RuntimeError):
            drive_ops.trash_folders(drive, [a, b])
        assert "root/a" not in FOLDER_CACHE and FOLDER_CACHE["root/b"] == b
    finally:
        FOLDER_CACHE.pop("root/b", None)


def test_drive_facade_comes_from_the_shared_google_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import mini_app_polis.google as google

    class _Api:
        drive = "the facade"

    monkeypatch.setattr(google.GoogleAPI, "from_env", classmethod(lambda *_: _Api()))
    assert drive_ops.drive_facade() == "the facade"
