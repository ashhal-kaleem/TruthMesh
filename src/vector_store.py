"""
vector_store.py — Pluggable vector store factory for TruthMesh RAG layer.

Controlled by VECTOR_BACKEND env var:
  "fake"     → InMemoryVectorStore + FakeEmbeddings  (default; dev / test)
  "pgvector" → PostgreSQL pgvector + Google gemini-embedding-2 API (production)

Production design principles:
  - No local model files — embeddings are generated via the Google Gemini API
    (model: gemini-embedding-2, 768 dimensions, free quota available)
  - No local vector-file storage — vectors are stored in a PostgreSQL table
    with the pgvector extension enabled (Supabase free tier recommended)
  - The same DATABASE_URL used for auth/history also stores RAG vectors

Both backends expose an identical interface:
  .add_documents(documents: List[Document]) -> None
  .similarity_search(query, k, user_id)    -> List[Document]

RAG privacy (Step 4A): documents carry metadata["user_id"] and search only
ever returns the requesting user's own past claims, above a cosine
similarity threshold (RAG_MIN_SIMILARITY, default 0.75). Anonymous
requests (user_id=None) get no past context, and legacy rows without a
user_id are excluded from search (not deleted).

Production requirements (no extra pip packages beyond psycopg2-binary):
  - DATABASE_URL → PostgreSQL instance with pgvector extension enabled
  - GOOGLE_API_KEY → for Google gemini-embedding-2

Test requirements (VECTOR_BACKEND=fake — default):
  - No external services required
"""

import logging
import os
from typing import List, Optional, Protocol, runtime_checkable

from langchain_core.documents import Document

# NOTE: resolved at call time inside create_vector_store(), not at import time.

log = logging.getLogger(__name__)


def _min_similarity() -> float:
    """Cosine-similarity floor for past-claim context (env-tunable)."""
    try:
        return float(os.getenv("RAG_MIN_SIMILARITY", "0.75"))
    except ValueError:
        return 0.75


# ── Interface ─────────────────────────────────────────────────────────────────

@runtime_checkable
class VectorStore(Protocol):
    def add_documents(self, documents: List[Document]) -> None: ...
    def similarity_search(
        self, query: str, k: int = 2, user_id: Optional[int] = None
    ) -> List[Document]: ...


# ── Fake backend (dev / test) ─────────────────────────────────────────────────

class _FakeVectorStore:
    """
    Wraps LangChain InMemoryVectorStore with FakeEmbeddings.
    Zero external dependencies — safe for CI and local dev.
    Set VECTOR_BACKEND=fake (or leave unset) to use this backend.
    """

    def __init__(self) -> None:
        from langchain_core.vectorstores import InMemoryVectorStore
        from langchain_community.embeddings import FakeEmbeddings

        self._store = InMemoryVectorStore(embedding=FakeEmbeddings(size=768))

    def add_documents(self, documents: List[Document]) -> None:
        self._store.add_documents(documents)

    def similarity_search(
        self, query: str, k: int = 2, user_id: Optional[int] = None
    ) -> List[Document]:
        if user_id is None:
            return []
        threshold = _min_similarity()
        # Over-fetch, then apply the same user + threshold rules as pgvector.
        # FakeEmbeddings are random, so dev past context will normally be
        # empty — that is the honest behaviour, not a bug.
        scored = self._store.similarity_search_with_score(
            query, k=max(k * 10, 20)
        )
        return [
            doc for doc, score in scored
            if doc.metadata.get("user_id") == user_id and score >= threshold
        ][:k]


# ── pgvector backend (production) ─────────────────────────────────────────────

class _PgVectorStore:
    """
    Cloud-native vector store backed by PostgreSQL + pgvector extension.

    Storage:    rag_documents table in the same PostgreSQL instance used for
                auth / claim history (DATABASE_URL). Supabase free tier has
                pgvector pre-installed. No local file or index storage.

    Embeddings: Google gemini-embedding-2 API via google-genai.
                768 dimensions. Free quota; separate from chat LLM quota.

    Deduplication: content-level — exact duplicate claims are not re-embedded.

    Connection: uses psycopg (v3) instead of psycopg2.  psycopg2 2.9+ fails
                against the Supabase transaction pooler (PgBouncer, port 6543)
                with "server didn't return client encoding" because PgBouncer
                does not echo that parameter in the startup handshake.  psycopg
                v3 handles this correctly without any workarounds.

    Set VECTOR_BACKEND=pgvector to activate this backend.
    """

    # DDL run once at startup
    _INIT_SQL = """
        CREATE EXTENSION IF NOT EXISTS vector;

        CREATE TABLE IF NOT EXISTS rag_documents (
            id        SERIAL PRIMARY KEY,
            content   TEXT        NOT NULL,
            embedding vector(768) NOT NULL,
            metadata  JSONB       NOT NULL DEFAULT '{}'
        );
    """

    def __init__(self) -> None:
        db_url = os.getenv("DATABASE_URL", "")
        if not db_url or "sqlite" in db_url:
            raise RuntimeError(
                "VECTOR_BACKEND=pgvector requires a PostgreSQL DATABASE_URL. "
                "Supabase free tier (https://supabase.com) is recommended."
            )
        # Supabase direct connections (port 5432) resolve to IPv6 on Render,
        # which fails with "Network is unreachable".  The transaction pooler
        # (port 6543) uses IPv4 and is the correct endpoint for serverless /
        # PaaS environments.  Swap silently if still on the direct port.
        if "supabase.co" in db_url and ":5432" in db_url:
            db_url = db_url.replace(":5432", ":6543")
            log.info(
                "[vector_store] Supabase direct port 5432 -> pooler port 6543 "
                "(IPv4-safe for Render)"
            )
        self._db_url = db_url
        self._init_table()
        log.info("[vector_store] pgvector backend ready (Google gemini-embedding-2)")

    # ── Internal helpers ───────────────────────────────────────────────────────

    def _connect(self):
        """Open and return a new psycopg connection (psycopg v3).

        psycopg2 2.9+ fails against the Supabase transaction pooler (PgBouncer,
        port 6543) with "server didn't return client encoding" because PgBouncer
        does not echo that startup parameter.  psycopg v3 handles the pooler
        handshake correctly and is a drop-in replacement for this usage.
        """
        import psycopg
        return psycopg.connect(self._db_url)

    def _embed(self, text: str) -> List[float]:
        """
        Embed *text* using Google gemini-embedding-2.
        Returns a list of 768 floats. No local model download.
        """
        from google import genai
        from google.genai import types

        api_key = os.getenv("GOOGLE_API_KEY")
        if not api_key:
            raise RuntimeError(
                "GOOGLE_API_KEY is required for VECTOR_BACKEND=pgvector embeddings"
            )
        client = genai.Client(api_key=api_key)
        result = client.models.embed_content(
            model="gemini-embedding-2",
            contents=text,
            config=types.EmbedContentConfig(output_dimensionality=768)
        )
        return result.embeddings[0].values   # list[float], len == 768

    @staticmethod
    def _vec_literal(embedding: List[float]) -> str:
        """Serialise a float list to the pgvector literal format '[0.1,0.2,...]'."""
        return "[" + ",".join(f"{v:.9f}" for v in embedding) + "]"

    def _init_table(self) -> None:
        """Create the pgvector extension and rag_documents table if absent."""
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute(self._INIT_SQL)
            conn.commit()
        finally:
            conn.close()

    # ── Public API ─────────────────────────────────────────────────────────────

    def add_documents(self, documents: List[Document]) -> None:
        """
        Embed each document and store it in rag_documents.
        Exact duplicate content (by text equality) is skipped.
        Makes one Google embedding API call per unique document.
        """
        import json as _json

        conn = self._connect()
        try:
            with conn.cursor() as cur:
                for doc in documents:
                    embedding = self._embed(doc.page_content)
                    vec_lit = self._vec_literal(embedding)
                    # psycopg v3 does not ship a Json wrapper; pass serialised
                    # JSON string with an explicit cast so the type is unambiguous.
                    meta = _json.dumps(doc.metadata or {})
                    # Skip if this user already stored identical content.
                    # (The same claim from another user is a separate row.)
                    owner = str((doc.metadata or {}).get("user_id", ""))
                    cur.execute(
                        """
                        INSERT INTO rag_documents (content, embedding, metadata)
                        SELECT %s, %s::vector, %s::jsonb
                        WHERE NOT EXISTS (
                            SELECT 1 FROM rag_documents
                            WHERE content = %s
                              AND metadata->>'user_id' = %s
                        )
                        """,
                        (doc.page_content, vec_lit, meta,
                         doc.page_content, owner),
                    )
            conn.commit()
        finally:
            conn.close()

    def similarity_search(
        self, query: str, k: int = 2, user_id: Optional[int] = None
    ) -> List[Document]:
        """
        Embed *query* and return the requesting user's own past claims
        whose cosine similarity clears RAG_MIN_SIMILARITY, most similar
        first. Anonymous requests get nothing (and spend no embedding
        quota). Legacy rows without metadata user_id never match.
        Makes one Google embedding API call.
        """
        if user_id is None:
            return []
        embedding = self._embed(query)
        vec_lit = self._vec_literal(embedding)

        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT content, metadata
                    FROM   rag_documents
                    WHERE  metadata->>'user_id' = %s
                      AND  1 - (embedding <=> %s::vector) >= %s
                    ORDER  BY embedding <=> %s::vector
                    LIMIT  %s
                    """,
                    (str(user_id), vec_lit, _min_similarity(), vec_lit, k),
                )
                rows = cur.fetchall()
        finally:
            conn.close()

        return [
            Document(page_content=row[0], metadata=row[1] or {})
            for row in rows
        ]


# ── Factory ───────────────────────────────────────────────────────────────────

def create_vector_store() -> VectorStore:
    """
    Return a configured vector store based on VECTOR_BACKEND env var.

    "fake"     → _FakeVectorStore  (InMemoryVectorStore + FakeEmbeddings)
    "pgvector" → _PgVectorStore    (PostgreSQL + pgvector + Google Embeddings API)

    Usage:
        store = create_vector_store()
        store.add_documents([Document(page_content="...", metadata={...})])
        docs = store.similarity_search("my query", k=3)
    """
    vector_backend: str = os.getenv("VECTOR_BACKEND", "fake")

    if vector_backend == "pgvector":
        log.info("[vector_store] Backend → pgvector (Google gemini-embedding-2)")
        return _PgVectorStore()

    log.info("[vector_store] Backend → InMemoryVectorStore + FakeEmbeddings")
    return _FakeVectorStore()
