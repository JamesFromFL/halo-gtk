"""Keep desktop recovery receipts isolated from the developer's sign-in state."""

from uuid import uuid4

import pytest


@pytest.fixture(autouse=True)
def isolated_account_recovery(monkeypatch, tmp_path_factory):
    from halo_gtk import account_recovery

    monkeypatch.setattr(
        account_recovery, "_state", tmp_path_factory.getbasetemp() / "account" / uuid4().hex
    )
    monkeypatch.setattr(account_recovery, "_clearing", False)
    monkeypatch.setattr(account_recovery, "_last_connection", None)


@pytest.fixture
def mp4_bytes():
    """A real in-memory MP4 for transport and publication tests."""
    import io

    import av

    output = io.BytesIO()
    with av.open(output, "w", format="mp4") as container:
        stream = container.add_stream("mpeg4", rate=10)
        stream.width = stream.height = 32
        frame = av.VideoFrame(32, 32, "yuv420p")
        for plane in frame.planes:
            plane.update(bytes(plane.buffer_size))
        for packet in (*stream.encode(frame), *stream.encode()):
            container.mux(packet)
    return output.getvalue()
