"""
ChromaDB Vector Store Manager with:
- Custom RouterHuggingFaceEmbeddingFunction (uses live router.huggingface.co endpoint,
  batching, retries on 429/502/503, response validation)
- Hybrid Dense + Pure-Python BM25 reranking
- Cosine distance cutoff to reject irrelevant chunks
- Document diversity sampling & round-robin selection
- Cold-start auto-hydration from Node/MongoDB MaterialKnowledge
"""

from collections import Counter
import logging
import math
import os
import re
import time
import zlib
from typing import Any, Dict, List, Optional

import chromadb
from chromadb.api.types import Documents, EmbeddingFunction, Embeddings, Space
from chromadb.config import Settings
import httpx

from config import (
    CHROMA_PERSIST_DIR,
    EMBEDDING_BATCH_SIZE,
    EMBEDDING_MODEL,
    HF_API_KEY,
    INTERNAL_API_KEY,
    NODE_BACKEND_URL,
    RAG_DISTANCE_THRESHOLD,
)

logger = logging.getLogger(__name__)

_HF_ROUTER_BASE = "https://router.huggingface.co/hf-inference/models"
_RETRYABLE_STATUS = {429, 502, 503, 504}
LEXICAL_HASH_MODEL = "lexical-hash-384"
LEXICAL_HASH_DIM = 384
_STOPWORDS = frozenset({
    "the", "is", "are", "was", "were", "be", "been", "being", "a", "an", "and",
    "or", "of", "to", "in", "on", "for", "with", "as", "by", "at", "from",
    "that", "this", "it", "its", "which", "what", "when", "where", "who",
    "how", "why", "can", "could", "should", "would", "do", "does", "did",
    "have", "has", "had", "not", "but", "if", "into", "about", "than",
})


def _normalize_hf_model_name(model_name: str) -> str:
    clean = (model_name or "all-MiniLM-L6-v2").strip()
    if "/" not in clean:
        return f"sentence-transformers/{clean}"
    return clean


def _mean_pool_if_nested(item: Any) -> list[float]:
    """Handle both sentence-level 1D vectors [f1, ...] and token-level 2D matrices [[f1, ...], ...]."""
    if isinstance(item, list) and item and isinstance(item[0], list):
        dims = len(item[0])
        if dims == 0:
            return []
        count = len(item)
        return [sum(tok[d] for tok in item) / count for d in range(dims)]
    if isinstance(item, list):
        return [float(x) for x in item]
    raise ValueError(f"Unexpected embedding element type: {type(item).__name__}")


def _tokenize_lexical(text: str) -> list[str]:
    """
    Tokenize text for BM25 while preserving technical identifiers (e.g. tf.keras, rmse, cnn).
    Emits both compound dotted/hyphenated tokens and split components.
    """
    if not text:
        return []
    lowered = text.lower()
    raw_matches = re.findall(r"[a-z0-9_]+(?:[.\-][a-z0-9_]+)*", lowered)
    tokens: list[str] = []
    for tok in raw_matches:
        if len(tok) > 1 and tok not in _STOPWORDS:
            tokens.append(tok)
        if "." in tok or "-" in tok:
            for sub in re.split(r"[.\-]+", tok):
                if len(sub) > 1 and sub not in _STOPWORDS:
                    tokens.append(sub)
    return tokens


def compute_bm25_scores(
    query: str,
    documents: list[str],
    k1: float = 1.5,
    b: float = 0.75,
) -> list[float]:
    """
    Compute normalized BM25 scores in [0.0, 1.0] across candidate documents.
    Pure Python; fast for candidate pools (~20-60 items) with zero extra dependencies.
    """
    n_docs = len(documents)
    if n_docs == 0 or not query or not query.strip():
        return [0.0] * n_docs

    q_terms = list(dict.fromkeys(_tokenize_lexical(query)))
    if not q_terms:
        return [0.0] * n_docs

    doc_tokens_list = [_tokenize_lexical(doc) for doc in documents]
    doc_tfs = [Counter(toks) for toks in doc_tokens_list]
    doc_lens = [len(toks) for toks in doc_tokens_list]
    avg_len = sum(doc_lens) / n_docs if n_docs > 0 else 1.0
    if avg_len <= 0:
        avg_len = 1.0

    # Document frequency per query term within candidate set
    raw_scores: list[float] = []
    for i in range(n_docs):
        score = 0.0
        dl = doc_lens[i]
        tf_map = doc_tfs[i]
        for term in q_terms:
            tf = tf_map.get(term, 0)
            if tf == 0:
                continue
            df = sum(1 for m in doc_tfs if m.get(term, 0) > 0)
            idf = math.log(((n_docs - df + 0.5) / (df + 0.5)) + 1.0)
            denom = tf + k1 * (1.0 - b + b * (dl / avg_len))
            score += idf * ((tf * (k1 + 1.0)) / denom)
        raw_scores.append(score)

    max_score = max(raw_scores) if raw_scores else 0.0
    if max_score <= 0.0:
        return [0.0] * n_docs
    return [s / max_score for s in raw_scores]


def compute_lexical_hash_embedding(text: str, dim: int = LEXICAL_HASH_DIM) -> list[float]:
    """
    Deterministic pure-Python 384-dim signed feature-hash embedding for offline/402 fallback.
    Requires zero ML runtime overhead and stays dimension-compatible with all-MiniLM-L6-v2.
    """
    if dim <= 0:
        raise ValueError("dim must be positive")
    tokens = _tokenize_lexical(text or "")
    if not tokens:
        val = 1.0 / math.sqrt(dim)
        return [val] * dim

    features: list[str] = list(tokens)
    for i in range(len(tokens) - 1):
        features.append(f"{tokens[i]}_{tokens[i + 1]}")
    for tok in set(tokens):
        if len(tok) >= 4:
            for j in range(len(tok) - 2):
                features.append(f"#{tok[j:j + 3]}")

    counts = Counter(features)
    vec = [0.0] * dim
    for feat, count in counts.items():
        h = zlib.crc32(feat.encode("utf-8"))
        idx = h % dim
        sign = 1.0 if ((h >> 16) & 1) == 0 else -1.0
        vec[idx] += sign * (1.0 + math.log(count))

    norm = math.sqrt(sum(v * v for v in vec))
    if norm <= 0.0:
        val = 1.0 / math.sqrt(dim)
        return [val] * dim
    return [round(v / norm, 6) for v in vec]


class RouterHuggingFaceEmbeddingFunction(EmbeddingFunction[Documents]):
    """
    HuggingFace Router inference embedding client using:
      https://router.huggingface.co/hf-inference/models/{model}/pipeline/feature-extraction
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        model_name: str = "sentence-transformers/all-MiniLM-L6-v2",
        api_key_env_var: str = "HF_API_KEY",
        batch_size: int = EMBEDDING_BATCH_SIZE,
        timeout: float = 30.0,
    ):
        self.api_key_env_var = api_key_env_var
        self._explicit_api_key = api_key
        self.model_name = _normalize_hf_model_name(model_name)
        self.batch_size = max(1, batch_size)
        self.timeout = timeout
        self._api_url = f"{_HF_ROUTER_BASE}/{self.model_name}/pipeline/feature-extraction"
        self._cooldown_until: float = 0.0
        self._cooldown_reason: str = ""

    def _resolve_api_key(self) -> str:
        return (
            self._explicit_api_key
            or os.getenv(self.api_key_env_var)
            or os.getenv("HF_API_KEY")
            or HF_API_KEY
            or ""
        )

    def _post_batch(self, client: httpx.Client, batch: list[str], headers: dict[str, str]) -> list[list[float]]:
        max_attempts = 3
        last_error: Optional[Exception] = None

        for attempt in range(max_attempts):
            try:
                resp = client.post(
                    self._api_url,
                    headers=headers,
                    json={"inputs": batch, "options": {"wait_for_model": True}},
                )

                if resp.status_code in _RETRYABLE_STATUS and attempt < max_attempts - 1:
                    retry_after = resp.headers.get("Retry-After")
                    wait_sec = float(retry_after) if retry_after and retry_after.replace(".", "", 1).isdigit() else (1.5 * (2 ** attempt))
                    logger.warning(f"[HF Embed] HTTP {resp.status_code}; retrying in {wait_sec:.1f}s")
                    time.sleep(min(wait_sec, 12.0))
                    continue

                if resp.status_code >= 400:
                    if resp.status_code in (401, 402, 403):
                        self._cooldown_until = time.monotonic() + 300.0
                        self._cooldown_reason = f"HTTP {resp.status_code}: {resp.text[:160]}"
                    raise RuntimeError(f"HF Router API HTTP {resp.status_code}: {resp.text[:300]}")

                data = resp.json()
                if isinstance(data, dict):
                    raise RuntimeError(f"HF Router API error response: {data.get('error', data)}")
                if not isinstance(data, list) or len(data) == 0:
                    raise RuntimeError(f"Unexpected HF Router payload shape: {type(data).__name__}")

                # Single string input occasionally returns 1D vector [f1, ...]
                if len(batch) == 1 and isinstance(data[0], (int, float)):
                    return [[float(x) for x in data]]

                if len(data) != len(batch):
                    raise RuntimeError(f"Embedding count mismatch: sent {len(batch)}, got {len(data)}")

                return [_mean_pool_if_nested(item) for item in data]

            except (httpx.TimeoutException, httpx.TransportError) as err:
                last_error = err
                if attempt < max_attempts - 1:
                    wait_sec = 1.5 * (2 ** attempt)
                    logger.warning(f"[HF Embed] Network error ({err}); retrying in {wait_sec:.1f}s")
                    time.sleep(wait_sec)
                    continue
                raise RuntimeError(f"HF Router request failed after {max_attempts} attempts: {err}") from err

        raise RuntimeError(f"HF Router request failed: {last_error}")

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        """Embed a list of strings in bounded batches and return float lists."""
        if not texts:
            return []

        if time.monotonic() < getattr(self, "_cooldown_until", 0.0):
            raise RuntimeError(f"HF embedding endpoint in cooldown: {getattr(self, '_cooldown_reason', 'quota/auth error')}")

        api_key = self._resolve_api_key()
        if not api_key:
            raise RuntimeError("HF_API_KEY is not configured; cannot compute embeddings.")

        sanitized = [(t.strip() if t and t.strip() else " ")[:1200] for t in texts]
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        vectors: list[list[float]] = []
        with httpx.Client(timeout=self.timeout) as client:
            for start in range(0, len(sanitized), self.batch_size):
                batch = sanitized[start : start + self.batch_size]
                vectors.extend(self._post_batch(client, batch, headers))

        return vectors

    def __call__(self, input: Documents) -> Embeddings:
        import numpy as np

        vectors = self.embed_batch(list(input))
        return [np.array(vec, dtype=np.float32) for vec in vectors]

    @staticmethod
    def name() -> str:
        return "router-huggingface"

    def default_space(self) -> Space:
        return "cosine"

    def supported_spaces(self) -> List[Space]:
        return ["cosine", "l2", "ip"]

    @staticmethod
    def build_from_config(config: Dict[str, Any]) -> "EmbeddingFunction[Documents]":
        return RouterHuggingFaceEmbeddingFunction(
            api_key_env_var=config.get("api_key_env_var", "HF_API_KEY"),
            model_name=config.get("model_name", "sentence-transformers/all-MiniLM-L6-v2"),
            batch_size=int(config.get("batch_size", EMBEDDING_BATCH_SIZE)),
        )

    def get_config(self) -> Dict[str, Any]:
        return {
            "api_key_env_var": self.api_key_env_var,
            "model_name": self.model_name,
            "batch_size": self.batch_size,
        }

    def validate_config_update(self, old_config: Dict[str, Any], new_config: Dict[str, Any]) -> None:
        if "model_name" in new_config and new_config["model_name"] != old_config.get("model_name"):
            raise ValueError("Embedding model_name cannot be changed after initialization.")

    @staticmethod
    def validate_config(config: Dict[str, Any]) -> None:
        if not isinstance(config, dict):
            raise ValueError("Embedding config must be a dict.")


def _build_where_clause(doc_ids: Optional[list[str]]) -> Optional[dict]:
    if not doc_ids:
        return None
    cleaned = [str(d) for d in doc_ids if d]
    if not cleaned:
        return None
    if len(cleaned) == 1:
        return {"doc_id": cleaned[0]}
    return {"doc_id": {"$in": cleaned}}


class VectorStoreManager:
    def __init__(self):
        os.makedirs(CHROMA_PERSIST_DIR, exist_ok=True)

        self.client = chromadb.PersistentClient(
            path=CHROMA_PERSIST_DIR,
            settings=Settings(anonymized_telemetry=False),
        )
        self.embedding_fn = RouterHuggingFaceEmbeddingFunction(
            api_key=HF_API_KEY,
            model_name=EMBEDDING_MODEL,
            api_key_env_var="HF_API_KEY",
            batch_size=EMBEDDING_BATCH_SIZE,
        )

    def get_or_create_collection(self, classroom_id: str):
        """Each classroom gets its own isolated ChromaDB collection."""
        collection_name = f"classroom_{classroom_id}"
        return self.client.get_or_create_collection(
            name=collection_name,
            embedding_function=self.embedding_fn,
            metadata={"hnsw:space": "cosine"},
        )

    def add_document(
        self,
        classroom_id: str,
        doc_id: str,
        chunks: list[str],
        metadatas: list[dict],
        embeddings: Optional[list[list[float]]] = None,
    ):
        """Adds chunks (and optional precomputed embeddings) to a classroom's collection."""
        if not chunks:
            return

        collection = self.get_or_create_collection(classroom_id)
        ids = [f"{doc_id}_chunk_{i}" for i in range(len(chunks))]

        add_kwargs: dict[str, Any] = {
            "documents": chunks,
            "ids": ids,
            "metadatas": metadatas,
        }
        if embeddings is not None and len(embeddings) == len(chunks):
            add_kwargs["embeddings"] = embeddings

        collection.add(**add_kwargs)
        logger.info(f"[Chroma] Added {len(chunks)} chunks to 'classroom_{classroom_id}' for doc {doc_id}")

    def delete_document(self, classroom_id: str, doc_id: str):
        """Removes a specific document's chunks from a collection."""
        collection = self.get_or_create_collection(classroom_id)
        results = collection.get(where={"doc_id": doc_id}, include=[])
        if results and results.get("ids"):
            collection.delete(ids=results["ids"])
            logger.info(f"[Chroma] Deleted {len(results['ids'])} chunks for doc {doc_id}")

    def delete_collection(self, classroom_id: str):
        """Deletes an entire classroom's collection."""
        collection_name = f"classroom_{classroom_id}"
        try:
            self.client.delete_collection(name=collection_name)
            logger.info(f"[Chroma] Deleted collection {collection_name}")
        except Exception as err:
            msg = str(err).lower()
            if isinstance(err, ValueError) or type(err).__name__ == "NotFoundError" or "does not exist" in msg:
                logger.info(f"[Chroma] Collection {collection_name} does not exist; nothing to delete")
                return
            raise

    def get_collection_stats(self, classroom_id: str) -> dict:
        """Return chunk count and distinct doc_ids currently present in ChromaDB."""
        collection = self.get_or_create_collection(classroom_id)
        total = collection.count()
        if total == 0:
            return {"classroom_id": classroom_id, "total_chunks": 0, "doc_ids": []}
        data = collection.get(include=["metadatas"])
        doc_ids = list(dict.fromkeys(
            str(m.get("doc_id")) for m in (data.get("metadatas") or []) if m and m.get("doc_id")
        ))
        return {"classroom_id": classroom_id, "total_chunks": total, "doc_ids": doc_ids}

    def hydrate_from_precomputed(self, classroom_id: str, documents: list[dict]) -> int:
        """
        Restore precomputed chunks & vectors into ChromaDB without re-downloading files.
        Each item in documents: { doc_id, original_name, file_type, embedding_model, chunks: [...] }.
        """
        if not documents:
            return 0

        total_added = 0
        expected_model = _normalize_hf_model_name(EMBEDDING_MODEL).split("/")[-1].lower()

        for doc in documents:
            doc_id = str(doc.get("doc_id") or doc.get("materialId") or "")
            chunks = doc.get("chunks") or []
            if not doc_id or not chunks:
                continue

            def _safe_chunk_idx(chunk: dict, fallback: int = 0) -> int:
                raw_idx = chunk.get("chunkIndex")
                if raw_idx is None:
                    raw_idx = chunk.get("chunk_index")
                if raw_idx is None:
                    return fallback
                try:
                    return int(raw_idx)
                except (TypeError, ValueError):
                    return fallback

            sorted_chunks = sorted(chunks, key=lambda c: _safe_chunk_idx(c, 0))
            texts = [c.get("text", "") for c in sorted_chunks]
            search_texts = [c.get("searchText") or c.get("search_text") or c.get("text", "") for c in sorted_chunks]
            source_name = doc.get("originalName") or doc.get("original_name") or "unknown"
            file_type = doc.get("fileType") or doc.get("file_type") or ""

            metadatas = []
            precomputed_embeddings: list[list[float]] = []
            embeddings_valid = True

            stored_model = str(doc.get("embeddingModel") or doc.get("embedding_model") or "").split("/")[-1].lower()
            is_known_compatible = stored_model in ("", expected_model, LEXICAL_HASH_MODEL)
            if stored_model and not is_known_compatible:
                embeddings_valid = False

            meta_model = stored_model or expected_model
            for idx, c in enumerate(sorted_chunks):
                c_idx = _safe_chunk_idx(c, idx)
                metadatas.append({
                    "doc_id": doc_id,
                    "classroom_id": str(classroom_id),
                    "source": source_name,
                    "file_type": file_type,
                    "chunk_index": c_idx,
                    "section_title": str(c.get("sectionTitle") or c.get("section_title") or ""),
                    "has_code": bool(c.get("hasCode", c.get("has_code", False))),
                    "has_table": bool(c.get("hasTable", c.get("has_table", False))),
                    "embedding_model": meta_model,
                })
                emb = c.get("embedding")
                if embeddings_valid and isinstance(emb, list) and len(emb) > 0:
                    precomputed_embeddings.append([float(v) for v in emb])
                else:
                    embeddings_valid = False

            if not embeddings_valid:
                try:
                    precomputed_embeddings = self.embedding_fn.embed_batch(search_texts)
                    for m in metadatas:
                        m["embedding_model"] = expected_model
                except Exception as embed_err:
                    logger.warning(
                        f"[Hydration] Dense embed failed for doc {doc_id} ({embed_err}); "
                        f"using {LEXICAL_HASH_MODEL} fallback vectors."
                    )
                    precomputed_embeddings = [compute_lexical_hash_embedding(t) for t in search_texts]
                    for m in metadatas:
                        m["embedding_model"] = LEXICAL_HASH_MODEL

            self.delete_document(classroom_id, doc_id)
            collection = self.get_or_create_collection(classroom_id)
            ids = [
                str(c.get("chunkId") or c.get("chunk_id") or f"{doc_id}_chunk_{i}")
                for i, c in enumerate(sorted_chunks)
            ]
            collection.add(
                ids=ids,
                documents=texts,
                metadatas=metadatas,
                embeddings=precomputed_embeddings,
            )
            total_added += len(texts)

        if total_added:
            logger.info(f"[Hydration] Restored {total_added} chunks for classroom {classroom_id}")
        return total_added

    def ensure_hydrated(self, classroom_id: str, doc_ids: Optional[list[str]] = None) -> bool:
        """
        Detect cache miss (empty collection or missing requested doc_ids) and fetch
        persisted MaterialKnowledge from Node/MongoDB to rebuild ChromaDB transparently.
        """
        if not classroom_id or not NODE_BACKEND_URL:
            return False

        collection = self.get_or_create_collection(classroom_id)
        needs_hydration = collection.count() == 0
        missing_docs: list[str] = []

        if not needs_hydration and doc_ids:
            for did in doc_ids:
                existing = collection.get(where={"doc_id": str(did)}, limit=1, include=[])
                if not existing or not existing.get("ids"):
                    missing_docs.append(str(did))
            if missing_docs:
                needs_hydration = True

        if not needs_hydration:
            return True

        url = f"{NODE_BACKEND_URL.rstrip('/')}/api/internal/knowledge/{classroom_id}"
        params = {}
        if missing_docs:
            params["docIds"] = ",".join(missing_docs)
        elif doc_ids:
            params["docIds"] = ",".join(str(d) for d in doc_ids)

        headers = {}
        if INTERNAL_API_KEY:
            headers["X-Internal-Key"] = INTERNAL_API_KEY

        try:
            with httpx.Client(timeout=20.0) as client:
                resp = client.get(url, params=params, headers=headers)
                if resp.status_code != 200:
                    logger.warning(f"[Hydration] Node returned HTTP {resp.status_code} for classroom {classroom_id}")
                    return False
                payload = resp.json()
                docs = payload.get("data", {}).get("documents") or payload.get("documents") or []
                if not docs:
                    return False
                restored = self.hydrate_from_precomputed(classroom_id, docs)
                return restored > 0
        except Exception as err:
            logger.warning(f"[Hydration] Could not restore classroom {classroom_id} from Node: {err}")
            return False

    @staticmethod
    def _select_results(candidates: list[dict], n_results: int, diverse_docs: bool) -> list[dict]:
        candidates.sort(key=lambda c: c["score"], reverse=True)
        if not diverse_docs:
            return candidates[:n_results]

        buckets: dict[str, list[dict]] = {}
        for cand in candidates:
            did = str(cand["metadata"].get("doc_id") or "_unknown")
            buckets.setdefault(did, []).append(cand)

        selected: list[dict] = []
        while len(selected) < n_results and any(buckets.values()):
            for did in list(buckets.keys()):
                if len(selected) >= n_results:
                    break
                if buckets[did]:
                    selected.append(buckets[did].pop(0))
        return selected

    def _bm25_fallback_search(
        self,
        collection,
        query: str,
        n_results: int,
        where_clause: Optional[dict],
        diverse_docs: bool,
    ) -> list[dict]:
        """Pure-Python lexical BM25 search when dense embeddings are temporarily unavailable (e.g. HF 402)."""
        data = collection.get(where=where_clause, include=["documents", "metadatas"])
        ids = data.get("ids") or []
        docs = data.get("documents") or []
        metas = data.get("metadatas") or []
        if not docs:
            return []

        lexical_texts = [
            f"{(m or {}).get('source', '')} {(m or {}).get('section_title', '')} {doc}"
            for doc, m in zip(docs, metas)
        ]
        bm25_scores = compute_bm25_scores(query, lexical_texts)

        candidates: list[dict] = []
        for cid, doc, meta, bm25 in zip(ids, docs, metas, bm25_scores):
            if bm25 <= 0.05:
                continue
            candidates.append({
                "id": cid,
                "text": doc,
                "metadata": meta or {},
                "distance": None,
                "bm25": round(bm25, 4),
                "score": round(bm25, 4),
                "retrieval_mode": "bm25_fallback",
            })

        if not candidates:
            return []
        return self._select_results(candidates, n_results, diverse_docs)

    def search(
        self,
        classroom_id: str,
        query: str,
        n_results: int = 5,
        doc_ids: Optional[list[str]] = None,
        max_distance: Optional[float] = None,
        diverse_docs: bool = False,
        auto_hydrate: bool = True,
    ) -> list[dict]:
        """
        Hybrid semantic + BM25 search with cosine distance filtering and optional
        round-robin document diversity. Falls back gracefully to pure-Python BM25
        if the dense embedding API is temporarily unavailable or out of credits.
        """
        if not classroom_id or not query or not query.strip():
            return []

        if auto_hydrate:
            self.ensure_hydrated(classroom_id, doc_ids)

        collection = self.get_or_create_collection(classroom_id)
        total_count = collection.count()
        if total_count == 0:
            return []

        where_clause = _build_where_clause(doc_ids)
        matched = collection.get(where=where_clause, include=["metadatas"])
        matched_metas = matched.get("metadatas") or []
        match_count = len(matched.get("ids") or [])
        if match_count == 0:
            return []
        candidate_k = min(max(n_results * 3, 20), match_count)

        lexical_doc_ids = list(dict.fromkeys(
            str((m or {}).get("doc_id"))
            for m in matched_metas
            if (m or {}).get("embedding_model") == LEXICAL_HASH_MODEL and (m or {}).get("doc_id")
        ))
        all_lexical = bool(matched_metas) and all(
            (m or {}).get("embedding_model") == LEXICAL_HASH_MODEL for m in matched_metas
        )
        if all_lexical:
            return self._bm25_fallback_search(collection, query, n_results, where_clause, diverse_docs)

        try:
            query_embedding = self.embedding_fn.embed_batch([query])[0]
        except Exception as embed_err:
            logger.warning(f"[Chroma] Dense query embed failed ({embed_err}); using BM25 lexical fallback.")
            return self._bm25_fallback_search(collection, query, n_results, where_clause, diverse_docs)

        results = collection.query(
            query_embeddings=[query_embedding],
            n_results=candidate_k,
            where=where_clause,
            include=["documents", "metadatas", "distances"],
        )

        ids = (results.get("ids") or [[]])[0]
        docs = (results.get("documents") or [[]])[0]
        metas = (results.get("metadatas") or [[]])[0] or [{}] * len(docs)
        dists = (results.get("distances") or [[]])[0] or [0.0] * len(docs)

        cutoff = RAG_DISTANCE_THRESHOLD if max_distance is None else max_distance

        candidates: list[dict] = []
        for cid, doc, meta, dist in zip(ids, docs, metas, dists):
            if (meta or {}).get("embedding_model") == LEXICAL_HASH_MODEL:
                continue
            dist_val = float(dist if dist is not None else 0.0)
            if dist_val <= cutoff:
                candidates.append({
                    "id": cid,
                    "text": doc,
                    "metadata": meta or {},
                    "distance": dist_val,
                })

        if candidates:
            lexical_texts = [
                f"{c['metadata'].get('source', '')} {c['metadata'].get('section_title', '')} {c['text']}"
                for c in candidates
            ]
            bm25_scores = compute_bm25_scores(query, lexical_texts)
            has_bm25_signal = any(s > 0.0 for s in bm25_scores)

            for cand, bm25 in zip(candidates, bm25_scores):
                dense_sim = max(0.0, 1.0 - cand["distance"])
                hybrid = (0.72 * dense_sim + 0.28 * bm25) if has_bm25_signal else dense_sim
                cand["bm25"] = round(bm25, 4)
                cand["score"] = round(hybrid, 4)

        if lexical_doc_ids:
            lex_where = _build_where_clause(lexical_doc_ids)
            lex_candidates = self._bm25_fallback_search(collection, query, n_results, lex_where, diverse_docs)
            candidates.extend(lex_candidates)

        if not candidates:
            return []

        return self._select_results(candidates, n_results, diverse_docs)

    def sample_diverse_chunks(
        self,
        classroom_id: str,
        n_results: int = 8,
        doc_ids: Optional[list[str]] = None,
        auto_hydrate: bool = True,
    ) -> list[dict]:
        """
        Retrieve evenly spaced chunks round-robin across selected documents when a teacher's
        topicFocus is broad/non-semantic (e.g. 'Chapter 1 to 3', 'all', or empty).
        """
        if not classroom_id:
            return []

        if auto_hydrate:
            self.ensure_hydrated(classroom_id, doc_ids)

        collection = self.get_or_create_collection(classroom_id)
        if collection.count() == 0:
            return []

        where_clause = _build_where_clause(doc_ids)
        data = collection.get(where=where_clause, include=["documents", "metadatas"])
        ids = data.get("ids") or []
        docs = data.get("documents") or []
        metas = data.get("metadatas") or []
        if not docs:
            return []

        buckets: dict[str, list[dict]] = {}
        for cid, doc, meta in zip(ids, docs, metas):
            m = meta or {}
            did = str(m.get("doc_id") or "_unknown")
            buckets.setdefault(did, []).append({
                "id": cid,
                "text": doc,
                "metadata": m,
                "distance": 0.0,
                "score": 1.0,
            })

        # Sort each document's chunks in natural reading order, then sample evenly spaced slices
        doc_iters: list[list[dict]] = []
        num_docs = max(1, len(buckets))
        per_doc_quota = max(2, math.ceil(n_results / num_docs))

        for items in buckets.values():
            items.sort(key=lambda c: int(c["metadata"].get("chunk_index", 0)))
            if len(items) <= per_doc_quota:
                doc_iters.append(items)
            else:
                step = (len(items) - 1) / max(1, per_doc_quota - 1)
                sampled_idxs = [round(i * step) for i in range(per_doc_quota)]
                doc_iters.append([items[idx] for idx in dict.fromkeys(sampled_idxs)])

        selected: list[dict] = []
        while len(selected) < n_results and any(doc_iters):
            for lst in doc_iters:
                if len(selected) >= n_results:
                    break
                if lst:
                    selected.append(lst.pop(0))

        return selected


store = VectorStoreManager()
