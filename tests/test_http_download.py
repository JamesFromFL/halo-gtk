from __future__ import annotations

import pytest

from halo_gtk import http_download

pytestmark = pytest.mark.asyncio


class FakeResponse:
    def __init__(
        self,
        chunks,
        *,
        url="https://cdn.example.test/video",
        headers=None,
        status_code=200,
    ):
        self._chunks = chunks
        self.url = url
        self.headers = headers or {}
        self.status = status_code
        self.content = self
        self.raise_calls = 0
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        self.closed = True

    def raise_for_status(self):
        self.raise_calls += 1

    async def iter_chunked(self, chunk_size):
        assert chunk_size == 64 * 1024
        for chunk in self._chunks:
            yield chunk


class Session:
    def __init__(self, **kwargs):
        self.options = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        pass


def mock_request(monkeypatch, get):
    Session.get = staticmethod(get)
    monkeypatch.setattr(http_download.aiohttp, "ClientSession", Session)


async def test_download_streams_https_to_atomic_destination(monkeypatch, tmp_path, mp4_bytes):
    response = FakeResponse(
        [mp4_bytes[:3], b"", mp4_bytes[3:]],
        headers={"Content-Length": str(len(mp4_bytes))},
    )
    calls = []

    def fake_get(url, **kwargs):
        calls.append((str(url), kwargs))
        return response

    mock_request(monkeypatch, fake_get)
    destination = tmp_path / "clip.mp4"
    destination.write_bytes(b"old")

    await http_download.async_download_https("https://example.test/clip", destination)

    assert destination.read_bytes() == mp4_bytes
    assert response.raise_calls == 1
    assert response.closed is True
    assert calls == [
        (
            "https://example.test/clip",
            {
                "allow_redirects": False,
            },
        )
    ]
    assert list(tmp_path.glob(".*.part")) == []


@pytest.mark.parametrize(
    "url",
    [
        "http://example.test/clip",
        "file:///tmp/clip",
        "https:///missing-host",
    ],
)
async def test_download_rejects_non_https_or_missing_host(monkeypatch, tmp_path, url):
    mock_request(
        monkeypatch,
        lambda *_args, **_kwargs: pytest.fail("network request should not be made"),
    )

    with pytest.raises(http_download.DownloadError, match="HTTPS"):
        await http_download.async_download_https(url, tmp_path / "clip.mp4")


async def test_download_rejects_insecure_redirect(monkeypatch, tmp_path):
    response = FakeResponse(
        [],
        headers={"Location": "http://cdn.example.test/video"},
        status_code=302,
    )
    mock_request(monkeypatch, lambda *_args, **_kwargs: response)

    with pytest.raises(http_download.DownloadError, match="HTTPS"):
        await http_download.async_download_https("https://example.test/clip", tmp_path / "clip.mp4")


async def test_download_rejects_declared_oversize_without_replacing_destination(
    monkeypatch,
    tmp_path,
):
    response = FakeResponse([], headers={"Content-Length": "11"})
    mock_request(monkeypatch, lambda *_args, **_kwargs: response)
    destination = tmp_path / "clip.mp4"
    destination.write_bytes(b"old")

    with pytest.raises(http_download.DownloadError, match="size limit"):
        await http_download.async_download_https(
            "https://example.test/clip",
            destination,
            max_bytes=10,
        )

    assert destination.read_bytes() == b"old"
    assert list(tmp_path.glob(".*.part")) == []


async def test_download_rejects_streamed_oversize_and_removes_partial(monkeypatch, tmp_path):
    response = FakeResponse([b"123456", b"789012"])
    mock_request(monkeypatch, lambda *_args, **_kwargs: response)
    destination = tmp_path / "clip.mp4"

    with pytest.raises(http_download.DownloadError, match="size limit"):
        await http_download.async_download_https(
            "https://example.test/clip",
            destination,
            max_bytes=10,
        )

    assert not destination.exists()
    assert list(tmp_path.glob(".*.part")) == []


async def test_download_interruption_keeps_existing_destination(monkeypatch, tmp_path):
    def interrupted_chunks():
        yield b"partial"
        raise OSError("connection dropped")

    response = FakeResponse(interrupted_chunks())
    mock_request(monkeypatch, lambda *_args, **_kwargs: response)
    destination = tmp_path / "clip.mp4"
    destination.write_bytes(b"old")

    with pytest.raises(OSError, match="connection dropped"):
        await http_download.async_download_https("https://example.test/clip", destination)

    assert destination.read_bytes() == b"old"
    assert list(tmp_path.glob(".*.part")) == []


async def test_download_can_install_with_a_unique_name_without_replacing(
    monkeypatch, tmp_path, mp4_bytes
):
    response = FakeResponse([mp4_bytes])
    mock_request(monkeypatch, lambda *_args, **_kwargs: response)
    destination = tmp_path / "clip.mp4"
    destination.write_bytes(b"old")

    installed = await http_download.async_download_https(
        "https://example.test/clip",
        destination,
        replace_existing=False,
    )

    assert destination.read_bytes() == b"old"
    assert installed == tmp_path / "clip_2.mp4"
    assert installed.read_bytes() == mp4_bytes
