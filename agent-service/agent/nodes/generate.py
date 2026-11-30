"""
Generate Node for initial exam creation.
Uses unified JSON-mode/fallback rotation across configured LLM providers.
"""

import logging
from pydantic import BaseModel, Field

from agent.state import AgentState, QuestionDraft
from llm_factory import invoke_sync_with_rotation
from prompts.exam_generation import get_exam_generation_prompt

logger = logging.getLogger(__name__)


class ExamOutputSchema(BaseModel):
    questions: list[QuestionDraft] = Field(description="The list of generated questions")


def validate_questions_payload(parsed) -> list[dict]:
    """Validate and unwrap a parsed questions JSON object or list."""
    if isinstance(parsed, dict) and isinstance(parsed.get("questions"), list) and parsed["questions"]:
        return parsed["questions"]
    if isinstance(parsed, list) and parsed:
        return parsed
    raise ValueError(f"Expected non-empty 'questions' array, got: {type(parsed).__name__}")


def generate_node(state: AgentState) -> AgentState:
    """
    Calls the LLM fallback chain to generate an exam based on config and context.
    Includes prior validation errors on retry so the model corrects schema issues.
    """
    config = state["config"]
    context_text = "\n\n---\n\n".join(state.get("context_chunks") or [])

    total_q = config.get("totalQuestions", 5)
    mcq_count = config.get("mcqCount", 3)
    subj_count = total_q - mcq_count

    state["steps_log"].append({
        "type": "generation",
        "message": f"Generating {total_q} questions ({mcq_count} MCQ, {subj_count} Subjective)...",
    })
    logger.info(f"[Agent] Generating exam. Total: {total_q}")

    extra_instr = config.get("additionalInstructions", "") or "None"
    prior_errors = state.get("validation_errors") or []
    if prior_errors:
        extra_instr = f"{extra_instr}\nPREVIOUS ATTEMPT FAILED VALIDATION — FIX THESE ERRORS:\n" + "\n".join(prior_errors)

    prompt = get_exam_generation_prompt()
    messages = prompt.format_messages(
        title=config.get("title", "Exam"),
        total_questions=total_q,
        mcq_count=mcq_count,
        subjective_count=subj_count,
        difficulty=config.get("difficulty", "medium"),
        marks_per_mcq=config.get("marksPerMcq", 1),
        marks_per_subjective=config.get("marksPerSubjective", 5),
        topic_focus=config.get("topicFocus", "General"),
        additional_instructions=extra_instr,
        context=context_text if context_text else "No specific materials provided. Use general knowledge.",
    )

    try:
        questions, provider = invoke_sync_with_rotation(
            messages=messages,
            prefer_json_mode=True,
            validator=validate_questions_payload,
        )
        state["questions"] = questions
        state["steps_log"].append({
            "type": "info",
            "message": f"Successfully generated {len(questions)} questions ({provider}).",
        })
    except Exception as e:
        logger.error(f"[Agent] Generation failed across all providers: {e}")
        state["questions"] = []
        state["validation_errors"].append(str(e))
        state["retry_count"] = 99  # Provider chain already exhausted; do not burn 3x duplicate retries
        state["steps_log"].append({
            "type": "error",
            "message": f"Failed to generate questions: {e}",
        })

    return state
