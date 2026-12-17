import os

import pytest
from cryptography.fernet import Fernet

os.environ.setdefault("VALKEY_PASSWORD", "unit_test_password")
os.environ.setdefault("FLASK_SECRET_KEY", "unit_test_secret")
os.environ.setdefault("SUBSCRIPTIONS_ENCRYPTION_KEY", Fernet.generate_key().decode())

from subscription_manager import app as app_module  # noqa: E402

BAD_FILTER = {"rules": [{"id": "r", "order": 1, "match": {"property": "p", "regex": "("}, "action": "accept"}]}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(app_module, "_persist_subscription", lambda *a: pytest.fail("must not persist"))
    return app_module.app.test_client()


def test_create_rejects_invalid_filter(client):
    response = client.post("/subscriptions", json={"topic": "cache/a/wis2/#", "filter": BAD_FILTER})

    assert response.status_code == 400
    assert "invalid 'regex'" in response.get_json()["error"]


@pytest.mark.parametrize("target", ["../x", "a/../../x", "/../x", 5])
def test_create_rejects_target_outside_data_root(client, target):
    response = client.post("/subscriptions", json={"topic": "cache/a/wis2/#", "target": target})

    assert response.status_code == 400
    assert response.get_json() == {"error": app_module.TARGET_ERROR}


@pytest.mark.parametrize("target, expected", [
    (None, None), ("./", None), ("/synop", "synop"), ("a/./b/../c", "a/c"),
])
def test_normalise_path(target, expected):
    assert app_module.normalise_path(target) == expected


def test_body_over_limit_rejected(client):
    body = b'{"topic": "' + b"x" * (1024 * 1024) + b'"}'

    response = client.post("/subscriptions", data=body, content_type="application/json")

    assert response.status_code == 413
    assert response.get_json() == {"error": "Request body larger than 1 MiB"}


def test_security_headers(client):
    response = client.post("/subscriptions", json={})

    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert response.headers["Cache-Control"] == "no-store"
    assert "default-src 'none'" in response.headers["Content-Security-Policy"]
