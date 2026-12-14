"""The two flows, against a fake API and an in-memory Drive."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

import pytest
from mini_app_polis.deadline import RunDeadlineReached
from mini_app_polis.google.drive import FOLDER_CACHE
from mini_app_polis.mp3.tag import AudioTagger
from mini_app_polis.pipeline_status import RunReport

from deejaytools_worker_cog import jobs
from deejaytools_worker_cog.api_client import (
    CopyResult,
    EventFxResult,
    FxOriginalResult,
    FxTaggedResult,
    LeaseLost,
    MovedShare,
    MoveSharesResult,
    NotHandedToWorker,
    ShareFolderResult,
    WorkerApiError,
)
from deejaytools_worker_cog.drive_ops import (
    EVENT_FX_APP_PROPERTY,
    FX_SONG_APP_PROPERTY,
    FX_TAGGED_APP_PROPERTY,
    SUBMISSION_APP_PROPERTY,
    TEST_FILE_APP_PROPERTY,
)
from tests.unit.fakes import (
    FakeApi,
    FakeDrive,
    destination,
    job,
    mp3_bytes,
    sweep_claim,
)


def _report() -> RunReport:
    return RunReport(flow_name="test", repo="deejaytools-worker-cog")


def _drive(fake: FakeDrive, *, to_trash: bool = False) -> tuple[jobs.Drive, list[str]]:
    """A Drive for the flows, and a log of when it was built."""
    built: list[str] = []

    def facade() -> FakeDrive:
        built.append("facade")
        return fake

    return jobs.Drive(facade=facade, root=lambda: "root", to_trash=to_trash), built


def _not_handed() -> NotHandedToWorker:
    return NotHandedToWorker(409, "NOT_HANDED_TO_WORKER", "off")


def _lease_lost() -> LeaseLost:
    return LeaseLost(409, "LEASE_LOST", "gone")


# -- Drive jobs -----------------------------------------------------------


def test_every_due_trash_job_is_run_and_completed() -> None:
    fake = FakeDrive()
    for name in ("f1", "f2"):
        fake.add("root", f"{name}.mp3", folder=False, id=name)
    api = FakeApi(claims=[job("j1", file_id="f1"), job("j2", file_id="f2"), None])
    drive, _ = _drive(fake)
    report = _report()
    jobs.run_drive_jobs(api, drive, report)  # type: ignore[arg-type]
    assert api.calls == [
        ("claim",),
        ("complete", "j1"),
        ("claim",),
        ("complete", "j2"),
        ("claim",),
    ]
    deprecated = fake.path("_deprecated")
    assert fake.nodes["f1"].parents == {deprecated} == fake.nodes["f2"].parents
    assert report.processed == 2 and report.severity == "SUCCESS"


def test_outside_production_a_trash_job_trashes_the_file() -> None:
    fake = FakeDrive()
    fake.add("root", "f1.mp3", folder=False, id="f1")
    drive, _ = _drive(fake, to_trash=True)
    jobs.run_drive_jobs(FakeApi(claims=[job(file_id="f1")]), drive, _report())  # type: ignore[arg-type]
    assert fake.nodes["f1"].trashed


def test_nothing_due_never_builds_drive() -> None:
    api = FakeApi(claims=[None])
    drive, built = _drive(FakeDrive())
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    assert api.calls == [("claim",)] and built == []


def test_switched_off_in_the_api_the_run_ends_quietly() -> None:
    api = FakeApi(claims=[_not_handed()])
    drive, built = _drive(FakeDrive())
    report = _report()
    jobs.run_drive_jobs(api, drive, report)  # type: ignore[arg-type]
    assert built == [] and report.notes["not_handed_to_worker"] == 1
    assert report.severity == "SUCCESS"


def test_a_drive_error_fails_the_job_for_the_api_to_retry() -> None:
    fake = FakeDrive()
    fake.add("root", "f1.mp3", folder=False, id="f1")
    fake.fail["ensure_folder"] = RuntimeError("drive answered 503")
    api = FakeApi(claims=[job("j1", file_id="f1"), None])
    report = _report()
    drive, _ = _drive(fake)
    jobs.run_drive_jobs(api, drive, report)  # type: ignore[arg-type]
    assert ("fail", "j1", "drive answered 503", False) in api.calls
    assert report.severity == "WARN" and report.issues["failed"] == 1


def test_a_job_without_its_file_is_failed_not_refused() -> None:
    api = FakeApi(claims=[job("j1", file_id=None), None])
    drive, built = _drive(FakeDrive())
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    assert api.calls[1] == ("fail", "j1", "trash job j1 has no file_id", False)
    assert built == []


def test_a_kind_this_worker_does_not_run_is_failed_without_touching_drive() -> None:
    api = FakeApi(claims=[job("j1", kind="song_build"), None])
    drive, built = _drive(FakeDrive())
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    assert api.calls[1] == (
        "fail",
        "j1",
        "deejaytools-worker-cog does not run song_build jobs",
        False,
    )
    assert built == []


# -- copy, rename and move ------------------------------------------------


def _copy_job(id: str = "j1", **overrides: str) -> Any:
    context = {
        "submission_id": "sub-1",
        "source_file_id": "src",
        "filename": "Novice - Song.mp3",
    } | destination(**overrides)
    return job(id, kind="copy", file_id=None, context=context)


def _with_source(fake: FakeDrive) -> FakeDrive:
    fake.add(fake.path("2026", "Novice"), "upload.mp3", folder=False, id="src")
    return fake


def test_a_copy_job_makes_the_folders_copies_and_completes_with_the_copy() -> None:
    fake = _with_source(FakeDrive())
    api = FakeApi(claims=[_copy_job(), None])
    report = _report()
    drive, _ = _drive(fake)
    jobs.run_drive_jobs(api, drive, report)  # type: ignore[arg-type]
    folder = fake.path("2026", "Events", "Swing Fling", "Novice")
    copies = [i for i, n in fake.nodes.items() if folder in n.parents]
    assert len(copies) == 1
    copy = fake.nodes[copies[0]]
    assert copy.name == "Novice - Song.mp3"
    assert copy.app_properties == {SUBMISSION_APP_PROPERTY: "sub-1"}
    assert api.calls[1] == (
        "complete",
        "j1",
        CopyResult(file_id=copies[0], reused=False),
    )
    assert report.processed == 1 and report.severity == "SUCCESS"


def test_a_copy_job_with_a_round_copies_into_its_subfolder() -> None:
    fake = _with_source(FakeDrive())
    api = FakeApi(claims=[_copy_job(subfolder="Finals"), None])
    drive, _ = _drive(fake)
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    finals = fake.path("2026", "Events", "Swing Fling", "Novice", "Finals")
    assert [n.name for n in fake.nodes.values() if finals in n.parents] == [
        "Novice - Song.mp3"
    ]


def test_a_copy_job_reuses_the_copy_tagged_for_its_submission() -> None:
    fake = _with_source(FakeDrive())
    folder = fake.path("2026", "Events", "Swing Fling", "Novice")
    fake.add(
        folder,
        "earlier.mp3",
        folder=False,
        id="earlier",
        app_properties={SUBMISSION_APP_PROPERTY: "sub-1"},
    )
    api = FakeApi(claims=[_copy_job(), None])
    drive, _ = _drive(fake)
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    assert api.calls[1] == (
        "complete",
        "j1",
        CopyResult(file_id="earlier", reused=True),
    )
    assert not any(name == "copy_file" for name, _ in fake.calls)


def test_outside_production_a_copy_is_tagged_as_a_test_file() -> None:
    fake = _with_source(FakeDrive())
    api = FakeApi(claims=[_copy_job(), None])
    drive, _ = _drive(fake, to_trash=True)
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    result = api.calls[1][2]
    assert fake.nodes[result.file_id].app_properties == {
        SUBMISSION_APP_PROPERTY: "sub-1",
        TEST_FILE_APP_PROPERTY: "1",
    }


def test_a_copy_job_whose_copy_fails_is_failed_for_the_api_to_retry() -> None:
    fake = _with_source(FakeDrive())
    fake.fail["copy_file"] = RuntimeError("drive answered 500")
    api = FakeApi(claims=[_copy_job(), None])
    report = _report()
    drive, _ = _drive(fake)
    jobs.run_drive_jobs(api, drive, report)  # type: ignore[arg-type]
    assert api.calls[1] == ("fail", "j1", "drive answered 500", False)
    assert report.issues["failed"] == 1


def test_a_copy_job_without_its_context_is_failed() -> None:
    api = FakeApi(claims=[job("j1", kind="copy", file_id=None), None])
    drive, built = _drive(FakeDrive())
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    assert api.calls[1] == ("fail", "j1", "copy job j1 has no context", False)
    assert built == []


def test_a_rename_job_renames_the_copy_and_completes_without_a_result() -> None:
    fake = FakeDrive()
    fake.add("root", "old.mp3", folder=False, id="c1")
    context = {"submission_id": "sub-1", "file_id": "c1", "filename": "new.mp3"}
    api = FakeApi(
        claims=[job("j1", kind="rename", file_id=None, context=context), None]
    )
    drive, _ = _drive(fake)
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    assert fake.nodes["c1"].name == "new.mp3"
    assert api.calls[1] == ("complete", "j1")


def test_a_rename_job_without_its_file_is_failed() -> None:
    context = {"submission_id": "sub-1", "filename": "new.mp3"}
    api = FakeApi(
        claims=[job("j1", kind="rename", file_id=None, context=context), None]
    )
    drive, _ = _drive(FakeDrive())
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    assert api.calls[1] == ("fail", "j1", "rename job j1 context has no file_id", False)


def test_a_move_job_moves_and_renames_the_copy() -> None:
    fake = FakeDrive()
    old = fake.path("2026", "Events", "Swing Fling", "Novice")
    fake.add(old, "Novice - Song.mp3", folder=False, id="c1")
    context = {
        "submission_id": "sub-1",
        "file_id": "c1",
        "filename": "Intermediate - Song.mp3",
    } | destination(division="Intermediate", subfolder="Prelims")
    api = FakeApi(claims=[job("j1", kind="move", file_id=None, context=context), None])
    drive, _ = _drive(fake)
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    prelims = fake.path("2026", "Events", "Swing Fling", "Intermediate", "Prelims")
    assert fake.nodes["c1"].parents == {prelims}
    assert fake.nodes["c1"].name == "Intermediate - Song.mp3"
    assert api.calls[1] == ("complete", "j1")


def test_a_move_job_whose_move_fails_is_failed() -> None:
    fake = FakeDrive()
    fake.add("root", "a.mp3", folder=False, id="c1")
    fake.fail["move_file"] = RuntimeError("drive answered 403")
    context = {"submission_id": "sub-1", "file_id": "c1", "filename": "a.mp3"}
    context |= destination()
    api = FakeApi(claims=[job("j1", kind="move", file_id=None, context=context), None])
    drive, _ = _drive(fake)
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    assert api.calls[1] == ("fail", "j1", "drive answered 403", False)


# -- the share kinds -------------------------------------------------------


class _DriveError(Exception):
    """A Drive error with Drive's reasons, as googleapiclient's HttpError
    carries them (``error_details``)."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"<HttpError 403 returned {reason!r}>")
        self.error_details = [{"reason": reason}]


def _share_folder_job(id: str = "j1", email: str = "dj@example.com") -> Any:
    context = {
        "event_id": "ev-1",
        "user_id": "user-1",
        "email": email,
        "season_year": "2026",
        "event_name": "Swing Fling",
    }
    return job(id, kind="share_event_folder", file_id=None, context=context)


def test_a_share_folder_job_makes_the_folder_shares_it_and_completes_with_it() -> None:
    fake = FakeDrive()
    api = FakeApi(claims=[_share_folder_job(email=" DJ@Example.com "), None])
    report = _report()
    drive, _ = _drive(fake)
    jobs.run_drive_jobs(api, drive, report)  # type: ignore[arg-type]
    folder = fake.path("2026", "Events", "Swing Fling")
    assert fake.nodes[folder].permissions == [("dj@example.com", "reader")]
    assert api.calls[1] == ("complete", "j1", ShareFolderResult(folder_id=folder))
    assert report.processed == 1


def test_a_share_folder_job_reuses_the_events_folder() -> None:
    fake = FakeDrive()
    folder = fake.path("2026", "Events", "Swing Fling")
    api = FakeApi(claims=[_share_folder_job(), None])
    drive, _ = _drive(fake)
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    assert api.calls[1] == ("complete", "j1", ShareFolderResult(folder_id=folder))


@pytest.mark.parametrize(
    ("reason", "says"),
    [
        ("invalidSharingRequest", "address of user user-1 (invalidSharingRequest)"),
        ("appNotAuthorizedToChild", "cannot share (appNotAuthorizedToChild)"),
    ],
)
def test_a_share_drive_refuses_is_refused(reason: str, says: str) -> None:
    fake = FakeDrive()
    fake.refuse["dj@example.com"] = _DriveError(reason)
    api = FakeApi(claims=[_share_folder_job(), None])
    report = _report()
    drive, _ = _drive(fake)
    jobs.run_drive_jobs(api, drive, report)  # type: ignore[arg-type]
    _, job_id, error, refused = api.calls[1]
    assert (job_id, refused) == ("j1", True) and says in error
    assert "dj@example.com" not in error
    assert report.issues["failed"] == 1


def test_a_refusal_named_only_in_the_message_is_refused() -> None:
    fake = FakeDrive()
    fake.refuse["dj@example.com"] = RuntimeError("Bad Request: invalidSharingRequest")
    api = FakeApi(claims=[_share_folder_job(), None])
    drive, _ = _drive(fake)
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    assert api.calls[1][3] is True


def test_any_other_share_failure_is_failed_for_the_api_to_retry() -> None:
    fake = FakeDrive()
    fake.refuse["dj@example.com"] = _DriveError("rateLimitExceeded")
    api = FakeApi(claims=[_share_folder_job(), None])
    drive, _ = _drive(fake)
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    assert api.calls[1][0] == "fail" and api.calls[1][3] is False


@pytest.mark.parametrize("email", ["not-an-address", "dj+clerk_test@example.com"])
def test_an_address_drive_cannot_share_with_is_refused(email: str) -> None:
    fake = FakeDrive()
    api = FakeApi(claims=[_share_folder_job(email=email), None])
    drive, _ = _drive(fake)
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    assert api.calls[1] == (
        "fail",
        "j1",
        "share_event_folder: the email address of user user-1 is not one Drive "
        "can share with",
        True,
    )
    assert not [c for c in fake.calls if c[0] == "share_with_readers" and c[1][1]]


def test_a_share_folder_job_whose_folder_fails_drops_the_cache_and_is_retried() -> None:
    fake = FakeDrive()
    fake.fail["ensure_folder"] = RuntimeError("drive answered 503")
    FOLDER_CACHE["stale"] = "gone"
    api = FakeApi(claims=[_share_folder_job(), None])
    drive, _ = _drive(fake)
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    assert api.calls[1] == ("fail", "j1", "drive answered 503", False)
    assert "stale" not in FOLDER_CACHE


def test_a_share_job_without_its_context_is_failed() -> None:
    api = FakeApi(claims=[job("j1", kind="share_event_folder", file_id=None), None])
    drive, built = _drive(FakeDrive())
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    assert api.calls[1] == (
        "fail",
        "j1",
        "share_event_folder job j1 has no context",
        False,
    )
    assert built == []


def test_an_unshare_job_removes_the_reader_from_each_folder() -> None:
    fake = FakeDrive()
    f1, f2 = fake.path("2026", "Events", "A"), fake.path("2025", "Events", "B")
    fake.nodes[f1].permissions = [("dj@example.com", "reader"), ("x@y.com", "reader")]
    fake.nodes[f2].permissions = [("dj@example.com", "writer")]
    context = {
        "event_id": "ev-1",
        "user_id": "user-1",
        "email": "dj@example.com",
        "folder_ids": [f1, f2],
    }
    api = FakeApi(
        claims=[
            job("j1", kind="unshare_event_folder", file_id=None, context=context),
            None,
        ]
    )
    drive, _ = _drive(fake)
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    assert fake.nodes[f1].permissions == [("x@y.com", "reader")]
    assert fake.nodes[f2].permissions == [("dj@example.com", "writer")]
    assert api.calls[1] == ("complete", "j1")


def test_an_unshare_job_whose_removal_fails_is_failed_for_the_api_to_retry() -> None:
    fake = FakeDrive()
    fake.fail["remove_permission"] = RuntimeError("drive answered 500")
    context = {"email": "dj@example.com", "folder_ids": ["f1"]}
    api = FakeApi(
        claims=[
            job("j1", kind="unshare_event_folder", file_id=None, context=context),
            None,
        ]
    )
    drive, _ = _drive(fake)
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    assert api.calls[1] == ("fail", "j1", "drive answered 500", False)


def _share_song_job(email: str = "partner@example.com") -> Any:
    context = {"song_id": "song-1", "file_id": "s1", "email": email}
    return job("j1", kind="share_song", file_id="s1", context=context)


def test_a_share_song_job_shares_the_file_with_the_partner() -> None:
    fake = FakeDrive()
    fake.add("root", "song.mp3", folder=False, id="s1")
    api = FakeApi(claims=[_share_song_job(), None])
    drive, _ = _drive(fake)
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    assert fake.nodes["s1"].permissions == [("partner@example.com", "reader")]
    assert api.calls[1] == ("complete", "j1")


def test_a_share_song_drive_refuses_still_completes() -> None:
    fake = FakeDrive()
    fake.add("root", "song.mp3", folder=False, id="s1")
    fake.refuse["partner@example.com"] = _DriveError("invalidSharingRequest")
    api = FakeApi(claims=[_share_song_job(), None])
    report = _report()
    drive, _ = _drive(fake)
    jobs.run_drive_jobs(api, drive, report)  # type: ignore[arg-type]
    assert api.calls[1] == ("complete", "j1") and report.processed == 1


def test_a_share_song_job_never_shares_with_a_test_address() -> None:
    fake = FakeDrive()
    fake.add("root", "song.mp3", folder=False, id="s1")
    api = FakeApi(claims=[_share_song_job("p+clerk_test@example.com"), None])
    drive, _ = _drive(fake)
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    assert fake.calls == [] and api.calls[1] == ("complete", "j1")


def _move_shares_job(folder_ids: list[str], song_file_ids: list[str]) -> Any:
    context = {
        "user_id": "user-1",
        "previous_email": "old@example.com",
        "email": "new@example.com",
        "folder_ids": folder_ids,
        "song_file_ids": song_file_ids,
    }
    return job("j1", kind="move_user_shares", file_id=None, context=context)


def test_a_move_shares_job_moves_each_share_and_reports_each() -> None:
    fake = FakeDrive()
    folder = fake.path("2026", "Events", "A")
    fake.nodes[folder].permissions = [("old@example.com", "reader")]
    for song in ("s1", "s2"):
        fake.add("root", f"{song}.mp3", folder=False, id=song)
    fake.nodes["s1"].permissions = [("old@example.com", "reader")] * 2
    api = FakeApi(claims=[_move_shares_job([folder], ["s1", "s2"]), None])
    drive, _ = _drive(fake)
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    assert api.calls[1] == (
        "complete",
        "j1",
        MoveSharesResult(
            moved=[
                MovedShare(kind="folder", file_id=folder, removed=1),
                MovedShare(kind="song_file", file_id="s1", removed=2, shared=True),
                MovedShare(kind="song_file", file_id="s2", removed=0, shared=True),
            ]
        ),
    )
    assert fake.nodes[folder].permissions == []
    assert fake.nodes["s1"].permissions == [("new@example.com", "reader")]


def test_a_song_file_drive_will_not_share_is_reported_not_shared() -> None:
    fake = FakeDrive()
    fake.add("root", "s1.mp3", folder=False, id="s1")
    fake.nodes["s1"].permissions = [("old@example.com", "reader")]
    fake.refuse["new@example.com"] = _DriveError("invalidSharingRequest")
    api = FakeApi(claims=[_move_shares_job([], ["s1"]), None])
    report = _report()
    drive, _ = _drive(fake)
    jobs.run_drive_jobs(api, drive, report)  # type: ignore[arg-type]
    assert api.calls[1] == (
        "complete",
        "j1",
        MoveSharesResult(
            moved=[MovedShare(kind="song_file", file_id="s1", removed=1, shared=False)]
        ),
    )
    assert report.processed == 1


def test_a_move_shares_job_with_nothing_recorded_completes_with_nothing() -> None:
    api = FakeApi(claims=[_move_shares_job([], []), None])
    drive, _ = _drive(FakeDrive())
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    assert api.calls[1] == ("complete", "j1", MoveSharesResult(moved=[]))


def test_a_move_shares_job_whose_drive_call_fails_is_failed_to_retry() -> None:
    fake = FakeDrive()
    folder = fake.path("2026", "Events", "A")
    fake.fail["remove_permission"] = RuntimeError("drive answered 500")
    fake.fail_after["remove_permission"] = 1
    fake.add("root", "s1.mp3", folder=False, id="s1")
    api = FakeApi(claims=[_move_shares_job([folder], ["s1"]), None])
    drive, _ = _drive(fake)
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    assert api.calls[1] == ("fail", "j1", "drive answered 500", False)


def test_a_move_shares_job_without_its_old_address_is_failed() -> None:
    context = {"email": "new@example.com", "folder_ids": [], "song_file_ids": []}
    api = FakeApi(
        claims=[job("j1", kind="move_user_shares", file_id=None, context=context), None]
    )
    drive, _ = _drive(FakeDrive())
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    assert api.calls[1] == (
        "fail",
        "j1",
        "move_user_shares job j1 context has no previous_email",
        False,
    )


def test_a_lost_lease_on_completion_is_skipped_and_the_loop_goes_on() -> None:
    fake = FakeDrive()
    fake.add("root", "f1.mp3", folder=False, id="f1")
    api = FakeApi(
        claims=[job("j1", file_id="f1"), None], raise_on={"complete": _lease_lost()}
    )
    report = _report()
    drive, _ = _drive(fake)
    jobs.run_drive_jobs(api, drive, report)  # type: ignore[arg-type]
    assert report.notes["lease_lost"] == 1 and report.processed == 0
    assert api.calls[-1] == ("claim",)


def test_a_lost_lease_on_failure_is_skipped() -> None:
    api = FakeApi(
        claims=[job("j1", file_id=None), None], raise_on={"fail": _lease_lost()}
    )
    report = _report()
    drive, _ = _drive(FakeDrive())
    jobs.run_drive_jobs(api, drive, report)  # type: ignore[arg-type]
    assert report.notes["lease_lost"] == 1 and not report.issues


def test_no_claim_once_the_run_is_short_of_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        jobs, "remaining_seconds", lambda: jobs.CLAIM_RESERVE_SECONDS - 1
    )
    api = FakeApi(claims=[job()])
    report = _report()
    drive, _ = _drive(FakeDrive())
    jobs.run_drive_jobs(api, drive, report)  # type: ignore[arg-type]
    assert api.calls == [] and report.notices["stopped_for_time"] == 1


def test_the_run_deadline_mid_job_is_not_the_jobs_failure() -> None:
    fake = FakeDrive()
    fake.add("root", "f1.mp3", folder=False, id="f1")
    fake.fail["ensure_folder"] = RunDeadlineReached("late")
    api = FakeApi(claims=[job(file_id="f1")])
    drive, _ = _drive(fake)
    with pytest.raises(RunDeadlineReached):
        jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    assert not [c for c in api.calls if c[0] == "fail"]


def test_default_drive_builds_nothing_until_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made: list[Any] = []

    def facade() -> str:
        made.append(1)
        return "facade"

    monkeypatch.setattr(jobs.drive_ops, "drive_facade", facade)
    drive = jobs.default_drive(to_trash=False)
    assert made == []
    assert drive.facade() == "facade" and drive.facade() == "facade"
    assert made == [1] and drive.root() == "root"


# -- the folder sweep -----------------------------------------------------


def _events(fake: FakeDrive) -> dict[str, str]:
    """Four event folders: kept, empty, holding a file, and empty again."""
    kept = fake.path("2026", "Events", "Kept")
    empty = fake.path("2026", "Events", "Gone")
    fake.add(empty, "Novice")
    full = fake.path("2025", "Events", "Has Files")
    fake.add(full, "song.mp3", folder=False)
    other = fake.path("2025", "Events", "Also Gone")
    return {"kept": kept, "empty": empty, "full": full, "other": other}


def test_the_sweep_trashes_unmapped_empty_event_folders_and_completes() -> None:
    fake = FakeDrive()
    ids = _events(fake)
    api = FakeApi(sweep=sweep_claim(limit=3, keep=[("2026", "Kept")]))
    report = _report()
    drive, _ = _drive(fake)
    jobs.run_folder_sweep(api, drive, report)  # type: ignore[arg-type]
    assert fake.nodes[ids["empty"]].trashed and fake.nodes[ids["other"]].trashed
    assert not fake.nodes[ids["kept"]].trashed and not fake.nodes[ids["full"]].trashed
    assert api.calls[-1] == ("complete_sweep", "claim-1", 2)
    assert report.processed == 2


def test_the_sweep_stops_at_its_limit() -> None:
    fake = FakeDrive()
    _events(fake)
    api = FakeApi(sweep=sweep_claim(limit=1, keep=[("2026", "Kept")]))
    drive, _ = _drive(fake)
    jobs.run_folder_sweep(api, drive, _report())  # type: ignore[arg-type]
    assert api.calls[-1] == ("complete_sweep", "claim-1", 1)
    assert (
        sum(
            1
            for n in fake.nodes.values()
            if n.trashed and n.name in {"Gone", "Also Gone"}
        )
        == 1
    )


def test_a_sweep_held_by_another_claim_does_nothing() -> None:
    api = FakeApi(sweep=None)
    drive, built = _drive(FakeDrive())
    report = _report()
    jobs.run_folder_sweep(api, drive, report)  # type: ignore[arg-type]
    assert built == [] and api.calls == [("claim_sweep",)]
    assert report.notes["held_by_another_claim"] == 1


def test_a_sweep_switched_off_in_the_api_ends_quietly() -> None:
    api = FakeApi(sweep=_not_handed())
    drive, built = _drive(FakeDrive())
    jobs.run_folder_sweep(api, drive, _report())  # type: ignore[arg-type]
    assert built == []


def test_a_drive_error_releases_the_claim_with_what_was_trashed_and_raises() -> None:
    fake = FakeDrive()
    _events(fake)
    fake.fail["trash_file"] = RuntimeError("drive 500")
    fake.fail_after["trash_file"] = 2  # "Gone" and its Novice folder
    api = FakeApi(sweep=sweep_claim(limit=3, keep=[("2026", "Kept")]))
    drive, _ = _drive(fake)
    with pytest.raises(RuntimeError, match="drive 500"):
        jobs.run_folder_sweep(api, drive, _report())  # type: ignore[arg-type]
    assert api.calls[-1] == ("complete_sweep", "claim-1", 1)


def test_a_failed_release_does_not_hide_the_drive_error() -> None:
    fake = FakeDrive()
    fake.fail["get_all_subfolders"] = RuntimeError("drive 500")
    api = FakeApi(
        sweep=sweep_claim(), raise_on={"complete_sweep": RuntimeError("api down")}
    )
    drive, _ = _drive(fake)
    with pytest.raises(RuntimeError, match="drive 500"):
        jobs.run_folder_sweep(api, drive, _report())  # type: ignore[arg-type]


def test_a_lost_sweep_lease_is_noted() -> None:
    api = FakeApi(sweep=sweep_claim(), raise_on={"complete_sweep": _lease_lost()})
    report = _report()
    drive, _ = _drive(FakeDrive())
    jobs.run_folder_sweep(api, drive, report)  # type: ignore[arg-type]
    assert report.notes["lease_lost"] == 1


# -- FX jobs ----------------------------------------------------------------


def _build_job(id: str = "j1") -> Any:
    return job(
        id,
        kind="build_fx_song",
        file_id=None,
        context={
            "fx_song_id": "fx1",
            "filename": "horn.mp3",
            "mime_type": "audio/mpeg",
        },
    )


def test_a_build_job_stores_the_staged_bytes_and_completes_with_the_original() -> None:
    fake = FakeDrive()
    api = FakeApi(claims=[_build_job(), None], staged={"j1": b"staged audio"})
    report = _report()
    drive, _ = _drive(fake)
    jobs.run_drive_jobs(api, drive, report)  # type: ignore[arg-type]
    originals = fake.path("FX", "_originals")
    stored = [i for i, n in fake.nodes.items() if originals in n.parents]
    assert len(stored) == 1
    node = fake.nodes[stored[0]]
    assert (node.name, node.content) == ("horn.mp3", b"staged audio")
    assert node.app_properties == {FX_SONG_APP_PROPERTY: "fx1"}
    assert api.calls[1:3] == [
        ("staged", "j1"),
        ("complete", "j1", FxOriginalResult(original_file_id=stored[0])),
    ]
    assert report.processed == 1 and report.severity == "SUCCESS"


def test_a_build_job_rerun_reuses_the_original_an_earlier_run_stored() -> None:
    fake = FakeDrive()
    fake.add(
        fake.path("FX", "_originals"),
        "horn.mp3",
        folder=False,
        id="earlier",
        app_properties={FX_SONG_APP_PROPERTY: "fx1"},
    )
    api = FakeApi(claims=[_build_job(), None], staged={"j1": b"staged audio"})
    drive, _ = _drive(fake)
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    assert not any(name == "upload_bytes" for name, _ in fake.calls)
    assert api.calls[2] == (
        "complete",
        "j1",
        FxOriginalResult(original_file_id="earlier"),
    )


def test_a_build_job_with_nothing_staged_is_failed_without_touching_drive() -> None:
    fake = FakeDrive()
    nothing = WorkerApiError(404, "NOT_FOUND", "nothing staged")
    api = FakeApi(claims=[_build_job(), None], staged={"j1": nothing})
    report = _report()
    drive, built = _drive(fake)
    jobs.run_drive_jobs(api, drive, report)  # type: ignore[arg-type]
    assert built == []
    assert api.calls[2] == ("fail", "j1", str(nothing), False)
    assert report.issues["failed"] == 1


def test_a_build_job_whose_lease_is_lost_fetching_its_bytes_is_skipped() -> None:
    api = FakeApi(claims=[_build_job(), None], staged={"j1": _lease_lost()})
    report = _report()
    drive, _ = _drive(FakeDrive())
    jobs.run_drive_jobs(api, drive, report)  # type: ignore[arg-type]
    assert [c[0] for c in api.calls] == ["claim", "staged", "claim"]
    assert report.notes["lease_lost"] == 1 and not report.issues


def _retag_job(*, event_only: bool = False, replaces: str = "") -> Any:
    return job(
        "j1",
        kind="retag_fx_song",
        file_id=None,
        context={
            "fx_song_id": "fx1",
            "source_file_id": "orig",
            "tags": {"title": "Air Horn", "artist": "Walk-on - Judge", "genre": "_FX_"},
            "mime_type": "audio/mpeg",
            "filename": "Air Horn.mp3",
            "tag": "fx1:abc",
            "event_only": event_only,
            "tagged_with": "Air Horn\x1fWalk-on - Judge",
            "replaces": replaces,
        },
    )


def _with_original(fake: FakeDrive) -> FakeDrive:
    fake.add(
        fake.path("FX", "_originals"),
        "horn.mp3",
        folder=False,
        id="orig",
        content=mp3_bytes(),
    )
    return fake


def test_a_retag_job_tags_the_original_and_completes_echoing_the_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tagged: list[dict[str, Any]] = []

    def tag(data: bytes, **tags: Any) -> bytes:
        tagged.append({"data": data, **tags})
        return b"tagged " + data[:4]

    monkeypatch.setattr(jobs.tagging, "tag_fx_bytes", tag)
    fake = _with_original(FakeDrive())
    api = FakeApi(claims=[_retag_job(replaces="old-tagged"), None])
    report = _report()
    drive, _ = _drive(fake)
    jobs.run_drive_jobs(api, drive, report)  # type: ignore[arg-type]
    assert tagged == [
        {
            "data": mp3_bytes(),
            "title": "Air Horn",
            "artist": "Walk-on - Judge",
            "genre": "_FX_",
            "mime_type": "audio/mpeg",
        }
    ]
    pool = fake.path("FX")
    stored = [
        i
        for i, n in fake.nodes.items()
        if pool in n.parents and n.name.endswith(".mp3")
    ]
    assert len(stored) == 1
    node = fake.nodes[stored[0]]
    assert (node.name, node.content) == ("Air Horn.mp3", b"tagged " + mp3_bytes()[:4])
    assert node.app_properties == {FX_TAGGED_APP_PROPERTY: "fx1:abc"}
    assert api.calls[1] == (
        "complete",
        "j1",
        FxTaggedResult(
            file_id=stored[0],
            tagged_with="Air Horn\x1fWalk-on - Judge",
            replaces="old-tagged",
        ),
    )
    assert report.processed == 1


def test_a_retag_job_writes_real_tags_with_the_shared_tagger() -> None:
    fake = _with_original(FakeDrive())
    api = FakeApi(claims=[_retag_job(), None])
    drive, _ = _drive(fake)
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    result = api.calls[1][2]
    assert isinstance(result, FxTaggedResult) and result.replaces == ""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "tagged.mp3"
        path.write_bytes(fake.nodes[result.file_id].content)
        snapshot = AudioTagger().read(str(path))
    assert getattr(snapshot, "tags", None) == {
        "tracktitle": "Air Horn",
        "artist": "Walk-on - Judge",
        "genre": "_FX_",
    }


def test_a_retag_job_rerun_reuses_the_file_tagged_for_it() -> None:
    fake = _with_original(FakeDrive())
    fake.add(
        fake.path("FX", "_event_only"),
        "Air Horn.mp3",
        folder=False,
        id="earlier",
        app_properties={FX_TAGGED_APP_PROPERTY: "fx1:abc"},
    )
    api = FakeApi(claims=[_retag_job(event_only=True), None])
    drive, _ = _drive(fake)
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    assert not any(name == "upload_bytes" for name, _ in fake.calls)
    result = api.calls[1][2]
    assert isinstance(result, FxTaggedResult) and result.file_id == "earlier"


def test_a_retag_job_without_its_tags_is_failed() -> None:
    claimed = job(
        "j1",
        kind="retag_fx_song",
        file_id=None,
        context={"fx_song_id": "fx1", "filename": "a.mp3", "mime_type": "audio/mpeg"},
    )
    api = FakeApi(claims=[claimed, None])
    drive, built = _drive(FakeDrive())
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    assert built == []
    assert (
        api.calls[1][0] == "fail"
        and "context has no source_file_id" in (api.calls[1][2])
    )


def test_a_retag_job_whose_download_fails_is_failed_for_the_api_to_retry() -> None:
    fake = _with_original(FakeDrive())
    fake.fail["download_file_bytes"] = RuntimeError("drive down")
    api = FakeApi(claims=[_retag_job(), None])
    drive, _ = _drive(fake)
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    assert api.calls[1] == ("fail", "j1", "drive down", False)


def _place_job(subcategory: str = "") -> Any:
    return job(
        "j1",
        kind="place_event_fx",
        file_id=None,
        context={
            "event_fx_id": "efx1",
            "source_file_id": "tagged",
            "tag": "efx1:tagged",
            "filename": "Air Horn.mp3",
            "season_year": "2026",
            "event_name": "Swing Fling",
            "category": "Walk-on",
            "subcategory": subcategory,
        },
    )


@pytest.mark.parametrize(
    ("subcategory", "folders"),
    [("", ("Walk-on",)), ("Judge", ("Walk-on", "Judge"))],
)
def test_a_place_job_copies_into_the_events_category_and_completes_with_it(
    subcategory: str, folders: tuple[str, ...]
) -> None:
    fake = FakeDrive()
    fake.add(fake.path("FX"), "Air Horn.mp3", folder=False, id="tagged")
    api = FakeApi(claims=[_place_job(subcategory), None])
    drive, _ = _drive(fake, to_trash=True)
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    folder = fake.path("2026", "Events", "Swing Fling", "FX", *folders)
    copies = [i for i, n in fake.nodes.items() if folder in n.parents]
    assert len(copies) == 1
    assert fake.nodes[copies[0]].app_properties == {
        EVENT_FX_APP_PROPERTY: "efx1:tagged",
        TEST_FILE_APP_PROPERTY: "1",
    }
    assert api.calls[1] == (
        "complete",
        "j1",
        EventFxResult(file_id=copies[0], folder_id=folder, source_file_id="tagged"),
    )


def test_a_place_job_rerun_reuses_the_events_copy() -> None:
    fake = FakeDrive()
    folder = fake.path("2026", "Events", "Swing Fling", "FX", "Walk-on")
    fake.add(
        folder,
        "Air Horn.mp3",
        folder=False,
        id="earlier",
        app_properties={EVENT_FX_APP_PROPERTY: "efx1:tagged"},
    )
    api = FakeApi(claims=[_place_job(), None])
    drive, _ = _drive(fake)
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    assert not any(name == "copy_file" for name, _ in fake.calls)
    assert api.calls[1] == (
        "complete",
        "j1",
        EventFxResult(file_id="earlier", folder_id=folder, source_file_id="tagged"),
    )


@pytest.mark.parametrize("kind", ["build_fx_song", "place_event_fx"])
def test_an_fx_job_without_its_context_is_failed(kind: str) -> None:
    api = FakeApi(claims=[job("j1", kind=kind, file_id=None), None])
    drive, built = _drive(FakeDrive())
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    assert built == []
    assert api.calls[1] == ("fail", "j1", f"{kind} job j1 has no context", False)
