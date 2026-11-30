"""
Evaluation Router — Strict RAG-based Answer Evaluation.

Evaluation logic:
- Linked Classroom / Source Materials: Hydrates ChromaDB if needed and performs multi-query
  hybrid retrieval (question + reference/student terms), grading strictly against retrieved chunks.
- Insufficient Context Guard: If a classroom is linked and has indexed materials but zero
  relevant chunks match and no teacher reference answer exists, returns score=0 with an
  insufficient-context flag rather than grading from general knowledge.
- Manual Exams without materials: Grades strictly against teacher's reference_answer & remarks.
"""

import asyncio
import logging
import math
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from llm_factory import LLMProviderExhaustedError, invoke_async_with_rotation
from prompts.evaluation import get_evaluation_prompt
from rag.store import store

logger = logging.getLogger(__name__)
router = APIRouter()


class PolicySchema(BaseModel):
    strictness: str = "moderate"       # lenient | moderate | strict
    reviewTone: str = "concise"        # concise | detailed | comprehensive | encouraging
    expectedLength: int = 30           # approximate word count for review
    customInstructions: str = ""       # exam-level teacher grading notes
    questionRemarks: str = ""          # per-question rubric/remarks


class EvaluateRequest(BaseModel):
    question: str
    student_answer: str
    max_marks: int = 100
    reference_answer: Optional[str] = None
    classroom_id: Optional[str] = None
    allowed_doc_ids: Optional[List[str]] = None
    exam_type: str = "manual"
    session_id: Optional[str] = None
    policy: Optional[PolicySchema] = None


class EvaluateResponse(BaseModel):
    score: int = Field(ge=0)
    review: str
    meta: Dict[str, Any]


def _normalize_doc_ids(raw_ids: Optional[List[str]]) -> list[str]:
    """Strip any legacy '_chunk_N' suffix so doc filtering always operates on document IDs."""
    cleaned: list[str] = []
    for item in raw_ids or []:
        s = str(item or "").strip()
        if not s:
            continue
        if "_chunk_" in s:
            s = s.split("_chunk_", 1)[0]
        if s not in cleaned:
            cleaned.append(s)
    return cleaned


def _multi_query_retrieve(req: EvaluateRequest, question_remarks: str) -> list[dict]:
    """
    Search ChromaDB with multiple complementary queries (question+remarks and
    question+reference/student key terms) and merge unique chunks by best score.
    """
    doc_filter = req.allowed_doc_ids if req.allowed_doc_ids else None
    queries: list[tuple[str, int]] = []

    q1 = f"{req.question} {question_remarks}".strip()
    if q1:
        queries.append((q1, 5))

    ref = (req.reference_answer or "").strip()
    stu = (req.student_answer or "").strip()
    if ref:
        queries.append((f"{req.question} {ref[:400]}".strip(), 4))
    elif stu:
        queries.append((f"{req.question} {stu[:300]}".strip(), 4))

    merged: dict[str, dict] = {}
    for q_text, k in queries:
        hits = store.search(
            classroom_id=req.classroom_id,
            query=q_text,
            n_results=k,
            doc_ids=doc_filter,
            diverse_docs=False,
        )
        for idx, hit in enumerate(hits):
            cid = str(
                hit.get("id")
                or f"{hit.get('metadata', {}).get('doc_id', '')}_chunk_{hit.get('metadata', {}).get('chunk_index', idx)}"
            )
            if cid not in merged or hit.get("score", 0.0) > merged[cid].get("score", 0.0):
                merged[cid] = hit

    ranked = sorted(merged.values(), key=lambda r: r.get("score", 0.0), reverse=True)
    return ranked[:6]


def _format_citations(results: list[dict], grounded_quote: str = "") -> tuple[list[str], list[dict]]:
    """Build clean used_docs labels and structured citation objects from retrieved hits."""
    used_docs: list[str] = []
    citations: list[dict] = []

    for idx, r in enumerate(results):
        meta = r.get("metadata") or {}
        source = str(meta.get("source") or "unknown")
        section = str(meta.get("section_title") or "")
        label = f"{source} ({section})" if section else source
        if label not in used_docs:
            used_docs.append(label)

        citations.append({
            "doc_id": str(meta.get("doc_id") or ""),
            "source": source,
            "section_title": section,
            "score": r.get("score", 0.0),
            "quote": grounded_quote if idx == 0 and grounded_quote and grounded_quote.lower() != "none" else "",
        })

    return used_docs, citations


@router.post("/evaluate", response_model=EvaluateResponse)
async def evaluate_answer(req: EvaluateRequest):
    """
    Evaluate a student's subjective answer using strict RAG and reference verification.
    """
    from session.manager import session_manager

    policy = req.policy or PolicySchema()
    req.allowed_doc_ids = _normalize_doc_ids(req.allowed_doc_ids)

    # Session fallback for AI exams when Node didn't resolve classroom/doc IDs
    if req.exam_type == "ai" and req.session_id:
        state = session_manager.get_session(req.session_id)
        if state:
            if not req.classroom_id:
                req.classroom_id = state.get("classroom_id")
            if not req.allowed_doc_ids:
                req.allowed_doc_ids = _normalize_doc_ids(
                    state.get("used_doc_ids") or state.get("used_chunk_ids") or []
                )

    results: list[dict] = []
    if req.classroom_id:
        results = await asyncio.to_thread(_multi_query_retrieve, req, policy.questionRemarks)

    has_ref = bool((req.reference_answer or "").strip())

    # Determine Strict-RAG mode & enforce insufficient-context guard when classroom materials exist
    if results:
        strict_mode = "strict_rag"
        context_text = "\n\n---\n\n".join(
            f"[Source: {r.get('metadata', {}).get('source', 'unknown')}"
            + (
                f" | Section: {r.get('metadata', {}).get('section_title')}"
                if r.get("metadata", {}).get("section_title")
                else ""
            )
            + f"]\n{r['text']}"
            for r in results
        )
    elif req.classroom_id and not has_ref:
        stats = await asyncio.to_thread(store.get_collection_stats, req.classroom_id)
        if stats.get("total_chunks", 0) > 0:
            logger.info(f"[Eval] Insufficient context for question in classroom {req.classroom_id}; flagging for review.")
            return EvaluateResponse(
                score=0,
                review=(
                    "No matching content was found in the linked classroom study materials for this question, "
                    "and no reference answer was provided. Scored 0 under Strict-RAG rules and flagged for teacher review."
                ),
                meta={
                    "evaluator": "strict-rag-ai",
                    "strict_mode": "insufficient_context",
                    "insufficient_context": True,
                    "exam_type": req.exam_type,
                    "sources_used": [],
                    "used_docs": [],
                    "source_count": 0,
                    "citations": [],
                    "allowed_doc_ids": req.allowed_doc_ids,
                    "had_reference_answer": False,
                },
            )
        strict_mode = "ungrounded"
        context_text = "No course materials indexed in this classroom yet."
    elif has_ref:
        strict_mode = "reference_only"
        context_text = (
            "No matching course-material chunks retrieved; evaluate strictly using the Teacher's Reference Answer."
            if req.classroom_id
            else "No course materials attached; evaluate strictly using the Teacher's Reference Answer."
        )
    else:
        strict_mode = "ungrounded"
        context_text = "No course materials or reference answer available; assess coherence and relevance only."

    custom_instr = f"- Additional Instructions: {policy.customInstructions}" if policy.customInstructions else ""
    q_remarks = f"- Question-Specific Grading Remarks: {policy.questionRemarks}" if policy.questionRemarks else ""
    prompt = get_evaluation_prompt()
    messages = prompt.format_messages(
        strict_mode=strict_mode,
        strictness=policy.strictness,
        review_tone=policy.reviewTone,
        expected_length=policy.expectedLength,
        custom_instructions=custom_instr,
        question_remarks=q_remarks,
        context=context_text,
        reference_answer=req.reference_answer or "No model answer provided by teacher.",
        question=req.question,
        student_answer=req.student_answer,
        max_marks=req.max_marks,
    )

    def _validate_eval_payload(parsed: Any) -> dict:
        if not isinstance(parsed, dict) or "score" not in parsed:
            raise ValueError(f"Invalid evaluation JSON keys: {list(parsed.keys()) if isinstance(parsed, dict) else type(parsed)}")
        raw_score = parsed.get("score")
        if isinstance(raw_score, bool) or raw_score is None:
            raise ValueError(f"Invalid non-numeric evaluation score: {raw_score!r}")
        try:
            num_score = float(raw_score)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Unparseable evaluation score: {raw_score!r}") from exc
        if not math.isfinite(num_score):
            raise ValueError(f"Non-finite evaluation score: {raw_score!r}")
        return parsed

    try:
        result, provider = await invoke_async_with_rotation(
            messages=messages,
            prefer_json_mode=True,
            validator=_validate_eval_payload,
        )
        score = max(0, min(req.max_marks, int(round(float(result.get("score", 0))))))
        review = str(result.get("review") or "No review provided.")
        grounded_quote = str(result.get("grounded_quote") or "")
        used_docs, citations = _format_citations(results, grounded_quote)

        return EvaluateResponse(
            score=score,
            review=review,
            meta={
                "evaluator": "strict-rag-ai",
                "provider": provider,
                "strict_mode": strict_mode,
                "insufficient_context": False,
                "exam_type": req.exam_type,
                "sources_used": used_docs,
                "used_docs": used_docs,
                "source_count": len(results),
                "citations": citations,
                "allowed_doc_ids": req.allowed_doc_ids,
                "had_reference_answer": has_ref,
            },
        )
    except LLMProviderExhaustedError as e:
        logger.error(f"[Eval] All LLM providers unavailable: {e}")
        raise HTTPException(status_code=503, detail=f"AI providers unavailable: {str(e)}")
    except Exception as e:
        logger.error(f"[Eval] Evaluation failed: {e}")
        raise HTTPException(status_code=500, detail=f"Evaluation failed: {str(e)}")
