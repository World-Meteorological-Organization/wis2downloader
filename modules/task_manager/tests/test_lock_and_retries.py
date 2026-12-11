import base64
import hashlib
from unittest.mock import MagicMock, create_autospec

import pytest
import urllib3
from celery.exceptions import Retry

from task_manager.tasks import wis2

BODY = b"BUFR" + b"x" * 100


def _job(**extra):
    digest = base64.b64encode(hashlib.sha512(BODY).digest()).decode()
    return {
        "topic": "cache/a/wis2/x/data/core/obs", "target": "t", "filter": {},
        "_broker": "b", "_received": "r", "_queued": "q",
        "payload": {
            "id": "m1",
            "properties": {"data_id": "wis2/x/data/obs-1", "pubtime": "2026-12-11T00:00:00Z",
                           "integrity": {"method": "sha512", "value": digest}},
            "links": [{"rel": "canonical", "href": "http://example.org/obs.bufr"}],
        },
        **extra,
    }


@pytest.fixture
def valkey(request_mock, monkeypatch):
    monkeypatch.setattr(wis2, "DOWNLOAD_MIN_FREE_BYTES", 0)
    return wis2.get_valkey_client()


@pytest.fixture
def retry(monkeypatch):
    mock = MagicMock(side_effect=Retry())
    monkeypatch.setattr(wis2.download_from_wis2, "retry", mock)
    return mock


def _serve(request_mock, status=200):
    response = create_autospec(urllib3.HTTPResponse, instance=True)
    response.status, response.headers = status, {}
    response.stream.return_value = iter([BODY])
    request_mock.side_effect, request_mock.return_value = None, response


# Lock

def test_lock_outlives_longest_download():
    assert wis2.LOCK_EXPIRE >= wis2.DOWNLOAD_MAX_SECONDS + 120


def test_lock_released_with_own_token(valkey, request_mock):
    _serve(request_mock)

    assert wis2.download_from_wis2.run(_job())["status"] == wis2.STATUS_SUCCESS

    key, token = valkey.set.call_args.args
    assert valkey.set.call_args.kwargs == {"nx": True, "ex": wis2.LOCK_EXPIRE}
    valkey.eval.assert_called_once_with(wis2._RELEASE_LOCK, 1, key, token)
    valkey.delete.assert_not_called()


def test_lock_tokens_unique(valkey, request_mock):
    for _ in range(2):
        wis2.download_from_wis2.run(_job())

    assert valkey.set.call_args_list[0].args[1] != valkey.set.call_args_list[1].args[1]


def test_held_lock_retries_until_it_could_expire(valkey, retry, request_mock):
    valkey.set.return_value = None  # SET NX failed: another worker holds the lock

    with pytest.raises(Retry):
        wis2.download_from_wis2.run(_job())

    assert retry.call_args.kwargs == {
        "countdown": wis2.LOCK_RETRY_SECONDS,
        "max_retries": -(-wis2.LOCK_EXPIRE // wis2.LOCK_RETRY_SECONDS),
    }
    request_mock.assert_not_called()
    valkey.eval.assert_not_called()


# HTTP retries are counted in the job, not by Celery

def test_http_retry_counts_in_job(valkey, retry, request_mock):
    _serve(request_mock, status=503)

    with pytest.raises(Retry):
        wis2.download_from_wis2.run(_job(_http_retries=2))

    assert retry.call_args.kwargs["countdown"] == 20
    assert retry.call_args.kwargs["args"][0]["_http_retries"] == 3
    valkey.eval.assert_called_once()  # lock released before the retry


def test_http_retries_exhausted_fail(valkey, retry, request_mock):
    _serve(request_mock, status=503)

    result = wis2.download_from_wis2.run(_job(_http_retries=wis2.HTTP_MAX_RETRIES))

    assert result["status"] == wis2.STATUS_FAILED
    assert result["error_class"] == "HTTPError"
    retry.assert_not_called()
