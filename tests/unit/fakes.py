"""In-memory stand-ins for Drive and api-deejaytools' worker routes."""

from __future__ import annotations

import io
import itertools
import wave
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from mini_app_polis.google.drive import DownloadedFile, ShareResult
from mini_app_polis.google.types import DriveFile

from deejaytools_worker_cog.api_client import (
    AudioCheckClaim,
    AudioCheckResult,
    CompletionResult,
    DriveJob,
    RecordedSongFile,
    SongBuildClaim,
    SongClaim,
    SweepClaim,
    WaveformClaim,
)
from deejaytools_worker_cog.drive_ops import FOLDER_MIME_TYPE

FILE_MIME_TYPE = "audio/mpeg"


@dataclass
class Node:
    name: str
    mime_type: str
    parents: set[str]
    trashed: bool = False
    app_properties: dict[str, str] = field(default_factory=dict)
    #: (address, role) of each user permission on it.
    permissions: list[tuple[str, str]] = field(default_factory=list)
    content: bytes = b""


class FakeDrive:
    """The parts of DriveFacade the worker calls, over an in-memory tree.

    ``fail`` maps a method name to the exception it raises, optionally after
    ``fail_after[name]`` calls that succeed. ``refuse`` maps an address to
    the exception ``share_with_readers`` reports for it in ``failed``.
    """

    def __init__(self) -> None:
        self.nodes: dict[str, Node] = {"root": Node("root", FOLDER_MIME_TYPE, set())}
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.fail: dict[str, BaseException] = {}
        self.fail_after: dict[str, int] = {}
        self.refuse: dict[str, Exception] = {}
        self._ids = itertools.count(1)

    # -- building the tree --------------------------------------------------

    def add(
        self,
        parent: str,
        name: str,
        *,
        folder: bool = True,
        id: str | None = None,
        app_properties: dict[str, str] | None = None,
        content: bytes = b"",
        mime_type: str = FILE_MIME_TYPE,
    ) -> str:
        node_id = id or f"{name}-{next(self._ids)}"
        mime = FOLDER_MIME_TYPE if folder else mime_type
        self.nodes[node_id] = Node(
            name, mime, {parent}, False, app_properties or {}, content=content
        )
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

    def get_file_name(self, file_id: str) -> str:
        self._record("get_file_name", file_id)
        return self.nodes[file_id].name

    def rename_file(self, file_id: str, new_name: str) -> None:
        self._record("rename_file", file_id, new_name)
        self.nodes[file_id].name = new_name

    def find_files_by_app_property(
        self, parent_folder_id: str, *, key: str, value: str
    ) -> list[str]:
        self._record("find_files_by_app_property", parent_folder_id, key, value)
        return [
            i
            for i, n in self._children(parent_folder_id)
            if n.app_properties.get(key) == value
        ]

    def copy_file(
        self,
        file_id: str,
        *,
        parent_folder_id: str | None = None,
        name: str | None = None,
        app_properties: dict[str, str] | None = None,
    ) -> str:
        self._record("copy_file", file_id, parent_folder_id, name)
        source = self.nodes[file_id]
        return self.add(
            parent_folder_id or "root",
            name or source.name,
            folder=False,
            app_properties=dict(app_properties or {}),
            content=source.content,
            mime_type=source.mime_type,
        )

    def download_file_bytes(self, file_id: str) -> DownloadedFile:
        self._record("download_file_bytes", file_id)
        node = self.nodes[file_id]
        return DownloadedFile(
            file_id=file_id, name=node.name, mime_type=node.mime_type, data=node.content
        )

    def upload_bytes(
        self,
        *,
        parent_id: str,
        filename: str,
        content: bytes,
        mime_type: str,
        app_properties: dict[str, str] | None = None,
        resumable: bool = False,
    ) -> str:
        self._record("upload_bytes", parent_id, filename, mime_type, resumable)
        return self.add(
            parent_id,
            filename,
            folder=False,
            app_properties=dict(app_properties or {}),
            content=content,
            mime_type=mime_type,
        )

    def share_with_readers(
        self, file_id: str, emails: Iterable[str | None]
    ) -> ShareResult:
        """As the facade: addresses trimmed, lowercased and de-duplicated,
        anything without an ``@`` and a dot after it dropped."""
        cleaned: list[str] = []
        for raw in emails:
            email = (raw or "").strip().lower()
            if "@" in email and "." in email.split("@")[-1] and email not in cleaned:
                cleaned.append(email)
        self._record("share_with_readers", file_id, tuple(cleaned))
        result = ShareResult(shared=[], failed=[])
        for email in cleaned:
            if email in self.refuse:
                result.failed.append((email, self.refuse[email]))
                continue
            self.nodes[file_id].permissions.append((email, "reader"))
            result.shared.append(email)
        return result

    def remove_permission(
        self, file_id: str, email: str, *, role: str | None = None
    ) -> int:
        self._record("remove_permission", file_id, email, role)
        node = self.nodes[file_id]
        wanted = email.strip().lower()
        kept = [
            (e, r)
            for e, r in node.permissions
            if not (e == wanted and (role is None or r == role))
        ]
        removed = len(node.permissions) - len(kept)
        node.permissions = kept
        return removed


def job(
    id: str = "job-1",
    *,
    kind: str = "trash",
    file_id: str | None = "file-1",
    attempts: int = 0,
    context: dict[str, Any] | None = None,
) -> DriveJob:
    """A claimed job; ``context`` is read as the client reads a claim's."""
    return DriveJob.model_validate(
        {
            "id": id,
            "kind": kind,
            "file_id": file_id,
            "attempts": attempts,
            "lease_expires_at": 1,
            "context": context,
        }
    )


def destination(**overrides: str) -> dict[str, str]:
    """A copy or move job's destination, as the claim's context has it."""
    return {
        "season_year": "2026",
        "event_name": "Swing Fling",
        "division": "Novice",
        "subfolder": "",
    } | overrides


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
    #: A job's staged bytes, or the exception fetching them raises.
    staged: dict[str, Any] = field(default_factory=dict)
    #: Each song step's claims, answered in order like ``claims``.
    song_claims: dict[str, list[Any]] = field(default_factory=dict)
    raise_on: dict[str, BaseException] = field(default_factory=dict)
    calls: list[tuple[Any, ...]] = field(default_factory=list)
    #: A build's staged bytes, by claim id.
    build_bytes: dict[str, bytes] = field(default_factory=dict)
    #: The file the API keeps for a build, when it has one already.
    kept_file: str | None = None

    def _maybe_raise(self, name: str) -> None:
        if name in self.raise_on:
            raise self.raise_on[name]

    def claim_drive_job(self) -> DriveJob | None:
        self.calls.append(("claim",))
        answer = self.claims.pop(0) if self.claims else None
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def staged_bytes(self, job_id: str) -> bytes:
        self.calls.append(("staged", job_id))
        answer = self.staged[job_id]
        if isinstance(answer, BaseException):
            raise answer
        data: bytes = answer
        return data

    def complete_drive_job(
        self, job_id: str, result: CompletionResult | None = None
    ) -> None:
        self.calls.append(
            ("complete", job_id) if result is None else ("complete", job_id, result)
        )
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

    def _claim_song(self, step: str) -> Any:
        self.calls.append(("claim_song", step))
        queue = self.song_claims.get(step) or []
        answer = queue.pop(0) if queue else None
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def claim_song_length(self) -> SongClaim | None:
        return self._claim_song("song-lengths")  # type: ignore[no-any-return]

    def claim_audio_check(self) -> AudioCheckClaim | None:
        return self._claim_song("audio-checks")  # type: ignore[no-any-return]

    def claim_waveform(self) -> WaveformClaim | None:
        return self._claim_song("waveforms")  # type: ignore[no-any-return]

    def complete_song_length(self, claim_id: str, duration_ms: int) -> None:
        self.calls.append(("complete_song", claim_id, duration_ms))
        self._maybe_raise("complete_song")

    def complete_audio_check(self, claim_id: str, result: AudioCheckResult) -> None:
        self.calls.append(("complete_song", claim_id, result))
        self._maybe_raise("complete_song")

    def complete_waveform(
        self, claim_id: str, peaks: list[float], rms: list[float]
    ) -> None:
        self.calls.append(("complete_song", claim_id, peaks, rms))
        self._maybe_raise("complete_song")

    def fail_song_step(self, step: str, claim_id: str, error: str) -> None:
        self.calls.append(("fail_song", step, claim_id, error))
        self._maybe_raise("fail_song")

    def claim_song_build(self) -> SongBuildClaim | None:
        return self._claim_song("song-builds")  # type: ignore[no-any-return]

    def renew_song_build(self, claim_id: str) -> int:
        self.calls.append(("renew", claim_id))
        self._maybe_raise("renew")
        return 1

    def song_build_bytes(self, claim_id: str) -> bytes:
        self.calls.append(("build_bytes", claim_id))
        self._maybe_raise("build_bytes")
        return self.build_bytes[claim_id]

    def record_song_build_file(self, claim_id: str, file_id: str) -> RecordedSongFile:
        self.calls.append(("record_file", claim_id, file_id))
        self._maybe_raise("record_file")
        kept = self.kept_file or file_id
        return RecordedSongFile(
            song_id="s1", drive_file_id=kept, recorded=self.kept_file is None
        )

    def complete_song_build(self, claim_id: str, duration_ms: int | None) -> None:
        self.calls.append(("complete_song", claim_id, duration_ms))
        self._maybe_raise("complete_song")

    def close(self) -> None:
        self.calls.append(("close",))


def mp3_bytes() -> bytes:
    """A short, silent MP3 with no tags: MPEG-1 Layer III frames, 128 kbit/s
    at 44.1 kHz (417 bytes each)."""
    return (bytes([0xFF, 0xFB, 0x90, 0x64]) + bytes(413)) * 20


def wav_bytes() -> bytes:
    """A short, silent WAV with no tags."""
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(bytes(1600))
    return out.getvalue()


def song_claim(**fields: Any) -> SongClaim:
    """A song length's claim of song ``s1``'s file ``f1``."""
    values: dict[str, Any] = {
        "claim_id": "c1",
        "lease_expires_at": 1,
        "song_id": "s1",
        "drive_file_id": "f1",
    }
    return SongClaim(**{**values, **fields})


def audio_check_claim(**fields: Any) -> AudioCheckClaim:
    """An audio check's claim of song ``s1``'s file ``f1``, two points."""
    return AudioCheckClaim(
        **{**song_claim().model_dump(), "extension": None, "peaks": 2, **fields}
    )


def waveform_claim(**fields: Any) -> WaveformClaim:
    """A waveform's claim of song ``s1``'s file ``f1``, two points."""
    return WaveformClaim(
        **{**song_claim().model_dump(), "suffix": ".mp3", "peaks": 2, **fields}
    )


def song_build_claim(**fields: Any) -> SongBuildClaim:
    """A song build's claim of song ``s1``, to upload into folder ``d1``
    unless ``drive_file_id`` is given."""
    values: dict[str, Any] = {
        "claim_id": "b1",
        "lease_expires_at": 1,
        "song_id": "s1",
        "attempts": 0,
        "filename": "Ann & Bob - Novice.mp3",
        "mime_type": "audio/mpeg",
        "folder_id": "d1",
        "drive_file_id": None,
        "app_properties": {"deejaytools_song_id": "s1"},
        "tags": {
            "title": "Ann & Bob",
            "artist": "Novice | Routine",
            "year": "2026",
            "genre": "_Routine_",
        },
        "share_with": ["ann@example.com", "bob@example.com"],
    }
    return SongBuildClaim.model_validate({**values, **fields})
