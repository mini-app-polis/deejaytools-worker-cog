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


# -- copy, rename and move ------------------------------------------------


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Swing Fling", "Swing Fling"),
        ("  A/B\\C  ", "A-B-C"),
        ("Two \t spaces", "Two spaces"),
        (" 　 ", "unknown"),
        ("", "unknown"),
    ],
)
def test_folder_names_are_sanitized_as_the_api_does(name: str, expected: str) -> None:
    assert drive_ops.sanitize_folder_name(name) == expected


def test_rename_skips_the_write_when_the_name_is_right() -> None:
    drive = FakeDrive()
    drive.add("root", "a.mp3", folder=False, id="f1")
    assert drive_ops.rename_file(drive, "f1", "a.mp3") is False
    assert not any(name == "rename_file" for name, _ in drive.calls)
    assert drive_ops.rename_file(drive, "f1", "b.mp3") is True
    assert drive.nodes["f1"].name == "b.mp3"


def _copy(drive: FakeDrive, **overrides: object) -> drive_ops.EventCopy:
    args: dict[str, object] = {
        "submission_id": "sub-1",
        "filename": "song.mp3",
        "season_year": "2026",
        "event_name": "Swing/Fling",
        "division": "Novice",
        "subfolder": None,
        "test_file": False,
    } | overrides
    return drive_ops.copy_song_to_event_folder(drive, "root", "src", **args)  # type: ignore[arg-type]


def test_a_copy_lands_in_the_sanitized_event_path_and_a_rerun_reuses_it() -> None:
    drive = FakeDrive()
    drive.add("root", "upload.mp3", folder=False, id="src")
    first = _copy(drive)
    assert first.folder_id == drive.path("2026", "Events", "Swing-Fling", "Novice")
    assert first.reused is False
    again = _copy(drive)
    assert (again.file_id, again.reused) == (first.file_id, True)


def test_a_failed_copy_drops_the_folder_cache() -> None:
    drive = FakeDrive()
    drive.add("root", "upload.mp3", folder=False, id="src")
    drive.fail["copy_file"] = RuntimeError("boom")
    FOLDER_CACHE["stale"] = "gone"
    with pytest.raises(RuntimeError, match="boom"):
        _copy(drive)
    assert "stale" not in FOLDER_CACHE


def test_a_copy_without_a_file_id_raises() -> None:
    drive = FakeDrive()
    drive.copy_file = lambda *_, **__: ""  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="did not return a file id"):
        _copy(drive)


def test_a_move_is_safe_to_repeat() -> None:
    drive = FakeDrive()
    drive.add(drive.path("2026", "Novice"), "old.mp3", folder=False, id="c1")
    kwargs = {
        "filename": "new.mp3",
        "season_year": "2026",
        "event_name": "Fling",
        "division": "Novice",
        "subfolder": "Finals",
    }
    folder = drive_ops.move_event_copy(drive, "root", "c1", **kwargs)  # type: ignore[arg-type]
    assert drive_ops.move_event_copy(drive, "root", "c1", **kwargs) == folder  # type: ignore[arg-type]
    assert drive.nodes["c1"].parents == {folder}
    assert drive.nodes["c1"].name == "new.mp3"
    assert sum(1 for name, _ in drive.calls if name == "rename_file") == 1


def test_a_failed_move_drops_the_folder_cache() -> None:
    drive = FakeDrive()
    drive.add("root", "a.mp3", folder=False, id="c1")
    drive.fail["move_file"] = RuntimeError("boom")
    FOLDER_CACHE["stale"] = "gone"
    with pytest.raises(RuntimeError, match="boom"):
        drive_ops.move_event_copy(
            drive,
            "root",
            "c1",
            filename="a.mp3",
            season_year="2026",
            event_name="Fling",
            division="Novice",
            subfolder=None,
        )
    assert "stale" not in FOLDER_CACHE


def test_ensure_event_folder_makes_the_sanitized_path_once() -> None:
    drive = FakeDrive()
    first = drive_ops.ensure_event_folder(
        drive, "root", season_year="2026", event_name=" Swing/Fling "
    )
    again = drive_ops.ensure_event_folder(
        drive, "root", season_year="2026", event_name="Swing-Fling"
    )
    assert first == again == drive.path("2026", "Events", "Swing-Fling")


def test_a_failed_ensure_event_folder_drops_the_folder_cache() -> None:
    drive = FakeDrive()
    drive.fail["ensure_folder"] = RuntimeError("boom")
    FOLDER_CACHE["stale"] = "gone"
    with pytest.raises(RuntimeError, match="boom"):
        drive_ops.ensure_event_folder(
            drive, "root", season_year="2026", event_name="Fling"
        )
    assert "stale" not in FOLDER_CACHE


def test_share_song_file_leaves_test_addresses_out() -> None:
    drive = FakeDrive()
    drive.add("root", "s.mp3", folder=False, id="s1")
    result = drive_ops.share_song_file(
        drive, "s1", ["a+clerk_test@example.com", "B@example.com", None]
    )
    assert result.shared == ["b@example.com"] and result.failed == []
    assert drive.calls == [("share_with_readers", ("s1", ("b@example.com",)))]


def test_share_song_file_with_only_test_addresses_calls_nothing() -> None:
    drive = FakeDrive()
    result = drive_ops.share_with_reader(drive, "s1", "a+CLERK_TEST@example.com")
    assert (result.shared, result.failed, drive.calls) == ([], [], [])


def test_remove_reader_removes_only_the_addresses_reader_permissions() -> None:
    drive = FakeDrive()
    drive.add("root", "s.mp3", folder=False, id="s1")
    drive.nodes["s1"].permissions = [
        ("a@example.com", "reader"),
        ("a@example.com", "writer"),
        ("b@example.com", "reader"),
    ]
    assert drive_ops.remove_reader(drive, "s1", " A@example.com ") == 1
    assert drive_ops.remove_reader(drive, "s1", "a@example.com") == 0
    assert drive.nodes["s1"].permissions == [
        ("a@example.com", "writer"),
        ("b@example.com", "reader"),
    ]


class _Detailed(Exception):
    def __init__(self, reasons: list[str]) -> None:
        super().__init__("HttpError 403")
        self.error_details = [{"reason": r} for r in reasons]


@pytest.mark.parametrize(
    ("error", "refused", "unauthorized"),
    [
        (_Detailed(["invalidSharingRequest"]), True, False),
        (_Detailed(["appNotAuthorizedToChild"]), False, True),
        (_Detailed(["rateLimitExceeded"]), False, False),
        (RuntimeError("bad request: INVALIDSHARINGREQUEST"), True, False),
        (RuntimeError("appNotAuthorizedToChild"), False, True),
        (RuntimeError("503"), False, False),
    ],
)
def test_drives_refusals_are_read_from_its_reasons_or_message(
    error: Exception, refused: bool, unauthorized: bool
) -> None:
    assert drive_ops.is_refused_recipient(error) is refused
    assert drive_ops.is_unauthorized_child(error) is unauthorized


# -- FX ---------------------------------------------------------------------


def _upload_original(drive: FakeDrive, *, test_file: bool = False) -> str:
    return drive_ops.upload_fx_original(
        drive,
        "root",
        b"audio",
        filename="horn.mp3",
        mime_type="audio/mpeg",
        fx_song_id="fx1",
        test_file=test_file,
    )


def test_an_fx_original_is_uploaded_tagged_to_originals_and_a_rerun_reuses_it() -> None:
    drive = FakeDrive()
    file_id = _upload_original(drive)
    node, originals = drive.nodes[file_id], drive.path("FX", "_originals")
    assert node.parents == {originals}
    assert (node.name, node.content, node.mime_type) == (
        "horn.mp3",
        b"audio",
        "audio/mpeg",
    )
    assert node.app_properties == {drive_ops.FX_SONG_APP_PROPERTY: "fx1"}
    resumable = True
    upload = ("upload_bytes", (originals, "horn.mp3", "audio/mpeg", resumable))
    assert upload in drive.calls
    assert _upload_original(drive) == file_id
    assert sum(1 for name, _ in drive.calls if name == "upload_bytes") == 1


def test_an_fx_file_made_outside_production_is_tagged_as_a_test_file() -> None:
    drive = FakeDrive()
    file_id = _upload_original(drive, test_file=True)
    assert drive.nodes[file_id].app_properties == {
        drive_ops.FX_SONG_APP_PROPERTY: "fx1",
        drive_ops.TEST_FILE_APP_PROPERTY: "1",
    }


def test_an_upload_without_a_file_id_raises() -> None:
    drive = FakeDrive()
    drive.upload_bytes = lambda **_: ""  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="did not return a file id"):
        _upload_original(drive)


@pytest.mark.parametrize(
    ("event_only", "folders"), [(False, ("FX",)), (True, ("FX", "_event_only"))]
)
def test_a_tagged_fx_file_goes_in_the_pool_or_its_event_only_folder(
    event_only: bool, folders: tuple[str, ...]
) -> None:
    drive = FakeDrive()

    def upload() -> str:
        return drive_ops.upload_fx_tagged(
            drive,
            "root",
            b"tagged",
            tag="fx1:abc",
            filename="Air Horn.mp3",
            mime_type="audio/mpeg",
            event_only=event_only,
            test_file=False,
        )

    file_id = upload()
    node = drive.nodes[file_id]
    assert node.parents == {drive.path(*folders)}
    assert node.app_properties == {drive_ops.FX_TAGGED_APP_PROPERTY: "fx1:abc"}
    assert upload() == file_id


def test_download_file_reads_the_files_bytes() -> None:
    drive = FakeDrive()
    drive.add("root", "a.mp3", folder=False, id="f1", content=b"abc")
    assert drive_ops.download_file(drive, "f1") == b"abc"


@pytest.mark.parametrize(
    ("subcategory", "folders"),
    [
        (None, ("2026", "Events", "Swing-Fling", "FX", "Walk-on")),
        ("Judge", ("2026", "Events", "Swing-Fling", "FX", "Walk-on", "Judge")),
    ],
)
def test_an_event_fx_copy_lands_in_its_category_and_a_rerun_reuses_it(
    subcategory: str | None, folders: tuple[str, ...]
) -> None:
    drive = FakeDrive()
    drive.add("root", "Air Horn.mp3", folder=False, id="tagged")

    def place() -> drive_ops.EventCopy:
        return drive_ops.copy_fx_to_event_folder(
            drive,
            "root",
            "tagged",
            tag="efx1:tagged",
            filename="Air Horn.mp3",
            season_year="2026",
            event_name="Swing/Fling",
            category="Walk-on",
            subcategory=subcategory,
            test_file=False,
        )

    first = place()
    assert first.folder_id == drive.path(*folders) and not first.reused
    assert drive.nodes[first.file_id].app_properties == {
        drive_ops.EVENT_FX_APP_PROPERTY: "efx1:tagged"
    }
    again = place()
    assert (again.file_id, again.reused) == (first.file_id, True)


def test_a_song_file_is_uploaded_with_the_claims_app_properties() -> None:
    fake = FakeDrive()
    folder = fake.add("root", "Novice")
    props = {"deejaytools_song_id": "s1", "deejaytools_test_file": "1"}

    file_id = drive_ops.upload_song_file(
        fake,
        folder,
        b"abc",
        filename="a.mp3",
        mime_type="audio/mpeg",
        app_properties=props,
    )

    node = fake.nodes[file_id]
    assert (node.name, node.content, node.app_properties) == ("a.mp3", b"abc", props)
    assert fake.calls == [("upload_bytes", (folder, "a.mp3", "audio/mpeg", True))]


def test_a_song_upload_without_a_file_id_raises() -> None:
    fake = FakeDrive()
    fake.upload_bytes = lambda **_: ""  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="file id"):
        drive_ops.upload_song_file(
            fake, "d1", b"", filename="a", mime_type="audio/mpeg", app_properties={}
        )
