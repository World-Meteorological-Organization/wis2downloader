import base64
import hashlib
from unittest.mock import create_autospec

import pytest
import urllib3

from task_manager.tasks import wis2

DATA_ID = "wis2/x/data/obs-1"
BODY = b"BUFR" + b"x" * 100


def _response(chunks, headers=None):
    response = create_autospec(urllib3.HTTPResponse, instance=True)
    response.status = 200
    response.headers = headers or {}
    response.stream.return_value = iter(chunks)
    return response


def _job(msg_id="m1", rel="canonical", data_id=DATA_ID, body=BODY, integrity=True, length=None, name="obs.bufr"):
    link = {"rel": rel, "href": f"http://example.org/{name}"}
    if length is not None:
        link["length"] = length
    props = {"data_id": data_id, "pubtime": "2026-12-11T00:00:00Z"}
    if integrity:
        props["integrity"] = {"method": "sha512", "value": base64.b64encode(hashlib.sha512(body).digest()).decode()}
    return {
        "topic": "cache/a/wis2/x/data/core/obs", "target": "t", "filter": {},
        "_broker": "b", "_received": "r", "_queued": "q",
        "payload": {"id": msg_id, "properties": props, "links": [link]},
    }


@pytest.fixture
def download(request_mock, monkeypatch):
    """Serve BODY (or the given chunks) for every request; returns the task runner."""
    monkeypatch.setattr(wis2, "DOWNLOAD_MIN_FREE_BYTES", 0)

    def run(job, chunks=None, headers=None):
        request_mock.side_effect = None
        request_mock.return_value = _response(chunks or [job_body(job)], headers)
        return wis2.download_from_wis2.run(job)
    return run


def job_body(job):
    return job.get("_body", BODY)


# Size limits

def test_size_limit():
    assert wis2._size_limit(None) == wis2.DOWNLOAD_MAX_BYTES
    assert wis2._size_limit(100) == 100 + wis2._LENGTH_TOLERANCE_MIN
    assert wis2._size_limit(10 * 1024 ** 2) == 10 * 1024 ** 2 * 21 // 20


def test_size_limit_unlimited(monkeypatch):
    monkeypatch.setattr(wis2, "DOWNLOAD_MAX_BYTES", 0)
    assert wis2._size_limit(None) is None


def test_declared_length_ignores_invalid():
    assert wis2._declared_length(5) == 5
    for value in (None, "5", -1, True, 1.5):
        assert wis2._declared_length(value) is None


def test_stream_stops_at_limit(tmp_path):
    with pytest.raises(wis2.DownloadTooLargeError):
        wis2._stream_response_to_file(_response([b"a" * 10, b"b" * 10]), str(tmp_path / "f"), None, "http://x",
                                      limit=15)


def test_oversized_stream_fails_and_cleans_up(download, tmp_path, monkeypatch):
    monkeypatch.setattr(wis2, "DOWNLOAD_MAX_BYTES", 50)

    result = download(_job(), chunks=[b"a" * 40, b"b" * 40])

    assert result["error_class"] == "DownloadTooLargeError"
    assert not any(p.is_file() for p in tmp_path.rglob("*"))


def test_content_length_over_limit_fails_before_reading(download, monkeypatch):
    monkeypatch.setattr(wis2, "DOWNLOAD_MAX_BYTES", 50)

    result = download(_job(), headers={"Content-Length": "1000"})

    assert result["error_class"] == "DownloadTooLargeError"
    wis2._pool.request.return_value.stream.assert_not_called()
    wis2._pool.request.return_value.close.assert_called_once()


def test_declared_length_over_max_skipped_without_request(download, request_mock, monkeypatch):
    monkeypatch.setattr(wis2, "DOWNLOAD_MAX_BYTES", 50)

    result = wis2.download_from_wis2.run(_job(length=1000))

    assert result["status"] == wis2.STATUS_SKIPPED
    assert result["error_class"] == "DownloadTooLargeError"
    request_mock.assert_not_called()


def test_insufficient_disk_space(request_mock, monkeypatch):
    monkeypatch.setattr(wis2, "DOWNLOAD_MIN_FREE_BYTES", 2 ** 62)

    result = wis2.download_from_wis2.run(_job())

    assert result["error_class"] == "InsufficientDiskSpaceError"
    request_mock.assert_not_called()


# Integrity

def test_verified_download(download):
    result = download(_job())

    assert result["status"] == wis2.STATUS_SUCCESS
    assert result["valid_hash"] is True


def test_unverified_download_saved_when_allowed(download, request_mock, monkeypatch):
    monkeypatch.setattr(wis2, "DOWNLOAD_REQUIRE_INTEGRITY", False)
    result = download(_job(integrity=False))
    sha512 = base64.b64encode(hashlib.sha512(BODY).digest()).decode()

    assert result["status"] == wis2.STATUS_SUCCESS
    assert result["valid_hash"] is None
    assert result["hash_method"] == "sha512"
    assert result["actual_hash"] == sha512
    assert wis2.get_status(sha512, "by-hash") == wis2.STATUS_SUCCESS

    # A later notification for the same file, now with integrity, is not downloaded again
    request_mock.reset_mock()
    later = wis2.download_from_wis2.run(_job("m2", data_id="other"))
    assert later["error_class"] == "PreviouslyProcessed"
    request_mock.assert_not_called()


def test_integrity_required_by_default(download, request_mock):
    result = wis2.download_from_wis2.run(_job(integrity=False))

    assert result["error_class"] == "MissingIntegrityError"
    request_mock.assert_not_called()


# File names

def test_name_collision_saved_under_data_id_name(download, tmp_path):
    first = download(_job("m1", data_id="centre-a/obs.bufr"))
    other = b"BUFR" + b"y" * 100
    job = _job("m2", data_id="centre-b/obs.bufr", body=other)
    job["_body"] = other
    second = download(job)

    assert first["filepath"].endswith("/obs.bufr")
    assert second["status"] == wis2.STATUS_SUCCESS
    assert second["filepath"] == str(wis2._alt_path(wis2.Path(first["filepath"]), "centre-b/obs.bufr"))
    assert wis2.Path(first["filepath"]).read_bytes() == BODY


def test_identical_file_not_saved_twice(download, monkeypatch):
    monkeypatch.setattr(wis2, "DOWNLOAD_REQUIRE_INTEGRITY", False)
    # Without integrity the hash dedup cannot catch it, so the file comparison must
    download(_job("m1", data_id="centre-a/obs.bufr", integrity=False))

    result = download(_job("m2", data_id="centre-b/obs.bufr", integrity=False))

    assert result["status"] == wis2.STATUS_SKIPPED
    assert "Identical" in result["reason"]


def test_update_replaces_own_file(download):
    first = download(_job("m1"))
    newer = b"BUFR" + b"z" * 100
    job = _job("m2", rel="update", body=newer)
    job["payload"]["properties"]["pubtime"] = "2026-12-11T01:00:00Z"
    job["_body"] = newer

    result = download(job)

    assert result["filepath"] == first["filepath"]
    assert wis2.Path(first["filepath"]).read_bytes() == newer


def test_update_cannot_replace_other_data_id(download):
    first = download(_job("m1", data_id="a"))
    other = b"BUFR" + b"z" * 100
    job = _job("m2", rel="update", data_id="b", body=other)
    job["_body"] = other

    result = download(job)

    assert result["filepath"] != first["filepath"]
    assert wis2.Path(first["filepath"]).read_bytes() == BODY


# Credentials only over https

CREDENTIALS = {"type": "bearer", "token": "secret"}


def _job_with_credentials(scheme):
    job = _job()
    job["credentials"] = CREDENTIALS
    job["payload"]["links"][0]["href"] = f"{scheme}://example.org/obs.bufr"
    return job


def test_credentials_not_sent_over_http(download, request_mock):
    result = wis2.download_from_wis2.run(_job_with_credentials("http"))

    assert result["status"] == wis2.STATUS_FAILED
    assert result["error_class"] == "InsecureCredentialsError"
    request_mock.assert_not_called()


def test_credentials_sent_over_https(download, request_mock):
    result = download(_job_with_credentials("https"))

    assert result["status"] == wis2.STATUS_SUCCESS
    assert request_mock.call_args.kwargs["headers"] == {"Authorization": "Bearer secret"}


@pytest.mark.parametrize("data_id, url, expected", [
    # data_id gives the name, whatever the cache's URL
    ("ca-eccc-msc/data/core/obs/WIGOS_0-1_20261211.bufr4", "https://gc1.example/x/y/file.bufr4",
     "WIGOS_0-1_20261211.bufr4"),
    ("ca-eccc-msc/data/core/obs/WIGOS_0-1_20261211.bufr4", "https://gc2.example/abc123", "WIGOS_0-1_20261211.bufr4"),
    # extension from the URL when data_id has none
    ("centre/data/obs-1", "https://gc.example/obs-1.bufr", "obs-1.bufr"),
    ("centre/data/obs-1", None, "obs-1"),
    ("centre/data/obs-1/", None, "obs-1"),
    # URL only without a data_id
    (None, "https://gc.example/path/obs.grib2", "obs.grib2"),
    ("", None, ""),
    # cleaned: unsafe characters, leading dots, traversal
    ("centre/data/a b\nc;rm.bufr", None, "a_b_c_rm.bufr"),
    ("centre/data/.hidden.bufr", None, "hidden.bufr"),
    ("centre/data/..", None, ""),
    ("urn:x:centre:obs-1", None, "urn_x_centre_obs-1"),
    ("centre/data/\u00e9t\u00e9.bufr", None, "_t_.bufr"),
])
def test_file_name(data_id, url, expected):
    assert wis2._file_name(data_id, url) == expected


def test_long_file_name_truncated_keeping_extension():
    name = wis2._file_name("centre/" + "a" * 300 + ".bufr4", None)

    assert len(name) == wis2.MAX_NAME_LENGTH
    assert name.endswith(".bufr4")


def test_extension_from_media_type_when_name_has_none(download):
    body = b"BUFR" + bytes(range(256)) * 4  # binary, as real BUFR is
    job = _job(data_id="centre/data/obs-1", name="obs-1", body=body)
    job["_body"] = body

    result = download(job)

    assert result["status"] == wis2.STATUS_SUCCESS
    assert result["filepath"].endswith("/obs-1.bufr")


# Symlinks below the data root

def test_symlinked_target_outside_data_root_rejected(download, request_mock, tmp_path):
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    (tmp_path / "t").symlink_to(outside, target_is_directory=True)

    result = download(_job())

    assert result["error_class"] == "InvalidTargetDirectory"
    assert not any(outside.iterdir())
    request_mock.assert_not_called()


def test_symlink_inside_data_root_allowed(download, tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "t").symlink_to(tmp_path / "real", target_is_directory=True)

    assert download(_job())["status"] == wis2.STATUS_SUCCESS
