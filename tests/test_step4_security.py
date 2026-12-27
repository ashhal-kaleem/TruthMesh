"""
test_step4_security.py — Step 4: RAG privacy, rate limiting, scrape SSRF.

All external calls are mocked; no Gemini/Serper quota is used.
"""

import os
import socket
import sys
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from langchain_core.documents import Document

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from src import api as api_module
from src.api import app
from src.database import init_db
from src.tools import retrieve as retrieve_module
from src.vector_store import _FakeVectorStore


@pytest.fixture(scope="module")
def client():
    init_db()
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def _clean_rate_limits():
    api_module._reset_rate_limits()
    yield
    api_module._reset_rate_limits()


# ── 4A: RAG user isolation + threshold ───────────────────────────────────────

def _store_with_claims():
    store = _FakeVectorStore()
    store.add_documents([
        Document(page_content="User one claim",
                 metadata={"user_id": 1, "verdict": "SUPPORT"}),
        Document(page_content="User two claim",
                 metadata={"user_id": 2, "verdict": "REFUTE"}),
        Document(page_content="Legacy claim without owner",
                 metadata={"verdict": "SUPPORT"}),
    ])
    return store


def test_rag_returns_only_own_claims(monkeypatch):
    # Threshold -1 isolates the user filter from FakeEmbeddings randomness.
    monkeypatch.setenv("RAG_MIN_SIMILARITY", "-1")
    store = _store_with_claims()
    docs = store.similarity_search("anything", k=5, user_id=1)
    assert [d.page_content for d in docs] == ["User one claim"]


def test_rag_anonymous_gets_nothing(monkeypatch):
    monkeypatch.setenv("RAG_MIN_SIMILARITY", "-1")
    store = _store_with_claims()
    assert store.similarity_search("anything", k=5, user_id=None) == []


def test_rag_threshold_filters_everything_below_it(monkeypatch):
    monkeypatch.setenv("RAG_MIN_SIMILARITY", "1.1")  # above any cosine score
    store = _store_with_claims()
    assert store.similarity_search("anything", k=5, user_id=1) == []


# ── 4B: rate limiting ────────────────────────────────────────────────────────

def _fake_agent():
    agent = MagicMock()
    agent.process_claim.return_value = {
        "label": "SUPPORT", "explanation": "ok", "evidence": {},
        "past_claims": [],
    }
    return agent


def test_anonymous_claim_rate_limit(client, monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_ANON_PER_HOUR", "2")
    with patch("src.api.get_agent", return_value=_fake_agent()):
        assert client.post("/check_claim", data={"claim": "One."}).status_code == 200
        assert client.post("/check_claim", data={"claim": "Two."}).status_code == 200
        resp = client.post("/check_claim", data={"claim": "Three."})
    assert resp.status_code == 429
    assert int(resp.headers["Retry-After"]) > 0


def test_auth_rate_limit(client, monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_AUTH_PER_15MIN", "2")
    payload = {"username": "nobody-here", "password": "Wrong123!"}
    assert client.post("/auth/login", json=payload).status_code == 401
    assert client.post("/auth/login", json=payload).status_code == 401
    assert client.post("/auth/login", json=payload).status_code == 429


# ── 4C: scrape SSRF + size cap ───────────────────────────────────────────────

def _addrinfo(ip):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))]


def test_private_ip_url_blocked(monkeypatch):
    monkeypatch.setattr(
        retrieve_module.socket, "getaddrinfo",
        lambda host, port: _addrinfo("169.254.169.254"),
    )
    with patch.object(retrieve_module.requests, "get") as mock_get:
        assert retrieve_module._fetch_public_page(
            "http://metadata.example/latest/meta-data/"
        ) is None
    mock_get.assert_not_called()


def test_non_http_scheme_blocked():
    assert retrieve_module._is_public_url("file:///etc/passwd") is False
    assert retrieve_module._is_public_url("ftp://example.com/x") is False


def _fake_response(status=200, headers=None, body=b""):
    resp = MagicMock()
    resp.status_code = status
    resp.headers = headers or {"Content-Type": "text/html"}
    resp.encoding = "utf-8"
    resp.iter_content = lambda chunk_size=65536: [body]
    resp.close = MagicMock()
    return resp


def test_redirect_to_private_ip_blocked(monkeypatch):
    def fake_getaddrinfo(host, port):
        return _addrinfo("93.184.216.34" if host == "example.com" else "127.0.0.1")

    monkeypatch.setattr(retrieve_module.socket, "getaddrinfo", fake_getaddrinfo)
    redirect = _fake_response(
        status=302, headers={"Location": "http://internal.example/admin"}
    )
    with patch.object(
        retrieve_module.requests, "get", return_value=redirect
    ) as mock_get:
        assert retrieve_module._fetch_public_page("https://example.com/") is None
    assert mock_get.call_count == 1  # second hop never fetched


def test_oversized_response_rejected(monkeypatch):
    monkeypatch.setattr(
        retrieve_module.socket, "getaddrinfo",
        lambda host, port: _addrinfo("93.184.216.34"),
    )
    big = _fake_response(body=b"x" * (retrieve_module._SCRAPE_MAX_BYTES + 1))
    with patch.object(retrieve_module.requests, "get", return_value=big):
        assert retrieve_module._fetch_public_page("https://example.com/") is None


def test_public_page_fetched(monkeypatch):
    monkeypatch.setattr(
        retrieve_module.socket, "getaddrinfo",
        lambda host, port: _addrinfo("93.184.216.34"),
    )
    ok = _fake_response(body=b"<html><p>Hello world, this is content.</p></html>")
    with patch.object(retrieve_module.requests, "get", return_value=ok):
        html = retrieve_module._fetch_public_page("https://example.com/")
    assert "Hello world" in html
