"""Local Favorites archive for preserved Ring event clips."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import threading
import time
import weakref
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any

from halo_gtk import device_names, storage_paths
from halo_gtk.atomic_io import atomic_write_json
from halo_gtk.http_download import async_download_https
from halo_gtk.media_staging import clear_staging, mark_staging
from halo_gtk.secret_store import valid_history_profile

DATA_DIR = storage_paths.data_dir()
FAVORITES_DIR = DATA_DIR / "favorites"
FAVORITE_VIDEOS_DIR = FAVORITES_DIR / "videos"
FAVORITE_THUMBNAILS_DIR = FAVORITES_DIR / "thumbnails"
FAVORITES_INDEX = FAVORITES_DIR / "index.json"

_index_lock = threading.RLock()
_async_locks = weakref.WeakKeyDictionary()
_async_locks_guard = threading.Lock()

_VIDEO_EXTENSIONS = {".mp4", ".m4v", ".mov", ".webm", ".mkv"}

_snapshot_lock = threading.Lock()
_snapshot_key: Path | None = None
_snapshot_failed = False
_damaged_root: Path | None = None
_snapshot_events: tuple = ()
_snapshot_ids: frozenset[str] = frozenset()
_snapshot_updated = 0.0
_snapshot_loading = False
_snapshot_callbacks: list = []
_snapshot_generation = 0
_snapshot_retry_after = 0.0


class ArchiveError(OSError):
    """An archive needs attention. Never substitute an empty index on write."""


def archive_directory() -> Path | None:
    """Only a bound Ring profile can identify an account's local archive."""
    from halo_gtk.ring_client import get_client

    client = get_client()
    profile = getattr(client, "_history_profile", None)
    if getattr(client, "is_authenticated", False) and valid_history_profile(profile):
        return FAVORITES_DIR / "profiles" / profile
    return None


def archive_available() -> bool:
    return archive_directory() is not None


def archive_read_failed() -> bool:
    with _snapshot_lock:
        root = archive_directory()
        return root is not None and (
            root == _damaged_root or (root == _snapshot_key and _snapshot_failed)
        )


def _require_archive() -> Path:
    root = archive_directory()
    if root is None:
        raise ArchiveError("Sign in again to use account-specific Favorites")
    return root


def _check_owner(root: Path) -> None:
    if root != archive_directory():
        raise ArchiveError("The Favorites account changed")


def cached_favorite_events() -> list[dict[str, Any]]:
    """Return copied immutable-cache entries without filesystem work on GTK."""
    request_reconcile()
    with _snapshot_lock:
        if _snapshot_key is None or _snapshot_key != archive_directory():
            return []
        return [dict(event) for event in _snapshot_events]


def cached_is_favorited(event: dict[str, Any]) -> bool:
    request_reconcile()
    with _snapshot_lock:
        return (
            _snapshot_key is not None
            and _snapshot_key == archive_directory()
            and favorite_id_for_event(event) in _snapshot_ids
        )


def request_reconcile(callback=None, *, force: bool = False) -> None:
    """Coalesce background scans; a mutation during a scan forces a fresh pass."""
    global _snapshot_key, _snapshot_loading, _snapshot_events, _snapshot_ids
    global _snapshot_updated, _snapshot_generation, _snapshot_retry_after
    global _snapshot_failed
    key = archive_directory()
    ready = []
    start = False
    with _snapshot_lock:
        if _snapshot_key != key:
            _snapshot_key, _snapshot_events, _snapshot_ids = key, (), frozenset()
            _snapshot_updated = 0.0
            _snapshot_retry_after = 0.0
            _snapshot_generation += 1
            _snapshot_failed = False
            _snapshot_callbacks.clear()
        if key is None:
            return
        if force:
            _snapshot_generation += 1
        if callback is not None:
            reference = (
                weakref.WeakMethod(callback) if getattr(callback, "__self__", None) else callback
            )
            if reference not in _snapshot_callbacks:
                _snapshot_callbacks.append(reference)
        if _snapshot_loading:
            return
        now = time.monotonic()
        if not force and now - _snapshot_updated < 2:
            ready = list(_snapshot_callbacks)
            _snapshot_callbacks.clear()
        elif now < _snapshot_retry_after:
            return
        else:
            _snapshot_loading = True
            start = True
    if ready:
        _dispatch_snapshot_callbacks(ready)
        return
    if not start:
        return

    def worker():
        global _snapshot_events, _snapshot_ids, _snapshot_updated, _snapshot_loading
        global _snapshot_retry_after, _snapshot_failed
        while True:
            with _snapshot_lock:
                generation = _snapshot_generation
                owner = _snapshot_key
                if owner is None:
                    _snapshot_loading = False
                    return
            try:
                events = favorite_events()
                if any(
                    event.get("_local_video_path")
                    and Path(event["_local_video_path"]).parent != owner / "videos"
                    for event in events
                ):
                    raise ArchiveError("The Favorites account changed during a scan")
                snapshot = tuple(MappingProxyType(dict(event)) for event in events)
                ids = frozenset(
                    str(event["_favorite_id"]) for event in events if event.get("_favorite_id")
                )
            except Exception:
                # Keep the last good snapshot on transient filesystem failures.
                snapshot = ids = None
            with _snapshot_lock:
                if generation != _snapshot_generation:
                    continue
                if owner != archive_directory():
                    _snapshot_loading = False
                    _snapshot_callbacks.clear()
                    return
                now = time.monotonic()
                _snapshot_failed = snapshot is None
                if snapshot is not None:
                    _snapshot_events, _snapshot_ids = snapshot, ids
                    _snapshot_updated = now
                    _snapshot_retry_after = 0.0
                else:
                    _snapshot_retry_after = now + 2
                _snapshot_loading = False
                callbacks = list(_snapshot_callbacks)
                _snapshot_callbacks.clear()
            _dispatch_snapshot_callbacks(callbacks)
            return

    try:
        threading.Thread(target=worker, name="halo-favorites-cache", daemon=True).start()
    except RuntimeError:
        with _snapshot_lock:
            _snapshot_loading = False
            _snapshot_retry_after = time.monotonic() + 2


def _dispatch_snapshot_callbacks(callbacks):
    if not callbacks:
        return
    from gi.repository import GLib

    for reference in callbacks:

        def deliver(reference=reference):
            callback = reference() if isinstance(reference, weakref.WeakMethod) else reference
            if callback is not None:
                callback()
            return False

        GLib.idle_add(deliver)


def favorite_id_for_event(event: dict[str, Any]) -> str | None:
    """Return the stable favorite id for a Ring history event."""
    event_id = event.get("id")
    device_id = _event_device_id(event)
    if event_id is None or device_id is None:
        return None
    return f"{device_id}-{event_id}"


def index_entries() -> list[dict[str, Any]]:
    """List playable entries without dropping records for unavailable media."""
    root = archive_directory()
    if root is None:
        return []
    with _index_transaction(root):
        return _index_entries_locked(root)


def _file_present(path: Path) -> bool:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(mode):
        raise ArchiveError("Expected a regular archive file")
    return True


def _confirm_missing_clip(path: Path) -> bool:
    """Only explicit edits can act on a missing file in a readable directory."""
    try:
        with os.scandir(path.parent) as files:
            return all(item.name != path.name for item in files)
    except FileNotFoundError:
        # A missing videos folder is also recoverable. Confirm its absence
        # in the readable archive instead of assuming storage is available.
        with os.scandir(path.parent.parent) as archive:
            return all(item.name != path.parent.name for item in archive)


def _index_entries_locked(root: Path, *, writing=False) -> list[dict[str, Any]]:
    index = _read_index(root)
    entries = index["favorites"]
    if index.get("_skipped"):
        if writing:
            raise ArchiveError("Repair Favorites in Settings before editing")
    else:
        _recover_add(root, entries)
    # An absent clip can also mean the storage is temporarily unavailable.
    if writing:
        return entries
    return [row for row in entries if _file_present(Path(row["video_path"]))]


def favorite_events() -> list[dict[str, Any]]:
    """Scan this profile's indexed and unindexed clips under the same lock."""
    root = archive_directory()
    if root is None:
        return []
    with _index_transaction(root):
        indexed = [_entry_to_event(entry) for entry in _index_entries_locked(root)]
        indexed_paths = {Path(entry["_local_video_path"]) for entry in indexed}
        orphaned = []
        videos = root / "videos"
        if videos.is_dir():
            for path in sorted(videos.iterdir(), key=lambda item: item.name.lower()):
                if path in indexed_paths or path.suffix.lower() not in _VIDEO_EXTENSIONS:
                    continue
                if _file_present(path):
                    orphaned.append(_missing_metadata_event(path))
        _check_owner(root)
        return sorted(indexed + orphaned, key=_event_sort_key, reverse=True)


async def async_add_favorite(event, recording_url, *, thumbnail_bytes=None, control=None):
    """App-owned archive save with cancellable transport and a final index fence."""
    root = _require_archive()
    staging_path = _new_staging_path(root, event)
    try:
        await async_download_https(recording_url, staging_path, control=control, publish=False)
        digest = await asyncio.to_thread(_clip_digest, staging_path)
        async with _async_index_transaction(control, root=root):
            _check_owner(root)
            if control is not None:
                control.begin_commit()
            entry = _write_favorite_locked(root, event, staging_path, thumbnail_bytes, digest)
        request_reconcile(force=True)
        return entry
    finally:
        staging_path.unlink(missing_ok=True)


def _new_staging_path(root: Path, event) -> Path:
    if favorite_id_for_event(event) is None:
        raise ValueError("Cannot favorite an event without device and event ids")
    return _stage_clip(root)


def _stage_clip(root: Path) -> Path:
    _prepare_archive(root)
    videos = root / "videos"
    videos.mkdir(exist_ok=True, mode=0o700)
    (root / "thumbnails").mkdir(exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(
        dir=root / "videos", prefix=".download-", suffix=".part", delete=False
    ) as temporary:
        mark_staging(temporary.fileno())
        return Path(temporary.name)


def _write_favorite_locked(root, event, staging_path, thumbnail_bytes, digest):
    # Validate and reconcile before touching any previously archived files.
    entries = _index_entries_locked(root, writing=True)
    favorite_id = favorite_id_for_event(event)
    for item in entries:
        if item["favorite_id"] == favorite_id:
            video = Path(item["video_path"])
            if not _file_present(video):
                if not _confirm_missing_clip(video):
                    raise ArchiveError("The archived clip is unavailable")
                # The original row and thumbnail still belong to this event.
                # Restore its bytes exclusively, even if the camera was renamed.
                _publish_clip(root, staging_path, entries, item, None, digest)
            return item
    video_path = root / "videos" / video_filename(event)
    thumb = root / "thumbnails" / f"{video_path.stem}.png" if thumbnail_bytes else None
    if _file_present(video_path) or (thumb and _file_present(thumb)):
        raise FileExistsError("An archive file already exists at this location")
    entry = {
        "favorite_id": favorite_id,
        "event_id": str(event.get("id")),
        "device_id": str(_event_device_id(event)),
        "camera_name": _event_camera_name(event),
        "event_kind": str(event.get("kind") or "event"),
        "created_at": _event_created_at(event).isoformat(),
        "video_path": str(video_path),
        "thumbnail_path": str(thumb) if thumb else "",
        "filename": video_path.name,
    }
    return _publish_clip(root, staging_path, entries, entry, thumbnail_bytes, digest)


def _clip_digest(path: Path) -> str:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as clip:
        if not stat.S_ISREG(os.fstat(clip.fileno()).st_mode):
            raise ArchiveError("Expected a regular archive file")
        return hashlib.file_digest(clip, "sha256").hexdigest()


def _publish_clip(root, staging_path, entries, entry, thumbnail, digest, *, unindexed=None):
    video_path = Path(entry["video_path"]) if entry else unindexed
    journal = root / ".pending-add.json"
    staged_info = staging_path.lstat()
    pending = {
        "entry": _portable_entry(entry) if entry else None,
        "video": video_path.name,
        "staged": staging_path.name,
        "source": [*_file_id(staged_info), staged_info.st_size],
        "sha256": digest,
    }
    if thumbnail:
        with Path(entry["thumbnail_path"]).open("xb") as out:
            pending["thumbnail"] = _file_id(os.fstat(out.fileno()))
            atomic_write_json(journal, pending, prefix=".pending-")
            if isinstance(thumbnail, Path):
                with thumbnail.open("rb") as source:
                    shutil.copyfileobj(source, out)
            else:
                out.write(thumbnail)
    else:
        atomic_write_json(journal, pending, prefix=".pending-")
    _publish_video(staging_path, video_path)
    staging_path.unlink()
    if entry is not None and entry not in entries:
        _write_index(root, [*entries, entry])
    journal.unlink()
    return entry


def _file_id(info: os.stat_result) -> list[int]:
    return [info.st_dev, info.st_ino]


def _publish_video(staged: Path, video: Path) -> None:
    clear_staging(staged)
    try:
        os.link(staged, video)
        return
    except OSError as exc:
        if exc.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.EXDEV, errno.ENOSYS):
            raise
    # FAT and some network shares have no hard links. Keep exclusive creation.
    with staged.open("rb") as source:
        fd = os.open(video, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as output:
            info = os.fstat(fd)
            try:
                # The transaction lock covers the journal and destination. Record
                # the exclusive reservation before exposing even one copied byte.
                journal = video.parent.parent / ".pending-add.json"
                pending = json.loads(journal.read_text(encoding="utf-8"))
                pending["copy"] = _file_id(info)
                atomic_write_json(journal, pending, prefix=".pending-")
                shutil.copyfileobj(source, output)
                output.flush()
                os.fsync(fd)
            except BaseException:
                with contextlib.suppress(FileNotFoundError):
                    if os.path.samestat(info, video.lstat()):
                        video.unlink()
                raise


def _resume_copy(staged: Path, video: Path, pending: dict) -> bool:
    """Finish only an intact prefix of the staged recording."""
    before = video.lstat()
    recorded = pending.get("source")
    # If only the destination changed, it may be an unrelated replacement.
    # After a remount even the private staging file can have new numbers.
    if pending.get("copy") != _file_id(before) and (
        recorded is None or recorded[:2] == _file_id(staged.lstat())
    ):
        return False
    with (
        staged.open("rb") as source,
        os.fdopen(os.open(video, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK), "r+b") as target,
    ):
        info = os.fstat(target.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or not os.path.samestat(before, info)
        ):
            return False
        # Inodes can be reused. Never truncate an edited or replacement clip.
        while chunk := target.read(1024 * 1024):
            if chunk != source.read(len(chunk)):
                return False
        shutil.copyfileobj(source, target)
        target.flush()
        os.fsync(target.fileno())
        return os.path.samestat(info, video.lstat())


def _matches_clip(path: Path, pending: dict) -> bool:
    if not _file_present(path):
        return False
    source = pending.get("source")
    if source is not None and path.lstat().st_size != source[2]:
        return False
    return "sha256" not in pending or _clip_digest(path) == pending["sha256"]


def _recover_video(journal: Path, pending: dict, staged: Path | None, video: Path) -> Path | None:
    if staged is None:
        if not _matches_clip(video, pending):
            return None
        # Older journals have no checksum. Keep their original identity check.
        source = pending.get("source")
        if (
            source is not None
            and "sha256" not in pending
            and _file_id(video.lstat()) != pending.get("copy", source[:2])
        ):
            return None
        return video

    if _file_present(video):
        if staged.samefile(video) or _resume_copy(staged, video, pending):
            return video
        # Preserve a conflicting destination and publish the good copy separately.
        video = video.with_name(f"recovered-{os.urandom(12).hex()}{video.suffix}")
        pending["video"] = video.name
        pending.pop("copy", None)
        atomic_write_json(journal, pending, prefix=".pending-")
    _publish_video(staged, video)
    return video


def _recover_add(root: Path, entries: list[dict]) -> None:
    journal = root / ".pending-add.json"
    try:
        data = journal.read_text(encoding="utf-8")
    except FileNotFoundError:
        return
    try:
        pending = json.loads(data)
        entry, staged = pending["entry"], pending["staged"]
    except (ValueError, RecursionError, TypeError, KeyError) as exc:
        raise ArchiveError("Unreadable pending Favorite") from exc
    if not isinstance(staged, str) or not re.fullmatch(r"\.download-[a-z0-9_]+\.part", staged):
        raise ArchiveError("Invalid pending Favorite file")
    if "source" in pending and (
        not isinstance(pending["source"], list)
        or len(pending["source"]) != 3
        or any(type(value) is not int for value in pending["source"])
    ):
        raise ArchiveError("Invalid pending Favorite source")
    existing = None
    if entry is not None:
        _validate_entry(root, entry)
        existing = next((e for e in entries if e["favorite_id"] == entry["favorite_id"]), None)
    videos = root / "videos"
    video = Path(_local_path(videos, pending.get("video") or (entry and entry["video_path"])))
    staging_path = videos / staged
    if video == staging_path or video.suffix.lower() not in _VIDEO_EXTENSIONS:
        raise ArchiveError("Invalid pending Favorite destination")
    if any(row is not existing and row["video_path"] == str(video) for row in entries):
        raise ArchiveError("Pending Favorite conflicts with another entry")
    if (
        existing
        and existing != entry
        and existing != dict(entry, video_path=str(video), filename=video.name)
    ):
        raise ArchiveError("Pending Favorite conflicts with the existing index")

    # Keep a damaged or replaced staging file out of the index and leave
    # its bytes alone. The final clip may already have been published.
    if not _matches_clip(staging_path, pending):
        staging_path = None
    video = _recover_video(journal, pending, staging_path, video)
    if entry and video is not None:
        if str(video) != entry["video_path"]:
            entry = dict(entry, video_path=str(video), filename=video.name)
        if existing != entry:
            if existing is not None:
                entries.remove(existing)
            entries.append(entry)
            _write_index(root, entries)
    elif not existing and entry and entry.get("thumbnail_path") and pending.get("thumbnail"):
        thumb = Path(entry["thumbnail_path"])
        if _file_present(thumb) and _file_id(thumb.lstat()) == pending["thumbnail"]:
            thumb.unlink()
    if staging_path is not None:
        staging_path.unlink(missing_ok=True)
    journal.unlink()


def _removal_id(event_or_id):
    return (event_or_id if isinstance(event_or_id, str) else event_or_id.get("_favorite_id")) or (
        favorite_id_for_event(event_or_id) if isinstance(event_or_id, dict) else None
    )


async def async_remove_favorite(event_or_id, *, control=None):
    root = _require_archive()
    async with _async_index_transaction(control, root=root):
        _check_owner(root)
        if control is not None:
            control.begin_commit()
        removed = _remove_favorite_locked(root, event_or_id)
    request_reconcile(force=True)
    return removed


def _remove_favorite_locked(root: Path, event_or_id) -> bool:
    entries = _index_entries_locked(root, writing=True)
    event = event_or_id if isinstance(event_or_id, dict) else {}
    expected = event.get("_local_video_path")
    if expected:
        _validate_file(root / "videos", expected)
    if event.get("_metadata_missing"):
        if not expected or any(entry["video_path"] == expected for entry in entries):
            return False
        path = Path(expected)
        if path.suffix.lower() not in _VIDEO_EXTENSIONS or not _file_present(path):
            return False
        path.unlink()
        return True

    favorite_id = _removal_id(event_or_id)
    for entry in entries:
        if entry["favorite_id"] != favorite_id:
            continue
        if expected and entry["video_path"] != expected:
            return False
        video = Path(entry["video_path"])
        present = _file_present(video)
        if not present and not _confirm_missing_clip(video):
            return False
        if entry.get("thumbnail_path"):
            Path(entry["thumbnail_path"]).unlink(missing_ok=True)
        if present:
            video.unlink()
        _write_index(root, [row for row in entries if row is not entry])
        return True
    return False


def _prepare_archive(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    for path in (
        root,
        root.parent,
        root / "videos",
        root / "thumbnails",
        root / "index.json",
        root / ".index.lock",
        root / ".pending-add.json",
    ):
        if path.is_symlink():
            raise ArchiveError("Unexpected link in Favorites archive")


@contextlib.contextmanager
def _index_transaction(root: Path):
    """Blocking API for background readers and legacy synchronous callers."""
    with _index_lock:
        _prepare_archive(root)
        with (root / ".index.lock").open("a+b") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


@contextlib.asynccontextmanager
async def _async_index_transaction(control=None, *, root=None):
    """Yield while waiting for thread/process locks; never stall other saves."""
    if root is None:
        root = _require_archive()
    loop = asyncio.get_running_loop()
    with _async_locks_guard:
        reference = _async_locks.get(loop)
        lock = reference() if reference is not None else None
        if lock is None:
            lock = asyncio.Lock()
            _async_locks[loop] = weakref.ref(lock)
    async with lock:
        while not _index_lock.acquire(blocking=False):
            if control is not None:
                control.checkpoint()
            await asyncio.sleep(0.01)
        try:
            _prepare_archive(root)
            with (root / ".index.lock").open("a+b") as lock_file:
                while True:
                    if control is not None:
                        control.checkpoint()
                    try:
                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        await asyncio.sleep(0.01)
                try:
                    yield
                finally:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        finally:
            _index_lock.release()


def _validate_file(folder: Path, value: Any) -> None:
    if (
        not isinstance(value, str)
        or not value
        or "\0" in value
        or Path(value).parent != folder
        or Path(value).name in {"", ".", ".."}
        or str(Path(value)) != value
        or folder.is_symlink()
        or Path(value).is_symlink()
    ):
        raise ArchiveError("File does not belong to this Favorites archive")


def _portable_entry(entry: dict) -> dict:
    row = entry.copy()
    for field in ("video_path", "thumbnail_path"):
        if row.get(field):
            row[field] = Path(row[field]).name
    return row


def _local_path(folder: Path, value: Any) -> str:
    if not isinstance(value, str) or not value or "\0" in value:
        raise ArchiveError("Invalid Favorite path")
    path = Path(value)
    # Legacy absolute paths are identifiers only. Never visit the old
    # location, and require the original archive and media folder names.
    if value != path.name and (
        not path.is_absolute()
        or str(path) != value
        or ".." in path.parts
        or path.parent.parts[-2:] != folder.parts[-2:]
    ):
        raise ArchiveError("Unexpected Favorite path")
    local = str(folder / path.name)
    _validate_file(folder, local)
    return local


def _validate_entry(root: Path, entry) -> None:
    if (
        not isinstance(entry, dict)
        or not isinstance(entry.get("favorite_id"), str)
        or not entry["favorite_id"]
        or any(
            entry.get(field) is not None and not isinstance(entry[field], str)
            for field in ("camera_name", "event_kind", "thumbnail_path", "created_at")
        )
        or any(
            entry.get(field) is not None and not isinstance(entry[field], (str, int))
            for field in ("device_id", "event_id")
        )
    ):
        raise ArchiveError("Invalid Favorite metadata")
    entry["video_path"] = _local_path(root / "videos", entry.get("video_path"))
    if entry.get("thumbnail_path"):
        entry["thumbnail_path"] = _local_path(root / "thumbnails", entry["thumbnail_path"])


def _read_index(root: Path) -> dict[str, Any]:
    global _damaged_root
    try:
        data = json.loads((root / "index.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"version": 1, "favorites": []}
    except (ValueError, RecursionError) as exc:
        raise ArchiveError("Unreadable Favorites index") from exc
    if (
        not isinstance(data, dict)
        or data.get("version") not in (1, 2)
        or not isinstance(data.get("favorites"), list)
    ):
        raise ArchiveError("Unsupported Favorites index")
    ids, paths = set(), set()
    valid = []
    for entry in data["favorites"]:
        try:
            _validate_entry(root, entry)
        except ArchiveError:
            continue
        if entry["favorite_id"] in ids or entry["video_path"] in paths:
            continue
        ids.add(entry["favorite_id"])
        paths.add(entry["video_path"])
        valid.append(entry)
    skipped = len(data["favorites"]) - len(valid)
    with _snapshot_lock:
        if skipped:
            _damaged_root = root
        elif _damaged_root == root:
            _damaged_root = None
    return {"version": data["version"], "favorites": valid, "_skipped": skipped}


def rebuild_index(root: Path) -> int:
    """Back up a damaged index before publishing the usable rows on request."""
    _check_owner(root)
    with _index_transaction(root):
        _check_owner(root)
        index = _read_index(root)
        skipped = index.get("_skipped", 0)
        if not skipped:
            _recover_add(root, index["favorites"])
            return 0
        with tempfile.NamedTemporaryFile(
            dir=root, prefix="index-backup-", suffix=".json", delete=False
        ) as backup:
            backup.write((root / "index.json").read_bytes())
            backup.flush()
            os.fsync(backup.fileno())
        _check_owner(root)
        _write_index(root, index["favorites"])
        _recover_add(root, index["favorites"])
        _read_index(root)
    return skipped


def _write_index(root: Path, entries: list[dict[str, Any]]) -> None:
    payload = {"version": 2, "favorites": [_portable_entry(row) for row in entries]}
    atomic_write_json(root / "index.json", payload, prefix=".index-")


def _entry_to_event(entry: dict[str, Any]) -> dict[str, Any]:
    created_at = _parse_datetime(entry.get("created_at"))
    return {
        "id": entry.get("event_id"),
        "kind": entry.get("event_kind") or "event",
        "created_at": created_at,
        "device_id": entry.get("device_id"),
        "camera_name": device_names.display_name_for_id(
            entry.get("device_id"),
            entry.get("camera_name") or "Unknown camera",
        ),
        "_favorite_id": entry.get("favorite_id"),
        "_local_video_path": entry.get("video_path"),
        "_local_thumbnail_path": entry.get("thumbnail_path"),
        "_is_local_favorite": True,
        "_metadata_missing": False,
    }


def _missing_metadata_event(path: Path) -> dict[str, Any]:
    stat = path.stat()
    return {
        "id": None,
        "kind": "favorite",
        "created_at": datetime.fromtimestamp(stat.st_mtime, tz=UTC),
        "camera_name": "Missing Metadata",
        "_local_video_path": str(path),
        "_is_local_favorite": True,
        "_metadata_missing": True,
        "_missing_metadata_filename": path.name,
    }


def _event_sort_key(event: dict[str, Any]) -> datetime:
    created_at = event.get("created_at")
    return created_at if isinstance(created_at, datetime) else datetime.fromtimestamp(0, tz=UTC)


def _event_created_at(event: dict[str, Any]) -> datetime:
    created_at = event.get("created_at")
    if isinstance(created_at, str):
        with contextlib.suppress(ValueError):
            created_at = datetime.fromisoformat(created_at)
    if isinstance(created_at, datetime):
        return created_at if created_at.tzinfo else created_at.replace(tzinfo=UTC)
    return datetime.now(tz=UTC)


def _parse_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return datetime.fromtimestamp(0, tz=UTC)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return datetime.fromtimestamp(0, tz=UTC)


def _event_device_id(event: dict[str, Any]) -> str | int | None:
    device = event.get("_device")
    return getattr(device, "id", None) or event.get("device_id") or event.get("doorbot_id")


def _event_camera_name(event: dict[str, Any]) -> str:
    device = event.get("_device")
    if device is not None:
        return device_names.display_name(device)
    return device_names.display_name_for_id(
        event.get("device_id") or event.get("doorbot_id"),
        event.get("camera_name") or "Unknown camera",
    )


def video_filename(event: dict[str, Any], *, download_camera: str | None = None) -> str:
    created = _event_created_at(event).astimezone().strftime("%Y-%m-%d_%H-%M-%S")
    camera = _safe_filename(download_camera or _event_camera_name(event))[:110]
    kind = _safe_filename(str(event.get("kind") or "event"))[:32]
    if download_camera is not None:
        return f"{created}_{camera}_{kind}.mp4"
    event_id = _safe_filename(str(event.get("id") or "unknown"))[:32]
    device_id = _safe_filename(str(_event_device_id(event)))[:32]
    return f"{created}_{device_id}_{camera}_{kind}_{event_id}.mp4"


def _safe_filename(value: str) -> str:
    cleaned = value.strip().lower()
    cleaned = re.sub(r"[^a-z0-9._-]+", "-", cleaned)
    cleaned = re.sub(r"-+", "-", cleaned).strip(".-")
    return cleaned or "unknown"


def _local_root(root: Path) -> bool:
    if FAVORITES_DIR.is_symlink():
        return False
    return root == FAVORITES_DIR or (
        root.parent == FAVORITES_DIR / "profiles"
        and valid_history_profile(root.name)
        and not root.parent.is_symlink()
        and not root.is_symlink()
    )


def local_clip(path: Path) -> Path:
    """Validate an explicit local playback choice independently of Ring."""
    root = path.parent.parent
    if not _local_root(root) or path.suffix.lower() not in _VIDEO_EXTENSIONS:
        raise ArchiveError("Unknown local archive")
    _validate_file(root / "videos", str(path))
    if not _file_present(path):
        raise ArchiveError("Local clip is unavailable")
    return path


def local_archive_roots() -> list[Path]:
    if not _local_root(FAVORITES_DIR):
        return []
    profiles = FAVORITES_DIR / "profiles"
    roots = [FAVORITES_DIR]
    if not profiles.is_symlink() and profiles.is_dir():
        roots.extend(path for path in sorted(profiles.iterdir()) if _local_root(path))
    return roots


def local_clips() -> list[tuple[str, Path]]:
    """Only for the local picker. Never merge these rows into Activity."""
    clips = []
    for root in local_archive_roots():
        videos = root / "videos"
        if not _local_root(root) or videos.is_symlink() or not videos.is_dir():
            continue
        label = "Earlier Favorites" if root == FAVORITES_DIR else f"Archive {root.name[:8]}"
        for path in sorted(videos.iterdir(), reverse=True):
            with contextlib.suppress(ArchiveError):
                clips.append((label, local_clip(path)))
    return clips


def copy_local_clip(path: Path, target: Path) -> None:
    """Copy one confirmed selection, never transferring ownership of the archive."""
    if _require_archive() != target or not _local_root(target):
        raise ArchiveError("The Favorites account changed")
    source = local_clip(path).parent.parent
    if source == target:
        raise FileExistsError("Already in current archive")
    if (source / "index.json").is_symlink():
        raise ArchiveError("Unexpected index link")
    rows = _read_index(source)["favorites"]
    row = next((r for r in rows if r["video_path"] == str(path)), None)
    thumb = Path(row["thumbnail_path"]) if row and row.get("thumbnail_path") else None
    if thumb and not _file_present(thumb):
        thumb = None
    staged = _stage_clip(target)
    try:
        shutil.copyfile(path, staged)
        digest = _clip_digest(staged)
        with _index_transaction(target):
            _check_owner(target)
            entries = _index_entries_locked(target, writing=True)
            video = target / "videos" / path.name
            image = target / "thumbnails" / thumb.name if thumb else None
            if (
                _file_present(video)
                or (image and _file_present(image))
                or any(
                    item["video_path"] == str(video)
                    or (row and item["favorite_id"] == row["favorite_id"])
                    or (image and item.get("thumbnail_path") == str(image))
                    for item in entries
                )
            ):
                raise FileExistsError("That clip is already in Favorites")
            if row:
                entry = dict(row, video_path=str(video), thumbnail_path=str(image) if image else "")
                _publish_clip(target, staged, entries, entry, thumb, digest)
            else:
                _publish_clip(target, staged, entries, None, None, digest, unindexed=video)
    finally:
        staged.unlink(missing_ok=True)
