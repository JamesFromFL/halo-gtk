"""Bounded ISO BMFF structure check before a downloaded clip is published."""

from pathlib import Path
from typing import BinaryIO


def valid_recording(path: Path) -> bool:
    """Check box boundaries, a declared video track and nonempty media data.

    Seek over large payloads. This checks completeness of the container, not
    the decodability of every frame. No codecs, external references or URLs
    are opened. Only descend through three fixed movie metadata levels.
    """
    with path.open("rb") as stream:
        try:
            return _has_video(stream, path.stat().st_size)
        except ValueError:
            return False


def _has_video(stream: BinaryIO, size: int) -> bool:
    budget = 8192

    def boxes(start, end):
        nonlocal budget
        while start < end:
            budget -= 1
            if budget < 0 or end - start < 8:
                raise ValueError("Incomplete or excessive box headers")
            stream.seek(start)
            header = stream.read(8)
            if len(header) != 8:
                raise ValueError("Truncated recording")
            length = int.from_bytes(header[:4], "big")
            if length == 1:
                length = int.from_bytes(stream.read(8), "big")
            elif length == 0:
                length = end - start
            payload = stream.tell()
            start += length
            if not payload <= start <= end:
                raise ValueError("Invalid box length")
            yield header[4:], payload, start

    video = media = file_type = False
    for kind, start, end in boxes(0, size):
        if kind == b"ftyp":
            file_type = end - start >= 8
        elif kind == b"mdat":
            media |= end > start
        elif kind == b"moov":
            for track, begin, stop in boxes(start, end):
                if track != b"trak":
                    continue
                for field, left, right in boxes(begin, stop):
                    if field != b"mdia":
                        continue
                    for sub, first, last in boxes(left, right):
                        if sub == b"hdlr" and last - first >= 12:
                            stream.seek(first + 8)
                            video |= stream.read(4) == b"vide"
    return video and media and file_type
