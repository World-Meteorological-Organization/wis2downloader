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


def test_update_rejects_invalid_filter(client, monkeypatch):
    monkeypatch.setattr(app_module, "_get_subscription",
                        lambda sub_id: {"id": sub_id, "topic": "t", "save_path": None, "filter": {}})

    response = client.put("/subscriptions/abc", json={"filter": BAD_FILTER})

    assert response.status_code == 400
    assert "invalid 'regex'" in response.get_json()["error"]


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


def test_csp_header(client):
    csp = client.get("/swagger").headers["Content-Security-Policy"]

    assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp
    assert "unsafe-eval" not in csp


def test_swagger_assets_served_locally(client):
    page = client.get("/swagger").get_data(as_text=True)

    assert "http://" not in page and "https://" not in page
    assert "<script>" not in page  # inline scripts would be blocked by the CSP
    for path in ("/static/swagger-ui/swagger-ui.css", "/static/swagger-ui/swagger-ui-bundle.js",
                 "/static/swagger-init.js"):
        assert path in page
        assert client.get(path).status_code == 200
