import os
from unittest.mock import MagicMock

import pytest

os.environ.setdefault("VALKEY_PASSWORD", "unit_test_password")

from subscriber import subscriber as subscriber_module  # noqa: E402


@pytest.fixture
def client(monkeypatch):
    client = MagicMock()
    monkeypatch.setattr(subscriber_module.mqtt, "Client", lambda **kwargs: client)
    return client


@pytest.mark.parametrize("port", [8883, 1883])
def test_tls_on_by_default_for_any_port(client, port):
    subscriber_module.Subscriber(host="broker", port=port)
    client.tls_set.assert_called_once()


def test_tls_can_be_disabled(client):
    subscriber_module.Subscriber(host="broker", port=1883, tls=False)
    client.tls_set.assert_not_called()
