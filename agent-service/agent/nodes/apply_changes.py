"""
Apply Changes Node for Refinement.
Executes zero-LLM operations directly or re-retrieves relevant context and invokes
the resilient multi-provider LLM fallback chain.
"""

import json
import logging

from agent.nodes.generate import validate_questions_payload
from agent.nodes.retrieve import format_context_chunk
from agent.state import AgentState
from llm_factory import invoke_sync_with_rotation
from prompts.refinement import get_exam_refinement_prompt
from rag.store import store

logger = logging.getLogger(__name__)


def _maybe_refresh_context(state: AgentState, raw_request: str) -> None:
    """Perform dynamic retrieval for the teacher's refinement query and merge new snippets."""
    classroom_id = state.get("classroom_id")
    if not classroom_id or not raw_request or len(raw_request.strip()) < 4:
        return

    doc_ids = state.get("config", {}).get("selectedMaterials") or None
    try:
        hits = store.search(
            classroom_id,
            query=raw_request,
            n_results=5,
            doc_ids=doc_ids,
            diverse_docs=True,
        )
        if not hits:
            return

        existing_chunks = list(state.get("context_chunks") or [])
        existing_set = set(existing_chunks)
        used_doc_ids = list(state.get("used_doc_ids") or [])
        used_chunk_ids = list(state.get("used_chunk_ids") or [])

        added_count = 0
        for idx, res in enumerate(hits):
            formatted = format_context_chunk(res)
            if formatted not in existing_set:
                existing_chunks.append(formatted)
                existing_set.add(formatted)
                added_count += 1

            meta = res.get("metadata") or {}
            doc_id = str(meta.get("doc_id") or "")
            chunk_id = str(res.get("id") or (f"{doc_id}_chunk_{meta.get('chunk_index', idx)}" if doc_id else ""))
            if doc_id and doc_id not in used_doc_ids:
                used_doc_ids.append(doc_id)
            if chunk_id and chunk_id not in used_chunk_ids:
                used_chunk_ids.append(chunk_id)

        state["context_chunks"] = existing_chunks
        state["used_doc_ids"] = used_doc_ids
        state["used_chunk_ids"] = used_chunk_ids

        if added_count > 0:
            state["steps_log"].append({
                "type": "retrieval",
                "message": f"Retrieved {added_count} additional course snippet(s) matching your refinement.",
            })
    except Exception as err:
        logger.warning(f"[Agent] Dynamic refinement retrieval skipped: {err}")


def apply_changes_node(state: AgentState) -> AgentState:
    """Applies the requested changes to the current exam draft."""
    intent = state.get("current_intent", {})
    intent_type = intent.get("type")
    questions = state.get("questions", [])

    if not questions:
        state["validation_errors"] = ["No draft questions available to modify."]
        state["retry_count"] = 99
        state["steps_log"].append({"type": "error", "message": "No draft to modify."})
        return state

    if intent_type == "update_marks":
        try:
            q_idx = int(intent["params"][0]) - 1
            new_marks = int(intent["params"][1])
            if not (1 <= new_marks <= 100):
                state["validation_errors"] = [f"Marks must be between 1 and 100 (got {new_marks})."]
                state["retry_count"] = 99
                state["steps_log"].append({"type": "error", "message": f"Marks must be between 1 and 100 (got {new_marks})."})
            elif 0 <= q_idx < len(questions):
                questions[q_idx]["max_marks"] = new_marks
                state["steps_log"].append({"type": "info", "message": f"Updated Question {q_idx+1} marks to {new_marks}."})
            else:
                state["steps_log"].append({"type": "error", "message": f"Question {q_idx+1} not found."})
        except Exception:
            pass

    elif intent_type == "remove_question":
        try:
            q_idx = int(intent["params"][0]) - 1
            if 0 <= q_idx < len(questions):
                questions.pop(q_idx)
                state["steps_log"].append({"type": "info", "message": f"Removed Question {q_idx+1}."})
            else:
                state["steps_log"].append({"type": "error", "message": f"Question {q_idx+1} not found."})
        except Exception:
            pass

    elif intent_type == "swap_questions":
        try:
            q1_idx = int(intent["params"][0]) - 1
            q2_idx = int(intent["params"][1]) - 1
            if 0 <= q1_idx < len(questions) and 0 <= q2_idx < len(questions):
                questions[q1_idx], questions[q2_idx] = questions[q2_idx], questions[q1_idx]
                state["steps_log"].append({"type": "info", "message": f"Swapped Question {q1_idx+1} and {q2_idx+1}."})
            else:
                state["steps_log"].append({"type": "error", "message": "One or both questions not found."})
        except Exception:
            pass

    elif intent_type == "update_difficulty":
        try:
            q_idx = int(intent["params"][0]) - 1
            new_diff = intent["params"][1].lower()
            if 0 <= q_idx < len(questions):
                questions[q_idx]["difficulty"] = new_diff
                state["steps_log"].append({"type": "info", "message": f"Updated Question {q_idx+1} difficulty to {new_diff}."})
            else:
                state["steps_log"].append({"type": "error", "message": f"Question {q_idx+1} not found."})
        except Exception:
            pass

    elif intent_type == "llm_required":
        raw_req = intent.get("raw", "")
        _maybe_refresh_context(state, raw_req)

        state["steps_log"].append({"type": "generation", "message": "Using AI to modify the exam..."})
        context_text = "\n\n---\n\n".join(state.get("context_chunks", []))

        prior_errors = state.get("validation_errors") or []
        req_text = raw_req
        if prior_errors:
            req_text = f"{raw_req}\nPREVIOUS ATTEMPT FAILED VALIDATION — FIX THESE ERRORS:\n" + "\n".join(prior_errors)

        draft_for_prompt = state.get("candidate_questions") if prior_errors and state.get("candidate_questions") else questions
        prompt = get_exam_refinement_prompt()
        messages = prompt.format_messages(
            current_draft=json.dumps(draft_for_prompt, indent=2),
            context=context_text if context_text else "No specific materials provided.",
            request=req_text,
        )

        try:
            updated_questions, provider = invoke_sync_with_rotation(
                messages=messages,
                prefer_json_mode=True,
                validator=validate_questions_payload,
            )
            state["candidate_questions"] = updated_questions
            state["questions"] = updated_questions
            state["validation_errors"] = []
            state["steps_log"].append({"type": "info", "message": f"AI modification successful ({provider})."})
        except Exception as e:
            logger.error(f"[Agent] Refinement LLM failed completely: {e}")
            state["validation_errors"].append(str(e))
            state["retry_count"] = 99  # Abort retry loop on provider exhaustion
            state["steps_log"].append({"type": "error", "message": f"AI modification failed: {e}"})

    else:
        state["steps_log"].append({"type": "error", "message": "Could not understand the request."})

    return state
