"""The Drive work, as api-deejaytools does it (its docs/DRIVE.md).

Every Drive call goes through the fleet's ``DriveFacade``
(``mini_app_polis.google``), which retries Google's transient errors itself;
nothing here calls googleapiclient. The layout is api-deejaytools'::

    <root>/
    ├── <season>/Events/<event>/…     event folders, the sweep's
    └── _deprecated/                  where a trash job moves a file

Each function mirrors the API's own (``services/drive.py``): ``soft_delete``,
``list_event_folders``, ``empty_folder_tree`` and ``trash_folders``. Keep
them in step with it: the worker runs the same job the API ran before its
switch was flipped.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from mini_app_polis.google.drive import FOLDER_CACHE

EVENTS_FOLDER = "Events"
DEPRECATED_FOLDER = "_deprecated"
FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"


def drive_facade() -> Any:
    """The fleet's Drive facade, from ``GOOGLE_CREDENTIALS_JSON``."""
    from mini_app_polis.google import GoogleAPI

    return GoogleAPI.from_env().drive


def soft_delete(drive: Any, root: str, file_id: str, *, to_trash: bool) -> None:
    """Move a file into ``<root>/_deprecated``, removing all its current
    parents; nothing is permanently deleted, and ``_deprecated`` is made if
    missing. With ``to_trash`` (outside production) the file goes to the
    Drive trash instead, so test runs leave nothing in ``_deprecated``."""
    if to_trash:
        drive.trash_file(file_id)
        return
    deprecated_id = drive.ensure_folder(root, DEPRECATED_FOLDER)
    drive.move_file(file_id, new_parent_id=deprecated_id, remove_from_parents=True)


@dataclass(frozen=True)
class EventFolder:
    """A folder ``<root>/<season>/Events/<name>/``, with the names Drive has."""

    folder_id: str
    season: str
    name: str


def list_event_folders(drive: Any, root: str) -> list[EventFolder]:
    """Every untrashed event folder, ``<root>/<season>/Events/<name>/``.

    Only lists; nothing is made. The upload folders
    ``<root>/<season>/<division>/`` and ``_deprecated`` are not event folders
    and are never returned.
    """
    found: list[EventFolder] = []
    for season in drive.get_all_subfolders(root):
        for child in drive.get_all_subfolders(season.id):
            if child.name != EVENTS_FOLDER:
                continue
            for event in drive.get_all_subfolders(child.id):
                found.append(EventFolder(event.id, season.name, event.name))
    return found


def empty_folder_tree(drive: Any, folder_id: str) -> list[str] | None:
    """The folder and every folder below it, deepest first, when none of them
    holds an untrashed file; None as soon as one does.

    Anything that is not a folder counts as a file, whoever put it there (a
    DJ's VirtualDJ files included), so such a folder is kept.
    """
    folders: list[str] = []

    def walk(current: str) -> bool:
        for child in drive.get_files_in_folder(current):
            if child.mime_type != FOLDER_MIME_TYPE or not walk(child.id):
                return False
        folders.append(current)
        return True

    return folders if walk(folder_id) else None


def trash_folders(drive: Any, folder_ids: list[str]) -> None:
    """Move folders to the Drive trash, in order (recoverable), and drop each
    one trashed from the folder cache, so a later find-or-create in this
    warm container looks the name up again rather than reusing it."""
    trashed: set[str] = set()
    try:
        for folder_id in folder_ids:
            drive.trash_file(folder_id)
            trashed.add(folder_id)
    finally:
        for key, cached in list(FOLDER_CACHE.items()):
            if cached in trashed:
                FOLDER_CACHE.pop(key, None)
