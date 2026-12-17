import base64
import datetime as dt
import gzip
import hashlib
from unittest.mock import create_autospec

import pytest
import urllib3

from task_manager.tasks import wis2

DATA = b"hello wis2\n"


def _content(encoding, value, size=len(DATA)):
    return {"encoding": encoding, "value": value, "size": size}


def _gzip_b64(data):
    return base64.b64encode(gzip.compress(data)).decode()


@pytest.fixture
def write(tmp_path):
    """Run _write_embedded_content; returns (result, bytes written, sha512 of what was hashed)."""
    def run(content, limit=None):
        dest = tmp_path / "out"
        hasher = hashlib.sha512()
        result = wis2._write_embedded_content(content, str(dest), hasher, limit)
        return result, dest.read_bytes() if dest.exists() else None, hasher.digest()
    return run


# size is required by the WNM schema but not by us; encoding names are case-insensitive
@pytest.mark.parametrize("encoding, value", [
    ("utf-8", DATA.decode()),
    ("base64", base64.b64encode(DATA).decode()),
    ("gzip", _gzip_b64(DATA)),
    ("UTF-8", DATA.decode()),
    ("GZIP", _gzip_b64(DATA)),
])
@pytest.mark.parametrize("with_size", [True, False])
def test_decoded(write, encoding, value, with_size):
    content = {"encoding": encoding, "value": value, **({"size": len(DATA)} if with_size else {})}

    result, data, digest = write(content)

    assert result[0] == len(DATA) and data == DATA
    assert digest == hashlib.sha512(DATA).digest()


def test_large_gzip_inflated_in_chunks(write):
    big = bytes(range(256)) * (5 * wis2._INFLATE_CHUNK // 256)

    result, data, digest = write(_content("gzip", _gzip_b64(big), size=len(big)))

    assert result[0] == len(big) and data == big
    assert digest == hashlib.sha512(big).digest()


def test_absent_content(write):
    assert write(None)[0] is None


def test_size_mismatch_rejected(write):
    assert write(_content("base64", base64.b64encode(DATA).decode(), size=3))[0] is None


def test_gzip_bomb_stops_past_declared_size(write, monkeypatch):
    monkeypatch.setattr(wis2, "_INFLATE_CHUNK", 1024)
    bomb = _gzip_b64(b"\0" * 10_000_000)

    result, data, _ = write(_content("gzip", bomb, size=100))

    assert result is None
    assert len(data) <= 100


def test_truncated_gzip_rejected(write):
    truncated = base64.b64encode(gzip.compress(DATA)[:-8]).decode()

    assert write(_content("gzip", truncated))[0] is None


def test_invalid_encoding_rejected(write):
    assert write(_content("rot13", "uryyb"))[0] is None
    assert write(_content("base64", "not base64!"))[0] is None
    assert write(_content("utf-8", 5))[0] is None
    assert write(_content("utf-8", "x", size=True))[0] is None


# Task

def _job(content, links=True, data_id="wis2/x/data/obs-2"):
    return {
        "topic": "cache/a/wis2/x/data/core/obs", "target": "t", "filter": {},
        "_broker": "b", "_received": "r", "_queued": "q",
        "payload": {
            "id": "m1",
            "properties": {
                "data_id": data_id, "pubtime": "2026-09-29T10:00:00Z",
                "integrity": {"method": "sha512", "value": base64.b64encode(hashlib.sha512(DATA).digest()).decode()},
                **({"content": content} if content else {}),
            },
            "links": [{"rel": "canonical", "href": "http://example.org/obs-2.txt"}] if links else [],
        },
    }


@pytest.fixture
def free_space(monkeypatch):
    monkeypatch.setattr(wis2, "DOWNLOAD_MIN_FREE_BYTES", 0)


def _saved(tmp_path, name):
    return tmp_path / "t" / f"{dt.date.today():%Y/%m/%d}" / name


def test_task_uses_embedded_content(request_mock, tmp_path, free_space):
    result = wis2.download_from_wis2.run(_job(_content("gzip", _gzip_b64(DATA))))

    assert result["status"] == wis2.STATUS_SUCCESS
    assert result["valid_hash"]
    request_mock.assert_not_called()
    assert _saved(tmp_path, "obs-2.txt").read_bytes() == DATA


def test_task_falls_back_to_link_when_content_invalid(request_mock, free_space):
    wis2.download_from_wis2.run(_job(_content("base64", "not base64!")))

    request_mock.assert_called_once()


def test_task_without_link_saves_under_data_id(request_mock, tmp_path, free_space):
    result = wis2.download_from_wis2.run(_job(_content("utf-8", DATA.decode()), links=False))

    assert result["status"] == wis2.STATUS_SUCCESS
    assert result["valid_hash"]
    request_mock.assert_not_called()
    assert _saved(tmp_path, "obs-2.txt").read_bytes() == DATA


def test_task_without_link_and_invalid_content_fails(request_mock, tmp_path, free_space):
    result = wis2.download_from_wis2.run(_job(_content("base64", "not base64!"), links=False))

    assert result["error_class"] == "InvalidEmbeddedContentError"
    request_mock.assert_not_called()
    assert not list(_saved(tmp_path, "").glob(".tmp_*"))


def test_fallback_after_partial_content_uses_fresh_hash(request_mock, monkeypatch, free_space):
    monkeypatch.setattr(wis2, "_INFLATE_CHUNK", 4)  # several chunks are hashed before the size check fails
    response = create_autospec(urllib3.HTTPResponse, instance=True)
    response.status, response.headers = 200, {}
    response.stream.return_value = iter([DATA])
    request_mock.side_effect, request_mock.return_value = None, response

    result = wis2.download_from_wis2.run(_job(_content("gzip", _gzip_b64(b"x" * 40), size=len(DATA))))

    request_mock.assert_called_once()
    assert result["status"] == wis2.STATUS_SUCCESS
    assert result["valid_hash"]


def test_missing_size_bounded_by_limit(write, monkeypatch):
    monkeypatch.setattr(wis2, "_INFLATE_CHUNK", 1024)

    result, data, _ = write({"encoding": "gzip", "value": _gzip_b64(b"\0" * 10_000_000)}, limit=4096)

    assert result is None
    assert len(data) <= 4096
