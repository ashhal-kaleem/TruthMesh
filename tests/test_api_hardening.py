"""
test_api_hardening.py — regression tests for the Step 1 API fixes.

Covers: health check without a configured agent, empty/oversized claim,
invalid/oversized image, provider quota error mapped to 503 (not 500),
invalid email rejected, and production refusing the insecure JWT default.
All external calls are mocked; no Gemini/Serper quota is used.
"""

import os
import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from src.api import app
from src.database import init_db


@pytest.fixture(scope="module")
def client():
    init_db()
    with TestClient(app) as c:
        yield c


def test_health_check_ok(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


def test_empty_claim_rejected(client):
    resp = client.post("/check_claim", data={"claim": "   "})
    assert resp.status_code == 422


def test_oversized_claim_rejected(client):
    resp = client.post("/check_claim", data={"claim": "x" * 5001})
    assert resp.status_code == 413


def test_invalid_image_rejected(client):
    resp = client.post(
        "/check_claim",
        data={"claim": "A claim."},
        files={"image": ("x.png", b"not an image", "image/png")},
    )
    assert resp.status_code == 415


def test_oversized_image_rejected(client):
    resp = client.post(
        "/check_claim",
        data={"claim": "A claim."},
        files={"image": ("x.png", b"\x89PNG" + b"0" * (5 * 1024 * 1024), "image/png")},
    )
    assert resp.status_code == 413


def test_provider_quota_error_is_503_not_500(client):
    fake_agent = MagicMock()
    fake_agent.process_claim.side_effect = Exception("429 quota exceeded")
    with patch("src.api.get_agent", return_value=fake_agent):
        resp = client.post("/check_claim", data={"claim": "A claim."})
    assert resp.status_code == 503
    assert "quota" in resp.json()["detail"]


def test_invalid_email_rejected(client):
    resp = client.post(
        "/auth/register",
        json={"username": "someuser", "email": "not-an-email", "password": "Pass1234!"},
    )
    assert resp.status_code == 422


def test_production_refuses_insecure_jwt_default():
    env = dict(os.environ)
    env["ENVIRONMENT"] = "production"
    env.pop("JWT_SECRET_KEY", None)
    proc = subprocess.run(
        [sys.executable, "-c", "import src.auth"],
        cwd=os.path.dirname(os.path.dirname(__file__)),
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0
    assert "JWT_SECRET_KEY" in proc.stderr
