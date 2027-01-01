from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import multiprocessing
import os
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest

from halo_gtk import favorites


@pytest.fixture(autouse=True)
def no_background_scans(monkeypatch):
    # Cache dispatch is qualified separately in test_favorite_jobs.
    monkeypatch.setattr(favorites, "request_reconcile", lambda **kwargs: None)


def add_favorite(*args, **kwargs):
    return asyncio.run(favorites.async_add_favorite(*args, **kwargs))


def remove_favorite(*args, **kwargs):
    return asyncio.run(favorites.async_remove_favorite(*args, **kwargs))


class _Device:
    id = 101
    name = "Front Yard Floodlight Cam"


def _event() -> dict:
    return {
        "id": 202,
        "kind": "motion",
        "created_at": datetime(2026, 5, 20, 20, 10, tzinfo=UTC),
        "_device": _Device(),
    }


def _redirect_favorites(monkeypatch, tmp_path):
    root = tmp_path / "halo-gtk" / "favorites"
    monkeypatch.setattr(favorites, "archive_directory", lambda: root)
    monkeypatch.setattr(favorites, "FAVORITES_DIR", root)
    monkeypatch.setattr(favorites, "FAVORITE_VIDEOS_DIR", root / "videos")
    monkeypatch.setattr(favorites, "FAVORITE_THUMBNAILS_DIR", root / "thumbnails")
    monkeypatch.setattr(favorites, "FAVORITES_INDEX", root / "index.json")
    return root


def _add_favorite_in_process(root_value: str, event_id: int, simultaneous_reads) -> None:
    root = Path(root_value)
    favorites.archive_directory = lambda: root
    favorites.FAVORITES_DIR = root
    favorites.FAVORITE_VIDEOS_DIR = root / "videos"
    favorites.FAVORITE_THUMBNAILS_DIR = root / "thumbnails"
    favorites.FAVORITES_INDEX = root / "index.json"
    original_read_index = favorites._read_index

    async def fake_download(_url, destination, **kwargs):
        Path(destination).write_bytes(b"video")

    def synchronized_read_index(root):
        data = original_read_index(root)
        with contextlib.suppress(threading.BrokenBarrierError):
            simultaneous_reads.wait(timeout=1)
        return data

    favorites.async_download_https = fake_download
    favorites.request_reconcile = lambda **kwargs: None
    favorites._read_index = synchronized_read_index
    add_favorite(
        {**_event(), "id": event_id},
        "https://example.test/video.mp4",
    )


def test_add_favorite_downloads_clip_and_indexes_metadata(monkeypatch, tmp_path):
    _redirect_favorites(monkeypatch, tmp_path)

    async def fake_download(_url, destination, **kwargs):
        Path(destination).write_bytes(b"video")

    monkeypatch.setattr(favorites, "async_download_https", fake_download)

    entry = add_favorite(
        _event(),
        "https://example.test/video.mp4",
        thumbnail_bytes=b"png",
    )

    assert favorites.favorite_events()[0]["_favorite_id"] == "101-202"
    assert entry["favorite_id"] == "101-202"
    assert entry["camera_name"] == "Front Yard Floodlight Cam"
    assert entry["event_kind"] == "motion"
    assert entry["video_path"].endswith("_front-yard-floodlight-cam_motion_202.mp4")
    assert entry["thumbnail_path"].endswith(".png")

    events = favorites.favorite_events()
    assert events[0]["_favorite_id"] == "101-202"
    assert events[0]["camera_name"] == "Front Yard Floodlight Cam"
    assert events[0]["_metadata_missing"] is False


def test_index_entries_hides_but_retains_missing_media(monkeypatch, tmp_path):
    root = _redirect_favorites(monkeypatch, tmp_path)
    favorites.FAVORITE_VIDEOS_DIR.mkdir(parents=True)
    present = favorites.FAVORITE_VIDEOS_DIR / "present.mp4"
    present.write_bytes(b"video")
    missing = favorites.FAVORITE_VIDEOS_DIR / "missing.mp4"
    root.mkdir(parents=True, exist_ok=True)
    favorites.FAVORITES_INDEX.write_text(
        f"""
        {{
          "version": 1,
          "favorites": [
            {{"favorite_id": "present", "video_path": "{present}"}},
            {{"favorite_id": "missing", "video_path": "{missing}"}}
          ]
        }}
        """,
        encoding="utf-8",
    )

    entries = favorites.index_entries()

    assert [entry["favorite_id"] for entry in entries] == ["present"]
    assert "missing" in favorites.FAVORITES_INDEX.read_text(encoding="utf-8")
    missing.write_bytes(b"returned")
    assert {e["favorite_id"] for e in favorites.index_entries()} == {"present", "missing"}


def test_favorite_events_shows_orphaned_clip_as_missing_metadata(monkeypatch, tmp_path):
    _redirect_favorites(monkeypatch, tmp_path)
    favorites.FAVORITE_VIDEOS_DIR.mkdir(parents=True)
    orphan = favorites.FAVORITE_VIDEOS_DIR / "orphan.mp4"
    orphan.write_bytes(b"video")

    events = favorites.favorite_events()

    assert events[0]["camera_name"] == "Missing Metadata"
    assert events[0]["_metadata_missing"] is True
    assert events[0]["_missing_metadata_filename"] == "orphan.mp4"


def test_missing_media_hidden_while_id_stays_in_index(monkeypatch, tmp_path):
    root = _redirect_favorites(monkeypatch, tmp_path)
    root.mkdir(parents=True, exist_ok=True)
    favorites.FAVORITES_INDEX.write_text(
        '{"version": 1, "favorites": [{"favorite_id": "101-202", "video_path": "%s"}]}'
        % (root / "videos" / "missing.mp4"),
        encoding="utf-8",
    )

    assert not favorites.favorite_events()
    assert favorites._read_index(root)["favorites"][0]["favorite_id"] == "101-202"


def test_remove_favorite_deletes_indexed_files(monkeypatch, tmp_path):
    _redirect_favorites(monkeypatch, tmp_path)

    async def fake_download(_url, destination, **kwargs):
        Path(destination).write_bytes(b"video")

    monkeypatch.setattr(favorites, "async_download_https", fake_download)
    entry = add_favorite(
        _event(),
        "https://example.test/video.mp4",
        thumbnail_bytes=b"png",
    )
    video_path = entry["video_path"]
    thumbnail_path = entry["thumbnail_path"]

    assert remove_favorite("101-202") is True

    assert favorites.index_entries() == []
    assert not Path(video_path).exists()
    assert not Path(thumbnail_path).exists()


def test_concurrent_favorite_adds_preserve_both_index_entries(monkeypatch, tmp_path):
    _redirect_favorites(monkeypatch, tmp_path)

    async def fake_download(_url, destination, **kwargs):
        Path(destination).write_bytes(b"video")

    original_read_index = favorites._read_index
    simultaneous_reads = threading.Barrier(2)

    def synchronized_read_index(root):
        data = original_read_index(root)
        with contextlib.suppress(threading.BrokenBarrierError):
            simultaneous_reads.wait(timeout=0.2)
        return data

    monkeypatch.setattr(favorites, "async_download_https", fake_download)
    monkeypatch.setattr(favorites, "_read_index", synchronized_read_index)
    events = [
        {**_event(), "id": 202},
        {**_event(), "id": 203},
    ]
    errors = []

    def add(event):
        try:
            add_favorite(event, "https://example.test/video.mp4")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=add, args=(event,)) for event in events]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=2)

    assert not errors
    assert all(not thread.is_alive() for thread in threads)
    assert {entry["favorite_id"] for entry in favorites.index_entries()} == {
        "101-202",
        "101-203",
    }


def test_cross_process_favorite_adds_preserve_both_index_entries(monkeypatch, tmp_path):
    root = _redirect_favorites(monkeypatch, tmp_path)
    process_context = multiprocessing.get_context("spawn")
    simultaneous_reads = process_context.Barrier(2)
    processes = [
        process_context.Process(
            target=_add_favorite_in_process,
            args=(str(root), event_id, simultaneous_reads),
        )
        for event_id in (202, 203)
    ]

    for process in processes:
        process.start()
    for process in processes:
        process.join(timeout=10)

    assert [process.exitcode for process in processes] == [0, 0]
    assert {entry["favorite_id"] for entry in favorites.index_entries()} == {
        "101-202",
        "101-203",
    }


def test_remove_favorite_does_not_delete_paths_outside_managed_roots(monkeypatch, tmp_path):
    root = _redirect_favorites(monkeypatch, tmp_path)
    outside_video = tmp_path / "outside.mp4"
    outside_thumbnail = tmp_path / "outside.png"
    outside_video.write_bytes(b"keep")
    outside_thumbnail.write_bytes(b"keep")
    root.mkdir(parents=True, exist_ok=True)
    favorites.FAVORITES_INDEX.write_text(
        f"""
        {{
          "version": 1,
          "favorites": [
            {{
              "favorite_id": "corrupt",
              "video_path": "{outside_video}",
              "thumbnail_path": "{outside_thumbnail}"
            }}
          ]
        }}
        """,
        encoding="utf-8",
    )

    original = favorites.FAVORITES_INDEX.read_bytes()
    with pytest.raises(favorites.ArchiveError):
        remove_favorite("corrupt")
    assert outside_video.read_bytes() == b"keep"
    assert outside_thumbnail.read_bytes() == b"keep"
    assert favorites.FAVORITES_INDEX.read_bytes() == original


@pytest.mark.parametrize("value", [None, {}, "invalid", 1])
def test_malformed_favorites_list_does_not_break_history(monkeypatch, tmp_path, value):
    root = _redirect_favorites(monkeypatch, tmp_path)
    root.mkdir(parents=True)
    favorites.FAVORITES_INDEX.write_text(json.dumps({"favorites": value}))

    with pytest.raises(favorites.ArchiveError):
        favorites.index_entries()
    assert favorites.cached_is_favorited(_event()) is False


def test_favorite_download_does_not_block_index_reads(monkeypatch, tmp_path):
    _redirect_favorites(monkeypatch, tmp_path)
    readers = []

    async def fake_download(_url, destination, **kwargs):
        reader = threading.Thread(target=favorites.index_entries, daemon=True)
        readers.append(reader)
        reader.start()
        reader.join(timeout=1)
        assert not reader.is_alive(), "Network download must not hold the index lock"
        Path(destination).write_bytes(b"video")

    monkeypatch.setattr(favorites, "async_download_https", fake_download)
    try:
        entry = add_favorite(_event(), "https://example.test/video.mp4")
    finally:
        for reader in readers:
            reader.join(timeout=1)

    assert Path(entry["video_path"]).read_bytes() == b"video"
    assert not list(favorites.FAVORITE_VIDEOS_DIR.glob("*.part"))


def test_same_name_cameras_never_overwrite_each_others_favorites(monkeypatch, tmp_path):
    _redirect_favorites(monkeypatch, tmp_path)
    event = _event()
    second_device = type("OtherDevice", (), {"id": 102, "name": _Device.name})()

    async def download(url, destination, **kwargs):
        destination.write_bytes(url.encode())

    monkeypatch.setattr(favorites, "async_download_https", download)

    first = add_favorite(event, "https://example.test/first")
    second = add_favorite({**event, "_device": second_device}, "https://example.test/second")

    assert first["video_path"] != second["video_path"]
    assert Path(first["video_path"]).read_bytes() == b"https://example.test/first"
    assert Path(second["video_path"]).read_bytes() == b"https://example.test/second"


def test_failed_favorite_download_cleans_staging_file(monkeypatch, tmp_path):
    _redirect_favorites(monkeypatch, tmp_path)

    async def fail_download(_url, destination, **kwargs):
        Path(destination).write_bytes(b"partial")
        raise OSError("network failed")

    monkeypatch.setattr(favorites, "async_download_https", fail_download)

    with pytest.raises(OSError, match="network failed"):
        add_favorite(_event(), "https://example.test/video.mp4")

    assert list(favorites.FAVORITE_VIDEOS_DIR.iterdir()) == []


def _staged_download(monkeypatch):
    async def download(url, path, **kwargs):
        path.write_bytes(b"clip")

    monkeypatch.setattr(favorites, "async_download_https", download)


def test_index_failure_after_publication_recovers_metadata_on_next_scan(monkeypatch, tmp_path):
    root = _redirect_favorites(monkeypatch, tmp_path)
    _staged_download(monkeypatch)
    add_favorite(_event(), "synthetic")
    with monkeypatch.context() as patch:

        def fail(*args):
            raise OSError("disk full")

        patch.setattr(favorites, "_write_index", fail)
        with pytest.raises(OSError, match="disk full"):
            add_favorite({**_event(), "id": 203}, "synthetic", thumbnail_bytes=b"png")
        assert (root / ".pending-add.json").is_file()

    events = favorites.favorite_events()
    assert {event["_favorite_id"] for event in events} == {"101-202", "101-203"}
    assert not (root / ".pending-add.json").exists()
    assert all(not event["_metadata_missing"] for event in events)
    assert len(favorites.favorite_events()) == 2


def test_incomplete_thumbnail_never_publishes_clip(monkeypatch, tmp_path):
    root = _redirect_favorites(monkeypatch, tmp_path)
    _staged_download(monkeypatch)

    def fail(*args):
        raise OSError("write failed")

    monkeypatch.setattr(favorites.os, "link", fail)
    with pytest.raises(OSError, match="write failed"):
        add_favorite(_event(), "synthetic", thumbnail_bytes=b"png")
    assert favorites.favorite_events() == []
    assert not list((root / "videos").iterdir())
    assert not list((root / "thumbnails").iterdir())


@pytest.mark.parametrize("invalid", [False, True])
def test_unreadable_index_must_not_be_overwritten(monkeypatch, tmp_path, invalid):
    root = _redirect_favorites(monkeypatch, tmp_path)
    _staged_download(monkeypatch)
    entry = add_favorite(_event(), "synthetic")
    index = root / "index.json"
    if invalid:
        index.write_text("{")
    original = index.read_bytes()
    read = Path.read_text

    def deny(path, *args, **kwargs):
        if path == index and not invalid:
            raise PermissionError("locked")
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", deny)
    with pytest.raises(OSError):
        add_favorite({**_event(), "id": 203}, "synthetic")
    assert index.read_bytes() == original
    assert list((root / "videos").iterdir()) == [Path(entry["video_path"])]


def test_remove_error_is_visible_and_preserves_metadata(monkeypatch, tmp_path):
    _redirect_favorites(monkeypatch, tmp_path)
    _staged_download(monkeypatch)
    entry = add_favorite(_event(), "synthetic")
    unlink = Path.unlink

    def fail(path, *args, **kwargs):
        if path == Path(entry["video_path"]):
            raise PermissionError("locked")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail)
    with pytest.raises(PermissionError):
        remove_favorite(_event())
    assert favorites.index_entries() == [entry]


def test_bound_archives_separate_overlapping_ids_and_preserve_unassigned(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from halo_gtk import ring_client

    monkeypatch.setattr(favorites, "FAVORITES_DIR", tmp_path)
    legacy = tmp_path / "videos" / "old.mp4"
    legacy.parent.mkdir()
    legacy.write_bytes(b"legacy")
    _staged_download(monkeypatch)
    client = SimpleNamespace(_history_profile="a" * 32, is_authenticated=True)
    monkeypatch.setattr(ring_client, "get_client", lambda: client)
    first = add_favorite(_event(), "synthetic")
    assert len(favorites.favorite_events()) == 1
    local = favorites.favorite_events()[0]
    client._history_profile = "b" * 32
    assert not favorites.cached_is_favorited(_event())
    assert favorites.favorite_events() == []
    second = add_favorite(_event(), "synthetic")
    with pytest.raises(favorites.ArchiveError):
        remove_favorite(local)
    assert first["video_path"] != second["video_path"]
    assert Path(first["video_path"]).is_file() and Path(second["video_path"]).is_file()
    client._history_profile = None
    assert not favorites.archive_available()
    assert favorites.favorite_events() == []
    with pytest.raises(favorites.ArchiveError):
        add_favorite(_event(), "synthetic")
    assert legacy.read_bytes() == b"legacy"


def test_interrupted_removal_prunes_only_the_deleted_entry(monkeypatch, tmp_path):
    _redirect_favorites(monkeypatch, tmp_path)
    _staged_download(monkeypatch)
    add_favorite(_event(), "synthetic")
    kept = add_favorite({**_event(), "id": 203}, "synthetic")

    def interrupt(*args):
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(favorites, "_write_index", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            remove_favorite(_event())
    assert favorites.index_entries() == [kept]
    assert Path(kept["video_path"]).read_bytes() == b"clip"


@pytest.mark.parametrize("legacy", [False, True])
def test_moved_archive_uses_local_files_and_migrates_names(monkeypatch, tmp_path, legacy):
    root = _redirect_favorites(monkeypatch, tmp_path)
    _staged_download(monkeypatch)
    entry = add_favorite(_event(), "synthetic", thumbnail_bytes=b"png")
    if legacy:
        (root / "index.json").write_text(json.dumps({"version": 1, "favorites": [entry]}))
    moved = tmp_path / "restored" / "favorites"
    moved.parent.mkdir()
    root.rename(moved)
    monkeypatch.setattr(favorites, "archive_directory", lambda: moved)
    [event] = favorites.favorite_events()
    assert Path(event["_local_video_path"]).read_bytes() == b"clip"
    assert Path(event["_local_thumbnail_path"]).read_bytes() == b"png"
    add_favorite({**_event(), "id": 203}, "synthetic")
    stored = json.loads((moved / "index.json").read_text())
    assert stored["favorites"][0]["video_path"] == Path(entry["video_path"]).name
    assert stored["favorites"][0]["thumbnail_path"] == Path(entry["thumbnail_path"]).name
    assert remove_favorite(event)


@pytest.mark.parametrize(
    "value", ["../lost.mp4", "/another/profile/videos/clip.mp4", "videos/clip.mp4", "a\0b"]
)
def test_migration_rejects_unsafe_media_paths(monkeypatch, tmp_path, value):
    root = _redirect_favorites(monkeypatch, tmp_path)
    root.mkdir(parents=True)
    (root / "index.json").write_text(
        json.dumps({"version": 1, "favorites": [{"favorite_id": "test", "video_path": value}]})
    )
    with pytest.raises(favorites.ArchiveError):
        remove_favorite("test")


def test_bad_row_isolated_until_explicit_rebuild_with_backup(monkeypatch, tmp_path):
    root = _redirect_favorites(monkeypatch, tmp_path)
    _staged_download(monkeypatch)
    first = add_favorite(_event(), "synthetic")
    second = add_favorite({**_event(), "id": 203}, "synthetic")
    index = root / "index.json"
    data = json.loads(index.read_text())
    data["favorites"][1]["thumbnail_path"] = "../unrelated.png"
    data["favorites"].extend([None, data["favorites"][0]])
    index.write_text(json.dumps(data))
    damaged = index.read_bytes()
    assert favorites.index_entries() == [first]
    assert len(favorites.favorite_events()) == 2
    assert favorites.archive_read_failed()
    with pytest.raises(favorites.ArchiveError):
        remove_favorite(first["favorite_id"])
    assert index.read_bytes() == damaged
    assert favorites.rebuild_index(root) == 3
    [backup] = root.glob("index-backup-*.json")
    assert backup.read_bytes() == damaged
    assert not favorites.archive_read_failed()
    assert favorites.index_entries() == [first]
    assert Path(second["video_path"]).read_bytes() == b"clip"
    assert favorites.rebuild_index(root) == 0
    assert remove_favorite(first["favorite_id"])


def test_rebuild_never_overwrites_unknown_versions_or_another_account(monkeypatch, tmp_path):
    root = _redirect_favorites(monkeypatch, tmp_path)
    root.mkdir(parents=True)
    index = root / "index.json"
    index.write_text('{"version": 3, "favorites":[null]}')
    with pytest.raises(favorites.ArchiveError):
        favorites.rebuild_index(root)
    index.write_text('{"version": 2, "favorites":[null]}')
    monkeypatch.setattr(favorites, "archive_directory", lambda: tmp_path)
    with pytest.raises(favorites.ArchiveError):
        favorites.rebuild_index(root)
    assert json.loads(index.read_text())["favorites"] == [None]


def test_missing_metadata_survives_add_and_remove_of_another_clip(monkeypatch, tmp_path):
    root = _redirect_favorites(monkeypatch, tmp_path)
    _staged_download(monkeypatch)
    entry = add_favorite(_event(), "synthetic")
    path = Path(entry["video_path"])
    path.rename(root / "offline.mp4")
    second = add_favorite({**_event(), "id": 203}, "synthetic")
    assert entry in favorites._read_index(root)["favorites"]
    assert remove_favorite(second["favorite_id"])
    assert not favorites.favorite_events()
    (root / "offline.mp4").rename(path)
    assert favorites.index_entries() == [entry]


@pytest.mark.parametrize("remove_first", [False, True])
def test_explicit_edit_recovers_a_manually_deleted_video(monkeypatch, tmp_path, remove_first):
    root = _redirect_favorites(monkeypatch, tmp_path)
    _staged_download(monkeypatch)
    first = add_favorite(_event(), "synthetic", thumbnail_bytes=b"first")
    kept = add_favorite({**_event(), "id": 203}, "synthetic")
    video, thumb = Path(first["video_path"]), Path(first["thumbnail_path"])
    index = root / "index.json"
    original = index.read_bytes()
    video.unlink()
    assert favorites.index_entries() == [kept]
    assert favorites.rebuild_index(root) == 0
    assert index.read_bytes() == original
    if remove_first:
        assert remove_favorite(_event())
        assert not thumb.exists()
        assert favorites._read_index(root)["favorites"] == [kept]
    restored = add_favorite(_event(), "synthetic", thumbnail_bytes=b"new")
    assert restored["favorite_id"] == first["favorite_id"]
    assert Path(restored["video_path"]).read_bytes() == b"clip"
    assert Path(restored["thumbnail_path"]).is_file()
    assert len(favorites.index_entries()) == 2
    assert kept in favorites.index_entries()
    assert not (root / ".pending-add.json").exists()


def test_reading_missing_video_directory_preserves_rows_until_it_returns(monkeypatch, tmp_path):
    root = _redirect_favorites(monkeypatch, tmp_path)
    _staged_download(monkeypatch)
    first = add_favorite(_event(), "synthetic", thumbnail_bytes=b"image")
    original = (root / "index.json").read_bytes()
    (root / "videos").rename(root / "offline")
    assert not favorites.favorite_events()
    assert favorites.rebuild_index(root) == 0
    assert not (root / "videos").exists()
    assert (root / "index.json").read_bytes() == original
    assert Path(first["thumbnail_path"]).read_bytes() == b"image"
    (root / "offline").rename(root / "videos")
    assert favorites.index_entries() == [first]


@pytest.mark.parametrize("edit", ["new", "restore", "remove", "unreadable"])
def test_explicit_edit_with_deleted_videos_folder(monkeypatch, tmp_path, edit):
    root = _redirect_favorites(monkeypatch, tmp_path)
    _staged_download(monkeypatch)
    first = add_favorite(_event(), "synthetic", thumbnail_bytes=b"first")
    kept = add_favorite({**_event(), "id": 203}, "synthetic", thumbnail_bytes=b"kept")
    videos = root / "videos"
    for entry in (first, kept):
        Path(entry["video_path"]).unlink()
    videos.rmdir()
    index = root / "index.json"
    original = index.read_bytes()
    assert not favorites.favorite_events() and index.read_bytes() == original
    if edit == "remove":
        assert remove_favorite(_event())
        assert not videos.exists()
        assert not Path(first["thumbnail_path"]).exists()
        assert favorites._read_index(root)["favorites"] == [kept]
    elif edit == "unreadable":
        scan = favorites.os.scandir

        def deny(path):
            if path == root:
                raise PermissionError("unavailable")
            return scan(path)

        monkeypatch.setattr(favorites.os, "scandir", deny)
        with pytest.raises(PermissionError):
            remove_favorite(_event())
        assert index.read_bytes() == original
        assert Path(first["thumbnail_path"]).read_bytes() == b"first"
    else:
        event = _event() if edit == "restore" else {**_event(), "id": 204}
        saved = add_favorite(event, "synthetic")
        assert videos.stat().st_mode & 0o777 == 0o700
        assert Path(saved["video_path"]).read_bytes() == b"clip"
        assert favorites.index_entries() == [saved]
        rows = favorites._read_index(root)["favorites"]
        assert first in rows and kept in rows
        assert len(rows) == (2 if edit == "restore" else 3)
    assert Path(kept["thumbnail_path"]).read_bytes() == b"kept"


def test_missing_clip_requires_readable_directory_for_edits(monkeypatch, tmp_path):
    root = _redirect_favorites(monkeypatch, tmp_path)
    _staged_download(monkeypatch)
    first = add_favorite(_event(), "synthetic")
    video = Path(first["video_path"])
    video.unlink()
    original = (root / "index.json").read_bytes()
    scan = favorites.os.scandir

    def deny(folder):
        if folder == root / "videos":
            raise PermissionError("unavailable")
        return scan(folder)

    monkeypatch.setattr(favorites.os, "scandir", deny)
    with pytest.raises(PermissionError):
        remove_favorite(_event())
    with pytest.raises(PermissionError):
        add_favorite(_event(), "synthetic")
    assert not video.exists() and (root / "index.json").read_bytes() == original


def _interrupt_copy(root, operation, after_copy):
    """Exit inside publication, skipping normal exception and staging cleanup."""
    favorites.archive_directory = lambda: root
    favorites.FAVORITES_DIR = root.parent.parent
    favorites.request_reconcile = lambda **kwargs: None

    async def download(_url, destination, **kwargs):
        destination.write_bytes(b"complete video")

    def unsupported(*args):
        raise OSError(errno.EPERM, "unsupported")

    def interrupt(source, output, *args):
        output.write(source.read(-1 if after_copy else 3))
        output.flush()
        os.fsync(output.fileno())
        os._exit(17)

    favorites.async_download_https = download
    favorites.os.link = unsupported
    favorites.shutil.copyfileobj = interrupt
    if operation.startswith("local"):
        favorites.copy_local_clip(favorites.FAVORITES_DIR / "videos" / "original.mp4", root)
    else:
        add_favorite(_event(), "synthetic", thumbnail_bytes=b"png")


def _crash_during_publish(root, operation="add", after_copy=False):
    process = multiprocessing.get_context("spawn").Process(
        target=_interrupt_copy, args=(root, operation, after_copy)
    )
    process.start()
    process.join(timeout=10)
    assert process.exitcode == 17
    [video] = (root / "videos").glob("*.mp4")
    assert video.read_bytes() == (b"complete video" if after_copy else b"com")
    return video


@pytest.mark.parametrize("operation", ["add", "restore", "local", "local-indexed"])
@pytest.mark.parametrize("after_copy", [False, True])
def test_interrupted_exclusive_copy_recovers_once(monkeypatch, tmp_path, operation, after_copy):
    root = tmp_path / "profiles" / ("b" * 32)
    monkeypatch.setattr(favorites, "archive_directory", lambda: root)
    _staged_download(monkeypatch)
    if operation == "restore":
        prior = add_favorite(_event(), "synthetic", thumbnail_bytes=b"png")
        Path(prior["video_path"]).unlink()
    if operation.startswith("local"):
        source = tmp_path / "videos" / "original.mp4"
        source.parent.mkdir()
        source.write_bytes(b"complete video")
        if operation == "local-indexed":
            favorites._write_index(
                tmp_path, [{"favorite_id": "101-202", "video_path": str(source)}]
            )

    video = _crash_during_publish(root, operation, after_copy)
    if after_copy:
        favorites.rebuild_index(root)
        assert not (root / ".pending-add.json").exists()
    [event] = favorites.favorite_events()
    assert video.read_bytes() == b"complete video"
    assert event["_local_video_path"] == str(video)
    if operation == "local":
        assert event["_metadata_missing"]
    else:
        assert event["_favorite_id"] == "101-202"
    if operation.startswith("local"):
        assert source.read_bytes() == b"complete video"
    else:
        assert Path(event["_local_thumbnail_path"]).read_bytes() == b"png"
    assert not (root / ".pending-add.json").exists()
    assert not list((root / "videos").glob("*.part"))
    add_favorite({**_event(), "id": 203}, "synthetic")
    assert len(favorites.favorite_events()) == 2


@pytest.mark.parametrize("conflict", ["replacement", "modified", "legacy"])
def test_interrupted_copy_preserves_unproven_target(monkeypatch, tmp_path, conflict):
    root = _redirect_favorites(monkeypatch, tmp_path)
    video = _crash_during_publish(root)
    journal = root / ".pending-add.json"
    if conflict == "replacement":
        other = tmp_path / "other"
        other.write_bytes(b"co")
        other.replace(video)
    elif conflict == "modified":
        video.write_bytes(b"new")
    else:
        pending = json.loads(journal.read_text())
        journal.write_text(json.dumps({k: pending[k] for k in ("staged", "entry")}))
    original = video.read_bytes()
    [row] = favorites.index_entries()
    assert row["favorite_id"] == "101-202"
    assert Path(row["video_path"]).read_bytes() == b"complete video"
    assert Path(row["video_path"]) != video
    assert remove_favorite("101-202")
    assert video.read_bytes() == original
    assert not journal.exists()


def test_failed_reservation_never_adopts_another_file(monkeypatch, tmp_path):
    root = _redirect_favorites(monkeypatch, tmp_path)
    _staged_download(monkeypatch)

    def race(_staged, video):
        video.write_bytes(b"keep")
        raise FileExistsError

    monkeypatch.setattr(favorites.os, "link", race)
    with pytest.raises(FileExistsError):
        add_favorite(_event(), "synthetic")
    assert favorites.index_entries() == []
    assert not remove_favorite("101-202")
    [video] = (root / "videos").glob("*.mp4")
    assert video.read_bytes() == b"keep"
    assert not (root / ".pending-add.json").exists()


def test_recovery_retries_after_an_interrupted_resume(monkeypatch, tmp_path):
    root = _redirect_favorites(monkeypatch, tmp_path)
    video = _crash_during_publish(root)

    def interrupt(source, target):
        target.write(source.read(2))
        raise OSError("temporary failure")

    with monkeypatch.context() as patch:
        patch.setattr(favorites.shutil, "copyfileobj", interrupt)
        with pytest.raises(OSError, match="temporary failure"):
            favorites.favorite_events()
    assert (root / ".pending-add.json").is_file()
    assert video.read_bytes() == b"compl"
    [event] = favorites.favorite_events()
    assert event["_favorite_id"] == "101-202"
    assert video.read_bytes() == b"complete video"
    assert not (root / ".pending-add.json").exists()


def test_pending_good_stage_survives_a_missing_target(monkeypatch, tmp_path):
    root = _redirect_favorites(monkeypatch, tmp_path)
    video = _crash_during_publish(root)
    video.unlink()
    journal = root / ".pending-add.json"
    pending = json.loads(journal.read_text())
    pending.pop("copy", None)
    journal.write_text(json.dumps(pending))
    [event] = favorites.favorite_events()
    assert event["_favorite_id"] == "101-202"
    assert video.read_bytes() == b"complete video"
    assert not journal.exists()


def test_failed_thumbnail_reservation_preserves_other_file(monkeypatch, tmp_path):
    root = _redirect_favorites(monkeypatch, tmp_path)
    _staged_download(monkeypatch)
    original_open = Path.open

    def race(path, mode="r", *args, **kwargs):
        if mode == "xb" and path.parent == root / "thumbnails":
            path.write_bytes(b"keep")
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", race)
    with pytest.raises(FileExistsError):
        add_favorite(_event(), "synthetic", thumbnail_bytes=b"png")
    assert not favorites.index_entries()
    [image] = (root / "thumbnails").glob("*.png")
    assert image.read_bytes() == b"keep"


@pytest.mark.parametrize("state", ["partial", "complete", "link", "conflict", "legacy"])
def test_pending_clip_survives_changed_file_numbers(monkeypatch, tmp_path, state):
    root = _redirect_favorites(monkeypatch, tmp_path)
    _staged_download(monkeypatch)
    video = _crash_during_publish(root, after_copy=state in {"complete", "link"})
    journal = root / ".pending-add.json"
    pending = json.loads(journal.read_text())
    # A remount can renumber both files. Copying a hard-linked pair can
    # also leave two separate files with identical contents.
    pending["source"][1] += 100
    pending["copy"][1] += 100
    if state == "link":
        pending.pop("copy")
    elif state == "conflict":
        video.write_bytes(b"another clip")
    elif state == "legacy":
        pending.pop("sha256", None)
    journal.write_text(json.dumps(pending))

    assert favorites.rebuild_index(root) == 0
    [row] = favorites.index_entries()
    saved = Path(row["video_path"])
    assert saved.read_bytes() == b"complete video"
    if state == "conflict":
        assert saved.name.startswith("recovered-")
        assert video.read_bytes() == b"another clip"
    else:
        assert saved == video
    assert not journal.exists()
    assert not list(video.parent.glob("*.part"))
    add_favorite({**_event(), "id": 203}, "synthetic")
    assert len(favorites.index_entries()) == 2


@pytest.mark.parametrize("change", ["device", "same-size-edit", "truncated"])
def test_pending_clip_without_staging_requires_original_content(monkeypatch, tmp_path, change):
    root = _redirect_favorites(monkeypatch, tmp_path)
    _staged_download(monkeypatch)
    with monkeypatch.context() as patch:

        def fail(*args):
            raise OSError("interrupted")

        patch.setattr(favorites, "_write_index", fail)
        with pytest.raises(OSError, match="interrupted"):
            add_favorite(_event(), "synthetic")

    journal = root / ".pending-add.json"
    pending = json.loads(journal.read_text())
    video = root / "videos" / pending["video"]
    assert not (video.parent / pending["staged"]).exists()
    if change == "device":
        pending["source"][0] += 1
        journal.write_text(json.dumps(pending))
    else:
        video.write_bytes(b"edit" if change == "same-size-edit" else b"cl")
    expected = video.read_bytes()
    rows = favorites.index_entries()
    assert [row["favorite_id"] for row in rows] == (["101-202"] if change == "device" else [])
    assert video.read_bytes() == expected
    assert not journal.exists()


def test_changed_staging_file_cannot_block_an_already_complete_clip(monkeypatch, tmp_path):
    root = _redirect_favorites(monkeypatch, tmp_path)
    video = _crash_during_publish(root, after_copy=True)
    journal = root / ".pending-add.json"
    staged = video.parent / json.loads(journal.read_text())["staged"]
    other = tmp_path / "other"
    other.write_bytes(b"unrelated data")
    other.replace(staged)
    [row] = favorites.index_entries()
    assert Path(row["video_path"]) == video
    assert video.read_bytes() == b"complete video"
    assert staged.read_bytes() == b"unrelated data"
    assert not journal.exists()
