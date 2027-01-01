"""Save feedback outlives navigation while page actions remain current."""

import gc
import weakref
from types import SimpleNamespace

import pytest

from halo_gtk import history_page
from halo_gtk.history_page import HistoryPage, RecordingSelection


class Toast:
    def __init__(self, title, **kwargs):
        self.title = title
        self.callback = kwargs.get("callback")
        self.button = kwargs.get("button_label")
        self.dismissed = False
        self.timeout = None

    def set_title(self, value):
        self.title = value

    def set_button_label(self, value):
        self.button = value

    def set_timeout(self, value):
        self.timeout = value

    def dismiss(self):
        self.dismissed = True


class Window:
    def __init__(self):
        self.toasts = []
        self.progress = []

    def add_save_progress(self, title, callback):
        item = Toast(title, button_label="Cancel", callback=callback)
        self.progress.append(item)
        return item

    def remove_save_progress(self, item):
        self.progress.remove(item)

    def show_toast(self, title, **kwargs):
        toast = Toast(title, **kwargs)
        self.toasts.append(toast)
        return toast


class Page:
    _submit_save_job = HistoryPage._submit_save_job
    _show_save_toast = HistoryPage._show_save_toast
    _retry_current_recording = HistoryPage._retry_current_recording
    _on_share = HistoryPage._on_share
    _selected_recording = HistoryPage._selected_recording

    def __init__(self, window):
        self.window = window
        self._save_ui_generation = 3
        self._playback_request_generation = 2
        self._playback_reads = history_page.LatestRead("play")
        self._copy_reads = history_page.LatestRead("copy")
        self.actions = []

    def get_root(self):
        return self.window

    def _do_copy_clipboard(self, value):
        self.actions.append(("copy", value))

    def _load_url_if_current(self, *args):
        self.actions.append(("play", args))


@pytest.mark.parametrize("change", ["hidden", "unrooted", "collected"])
def test_save_outcome_survives_navigation_but_page_action_does_not(monkeypatch, change):
    submitted = []

    def submit(_owner, key, label, operation, **kwargs):
        job = SimpleNamespace(
            key=key,
            label=label,
            state="queued",
            result="saved",
            error=None,
            total=None,
            downloaded=0,
            cancel=lambda: True,
        )
        submitted.append((job, kwargs["on_update"], operation))
        return job

    monkeypatch.setattr(
        history_page.save_jobs, "get_manager", lambda: SimpleNamespace(submit=submit)
    )
    window = Window()
    page = Page(window)
    actions = []

    async def operation(_job):
        return "saved"

    page._submit_save_job(
        object(),
        ("download", "1"),
        "Saving",
        operation,
        on_success=lambda _page, result: actions.append(result),
    )
    job, callback, _operation = submitted[0]
    callback(job)
    assert window.progress[0].button == "Cancel"
    assert not window.toasts
    reference = weakref.ref(page)
    if change == "hidden":
        page._save_ui_generation += 1
    elif change == "unrooted":
        page.window = None
    else:
        del page
        gc.collect()
        assert reference() is None
    job.state = "succeeded"
    callback(job)
    assert actions == []
    assert not window.progress
    assert window.toasts[-1].title == "Saved"


def test_save_progress_cancel_and_timeout_are_visible(monkeypatch):
    submitted = []

    def submit(_owner, key, label, _operation, **kwargs):
        job = SimpleNamespace(
            key=key,
            label=label,
            state="running",
            total=100,
            downloaded=25,
            cancel=lambda: True,
            error=None,
        )
        submitted.append((job, kwargs["on_update"]))
        return job

    monkeypatch.setattr(
        history_page.save_jobs, "get_manager", lambda: SimpleNamespace(submit=submit)
    )
    window = Window()
    page = Page(window)
    page._submit_save_job(object(), ("download", "1"), "Saving", None)
    job, callback = submitted[0]
    callback(job)
    assert window.progress[0].title == "Saving — 25%"
    window.show_toast("Unrelated error")
    assert [t.title for t in window.toasts] == ["Unrelated error"]
    window.progress[0].callback()
    assert window.progress[0].title == "Cancelling save…"
    assert window.progress[0].button is None
    job.state, job.error = "failed", TimeoutError()
    callback(job)
    assert not window.progress
    assert window.toasts[-1].title == "Saving timed out. Try again."


@pytest.fixture
def recording_steps(monkeypatch):
    workers, ui = [], []

    def worker(*, target, args, **_):
        return SimpleNamespace(start=lambda: workers.append(lambda: target(*args)))

    monkeypatch.setattr(history_page.threading, "Thread", worker)
    monkeypatch.setattr(
        history_page.GLib, "idle_add", lambda cb, *args: ui.append(lambda: cb(*args))
    )
    return workers, ui


@pytest.mark.parametrize("operation", ["play", "share"])
@pytest.mark.parametrize("failure", ["missing", "error", "timeout", "denied"])
def test_operation_failures_are_visible_and_stale_callbacks_are_dropped(
    monkeypatch, operation, failure, recording_steps
):
    workers, pending = recording_steps

    def recording_url(*_args):
        if failure == "missing":
            return None
        if failure == "denied":
            raise PermissionError("private URL")
        if failure == "timeout":
            raise TimeoutError()
        raise RuntimeError("private URL must not be shown")

    client = SimpleNamespace(recording_url=recording_url, recording_target_current=lambda *_: True)
    monkeypatch.setattr(history_page, "get_client", lambda: client)
    window = Window()
    page = Page(window)
    errors = []
    page._player = SimpleNamespace(show_error=errors.append)
    page._selection = RecordingSelection(client, 7, object(), 1, None)
    page._current_event = {"id": 1, "_device": page._selection.device}
    request = page._retry_current_recording if operation == "play" else page._on_share
    request()
    workers.pop()()
    pending.pop()()
    messages = errors if operation == "play" else [toast.title for toast in window.toasts]
    assert messages
    assert "private URL" not in messages[-1]
    if failure == "denied":
        assert "denied" in messages[-1]
    request()
    workers.pop()()
    page._save_ui_generation += 1
    window.toasts.clear()
    errors.clear()
    for callback in pending:
        callback()
    assert window.toasts == [] and errors == []


def test_cloud_event_never_offers_delete(monkeypatch):
    page = Page(Window())
    page._current_event = {"id": 1, "_device": object()}
    visible = []
    page._delete_local_btn = SimpleNamespace(set_visible=visible.append)
    page._favorite_btn = SimpleNamespace(
        set_sensitive=lambda *_: None,
        set_icon_name=lambda *_: None,
        set_tooltip_text=lambda *_: None,
    )
    monkeypatch.setattr(history_page.favorites, "archive_available", lambda: True)
    monkeypatch.setattr(history_page.favorites, "cached_is_favorited", lambda _: True)
    HistoryPage._update_favorite_button(page)
    HistoryPage._on_delete(page)
    assert visible == [False]
    assert not hasattr(history_page.RingClient, "delete_recording")


def test_recording_retry_drops_worker_after_account_replacement(monkeypatch, recording_steps):
    workers, ui = recording_steps
    old = SimpleNamespace(
        recording_url=lambda *_: pytest.fail("stale recording URL fetch"),
        recording_target_current=lambda *_: True,
    )
    monkeypatch.setattr(history_page, "get_client", lambda: old)
    page = Page(Window())
    page._selection = RecordingSelection(old, 7, object(), 1, None)
    page._current_event = {"id": 1, "_device": page._selection.device}
    page._retry_current_recording()
    monkeypatch.setattr(history_page, "get_client", lambda: object())
    workers.pop()()
    ui.pop()()
    assert not page.actions


def test_rapid_play_and_copy_coalesce_without_late_clipboard_writes(monkeypatch, recording_steps):
    workers, ui = recording_steps
    fetched = []

    def lookup(device, event_id, generation, cancel):
        assert not cancel.is_set()
        fetched.append(event_id)
        return f"clip-{event_id}"

    client = SimpleNamespace(recording_url=lookup, recording_target_current=lambda *_: True)
    monkeypatch.setattr(history_page, "get_client", lambda: client)
    page = Page(Window())
    device = object()
    for event_id in range(50):
        page._selection = RecordingSelection(client, 7, device, event_id, None)
        page._current_event = {"id": event_id, "_device": device}
        page._retry_current_recording()
        page._on_share()
        page._on_share()
    assert len(workers) == 2
    while workers:
        workers.pop(0)()
        ui.pop(0)()
    assert fetched == [49, 49]
    assert page.actions == [("play", ("clip-49", 52)), ("copy", "clip-49")]
    page._on_share()
    workers.pop()()
    history_page._invalidate_playback(page)
    ui.pop()()
    assert len(page.actions) == 2


def _page_with_account(monkeypatch):
    from halo_gtk import ring_client

    client = ring_client.RingClient()
    device = SimpleNamespace(
        id=42,
        family="doorbots",
        async_recording_url=lambda *_: pytest.fail("unexpected Ring request"),
    )
    client._published_generation = 4
    client._authenticated = True
    client._ring = SimpleNamespace(devices=lambda: SimpleNamespace(all_devices=[device]))
    monkeypatch.setattr(ring_client, "_client", client)
    monkeypatch.setattr(ring_client, "_active_client_generation", 4)
    page = HistoryPage.__new__(HistoryPage)
    page._current_event = {"id": 5, "_device": device}
    page._selection = RecordingSelection(client, 4, device, 5, None)
    page._save_ui_generation = 8
    page._playback_request_generation = 7
    page._show_save_toast = lambda *_: None
    return page, client, device


@pytest.mark.parametrize("change", ["account", "generation", "device", "event"])
def test_media_actions_submit_nothing_after_context_changes(monkeypatch, change):
    from halo_gtk import ring_client

    page, client, camera = _page_with_account(monkeypatch)
    page._submit_save_job = lambda *_a, **_k: pytest.fail("unexpected save job")
    monkeypatch.setattr(
        history_page.threading, "Thread", lambda **_: pytest.fail("unexpected worker")
    )
    if change == "account":
        monkeypatch.setattr(ring_client, "_client", object())
    elif change == "generation":
        client._published_generation += 1
    elif change == "device":
        client._ring = SimpleNamespace(
            devices=lambda: SimpleNamespace(all_devices=[SimpleNamespace(**vars(camera))])
        )
    else:
        page._current_event["id"] += 1
    page._on_download()
    page._on_share()
    page._on_favorite()
    page._on_screenshot()


@pytest.mark.asyncio
async def test_mismatched_account_prevents_a_queued_url_lookup(monkeypatch):
    from halo_gtk import ring_client

    page, client, camera = _page_with_account(monkeypatch)
    queued = client.async_recording_url(camera, 5, page._selection.generation)
    monkeypatch.setattr(ring_client, "_client", object())
    assert await queued is None


@pytest.mark.parametrize("action", ["_on_delete", "_on_favorite"])
@pytest.mark.parametrize("response", ["copy", "cancel", "remove", "account-change"])
def test_local_only_clip_actions_require_confirmation(monkeypatch, tmp_path, action, response):
    import asyncio
    from unittest.mock import Mock

    from halo_gtk import ring_client

    page, client, _ = _page_with_account(monkeypatch)
    source = tmp_path / "videos" / "local.mp4"
    source.parent.mkdir()
    source.write_bytes(b"last copy")
    event = {
        "id": "5",
        "device_id": "42",
        "_local_video_path": str(source),
        "_is_local_favorite": True,
    }
    page._selection = RecordingSelection(client, 4, None, "5", str(source))
    page._current_event = event
    page._removal_dialog = None
    dialog = Mock()
    monkeypatch.setattr(history_page.Adw, "AlertDialog", lambda **_: dialog)
    monkeypatch.setattr(history_page.favorites, "archive_directory", lambda: tmp_path)
    monkeypatch.setattr(history_page.media_paths, "video_dir", lambda _: tmp_path / "exported")
    operations = []
    page._submit_save_job = lambda owner, key, label, op, **kw: operations.append((key[0], op, kw))
    getattr(page, action)()
    assert operations == []
    dialog.set_default_response.assert_called_once_with("cancel")
    _, callback, captured, selection = dialog.connect.call_args.args
    if response == "account-change":
        monkeypatch.setattr(ring_client, "_client", object())
    callback(dialog, "remove" if response == "account-change" else response, captured, selection)
    if response in {"cancel", "account-change"}:
        assert operations == []
    else:
        key, operation, kwargs = operations[0]
        assert kwargs["is_current"]()
        if response == "remove":
            assert key == "remove-favorite"
        else:
            assert key == "copy-favorite"
            destination = asyncio.run(operation(Mock()))
            assert destination.read_bytes() == source.read_bytes()
            assert destination.parent == tmp_path / "exported"
    assert source.read_bytes() == b"last copy"


def test_local_copy_action_uses_literal_path_and_opens_its_folder(tmp_path):
    target = tmp_path / "Front Door" / "camera video.mp4"
    actions = []
    page = SimpleNamespace(
        _current_event={"_local_video_path": target},
        _selected_recording=lambda: SimpleNamespace(local_path=target),
        _do_copy_clipboard=lambda text, *, local: actions.append(("copy", text, local)),
        _open_folder=lambda folder: actions.append(("open", folder)),
    )
    HistoryPage._on_share(page)
    HistoryPage._on_download(page)
    assert actions == [("copy", str(target), True), ("open", target.parent)]


def test_combined_tag_filter_does_not_exclude_favorites_of_other_types():
    page = SimpleNamespace(_active_filter_keys={"person", "favorite"})
    assert HistoryPage._backend_history_kind(page) is None
    page._active_filter_keys = {"person", "vehicle"}
    assert HistoryPage._backend_history_kind(page) == "motion"
