import json
import os
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

os.environ.setdefault("VALKEY_PASSWORD", "unit_test_password")

from subscriber import subscriber as subscriber_module  # noqa: E402
from subscriber.subscriber import Subscriber, ValkeyMemoryGuard  # noqa: E402

TOPIC = "cache/a/wis2/x/data/core/obs"
GIB = 1024 ** 3


@pytest.fixture
def valkey(monkeypatch):
    client = MagicMock()
    client.info.return_value = {"used_memory": GIB // 2, "maxmemory": GIB}
    monkeypatch.setattr(subscriber_module, "get_valkey_client", lambda: client)
    return client


@pytest.fixture
def counters(monkeypatch):
    calls = []
    monkeypatch.setattr(subscriber_module, "incr_counter", lambda metric, labels, *a: calls.append((metric, labels)))
    return calls


@pytest.fixture
def workflow(monkeypatch):
    chain = MagicMock()
    monkeypatch.setattr(subscriber_module, "wis2_download", MagicMock(return_value=chain))
    return chain


def _subscriber(percent=80):
    sub = Subscriber.__new__(Subscriber)  # bypass __init__, which connects to the broker
    sub.host = "gb.example"
    sub.queue_delay = 0
    sub.memory_guard = ValkeyMemoryGuard(percent)
    sub.active_subscriptions = {TOPIC: {"pattern": TOPIC, "subscriptions": {"s1": {"id": "s1", "save_path": "x"}}}}
    return sub


def _message(payload=b'{"id": "m1", "properties": {}}'):
    return SimpleNamespace(topic=TOPIC, payload=payload)


def _dropped(counters):
    return [labels["reason"] for metric, labels in counters if metric == "notifications_dropped_total"]


# ValkeyMemoryGuard

def test_guard_below_threshold(valkey):
    assert not ValkeyMemoryGuard(80).full()


def test_guard_at_threshold(valkey):
    valkey.info.return_value = {"used_memory": 800, "maxmemory": 1000}

    assert ValkeyMemoryGuard(80).full()


def test_guard_off_without_maxmemory(valkey):
    valkey.info.return_value = {"used_memory": 10 * GIB, "maxmemory": 0}

    assert not ValkeyMemoryGuard(80).full()


def test_guard_disabled_does_not_query(valkey):
    assert not ValkeyMemoryGuard(0).full()
    valkey.info.assert_not_called()


def test_guard_checks_at_most_once_per_interval(valkey):
    guard = ValkeyMemoryGuard(80, interval=60)

    guard.full()
    guard.full()

    valkey.info.assert_called_once()


def test_guard_fails_open_when_valkey_unreadable(valkey):
    valkey.info.side_effect = ConnectionError("down")

    assert not ValkeyMemoryGuard(80).full()


# _on_message

def test_queued_when_memory_available(valkey, counters, workflow):
    _subscriber()._on_message(None, None, _message())

    workflow.apply_async.assert_called_once()
    assert _dropped(counters) == []


def test_dropped_when_memory_full(valkey, counters, workflow):
    valkey.info.return_value = {"used_memory": GIB, "maxmemory": GIB}

    _subscriber()._on_message(None, None, _message())

    workflow.apply_async.assert_not_called()
    assert _dropped(counters) == ["valkey_memory"]
    assert ("notifications_received_total", {"broker": "gb.example"}) in counters


@pytest.mark.parametrize("payload", [b"not json", b"\xff\xfe"])
def test_invalid_json_dropped(valkey, counters, workflow, payload):
    _subscriber()._on_message(None, None, _message(payload))

    workflow.apply_async.assert_not_called()
    assert _dropped(counters) == ["invalid_json"]


def test_large_payload_not_capped(valkey, counters, workflow):
    payload = json.dumps({"id": "m1", "properties": {"pad": "x" * 2_000_000}}).encode()

    _subscriber()._on_message(None, None, _message(payload))

    workflow.apply_async.assert_called_once()
