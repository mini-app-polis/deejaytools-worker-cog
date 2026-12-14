"""The two flows, against a fake API and an in-memory Drive."""

from __future__ import annotations

from typing import Any

import pytest
from mini_app_polis.deadline import RunDeadlineReached
from mini_app_polis.pipeline_status import RunReport

from deejaytools_worker_cog import jobs
from deejaytools_worker_cog.api_client import LeaseLost, NotHandedToWorker
from tests.unit.fakes import FakeApi, FakeDrive, job, sweep_claim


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
    api = FakeApi(claims=[job("j1", kind="copy"), None])
    drive, built = _drive(FakeDrive())
    jobs.run_drive_jobs(api, drive, _report())  # type: ignore[arg-type]
    assert api.calls[1] == (
        "fail",
        "j1",
        "deejaytools-worker-cog does not run copy jobs",
        False,
    )
    assert built == []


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
