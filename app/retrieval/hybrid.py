"""Hybrid search: filter by allowed clients, then dense + sparse, RRF, rerank.

Postgres with pgvector runs the filter inside SQL (`client_id = ANY(...)`) before
vector and full-text scoring. SQLite, and Postgres without pgvector, runs the same
predicate in SQL and only then scores the remaining rows in process.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Session
from sqlalchemy.types import String

from app.db import pgvector_enabled
from app.retrieval.embeddings import _bm25 as bm25_scores
from app.retrieval.embeddings import bigrams, cosine, get_embedder, get_reranker, tokens
from app.security import redact_text, strip_injection_lines

RRF_K = 60
DENSE_K = 30
SPARSE_K = 30
RERANK_POOL = 20
TOP_N = 5

POSTGRES_HYBRID_SQL = """
WITH allowed AS (
  SELECT id, document_id, page_no, content, embedding, tsv
  FROM document_chunks
  WHERE firm_id = :firm_id
    AND client_id = ANY(:allowed_client_ids)
),
dense AS (
  SELECT id, document_id, page_no, content,
         row_number() OVER (ORDER BY embedding <=> CAST(:q_vec AS vector)) AS r
  FROM allowed
  ORDER BY embedding <=> CAST(:q_vec AS vector)
  LIMIT 30
),
sparse AS (
  SELECT id, document_id, page_no, content,
         row_number() OVER (
           ORDER BY ts_rank_cd(tsv, plainto_tsquery('english', :q)) DESC
         ) AS r
  FROM allowed
  WHERE tsv @@ plainto_tsquery('english', :q)
  LIMIT 30
)
SELECT COALESCE(d.id, s.id) AS chunk_id,
       COALESCE(d.document_id, s.document_id) AS document_id,
       COALESCE(d.page_no, s.page_no) AS page_no,
       COALESCE(d.content, s.content) AS content,
       COALESCE(1.0 / (60 + d.r), 0) + COALESCE(1.0 / (60 + s.r), 0) AS rrf_score
FROM dense d
FULL OUTER JOIN sparse s USING (id)
ORDER BY rrf_score DESC
LIMIT 20
"""


@dataclass
class Hit:
    chunk_id: int
    doc_id: str
    file_name: str
    page: int | None
    content: str
    snippet: str
    client_id: str
    score: float

    def citation(self) -> dict:
        return {
            "chunk_id": self.chunk_id,
            "doc_id": self.doc_id,
            "file_name": self.file_name,
            "page": self.page,
            "snippet": self.snippet,
            "client_id": self.client_id,
            "score": round(self.score, 6),
        }


def rrf_fuse(*ranked_ids: list[int], k: int = RRF_K) -> list[tuple[int, float]]:
    scores: dict[int, float] = {}
    for ids in ranked_ids:
        for rank, chunk_id in enumerate(ids, start=1):
            scores[chunk_id] = scores.get(chunk_id, 0.0) + 1.0 / (k + rank)
    return sorted(scores.items(), key=lambda item: (-item[1], item[0]))


def _snippet(content: str) -> str:
    cleaned = strip_injection_lines(content)
    cleaned = redact_text(cleaned)
    cleaned = " ".join(cleaned.split())
    return cleaned[:500]


def _rows(session: Session, firm_id: str, allowed: list[str]) -> list[dict]:
    if not allowed:
        return []
    clause = ", ".join(f":id{i}" for i in range(len(allowed)))
    params: dict = {"firm": firm_id}
    params.update({f"id{i}": value for i, value in enumerate(allowed)})
    sql = text(
        f"""
        SELECT c.id AS chunk_id, c.document_id AS doc_id, c.page_no AS page,
               c.content AS content, c.embedding_json AS embedding_json,
               c.client_id AS client_id, d.file_name AS file_name
        FROM document_chunks c
        JOIN documents d ON d.id = c.document_id
        WHERE c.firm_id = :firm
          AND c.client_id IN ({clause})
        """
    )
    found = []
    for row in session.execute(sql, params):
        found.append(
            {
                "chunk_id": int(row.chunk_id),
                "doc_id": row.doc_id,
                "page": row.page,
                "content": row.content,
                "embedding": json.loads(row.embedding_json),
                "client_id": row.client_id,
                "file_name": row.file_name,
            }
        )
    return found


def _rank_dense(query_vec: list[float], rows: list[dict]) -> list[int]:
    scored = []
    for row in rows:
        scored.append((cosine(query_vec, row["embedding"]), row["chunk_id"]))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [chunk_id for score, chunk_id in scored if score > 0][:DENSE_K]


def _rank_sparse(query: str, rows: list[dict]) -> list[int]:
    q = tokens(query)
    docs = [tokens(row["content"]) for row in rows]
    base = bm25_scores(q, docs)
    q_bi = set(bigrams(q))
    scored = []
    for row, toks, bm in zip(rows, docs, base, strict=False):
        bonus = len(q_bi & set(bigrams(toks))) if q_bi else 0
        score = bm + 1.5 * bonus
        if score > 0:
            scored.append((score, row["chunk_id"]))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [chunk_id for _, chunk_id in scored][:SPARSE_K]


def _hits_from_ids(
    ids_scores: list[tuple[int, float]],
    by_id: dict[int, dict],
    *,
    limit: int,
) -> list[Hit]:
    hits = []
    for chunk_id, score in ids_scores[:limit]:
        row = by_id[chunk_id]
        hits.append(
            Hit(
                chunk_id=chunk_id,
                doc_id=row["doc_id"],
                file_name=row["file_name"],
                page=row["page"],
                content=row["content"],
                snippet=_snippet(row["content"]),
                client_id=row["client_id"],
                score=score,
            )
        )
    return hits


def _search_python(
    session: Session,
    *,
    firm_id: str,
    allowed_client_ids: list[str],
    query: str,
    mode: str,
    limit: int,
) -> list[Hit]:
    rows = _rows(session, firm_id, allowed_client_ids)
    if not rows or not query.strip():
        return []
    by_id = {row["chunk_id"]: row for row in rows}
    embedder = get_embedder()
    query_vec = embedder.embed_query(query)
    dense_ids = _rank_dense(query_vec, rows)
    if mode == "dense":
        paired = [(chunk_id, 1.0 / (RRF_K + rank)) for rank, chunk_id in enumerate(dense_ids, start=1)]
        return _hits_from_ids(paired, by_id, limit=limit)
    sparse_ids = _rank_sparse(query, rows)
    fused = rrf_fuse(dense_ids, sparse_ids, k=RRF_K)
    if mode == "hybrid":
        return _hits_from_ids(fused, by_id, limit=limit)
    pool = fused[:RERANK_POOL]
    if not pool:
        return []
    reranker = get_reranker()
    texts = [by_id[chunk_id]["content"] for chunk_id, _ in pool]
    scores = reranker.score(query, texts)
    rescored = sorted(
        ((score, chunk_id) for (chunk_id, _), score in zip(pool, scores, strict=False)),
        key=lambda item: (-item[0], item[1]),
    )
    return _hits_from_ids([(chunk_id, score) for score, chunk_id in rescored], by_id, limit=limit)


def _search_pgvector(
    session: Session,
    *,
    firm_id: str,
    allowed_client_ids: list[str],
    query: str,
    mode: str,
    limit: int,
) -> list[Hit]:
    embedder = get_embedder()
    vector = "[" + ",".join(f"{v:.7f}" for v in embedder.embed_query(query)) + "]"
    stmt = text(POSTGRES_HYBRID_SQL).bindparams(
        bindparam("allowed_client_ids", type_=ARRAY(String))
    )
    rows = session.execute(
        stmt,
        {
            "q_vec": vector,
            "q": query,
            "firm_id": firm_id,
            "allowed_client_ids": list(allowed_client_ids),
        },
    ).mappings().all()
    if mode == "hybrid_rerank" and rows:
        reranker = get_reranker()
        texts = [row["content"] for row in rows]
        scores = reranker.score(query, texts)
        order = sorted(range(len(rows)), key=lambda i: (-scores[i], rows[i]["chunk_id"]))
        rows = [rows[i] for i in order]
        score_of = {rows[i]["chunk_id"]: scores[order[i]] for i in range(len(rows))}
    else:
        score_of = {row["chunk_id"]: float(row["rrf_score"]) for row in rows}
    names = _file_names(session, [row["document_id"] for row in rows])
    client_of = _client_of(session, [int(row["chunk_id"]) for row in rows])
    hits = []
    for row in rows[:limit]:
        chunk_id = int(row["chunk_id"])
        hits.append(
            Hit(
                chunk_id=chunk_id,
                doc_id=row["document_id"],
                file_name=names.get(row["document_id"], ""),
                page=row["page_no"],
                content=row["content"],
                snippet=_snippet(row["content"]),
                client_id=client_of.get(chunk_id, ""),
                score=float(score_of.get(chunk_id, row["rrf_score"])),
            )
        )
    return hits


def _file_names(session: Session, doc_ids: list[str]) -> dict[str, str]:
    if not doc_ids:
        return {}
    clause = ", ".join(f":d{i}" for i in range(len(doc_ids)))
    params = {f"d{i}": value for i, value in enumerate(doc_ids)}
    rows = session.execute(text(f"SELECT id, file_name FROM documents WHERE id IN ({clause})"), params)
    return {row.id: row.file_name for row in rows}


def _client_of(session: Session, chunk_ids: list[int]) -> dict[int, str]:
    if not chunk_ids:
        return {}
    clause = ", ".join(f":c{i}" for i in range(len(chunk_ids)))
    params = {f"c{i}": value for i, value in enumerate(chunk_ids)}
    rows = session.execute(
        text(f"SELECT id, client_id FROM document_chunks WHERE id IN ({clause})"),
        params,
    )
    return {int(row.id): row.client_id for row in rows}


def search_client_documents(
    session: Session,
    *,
    firm_id: str,
    allowed_client_ids: list[str],
    query: str,
    mode: str = "hybrid_rerank",
    limit: int = TOP_N,
) -> list[Hit]:
    if mode not in {"dense", "hybrid", "hybrid_rerank"}:
        raise ValueError(f"unknown retrieval mode {mode}")
    allowed = [cid for cid in allowed_client_ids if cid]
    if not allowed:
        return []
    url = str(session.get_bind().url)
    if pgvector_enabled(url) and mode != "dense":
        try:
            with session.begin_nested():
                return _search_pgvector(
                    session,
                    firm_id=firm_id,
                    allowed_client_ids=allowed,
                    query=query,
                    mode=mode,
                    limit=limit,
                )
        except Exception:
            pass
    return _search_python(
        session,
        firm_id=firm_id,
        allowed_client_ids=allowed,
        query=query,
        mode=mode,
        limit=limit,
    )
