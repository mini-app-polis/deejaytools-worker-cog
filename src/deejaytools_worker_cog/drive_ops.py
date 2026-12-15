"""The Drive work, as api-deejaytools does it (its docs/DRIVE.md).

Every Drive call goes through the fleet's ``DriveFacade``
(``mini_app_polis.google``), which retries Google's transient errors itself;
nothing here calls googleapiclient. The layout is api-deejaytools'::

    <root>/
    ├── <season>/Events/<event>/<division>[/<subfolder>]/
    │                                 event folders: a submission's copy,
    │                                 the sweep's
    ├── <season>/Events/<event>/FX/<category>[/<subcategory>]/
    │                                 an event's FX copies
    ├── FX/<title>.<ext>              the FX pool, tagged (_event_only/ for
    │                                 a song uploaded for one event)
    ├── FX/_originals/<filename>      the FX uploads, untouched
    └── _deprecated/                  where a trash job moves a file

Each function mirrors the API's own (``services/drive.py``): ``soft_delete``,
``rename_file``, ``copy_song_to_event_folder``, ``move_event_copy``,
``ensure_event_folder``, ``share_with_reader``, ``share_song_file``,
``remove_reader``, ``list_event_folders``, ``empty_folder_tree``,
``trash_folders``, ``download_file``, ``upload_fx_original``,
``upload_fx_tagged``, ``upload_song_file`` and ``copy_fx_to_event_folder``; ``is_refused_recipient`` and ``is_unauthorized_child``
mirror its share runners' (``services/drive_jobs/share_jobs.py``). Keep
them in step with it: the worker runs the same job the API ran before its
switch was flipped.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from mini_app_polis.google.drive import FOLDER_CACHE, ShareResult, clear_folder_cache

EVENTS_FOLDER = "Events"
DEPRECATED_FOLDER = "_deprecated"
FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"

#: The tag on a submission's copy, so a rerun finds and reuses it.
SUBMISSION_APP_PROPERTY = "deejaytools_submission_id"

#: The FX pool's folder under the root, and an event's FX folder in its
#: event folder; the untouched uploads and the one-event songs' tagged files
#: are in folders inside the pool's.
FX_FOLDER = "FX"
FX_ORIGINALS_FOLDER = "_originals"
FX_EVENT_ONLY_FOLDER = "_event_only"

#: The tags that let a rerun find a file an earlier run made: an FX
#: original (its song), a tagged FX file (its song and tags) and an event's
#: FX copy (its row and source).
FX_SONG_APP_PROPERTY = "deejaytools_fx_song_id"
FX_TAGGED_APP_PROPERTY = "deejaytools_fx_tagged"
EVENT_FX_APP_PROPERTY = "deejaytools_event_fx_copy"

#: The tag on a file made outside production, as api-deejaytools tags its own.
TEST_FILE_APP_PROPERTY = "deejaytools_test_file"
_TEST_FILE_VALUE = "1"

#: What marks a Clerk test address (the API's e2e and contract suites'),
#: which Drive always refuses: such an address is never shared with.
TEST_ADDRESS_MARKER = "+clerk_test@"

# JavaScript's WhiteSpace and LineTerminator (api-deejaytools' zod_coerce):
# what its folder names are trimmed of and split on.
_JS_WHITESPACE = (
    "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006"
    "\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
)
_JS_WS_RUN = re.compile(f"[{re.escape(_JS_WHITESPACE)}]+")


def sanitize_folder_name(name: str) -> str:
    """A folder name as api-deejaytools makes it: ``/`` and ``\\`` become
    ``-``, runs of whitespace collapse to one space, the ends are trimmed,
    and an empty result becomes ``unknown``."""
    trimmed = name.replace("/", "-").replace("\\", "-").strip(_JS_WHITESPACE)
    return " ".join(_JS_WS_RUN.split(trimmed)) if trimmed else "unknown"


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


def rename_file(drive: Any, file_id: str, name: str) -> bool:
    """Rename a file if its current name differs; True when a change was
    made. Reading first makes a repeated rename cost no write."""
    if drive.get_file_name(file_id) == name:
        return False
    drive.rename_file(file_id, name)
    return True


def _ensure_event_path(
    drive: Any,
    root: str,
    *,
    season_year: str,
    event_name: str,
    division: str,
    subfolder: str | None,
    nested: str | None = None,
) -> str:
    """``<root>/<season_year>/Events/<event_name>/<division>[/<subfolder>[/<nested>]]``,
    each folder found or made; the last one's id."""
    year_id = drive.ensure_folder(root, sanitize_folder_name(season_year))
    events_id = drive.ensure_folder(year_id, EVENTS_FOLDER)
    event_id = drive.ensure_folder(events_id, sanitize_folder_name(event_name))
    folder_id: str = drive.ensure_folder(event_id, sanitize_folder_name(division))
    if subfolder:
        folder_id = drive.ensure_folder(folder_id, sanitize_folder_name(subfolder))
        if nested:
            folder_id = drive.ensure_folder(folder_id, sanitize_folder_name(nested))
    return folder_id


@dataclass(frozen=True)
class EventCopy:
    """An event copy: its id, the folder it is in, and whether it already
    existed."""

    file_id: str
    folder_id: str
    reused: bool


def copy_song_to_event_folder(
    drive: Any,
    root: str,
    source_file_id: str,
    *,
    submission_id: str,
    filename: str,
    season_year: str,
    event_name: str,
    division: str,
    subfolder: str | None,
    test_file: bool,
    nested: str | None = None,
    tag_key: str = SUBMISSION_APP_PROPERTY,
) -> EventCopy:
    """Copy a song file into
    ``<root>/<season_year>/Events/<event_name>/<division>[/<subfolder>[/<nested>]]/<filename>``,
    tagged ``deejaytools_submission_id=<submission_id>`` (or ``tag_key``, for
    an event FX copy; and, with ``test_file``, as a test file).

    A file already in the destination with the submission's tag is returned
    (``reused``) instead of a second copy, so a rerun after a lost lease or
    a failed completion makes none. On any error the folder cache is
    dropped before re-raising: a cached id for a folder since deleted would
    otherwise fail every retry in this warm container.
    """
    try:
        folder_id = _ensure_event_path(
            drive,
            root,
            season_year=season_year,
            event_name=event_name,
            division=division,
            subfolder=subfolder,
            nested=nested,
        )
        existing = drive.find_files_by_app_property(
            folder_id, key=tag_key, value=submission_id
        )
        if existing:
            return EventCopy(existing[0], folder_id, reused=True)
        file_id = drive.copy_file(
            source_file_id,
            parent_folder_id=folder_id,
            name=filename,
            app_properties=_tagged({tag_key: submission_id}, test_file),
        )
    except Exception:
        clear_folder_cache()
        raise
    if not file_id:
        raise RuntimeError("Drive copy did not return a file id")
    return EventCopy(file_id, folder_id, reused=False)


def _tagged(tags: dict[str, str], test_file: bool) -> dict[str, str]:
    """``tags``, plus the test-file tag with ``test_file``."""
    return {**tags, TEST_FILE_APP_PROPERTY: _TEST_FILE_VALUE} if test_file else tags


def copy_fx_to_event_folder(
    drive: Any,
    root: str,
    source_file_id: str,
    *,
    tag: str,
    filename: str,
    season_year: str,
    event_name: str,
    category: str,
    subcategory: str | None,
    test_file: bool,
) -> EventCopy:
    """Copy a tagged FX pool file into
    ``<root>/<season_year>/Events/<event_name>/FX/<category>[/<subcategory>]/<filename>``,
    tagged ``deejaytools_event_fx_copy=<tag>``; a copy already there with the
    tag is reused, as for a submission's copy."""
    return copy_song_to_event_folder(
        drive,
        root,
        source_file_id,
        submission_id=tag,
        filename=filename,
        season_year=season_year,
        event_name=event_name,
        division=FX_FOLDER,
        subfolder=category,
        nested=subcategory,
        tag_key=EVENT_FX_APP_PROPERTY,
        test_file=test_file,
    )


def download_file(drive: Any, file_id: str) -> bytes:
    """A file's bytes, read into memory."""
    data: bytes = drive.download_file_bytes(file_id).data
    return data


def _find_or_upload(
    drive: Any,
    parent_id: str,
    *,
    key: str,
    value: str,
    data: bytes,
    filename: str,
    mime_type: str,
    test_file: bool,
) -> str:
    """The file in ``parent_id`` tagged ``key=value``, or a new upload of
    ``data`` so tagged: a retry after an upload never makes a second one."""
    found = drive.find_files_by_app_property(parent_id, key=key, value=value)
    if found:
        return str(found[0])
    file_id = drive.upload_bytes(
        parent_id=parent_id,
        filename=filename,
        content=data,
        mime_type=mime_type,
        app_properties=_tagged({key: value}, test_file),
        resumable=True,
    )
    if not file_id:
        raise RuntimeError("Drive upload did not return a file id")
    return str(file_id)


def upload_fx_original(
    drive: Any,
    root: str,
    data: bytes,
    *,
    filename: str,
    mime_type: str,
    fx_song_id: str,
    test_file: bool,
) -> str:
    """The original of FX song ``fx_song_id``, as uploaded:
    ``<root>/FX/_originals/<filename>``, found by its tag or else uploaded;
    its id."""
    fx_id = drive.ensure_folder(root, FX_FOLDER)
    originals_id = drive.ensure_folder(fx_id, FX_ORIGINALS_FOLDER)
    return _find_or_upload(
        drive,
        originals_id,
        key=FX_SONG_APP_PROPERTY,
        value=fx_song_id,
        data=data,
        filename=filename,
        mime_type=mime_type,
        test_file=test_file,
    )


def upload_fx_tagged(
    drive: Any,
    root: str,
    data: bytes,
    *,
    tag: str,
    filename: str,
    mime_type: str,
    event_only: bool,
    test_file: bool,
) -> str:
    """A tagged FX file, ``<root>/FX/<filename>`` (in ``_event_only/`` for a
    song uploaded for one event), carrying ``deejaytools_fx_tagged=<tag>``:
    found by it, or else uploaded; its id."""
    fx_id = drive.ensure_folder(root, FX_FOLDER)
    if event_only:
        fx_id = drive.ensure_folder(fx_id, FX_EVENT_ONLY_FOLDER)
    return _find_or_upload(
        drive,
        fx_id,
        key=FX_TAGGED_APP_PROPERTY,
        value=tag,
        data=data,
        filename=filename,
        mime_type=mime_type,
        test_file=test_file,
    )


def upload_song_file(
    drive: Any,
    folder_id: str,
    data: bytes,
    *,
    filename: str,
    mime_type: str,
    app_properties: dict[str, str],
) -> str:
    """A built song's file: ``data`` uploaded into ``folder_id`` as
    ``filename``, carrying ``app_properties`` as the build's claim gives
    them; its id. Never looks for an earlier upload: the claim does
    (its ``drive_file_id``)."""
    file_id = drive.upload_bytes(
        parent_id=folder_id,
        filename=filename,
        content=data,
        mime_type=mime_type,
        app_properties=dict(app_properties),
        resumable=True,
    )
    if not file_id:
        raise RuntimeError("Drive upload did not return a file id")
    return str(file_id)


def move_event_copy(
    drive: Any,
    root: str,
    file_id: str,
    *,
    filename: str,
    season_year: str,
    event_name: str,
    division: str,
    subfolder: str | None,
) -> str:
    """Move an event copy into
    ``<root>/<season_year>/Events/<event_name>/<division>[/<subfolder>]/``,
    out of every folder it was in, and rename it ``filename``; the
    destination folder's id. Safe to repeat. On an error finding the folders
    or moving, the folder cache is dropped before re-raising, as for a copy.
    """
    try:
        folder_id = _ensure_event_path(
            drive,
            root,
            season_year=season_year,
            event_name=event_name,
            division=division,
            subfolder=subfolder,
        )
        drive.move_file(file_id, new_parent_id=folder_id, remove_from_parents=True)
    except Exception:
        clear_folder_cache()
        raise
    rename_file(drive, file_id, filename)
    return folder_id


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


def ensure_event_folder(
    drive: Any, root: str, *, season_year: str, event_name: str
) -> str:
    """The event's folder, ``<root>/<season_year>/Events/<event_name>/``,
    made if missing, as an event copy makes it. On any error the folder
    cache is dropped before re-raising, as for a copy."""
    try:
        year_id = drive.ensure_folder(root, sanitize_folder_name(season_year))
        events_id = drive.ensure_folder(year_id, EVENTS_FOLDER)
        folder_id: str = drive.ensure_folder(
            events_id, sanitize_folder_name(event_name)
        )
    except Exception:
        clear_folder_cache()
        raise
    return folder_id


def is_test_address(email: str | None) -> bool:
    """Whether ``email`` is a Clerk test address (``TEST_ADDRESS_MARKER``)."""
    return TEST_ADDRESS_MARKER in (email or "").lower()


def share_song_file(
    drive: Any, file_id: str, emails: Iterable[str | None]
) -> ShareResult:
    """Grant ``reader`` on a file to each address, with no notification
    email (the facade's ``share_with_readers``, which cleans the addresses).
    Clerk test addresses are left out: Drive would only refuse them.
    Per-address failures come back in ``ShareResult.failed``, never
    raised."""
    addresses = [email for email in emails if not is_test_address(email)]
    if not addresses:
        return ShareResult(shared=[], failed=[])
    result: ShareResult = drive.share_with_readers(file_id, addresses)
    return result


def share_with_reader(drive: Any, file_id: str, email: str) -> ShareResult:
    """Grant ``reader`` on a file or folder to one address, as
    ``share_song_file`` does. An address the facade drops as invalid comes
    back in neither list."""
    return share_song_file(drive, file_id, [email])


def remove_reader(drive: Any, file_id: str, email: str) -> int:
    """Remove every ``reader`` permission ``email`` holds directly on a file
    or folder (the facade's ``remove_permission``); how many were removed.
    Safe to repeat. Drive errors propagate."""
    removed: int = drive.remove_permission(file_id, email, role="reader")
    return removed


def _has_reason(error: BaseException, reason: str) -> bool:
    """Whether Drive gave ``reason`` for ``error``, in its details or, when
    it has none, its message."""
    details = getattr(error, "error_details", None)
    if isinstance(details, list) and any(
        isinstance(d, dict) and d.get("reason") == reason for d in details
    ):
        return True
    return reason.lower() in str(error).lower()


def is_refused_recipient(error: BaseException) -> bool:
    """Whether Drive refused the recipient itself (``invalidSharingRequest``:
    no Google account for the address while the share sends no email, or a
    domain policy). Retrying cannot change that answer."""
    return _has_reason(error, "invalidSharingRequest")


def is_unauthorized_child(error: BaseException) -> bool:
    """Whether Drive refused because the folder holds a file the app cannot
    write (``appNotAuthorizedToChild``): one put there outside the app.
    Retrying cannot change that answer until the file is moved out."""
    return _has_reason(error, "appNotAuthorizedToChild")
