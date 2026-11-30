"""
Main embedding pipeline.
Connects loader, structure-aware chunker, HuggingFace Router embeddings,
and ChromaDB vector store, returning full chunk records & vectors for
persistent storage in MongoDB MaterialKnowledge.
"""

import asyncio
import hashlib
import logging
import os

from config import CHUNK_OVERLAP, CHUNK_SIZE, EMBEDDING_MODEL
from rag.chunker import split_structured
from rag.loader import extract_text_from_url
from rag.store import LEXICAL_HASH_MODEL, compute_lexical_hash_embedding, store

logger = logging.getLogger(__name__)


async def process_and_store_document(
    classroom_id: str,
    doc_id: str,
    file_url: str,
    original_name: str,
) -> dict:
    """
    Full pipeline to extract, structure-chunk, embed, and store a document in ChromaDB.
    Returns metadata, extracted_markdown, and full chunks+embeddings so Node can persist them.
    """
    logger.info(f"[Embedder] Processing doc {doc_id} ({original_name}) for classroom {classroom_id}")

    try:
        text = await extract_text_from_url(file_url, original_name)

        if not text or not text.strip():
            logger.warning(f"[Embedder] No text extracted from {original_name}")
            return {"status": "failed", "reason": "No text extracted"}

        chunk_records = split_structured(
            text,
            source_name=original_name,
            chunk_size=CHUNK_SIZE,
            chunk_overlap=CHUNK_OVERLAP,
        )

        if not chunk_records:
            logger.warning(f"[Embedder] No chunks created from {original_name}")
            return {"status": "failed", "reason": "No chunks created"}

        ext = os.path.splitext(original_name)[1].lower().lstrip(".")
        content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()

        texts = [rec["text"] for rec in chunk_records]
        search_texts = [rec["search_text"] for rec in chunk_records]

        # Compute dense embeddings via HF Router, falling back seamlessly to lexical-hash-384 + BM25 on 402/outage
        used_embedding_model = EMBEDDING_MODEL
        try:
            embeddings = await asyncio.to_thread(store.embedding_fn.embed_batch, search_texts)
        except Exception as embed_err:
            logger.warning(
                f"[Embedder] Dense HF embedding unavailable for '{original_name}' ({embed_err}); "
                f"falling back to {LEXICAL_HASH_MODEL} + BM25 indexing."
            )
            embeddings = [compute_lexical_hash_embedding(t) for t in search_texts]
            used_embedding_model = LEXICAL_HASH_MODEL

        plain_embeddings = [[float(v) for v in emb] for emb in embeddings]
        metadatas = [
            {
                "doc_id": doc_id,
                "classroom_id": classroom_id,
                "source": original_name,
                "file_type": ext,
                "chunk_index": rec["chunk_index"],
                "section_title": rec["section_title"],
                "has_code": rec["has_code"],
                "has_table": rec["has_table"],
                "embedding_model": used_embedding_model,
            }
            for rec in chunk_records
        ]

        def _persist_chunks() -> None:
            store.delete_document(classroom_id, doc_id)
            store.add_document(
                classroom_id,
                doc_id,
                texts,
                metadatas,
                embeddings=plain_embeddings,
            )

        await asyncio.to_thread(_persist_chunks)

        logger.info(
            f"[Embedder] Successfully indexed {len(chunk_records)} chunks for {original_name} ({used_embedding_model})"
        )

        serialized_chunks = [
            {
                "chunk_id": f"{doc_id}_chunk_{rec['chunk_index']}",
                "chunk_index": rec["chunk_index"],
                "text": rec["text"],
                "search_text": rec["search_text"],
                "section_title": rec["section_title"],
                "has_code": rec["has_code"],
                "has_table": rec["has_table"],
                "embedding": emb,
            }
            for rec, emb in zip(chunk_records, plain_embeddings)
        ]

        return {
            "status": "success",
            "chunk_count": len(chunk_records),
            "file_type": ext,
            "content_hash": content_hash,
            "embedding_model": used_embedding_model,
            "extracted_markdown": text,
            "chunks": serialized_chunks,
        }
    except Exception as e:
        logger.exception(f"[Embedder] Error processing doc {doc_id} ({original_name}): {e}")
        return {"status": "failed", "reason": str(e)}
