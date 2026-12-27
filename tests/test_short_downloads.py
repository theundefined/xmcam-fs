"""Downloads shorter than the listed length, through the real DVRIP client on a scripted socket.

Runs with xmcam-py 0.4.1 (a short stream just ends) and with later versions (it raises).
"""

from __future__ import annotations

import json
import logging
import os
import struct
import threading

import pytest
import trio

from test_stream import _rec, blob  # noqa: F401 - fixture
from xmcam.dvrip import DVRIPClient
from xmcam.exceptions import XMCamError
from xmcam.media import have_ffmpeg
from xmcam.models import Credentials
from xmcamfs import stream as stream_mod
from xmcamfs.cache import SegmentCache

pytestmark = pytest.mark.skipif(not have_ffmpeg(), reason="needs ffmpeg")


def _frame(msgid, payload):
    return struct.pack("<BB2xIIBBHI", 0xFF, 0, 1, 0, 0, 0, msgid, len(payload)) + payload


class _Socket:
    """Answers the claim with *ret*, sends *data*, then ends cleanly or with a connection reset."""

    def __init__(self, data, reset=False, ret=100):
        self.inbound = _frame(1425, json.dumps({"Ret": ret}).encode() + b"\x0a\x00")
        self.inbound += b"".join(_frame(1426, data[i : i + 8192]) for i in range(0, len(data), 8192))
        self.reset = reset

    def recv(self, n):
        if not self.inbound and self.reset:
            raise ConnectionResetError("reset by peer")
        chunk, self.inbound = self.inbound[:n], self.inbound[n:]
        return chunk

    def sendall(self, data):
        pass

    def settimeout(self, value):
        pass

    def close(self):
        pass


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(stream_mod, "PROBE_BYTES", 4096)
    return SegmentCache("192.0.2.10", Credentials("u", "p"), tmp_path / "cache")


def _attempt(cache, monkeypatch, view, rec, data, **kwargs):
    """One download attempt; True if the segment was accepted (and so cached)."""

    def client(self):
        cam = DVRIPClient("192.0.2.10")
        cam.socket = _Socket(data, **kwargs)
        return cam

    monkeypatch.setattr(SegmentCache, "_client", client)
    try:
        path = cache.ensure(rec, view)
    except (XMCamError, OSError):
        assert not cache.path_for(rec, view).exists()
        return False
    assert path.stat().st_size > 0
    return True


VIEWS = pytest.mark.parametrize("view", ["raw", "mp4", "ts"])


@VIEWS
def test_second_identical_short_download_is_accepted(cache, monkeypatch, caplog, blob, view):  # noqa: F811
    rec = _rec(len(blob) * 2)  # the camera lists more than it has
    assert not _attempt(cache, monkeypatch, view, rec, blob)
    assert not [r for r in caplog.records if r.levelno == logging.WARNING]
    assert _attempt(cache, monkeypatch, view, rec, blob)
    assert "accepting" in caplog.text


@VIEWS
def test_different_short_downloads_are_not_accepted(cache, monkeypatch, blob, view):  # noqa: F811
    rec = _rec(len(blob) * 2)
    assert not _attempt(cache, monkeypatch, view, rec, blob)
    assert not _attempt(cache, monkeypatch, view, rec, blob[:-9000])
    assert not _attempt(cache, monkeypatch, view, _rec(len(blob) * 3), blob[:-9000])  # listed anew: starts over


@VIEWS
def test_broken_connection_is_never_accepted(cache, monkeypatch, blob, view):  # noqa: F811
    rec = _rec(len(blob) * 2)
    for _ in range(3):
        assert not _attempt(cache, monkeypatch, view, rec, blob, reset=True)
    assert not _attempt(cache, monkeypatch, view, rec, blob)  # the resets did not count as a first attempt


@VIEWS
def test_refused_or_empty_download_is_never_accepted(cache, monkeypatch, view):
    rec = _rec(100_000)
    for ret in (103, 103, 100, 100):
        assert not _attempt(cache, monkeypatch, view, rec, b"", ret=ret)


def test_ts_reader_gets_all_the_footage_before_the_error(cache, monkeypatch, blob):  # noqa: F811
    rec = _rec(len(blob) * 2)

    def client(self):
        cam = DVRIPClient("192.0.2.10")
        cam.socket = _Socket(blob)
        return cam

    monkeypatch.setattr(SegmentCache, "_client", client)

    # A failed job removes its file: hold the verdict back until the reader has opened it.
    opened = threading.Event()
    check_complete = SegmentCache.check_complete

    def check_when_opened(self, *args):
        assert opened.wait(10)
        return check_complete(self, *args)

    monkeypatch.setattr(SegmentCache, "check_complete", check_when_opened)

    async def read_all():
        job = cache.acquire_ts_job(rec)
        await job.wait_started()
        fd = job.open_fd()
        opened.set()
        pos = 0
        try:
            while chunk := await job.read(fd, pos, 65536):
                pos += len(chunk)
        except OSError as exc:
            return pos, str(exc)
        finally:
            os.close(fd)
            job.release()
        return pos, None

    first, error = trio.run(read_all)
    assert "ended early" in error
    second, error = trio.run(read_all)
    assert error is None and first == second
