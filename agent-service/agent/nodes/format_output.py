"""
Output Formatting and Validation Node.
Normalizes LLM output variations and validates against exam question constraints.
"""

import logging
from agent.state import AgentState

logger = logging.getLogger(__name__)


def _coerce_bool(val) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in ("true", "1", "yes")
    return bool(val)


def _normalize_question(q: dict) -> dict:
    """Normalize common LLM field-name and type variations into the expected schema."""
    if not isinstance(q, dict):
        return {}

    # text: LLMs sometimes use 'question' or 'prompt' instead of 'text'
    if "text" not in q:
        for alt in ("question", "prompt", "stem"):
            if q.get(alt):
                q["text"] = q.pop(alt)
                break

    # type alias normalization
    raw_type = str(q.get("type") or "").strip().lower().replace("_", "-")
    if raw_type in ("mcq", "multiple-choice", "multiple choice"):
        q["type"] = "multiple-choice"
    elif raw_type in ("subjective", "descriptive", "short-answer", "long-answer", "open-ended", "essay"):
        q["type"] = "subjective"

    # max_marks normalization & numeric coercion
    if "max_marks" not in q and "marks" in q:
        q["max_marks"] = q.pop("marks")
    try:
        q["max_marks"] = max(1, int(float(q.get("max_marks", 1))))
    except (TypeError, ValueError):
        q["max_marks"] = 1

    # difficulty: clamp/default safely
    diff = str(q.get("difficulty") or "medium").strip().lower()
    q["difficulty"] = diff if diff in ("easy", "medium", "hard") else "medium"

    # options normalization for MCQs
    if q.get("type") == "multiple-choice":
        raw_options = q.get("options")
        if not isinstance(raw_options, list):
            raw_options = []
        norm_opts = []
        for opt in raw_options:
            if isinstance(opt, dict):
                text_val = opt.get("text") or opt.get("option") or opt.get("label") or ""
                is_corr = opt.get("isCorrect")
                if is_corr is None:
                    is_corr = opt.get("correct")
                if is_corr is None:
                    is_corr = opt.get("is_correct")
                norm_opts.append({
                    "text": str(text_val).strip(),
                    "isCorrect": _coerce_bool(is_corr) if is_corr is not None else False,
                })
            else:
                norm_opts.append({"text": str(opt).strip(), "isCorrect": False})
        q["options"] = norm_opts

    # model_answer alias for subjective questions
    if q.get("type") == "subjective" and not q.get("answer"):
        for alt in ("model_answer", "expected_answer", "rubric"):
            if q.get(alt):
                q["answer"] = str(q.pop(alt)).strip()
                break

    # tags: ensure list of strings
    raw_tags = q.get("tags")
    if isinstance(raw_tags, list):
        q["tags"] = [str(t) for t in raw_tags if t]
    else:
        q["tags"] = []

    return q


def format_node(state: AgentState) -> AgentState:
    """
    Normalizes and validates the generated questions against the required schema.
    If valid, clears validation_errors. If invalid, records specific errors for retry.
    """
    questions = state.get("questions", [])
    errors = []

    if not questions:
        errors.append("No questions were generated.")

    questions = [_normalize_question(q) for q in questions]
    state["questions"] = questions

    for i, q in enumerate(questions):
        q_type = q.get("type")
        if q_type not in ["multiple-choice", "subjective"]:
            errors.append(f"Question {i+1} has invalid type: {q_type}")

        if not str(q.get("text") or "").strip():
            errors.append(f"Question {i+1} is missing question text.")

        if q_type == "multiple-choice":
            options = q.get("options") or []
            if len(options) != 4:
                errors.append(f"Question {i+1} (MCQ) must have exactly 4 options. Found {len(options)}.")
            correct_count = sum(1 for opt in options if opt.get("isCorrect"))
            if correct_count != 1:
                errors.append(f"Question {i+1} (MCQ) must have exactly 1 correct option. Found {correct_count}.")

        if q_type == "subjective":
            if not q.get("answer"):
                errors.append(f"Question {i+1} (Subjective) is missing a model answer.")

    if errors:
        state["validation_errors"] = errors
        state["retry_count"] = state.get("retry_count", 0) + 1
        state["steps_log"].append({
            "type": "error",
            "message": "Validation failed:\n" + "\n".join(errors),
        })
        logger.warning(f"[Agent] Validation failed with {len(errors)} errors. (retry {state['retry_count']})")
    else:
        state["validation_errors"] = []
        if state.get("retry_count", 0) > 0:
            state["steps_log"].append({
                "type": "info",
                "message": "Validation passed after retry.",
            })

    return state
