"""Local hashed embeddings, plus optional BGE / OpenAI / Gemini / Groq clients.

The default path is deterministic and does not download a model or call a network.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
from collections import Counter

import httpx

DIM = 768
_TOKEN = re.compile(r"[a-z0-9]+(?:\.[0-9]+)?")
_STOP = frozenset(
    "a an the of to for and or in on at by with from is was were be as that this it its "
    "their his her not no do does did you your we our they them about into over".split()
)


def tokens(text: str) -> list[str]:
    return [t for t in _TOKEN.findall((text or "").lower()) if t not in _STOP and len(t) > 1]


def bigrams(toks: list[str]) -> list[tuple[str, str]]:
    return list(zip(toks, toks[1:], strict=False))


def _hash_embed(text: str) -> list[float]:
    vec = [0.0] * DIM
    counts = Counter(tokens(text))
    if not counts:
        return vec
    for tok, n in counts.items():
        digest = hashlib.sha256(tok.encode()).digest()
        idx = int.from_bytes(digest[:4], "little") % DIM
        sign = 1.0 if digest[4] & 1 else -1.0
        vec[idx] += sign * (1.0 + math.log(n))
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=False))


class LocalHashEmbedder:
    name = "local-hash-768"
    dim = DIM

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [_hash_embed(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return _hash_embed(text)


class BgeEmbedder:
    """Lazy loader for BAAI/bge-base-en-v1.5. Import happens on first embed."""

    name = "bge-base-en-v1.5"
    dim = DIM

    def __init__(self, model_name: str | None = None) -> None:
        self.model_name = model_name or os.environ.get("FIRMOPS_EMBEDDING_MODEL") or self.name
        self._model = None

    def _load(self):
        if self._model is None:
            from sentence_transformers import SentenceTransformer

            self._model = SentenceTransformer(self.model_name)
        return self._model

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        model = self._load()
        vecs = model.encode(texts, normalize_embeddings=True)
        return [list(map(float, row)) for row in vecs]

    def embed_query(self, text: str) -> list[float]:
        prompt = "Represent this sentence for searching relevant passages: " + text
        return self.embed_documents([prompt])[0]


class OpenAICompatibleEmbedder:
    name = "openai-compatible"
    dim = DIM

    def __init__(self, *, base_url: str, api_key: str, model: str, provider: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.name = model
        self.provider = provider

    def _embed(self, texts: list[str]) -> list[list[float]]:
        if not self.api_key:
            raise RuntimeError(f"{self.provider} embeddings need an API key")
        response = httpx.post(
            f"{self.base_url}/embeddings",
            headers={"Authorization": f"Bearer {self.api_key}"},
            json={"model": self.model, "input": texts, "dimensions": DIM},
            timeout=30.0,
        )
        response.raise_for_status()
        data = response.json()["data"]
        ordered = sorted(data, key=lambda row: row.get("index", 0))
        return [list(map(float, row["embedding"])) for row in ordered]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return self._embed(texts)

    def embed_query(self, text: str) -> list[float]:
        return self._embed([text])[0]


class GeminiEmbedder:
    name = "text-embedding-004"
    dim = DIM

    def __init__(self, model: str | None = None) -> None:
        self.model = model or os.environ.get("FIRMOPS_EMBEDDING_MODEL") or self.name
        self.api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or ""

    def _embed(self, text: str) -> list[float]:
        if not self.api_key:
            raise RuntimeError("Gemini embeddings need GEMINI_API_KEY or GOOGLE_API_KEY")
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.model}:embedContent?key={self.api_key}"
        )
        response = httpx.post(
            url,
            json={
                "content": {"parts": [{"text": text}]},
                "outputDimensionality": DIM,
            },
            timeout=30.0,
        )
        response.raise_for_status()
        return [float(v) for v in response.json()["embedding"]["values"]]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._embed(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._embed(text)


def selected_embedding_provider() -> str:
    from app.config import load_local_env

    load_local_env()
    raw = os.environ.get("EMBEDDING_PROVIDER") or os.environ.get("FIRMOPS_EMBEDDING_PROVIDER") or "local_hash"
    raw = raw.strip().lower() or "local_hash"
    return {
        "local_hash": "local",
        "local": "local",
        "sentence_transformers": "bge",
        "bge": "bge",
        "openai": "openai",
        "groq": "groq",
        "gemini": "gemini",
    }.get(raw, raw)


def get_embedder():
    provider = selected_embedding_provider()
    model = os.environ.get("FIRMOPS_EMBEDDING_MODEL", "") or os.environ.get("EMBEDDING_MODEL", "")
    if provider == "local":
        return LocalHashEmbedder()
    if provider == "bge":
        try:
            import sentence_transformers  # noqa: F401
        except Exception:
            return LocalHashEmbedder()
        return BgeEmbedder(model or None)
    if provider == "openai":
        return OpenAICompatibleEmbedder(
            base_url=os.environ.get("FIRMOPS_EMBEDDING_BASE_URL", "https://api.openai.com/v1"),
            api_key=os.environ.get("OPENAI_API_KEY", ""),
            model=model or "text-embedding-3-small",
            provider="openai",
        )
    if provider == "groq":
        return OpenAICompatibleEmbedder(
            base_url=os.environ.get("FIRMOPS_EMBEDDING_BASE_URL", "https://api.groq.com/openai/v1"),
            api_key=os.environ.get("GROQ_API_KEY", ""),
            model=model or "text-embedding-3-small",
            provider="groq",
        )
    if provider == "gemini":
        return GeminiEmbedder(model or None)
    raise RuntimeError(f"Unknown FIRMOPS_EMBEDDING_PROVIDER={provider}")


class LocalReranker:
    """Lexical cross-check: BM25 plus phrase and window bonuses. No model download."""

    name = "local-bm25-window"

    def score(self, query: str, texts: list[str]) -> list[float]:
        q = tokens(query)
        docs = [tokens(t) for t in texts]
        base = _bm25(q, docs)
        q_bi = set(bigrams(q))
        scores = []
        for text, toks, bm in zip(texts, docs, base, strict=False):
            bi = len(q_bi & set(bigrams(toks))) if q_bi else 0
            window = 1.0 if _window(q, toks) else 0.0
            exact = 2.0 if q and " ".join(q) in " ".join(toks) else 0.0
            scores.append(bm + 3.0 * bi + 2.0 * window + exact)
        return scores


def _bm25(query: list[str], docs: list[list[str]], k1: float = 1.2, b: float = 0.75) -> list[float]:
    if not docs:
        return []
    if not query:
        return [0.0] * len(docs)
    n = len(docs)
    df: Counter[str] = Counter()
    for toks in docs:
        df.update(set(toks))
    avgdl = sum(len(t) for t in docs) / n or 1.0
    scores = []
    for toks in docs:
        tf = Counter(toks)
        dl = len(toks) or 1
        score = 0.0
        for term in query:
            freq = tf.get(term, 0)
            if not freq:
                continue
            idf = math.log(1 + (n - df[term] + 0.5) / (df[term] + 0.5))
            score += idf * (freq * (k1 + 1)) / (freq + k1 * (1 - b + b * dl / avgdl))
        scores.append(score)
    return scores


def _window(query: list[str], doc: list[str]) -> bool:
    if not query:
        return False
    need = set(query)
    width = len(query) + 6
    if len(doc) <= width:
        return need <= set(doc)
    for start in range(0, len(doc) - width + 1):
        if need <= set(doc[start : start + width]):
            return True
    return False


class BgeReranker:
    name = "bge-reranker-base"

    def __init__(self, model_name: str | None = None) -> None:
        self.model_name = model_name or "BAAI/bge-reranker-base"
        self._model = None

    def _load(self):
        if self._model is None:
            from sentence_transformers import CrossEncoder

            self._model = CrossEncoder(self.model_name)
        return self._model

    def score(self, query: str, texts: list[str]) -> list[float]:
        model = self._load()
        pairs = [(query, text) for text in texts]
        return [float(s) for s in model.predict(pairs)]


def get_reranker():
    from app.config import load_local_env

    load_local_env()
    raw = os.environ.get("RERANK_PROVIDER") or os.environ.get("FIRMOPS_RERANK_PROVIDER") or "local"
    provider = raw.strip().lower() or "local"
    if provider in {"sentence_transformers", "bge"}:
        try:
            import sentence_transformers  # noqa: F401
        except Exception:
            return LocalReranker()
        return BgeReranker(os.environ.get("FIRMOPS_RERANK_MODEL") or None)
    if provider == "local":
        return LocalReranker()
    raise RuntimeError(f"Unknown rerank provider={provider}")
