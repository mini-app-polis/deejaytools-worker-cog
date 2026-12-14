"""In-memory stand-ins for Drive and api-deejaytools' worker routes."""

from __future__ import annotations

import itertools
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from mini_app_polis.google.types import DriveFile

from deejaytools_worker_cog.api_client import DriveJob, SweepClaim
from deejaytools_worker_cog.drive_ops import FOLDER_MIME_TYPE

FILE_MIME_TYPE = "audio/mpeg"


@dataclass
class Node:
    name: str
    mime_type: str
    parents: set[str]
    trashed: bool = False


class FakeDrive:
    """The parts of DriveFacade the worker calls, over an in-memory tree.

    ``fail`` maps a method name to the exception it raises, optionally after
    ``fail_after[name]`` calls that succeed.
    """

    def __init__(self) -> None:
        self.nodes: dict[str, Node] = {"root": Node("root", FOLDER_MIME_TYPE, set())}
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.fail: dict[str, BaseException] = {}
        self.fail_after: dict[str, int] = {}
        self._ids = itertools.count(1)

    # -- building the tree --------------------------------------------------

    def add(
        self, parent: str, name: str, *, folder: bool = True, id: str | None = None
    ) -> str:
        node_id = id or f"{name}-{next(self._ids)}"
        mime = FOLDER_MIME_TYPE if folder else FILE_MIME_TYPE
        self.nodes[node_id] = Node(name, mime, {parent})
        return node_id

    def path(self, *names: str) -> str:
        """Make ``root/<names…>`` as folders, reusing any already there."""
        current = "root"
        for name in names:
            found = [
                i
                for i, n in self.nodes.items()
                if current in n.parents and n.name == name and not n.trashed
            ]
            current = found[0] if found else self.add(current, name)
        return current

    # -- the facade ---------------------------------------------------------

    def _record(self, name: str, *args: Any) -> None:
        self.calls.append((name, args))
        if name in self.fail:
            left = self.fail_after.get(name, 0)
            if left <= 0:
                raise self.fail[name]
            self.fail_after[name] = left - 1

    def _children(self, parent: str) -> Iterable[tuple[str, Node]]:
        return (
            (i, n)
            for i, n in self.nodes.items()
            if parent in n.parents and not n.trashed
        )

    def get_all_subfolders(self, parent_folder_id: str) -> list[DriveFile]:
        self._record("get_all_subfolders", parent_folder_id)
        return [
            DriveFile(id=i, name=n.name, mime_type=n.mime_type)
            for i, n in self._children(parent_folder_id)
            if n.mime_type == FOLDER_MIME_TYPE
        ]

    def get_files_in_folder(self, folder_id: str) -> list[DriveFile]:
        self._record("get_files_in_folder", folder_id)
        return [
            DriveFile(id=i, name=n.name, mime_type=n.mime_type)
            for i, n in self._children(folder_id)
        ]

    def trash_file(self, file_id: str) -> None:
        self._record("trash_file", file_id)
        self.nodes[file_id].trashed = True

    def ensure_folder(self, parent_id: str, name: str) -> str:
        self._record("ensure_folder", parent_id, name)
        for i, n in self._children(parent_id):
            if n.name == name and n.mime_type == FOLDER_MIME_TYPE:
                return i
        return self.add(parent_id, name)

    def move_file(
        self, file_id: str, *, new_parent_id: str, remove_from_parents: bool = True
    ) -> None:
        self._record("move_file", file_id, new_parent_id, remove_from_parents)
        node = self.nodes[file_id]
        node.parents = (
            {new_parent_id} if remove_from_parents else {*node.parents, new_parent_id}
        )


def job(
    id: str = "job-1",
    *,
    kind: str = "trash",
    file_id: str | None = "file-1",
    attempts: int = 0,
) -> DriveJob:
    return DriveJob(
        id=id, kind=kind, file_id=file_id, attempts=attempts, lease_expires_at=1
    )


def sweep_claim(*, limit: int = 3, keep: Iterable[tuple[str, str]] = ()) -> SweepClaim:
    return SweepClaim(
        claim_id="claim-1",
        lease_expires_at=1,
        limit=limit,
        keep=[{"season": s, "name": n} for s, n in keep],  # type: ignore[misc]
    )


@dataclass
class FakeApi:
    """api-deejaytools' worker routes: claims answered from ``claims`` in
    order (a value, None, or an exception to raise), and every call
    recorded."""

    claims: list[Any] = field(default_factory=list)
    sweep: Any = None
    raise_on: dict[str, BaseException] = field(default_factory=dict)
    calls: list[tuple[Any, ...]] = field(default_factory=list)

    def _maybe_raise(self, name: str) -> None:
        if name in self.raise_on:
            raise self.raise_on[name]

    def claim_drive_job(self) -> DriveJob | None:
        self.calls.append(("claim",))
        answer = self.claims.pop(0) if self.claims else None
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def complete_drive_job(self, job_id: str) -> None:
        self.calls.append(("complete", job_id))
        self._maybe_raise("complete")

    def fail_drive_job(self, job_id: str, error: str, *, refused: bool) -> None:
        self.calls.append(("fail", job_id, error, refused))
        self._maybe_raise("fail")

    def claim_folder_sweep(self) -> SweepClaim | None:
        self.calls.append(("claim_sweep",))
        if isinstance(self.sweep, BaseException):
            raise self.sweep
        return self.sweep

    def complete_folder_sweep(self, claim_id: str, trashed: int) -> None:
        self.calls.append(("complete_sweep", claim_id, trashed))
        self._maybe_raise("complete_sweep")

    def close(self) -> None:
        self.calls.append(("close",))
