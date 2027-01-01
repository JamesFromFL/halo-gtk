"""Explicit local archive access stays separate from account-bound Activity."""

import asyncio
from types import SimpleNamespace

import pytest

from halo_gtk import favorites, ring_client


@pytest.fixture
def archives(monkeypatch, tmp_path):
    client = SimpleNamespace(is_authenticated=True, _history_profile="a" * 32)
    monkeypatch.setattr(ring_client, "get_client", lambda: client)
    monkeypatch.setattr(favorites, "FAVORITES_DIR", tmp_path / "favorites")

    async def download(_, path, **kwargs):
        path.write_bytes(b"clip")

    monkeypatch.setattr(favorites, "async_download_https", download)
    monkeypatch.setattr(favorites, "request_reconcile", lambda **kwargs: None)
    asyncio.run(
        favorites.async_add_favorite(
            {"id": 5, "device_id": 3}, "synthetic", thumbnail_bytes=b"image"
        )
    )
    original = favorites.archive_directory()
    client.is_authenticated = False
    return client, original


def test_local_picker_can_open_signed_out_but_never_auto_binds(archives):
    client, source = archives
    [(label, clip)] = favorites.local_clips()
    assert "aaaaaaaa" in label.lower()
    assert favorites.local_clip(clip).read_bytes() == b"clip"
    assert favorites.favorite_events() == []
    client._history_profile, client.is_authenticated = "b" * 32, True
    target = favorites.archive_directory()
    assert favorites.favorite_events() == []
    favorites.copy_local_clip(clip, target)
    [row] = favorites.index_entries()
    assert row["favorite_id"] == "3-5"
    assert (target / "videos" / clip.name).read_bytes() == b"clip"
    assert (target / "thumbnails" / (clip.stem + ".png")).read_bytes() == b"image"
    with pytest.raises(FileExistsError):
        favorites.copy_local_clip(clip, target)
    assert asyncio.run(favorites.async_remove_favorite("3-5"))
    assert clip.read_bytes() == b"clip"
    assert source != target


def test_local_picker_rejects_links_and_stale_copy_destination(archives, tmp_path):
    client, source = archives
    _, clip = favorites.local_clips()[0]
    unrelated = tmp_path / "another.mp4"
    unrelated.write_bytes(b"unrelated")
    linked = source / "videos" / "link.mp4"
    linked.symlink_to(unrelated)
    (source.parent / ("b" * 32)).symlink_to(source, target_is_directory=True)
    assert len(favorites.local_clips()) == 1
    for invalid in (linked, unrelated, source.parent / ("b" * 32) / "videos" / clip.name):
        with pytest.raises(favorites.ArchiveError):
            favorites.local_clip(invalid)
    client._history_profile, client.is_authenticated = "c" * 32, True
    previous = favorites.archive_directory()
    client._history_profile = "d" * 32
    with pytest.raises(favorites.ArchiveError):
        favorites.copy_local_clip(clip, previous)
    assert not previous.exists()


def test_pre_profile_video_is_available_without_index(archives):
    client, _source = archives
    legacy = favorites.FAVORITES_DIR / "videos" / "early.mp4"
    legacy.parent.mkdir()
    legacy.write_bytes(b"early")
    assert any(path == legacy for _, path in favorites.local_clips())
    client._history_profile, client.is_authenticated = "b" * 32, True
    target = favorites.archive_directory()
    favorites.copy_local_clip(legacy, target)
    [event] = favorites.favorite_events()
    assert event["_metadata_missing"]
    assert (target / "videos" / legacy.name).read_bytes() == legacy.read_bytes()


def test_local_copy_requires_confirmation_and_same_target(monkeypatch, archives):
    from halo_gtk.local_favorites import LocalFavoritesDialog

    client, old = archives
    _, clip = favorites.local_clips()[0]
    client._history_profile, client.is_authenticated = "b" * 32, True
    target = favorites.archive_directory()
    calls = []
    page = SimpleNamespace(_closed=False, _start_copy=lambda *args: calls.append(args))
    LocalFavoritesDialog._confirmed(page, None, "cancel", clip, target)
    LocalFavoritesDialog._confirmed(page, None, "copy", clip, old)
    assert calls == []
    LocalFavoritesDialog._confirmed(page, None, "copy", clip, target)
    assert calls == [(clip, target)]
