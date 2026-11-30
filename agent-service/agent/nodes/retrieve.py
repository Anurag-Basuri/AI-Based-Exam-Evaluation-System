"""
Retrieve Node for RAG.
Searches ChromaDB using hybrid dense+BM25 scoring and document diversity,
and records both the doc_ids and chunk_ids used for Strict-RAG evaluation.
"""

import logging
import re

from agent.state import AgentState
from rag.store import store

logger = logging.getLogger(__name__)

_BROAD_TOPIC_PATTERNS = (
    re.compile(r"^\s*$"),
    re.compile(r"^(all|general|general exam topics|full syllabus|entire syllabus|overview|everything)$", re.IGNORECASE),
    re.compile(r"^(chapters?|units?|modules?|lectures?|slides?|topics?)\s+\d+(?:\s*(?:to|-|–|&|,)\s*\d+)*\s*$", re.IGNORECASE),
)


def is_broad_topic(topic: str) -> bool:
    """Return True if topicFocus is a generic range/placeholder rather than a semantic query."""
    cleaned = (topic or "").strip()
    return any(pat.match(cleaned) for pat in _BROAD_TOPIC_PATTERNS)


def format_context_chunk(res: dict) -> str:
    """Format a retrieved chunk with source filename and section breadcrumb for the LLM."""
    meta = res.get("metadata") or {}
    source = meta.get("source", "unknown")
    section = meta.get("section_title", "")
    header = f"[Source: {source} | Section: {section}]" if section else f"[Source: {source}]"
    return f"{header}\n{res['text']}"


def retrieve_node(state: AgentState) -> AgentState:
    """
    Retrieves context from ChromaDB based on the teacher's config.
    Handles broad topic ranges via diverse multi-document sampling and
    records used_doc_ids + used_chunk_ids for downstream strict evaluation.
    """
    classroom_id = state["classroom_id"]
    config = state["config"]

    topic = (config.get("topicFocus") or "").strip()
    additional = (config.get("additionalInstructions") or "").strip()
    doc_ids = config.get("selectedMaterials") or []
    broad = is_broad_topic(topic)

    effective_query = topic if not broad else (additional or config.get("title") or "core concepts")

    logger.info(f"[Agent] Retrieving context (broad={broad}, query={effective_query!r}, docs={len(doc_ids)})")
    state["steps_log"].append({
        "type": "retrieval",
        "message": (
            f"Sampling diverse sections across {len(doc_ids) or 'all'} classroom material(s)..."
            if broad
            else f"Searching classroom materials for topic: '{effective_query}'..."
        ),
    })

    results: list[dict] = []
    try:
        if broad:
            results = store.sample_diverse_chunks(
                classroom_id,
                n_results=8,
                doc_ids=doc_ids or None,
            )
            if additional and len(additional) >= 4:
                focused = store.search(
                    classroom_id,
                    query=additional,
                    n_results=4,
                    doc_ids=doc_ids or None,
                    diverse_docs=True,
                )
                seen_ids = {r.get("id") for r in results}
                for item in focused:
                    if item.get("id") not in seen_ids:
                        results.append(item)
                        seen_ids.add(item.get("id"))
        else:
            results = store.search(
                classroom_id,
                query=effective_query,
                n_results=8,
                doc_ids=doc_ids or None,
                diverse_docs=True,
            )
            if len(results) < 2:
                sampled = store.sample_diverse_chunks(
                    classroom_id,
                    n_results=6,
                    doc_ids=doc_ids or None,
                )
                seen_ids = {r.get("id") for r in results}
                for item in sampled:
                    if item.get("id") not in seen_ids:
                        results.append(item)
                        seen_ids.add(item.get("id"))
    except Exception as e:
        logger.error(f"[Agent] Retrieval failed: {e}")
        state["steps_log"].append({
            "type": "error",
            "message": f"Failed to retrieve context: {e}",
        })
        results = []

    context_chunks = [format_context_chunk(res) for res in results]

    used_doc_ids: list[str] = []
    used_chunk_ids: list[str] = []
    for idx, res in enumerate(results):
        meta = res.get("metadata") or {}
        doc_id = str(meta.get("doc_id") or "")
        chunk_id = str(res.get("id") or (f"{doc_id}_chunk_{meta.get('chunk_index', idx)}" if doc_id else ""))
        if doc_id and doc_id not in used_doc_ids:
            used_doc_ids.append(doc_id)
        if chunk_id and chunk_id not in used_chunk_ids:
            used_chunk_ids.append(chunk_id)

    msg = f"Retrieved {len(context_chunks)} relevant snippet(s) from {len(used_doc_ids)} document(s)."
    state["steps_log"].append({
        "type": "info",
        "message": msg,
    })
    logger.info(f"[Agent] {msg}")

    state["context_chunks"] = context_chunks
    state["used_doc_ids"] = used_doc_ids
    state["used_chunk_ids"] = used_chunk_ids
    return state
