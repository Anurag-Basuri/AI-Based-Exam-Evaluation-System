"""
Main embedding pipeline.
Connects loader, chunker, and ChromaDB vector store.
"""

import asyncio
import logging
import os

from rag.loader import extract_text_from_url
from rag.chunker import split_text
from rag.store import store

logger = logging.getLogger(__name__)


async def process_and_store_document(
    classroom_id: str,
    doc_id: str,
    file_url: str,
    original_name: str,
) -> dict:
    """
    Full pipeline to extract, chunk, and store a document in ChromaDB.
    Returns metadata about the embedding process.
    """
    logger.info(f"[Embedder] Processing doc {doc_id} ({original_name}) for classroom {classroom_id}")

    try:
        text = await extract_text_from_url(file_url, original_name)

        if not text or not text.strip():
            logger.warning(f"[Embedder] No text extracted from {original_name}")
            return {"status": "failed", "reason": "No text extracted"}

        chunks = split_text(text)

        if not chunks:
            logger.warning(f"[Embedder] No chunks created from {original_name}")
            return {"status": "failed", "reason": "No chunks created"}

        ext = os.path.splitext(original_name)[1].lower().lstrip(".")
        metadatas = [
            {
                "doc_id": doc_id,
                "classroom_id": classroom_id,
                "source": original_name,
                "file_type": ext,
                "chunk_index": i,
            }
            for i in range(len(chunks))
        ]

        def _persist_chunks() -> None:
            store.delete_document(classroom_id, doc_id)
            store.add_document(classroom_id, doc_id, chunks, metadatas)

        await asyncio.to_thread(_persist_chunks)

        logger.info(f"[Embedder] Successfully embedded {len(chunks)} chunks for {original_name}")

        return {
            "status": "success",
            "chunk_count": len(chunks),
        }
    except Exception as e:
        logger.exception(f"[Embedder] Error processing doc {doc_id} ({original_name}): {e}")
        return {"status": "failed", "reason": str(e)}
