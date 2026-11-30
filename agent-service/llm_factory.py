"""
LLM Factory with resilient multi-provider & multi-model fallback chain,
circuit-breaker cooldowns (for 402/404/429/timeout isolation),
reasoning-tag stripping, and unified JSON invocation helpers.
"""

from dataclasses import dataclass
import json
import logging
import os
import re
import threading
import time
from typing import Any, Awaitable, Callable, Optional, Tuple

import httpx
from langchain_core.language_models.chat_models import BaseChatModel

from config import (
    CEREBRAS_MODEL,
    GROQ_MODEL,
    HF_MODEL,
    LLM_MAX_TOKENS,
    LLM_REQUEST_TIMEOUT,
    LLM_TEMPERATURE,
    NODE_BACKEND_URL,
    OPENROUTER_MODEL,
)

logger = logging.getLogger(__name__)


class LLMProviderExhaustedError(Exception):
    """Raised when no LLM providers are available or functioning."""
    pass


@dataclass(frozen=True)
class ProviderTarget:
    provider: str
    env_var: str
    model: str
    base_url: str


def _build_target_catalog() -> list[ProviderTarget]:
    """Ordered fallback chain of (provider, env_var, model, base_url)."""
    raw_specs = [
        # Primary Groq models (verified live free-tier chat/JSON endpoints)
        ("groq", "GROQ_API_KEY", GROQ_MODEL, "https://api.groq.com/openai/v1"),
        ("groq", "GROQ_API_KEY", "openai/gpt-oss-120b", "https://api.groq.com/openai/v1"),
        ("groq", "GROQ_API_KEY", "openai/gpt-oss-20b", "https://api.groq.com/openai/v1"),
        # OpenRouter free router & reliable :free fallback model
        ("openrouter", "OPENROUTER_API_KEY", OPENROUTER_MODEL, "https://openrouter.ai/api/v1"),
        ("openrouter", "OPENROUTER_API_KEY", "google/gemma-4-31b-it:free", "https://openrouter.ai/api/v1"),
        # Cerebras (active when account credits/quota are available)
        ("cerebras", "CEREBRAS_API_KEY", CEREBRAS_MODEL, "https://api.cerebras.ai/v1"),
        ("cerebras", "CEREBRAS_API_KEY", "qwen-3.8-27b", "https://api.cerebras.ai/v1"),
        # HuggingFace Inference Router (active when HF monthly credits are available)
        ("huggingface", "HF_API_KEY", HF_MODEL, "https://router.huggingface.co/v1"),
        ("huggingface", "HF_API_KEY", "google/gemma-4-31B-it", "https://router.huggingface.co/v1"),
    ]
    seen: set[tuple[str, str]] = set()
    targets: list[ProviderTarget] = []
    for provider, env_var, model, base_url in raw_specs:
        key = (provider, model)
        if key not in seen and model:
            seen.add(key)
            targets.append(ProviderTarget(provider=provider, env_var=env_var, model=model, base_url=base_url))
    return targets


_THINK_TAG_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_LOCK = threading.RLock()
_cached_llm: Optional[Tuple[BaseChatModel, str]] = None  # stores (llm, target_label)
_target_health: dict[str, dict[str, Any]] = {}
_target_cooldowns: dict[str, dict[str, Any]] = {}


def _target_id(provider: str, model: str) -> str:
    return f"{provider}:{model}"


def _classify_failure(err: Exception) -> Tuple[str, float]:
    """
    Classify provider failures into (status_label, cooldown_seconds) so dead/402/404
    endpoints are isolated cleanly without burning request latency.
    """
    msg = str(err or "").lower()
    status_code = getattr(err, "status_code", None)

    if status_code in (401, 403) or any(tok in msg for tok in ("401", "403", "invalid_api_key", "authentication", "unauthorized")):
        return "auth_error", 1800.0
    if status_code == 402 or any(tok in msg for tok in ("402", "payment_required", "pre-paid credits", "insufficient_quota", "billing", "credit balance", "spend limit")):
        return "quota_exhausted", 1800.0
    if status_code == 404 or any(tok in msg for tok in ("404", "model_not_found", "model_not_supported", "does not exist", "decommissioned", "deprecated")):
        return "model_unavailable", 3600.0
    if status_code == 429 or any(tok in msg for tok in ("429", "rate limit", "rate_limit", "too many requests")):
        return "rate_limited", 60.0
    if status_code in (500, 502, 503, 504) or any(tok in msg for tok in ("timeout", "timed out", "connect", "getaddrinfo", "network", "502", "503", "504", "overloaded")):
        return "transient_error", 25.0
    if "json" in msg or "valid" in msg or "empty" in msg:
        # Bad output format from a single completion shouldn't blacklist the whole model long-term
        return "format_glitch", 5.0
    return "error", 20.0


def _record_success(target: ProviderTarget) -> None:
    tid = _target_id(target.provider, target.model)
    with _LOCK:
        _target_cooldowns.pop(tid, None)
        entry = _target_health.setdefault(tid, {"successes": 0, "failures": 0})
        entry["status"] = "healthy"
        entry["format_glitch_streak"] = 0
        entry["last_error"] = None
        entry["last_checked"] = time.time()
        entry["successes"] += 1


def _record_failure(target: ProviderTarget, err: Exception) -> Tuple[str, float]:
    tid = _target_id(target.provider, target.model)
    label, base_cd = _classify_failure(err)
    now = time.monotonic()

    with _LOCK:
        entry = _target_health.setdefault(tid, {"successes": 0, "failures": 0})
        entry["failures"] += 1
        if label == "format_glitch":
            fg_streak = int(entry.get("format_glitch_streak", 0)) + 1
            entry["format_glitch_streak"] = fg_streak
            streak = fg_streak
        else:
            entry["format_glitch_streak"] = 0
            prev_cd = _target_cooldowns.get(tid, {})
            streak = int(prev_cd.get("streak", 0)) + 1

        # Exponential backoff on repeated rate-limits/glitches, fixed cooldown on 402/404
        cooldown = min(300.0, base_cd * (2 ** min(streak - 1, 2))) if label in ("rate_limited", "transient_error") else base_cd
        if label == "format_glitch" and streak == 1:
            cooldown = 0.0

        entry["status"] = label
        entry["last_error"] = str(err)[:220]
        entry["last_checked"] = time.time()

        if cooldown > 0:
            _target_cooldowns[tid] = {"until": now + cooldown, "label": label, "streak": streak}

    return label, cooldown


def _is_on_cooldown(target: ProviderTarget) -> bool:
    tid = _target_id(target.provider, target.model)
    with _LOCK:
        cd = _target_cooldowns.get(tid)
        if not cd:
            return False
        if time.monotonic() >= cd["until"]:
            _target_cooldowns.pop(tid, None)
            return False
        return True


def _build_llm(provider: str, api_key: str, model: Optional[str] = None) -> BaseChatModel:
    """
    Instantiate a LangChain ChatOpenAI client with explicit timeout and max_retries=0
    so fallback switching happens immediately instead of blocking inside SDK retries.
    """
    from langchain_openai import ChatOpenAI

    resolved_model = model
    if not resolved_model:
        defaults = {
            "groq": GROQ_MODEL,
            "cerebras": CEREBRAS_MODEL,
            "openrouter": OPENROUTER_MODEL,
            "huggingface": HF_MODEL,
        }
        if provider not in defaults:
            raise ValueError(f"Unknown LLM provider: {provider}")
        resolved_model = defaults[provider]

    base_urls = {
        "groq": "https://api.groq.com/openai/v1",
        "cerebras": "https://api.cerebras.ai/v1",
        "openrouter": "https://openrouter.ai/api/v1",
        "huggingface": "https://router.huggingface.co/v1",
    }
    if provider not in base_urls:
        raise ValueError(f"Unknown LLM provider: {provider}")

    kwargs: dict[str, Any] = {
        "model": resolved_model,
        "api_key": api_key,
        "base_url": base_urls[provider],
        "temperature": LLM_TEMPERATURE,
        "max_tokens": LLM_MAX_TOKENS,
        "timeout": httpx.Timeout(LLM_REQUEST_TIMEOUT, connect=5.0),
        "max_retries": 0,
    }
    if provider == "openrouter":
        kwargs["default_headers"] = {
            "HTTP-Referer": NODE_BACKEND_URL or "http://localhost:8000",
            "X-Title": "AI-Based Exam Evaluation System",
        }

    return ChatOpenAI(**kwargs)


def _iter_active_candidates() -> list[Tuple[ProviderTarget, str]]:
    """
    Return configured (ProviderTarget, api_key) pairs prioritizing:
      1) Any target NOT currently on cooldown (sticky cached provider/model first)
      2) Remaining transient/rate-limited targets ONLY if zero ready targets exist
         (confirmed 404/401/402 targets remain skipped unless everything else failed).
    """
    catalog = _build_target_catalog()
    configured: list[Tuple[ProviderTarget, str]] = []
    for tgt in catalog:
        api_key = (os.getenv(tgt.env_var) or "").strip()
        if api_key:
            configured.append((tgt, api_key))

    if not configured:
        return []

    ready = [(tgt, key) for tgt, key in configured if not _is_on_cooldown(tgt)]

    with _LOCK:
        cached_label = _cached_llm[1] if _cached_llm else None

    if cached_label:
        cached_provider = cached_label.split(":", 1)[0]
        ready.sort(
            key=lambda pair: (
                0 if _target_id(pair[0].provider, pair[0].model) == cached_label
                else (1 if pair[0].provider == cached_provider else 2)
            )
        )

    if ready:
        return ready

    # Emergency fallback if all targets are in temporary cooldown (e.g. burst 429):
    # try non-permanent targets first, then everything configured.
    with _LOCK:
        soft = [
            (tgt, key)
            for tgt, key in configured
            if _target_health.get(_target_id(tgt.provider, tgt.model), {}).get("status")
            not in ("model_unavailable", "auth_error", "quota_exhausted")
        ]
    return soft if soft else configured


def get_llm_with_fallback(skip_health_check: bool = False) -> Tuple[BaseChatModel, str]:
    """
    Try each configured candidate target in priority order.
    Returns (llm_instance, target_label) e.g. (llm, "groq:qwen/qwen3.8-27b").
    """
    global _cached_llm
    candidates = _iter_active_candidates()
    if not candidates:
        raise LLMProviderExhaustedError("No LLM API keys configured. Set at least one provider key in .env.")

    errors = []
    for target, api_key in candidates:
        label = _target_id(target.provider, target.model)
        try:
            llm = _build_llm(target.provider, api_key, target.model)
            if not skip_health_check:
                llm.invoke("Respond with OK")
                _record_success(target)
                with _LOCK:
                    _cached_llm = (llm, label)
            logger.info(f"[LLM] Selected provider target: {label}")
            return llm, label
        except Exception as e:
            kind, _ = _record_failure(target, e)
            msg = f"{label} ({kind}): {type(e).__name__}: {e}"
            logger.warning(f"[LLM] Target {label} failed — {msg}")
            errors.append(msg)

    error_summary = "\n".join(f"  * {err}" for err in errors)
    raise LLMProviderExhaustedError(f"All configured LLM providers failed:\n{error_summary}")


def get_llm_lazy() -> Tuple[BaseChatModel, str]:
    """Defer actual HTTP check until real invocation (fast startup / zero idle token burn)."""
    return get_llm_with_fallback(skip_health_check=True)


def get_llm() -> Tuple[BaseChatModel, str]:
    """
    Returns an active cached LLM instance (or selects the best non-cooldown candidate).
    """
    global _cached_llm
    with _LOCK:
        if _cached_llm is not None:
            llm, label = _cached_llm
            provider, _, model = label.partition(":")
            tgt = ProviderTarget(provider=provider, env_var="", model=model, base_url="")
            if not _is_on_cooldown(tgt):
                return llm, label
            _cached_llm = None

    llm, label = get_llm_lazy()
    with _LOCK:
        _cached_llm = (llm, label)
    return llm, label


def reset_llm_cache(clear_cooldowns: bool = True):
    """Clear sticky LLM cache and optionally reset circuit-breaker cooldowns."""
    global _cached_llm
    with _LOCK:
        _cached_llm = None
        if clear_cooldowns:
            _target_cooldowns.clear()
            _target_health.clear()


def get_provider_statuses() -> list[dict]:
    """Return structured status for each primary provider (safe to expose via /health)."""
    catalog = _build_target_catalog()
    seen_providers: dict[str, list[ProviderTarget]] = {}
    for tgt in catalog:
        seen_providers.setdefault(tgt.provider, []).append(tgt)

    now = time.monotonic()
    statuses: list[dict] = []
    with _LOCK:
        for provider, targets in seen_providers.items():
            primary = targets[0]
            configured = bool((os.getenv(primary.env_var) or "").strip())
            target_reports = []
            best_state = "not_configured" if not configured else "ready"

            if configured:
                ready_count = 0
                for tgt in targets:
                    tid = _target_id(tgt.provider, tgt.model)
                    health = _target_health.get(tid, {})
                    cd = _target_cooldowns.get(tid)
                    cd_remaining = max(0, round(cd["until"] - now)) if cd else 0
                    st = health.get("status", "ready")
                    if cd_remaining == 0 and st != "healthy":
                        st = "ready"
                    if cd_remaining == 0:
                        ready_count += 1
                    target_reports.append({
                        "model": tgt.model,
                        "status": st,
                        "cooldown_seconds": cd_remaining,
                        "last_error": health.get("last_error"),
                    })
                if ready_count == 0 and target_reports:
                    best_state = target_reports[0]["status"]
                elif any(r["status"] == "healthy" for r in target_reports):
                    best_state = "healthy"

            statuses.append({
                "name": provider,
                "model": primary.model,
                "configured": configured,
                "status": best_state,
                "targets": target_reports,
            })

    return statuses


def probe_all_providers() -> list[dict]:
    """
    Actively probe one request against each primary configured model to report live
    connectivity/quota status without leaking secrets. Uses tiny 8-token request.
    """
    global _cached_llm
    catalog = _build_target_catalog()
    results = []
    first_healthy: Optional[Tuple[BaseChatModel, str]] = None

    for tgt in catalog:
        api_key = (os.getenv(tgt.env_var) or "").strip()
        if not api_key:
            continue
        label = _target_id(tgt.provider, tgt.model)
        t0 = time.monotonic()
        try:
            llm = _build_llm(tgt.provider, api_key, tgt.model)
            msg = httpx.post(
                f"{tgt.base_url}/chat/completions",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                    **({"HTTP-Referer": NODE_BACKEND_URL or "http://localhost:8000", "X-Title": "AI Exam System"} if tgt.provider == "openrouter" else {}),
                },
                json={"model": tgt.model, "messages": [{"role": "user", "content": "OK"}], "max_tokens": 8, "temperature": 0.0},
                timeout=10.0,
            )
            elapsed_ms = round((time.monotonic() - t0) * 1000)
            if msg.status_code >= 400:
                raise RuntimeError(f"HTTP {msg.status_code}: {msg.text[:160]}")
            _record_success(tgt)
            if first_healthy is None:
                first_healthy = (llm, label)
            results.append({"target": label, "status": "healthy", "latency_ms": elapsed_ms})
        except Exception as err:
            elapsed_ms = round((time.monotonic() - t0) * 1000)
            kind, cd = _record_failure(tgt, err)
            results.append({
                "target": label,
                "status": kind,
                "latency_ms": elapsed_ms,
                "cooldown_seconds": int(cd),
                "error": str(err)[:180],
            })

    if first_healthy is not None:
        with _LOCK:
            _cached_llm = first_healthy

    return results


def extract_message_text(response: Any) -> str:
    """
    Safely extract text content from a LangChain AIMessage or string, stripping
    <think>...</think> blocks and falling back to reasoning_content if content is empty.
    """
    if response is None:
        return ""
    if isinstance(response, str):
        text = response
    else:
        content = getattr(response, "content", "")
        if isinstance(content, list):
            # Multi-part content blocks occasionally returned by some OpenRouter models
            parts = []
            for block in content:
                if isinstance(block, dict) and block.get("text"):
                    parts.append(str(block["text"]))
                elif isinstance(block, str):
                    parts.append(block)
            text = "\n".join(parts)
        else:
            text = str(content or "")

        if not text.strip():
            extra = getattr(response, "additional_kwargs", None) or {}
            text = str(extra.get("reasoning_content") or extra.get("reasoning") or "")

    return _THINK_TAG_RE.sub("", text).strip()


def parse_json_from_text(text: str) -> Any:
    """Extract JSON from LLM text output, handling reasoning tags, markdown fences, and prose."""
    cleaned = _THINK_TAG_RE.sub("", text or "").strip()

    if "```" in cleaned:
        fence_lines: list[str] = []
        in_fence = False
        for line in cleaned.splitlines():
            if line.strip().startswith("```"):
                in_fence = not in_fence
                continue
            if in_fence:
                fence_lines.append(line)
        if fence_lines:
            candidate = "\n".join(fence_lines).strip()
            try:
                return json.loads(candidate)
            except json.JSONDecodeError:
                pass
        else:
            lines = [l for l in cleaned.splitlines() if not l.strip().startswith("```")]
            cleaned = "\n".join(lines).strip()

    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass

    start = cleaned.find("{")
    end = cleaned.rfind("}") + 1
    if start >= 0 and end > start:
        try:
            return json.loads(cleaned[start:end])
        except json.JSONDecodeError:
            pass

    start = cleaned.find("[")
    end = cleaned.rfind("]") + 1
    if start >= 0 and end > start:
        try:
            arr = json.loads(cleaned[start:end])
            return {"questions": arr}
        except json.JSONDecodeError:
            pass

    raise ValueError(f"Could not extract valid JSON from LLM output: {cleaned[:300]}")


def _is_response_format_error(err: Exception) -> bool:
    msg = str(err or "").lower()
    return any(tok in msg for tok in ("response_format", "json_object", "json_schema", "structured output"))


def invoke_sync_with_rotation(
    fn: Optional[Callable[[BaseChatModel, str], Any]] = None,
    *,
    messages: Any = None,
    prefer_json_mode: bool = True,
    validator: Optional[Callable[[Any], Any]] = None,
) -> Tuple[Any, str]:
    """
    Execute a synchronous LLM callback OR structured JSON message invocation with
    circuit-breaker tracking and automatic fallback across all configured targets.
    """
    global _cached_llm
    candidates = _iter_active_candidates()
    if not candidates:
        raise LLMProviderExhaustedError("No LLM providers configured.")

    errors: list[str] = []
    for target, api_key in candidates:
        label = _target_id(target.provider, target.model)
        try:
            llm = _build_llm(target.provider, api_key, target.model)
            if fn is not None:
                res = fn(llm, label)
            else:
                res = _invoke_sync_json_once(llm, messages, prefer_json_mode, validator)

            _record_success(target)
            with _LOCK:
                _cached_llm = (llm, label)
            return res, label
        except Exception as err:
            kind, _ = _record_failure(target, err)
            msg = f"{label} ({kind}): {type(err).__name__}: {err}"
            logger.warning(f"[LLM Rotation] Target {label} failed — {msg}")
            errors.append(msg)

    raise LLMProviderExhaustedError("All configured LLM providers failed:\n" + "\n".join(errors))


def _invoke_sync_json_once(
    llm: BaseChatModel,
    messages: Any,
    prefer_json_mode: bool,
    validator: Optional[Callable[[Any], Any]],
) -> Any:
    raw_resp = None
    if prefer_json_mode:
        try:
            raw_resp = llm.bind(response_format={"type": "json_object"}).invoke(messages)
        except Exception as err:
            if not _is_response_format_error(err):
                raise
            logger.info(f"[LLM] Model rejected response_format=json_object; retrying plain completion.")
    if raw_resp is None:
        raw_resp = llm.invoke(messages)

    parsed = parse_json_from_text(extract_message_text(raw_resp))
    return validator(parsed) if validator else parsed


async def invoke_async_with_rotation(
    fn: Optional[Callable[[BaseChatModel, str], Awaitable[Any]]] = None,
    *,
    messages: Any = None,
    prefer_json_mode: bool = True,
    validator: Optional[Callable[[Any], Any]] = None,
) -> Tuple[Any, str]:
    """Async counterpart to invoke_sync_with_rotation for FastAPI async routes."""
    global _cached_llm
    candidates = _iter_active_candidates()
    if not candidates:
        raise LLMProviderExhaustedError("No LLM providers configured.")

    errors: list[str] = []
    for target, api_key in candidates:
        label = _target_id(target.provider, target.model)
        try:
            llm = _build_llm(target.provider, api_key, target.model)
            if fn is not None:
                res = await fn(llm, label)
            else:
                res = await _invoke_async_json_once(llm, messages, prefer_json_mode, validator)

            _record_success(target)
            with _LOCK:
                _cached_llm = (llm, label)
            return res, label
        except Exception as err:
            kind, _ = _record_failure(target, err)
            msg = f"{label} ({kind}): {type(err).__name__}: {err}"
            logger.warning(f"[LLM Async Rotation] Target {label} failed — {msg}")
            errors.append(msg)

    raise LLMProviderExhaustedError("All configured LLM providers failed:\n" + "\n".join(errors))


async def _invoke_async_json_once(
    llm: BaseChatModel,
    messages: Any,
    prefer_json_mode: bool,
    validator: Optional[Callable[[Any], Any]],
) -> Any:
    raw_resp = None
    if prefer_json_mode:
        try:
            raw_resp = await llm.bind(response_format={"type": "json_object"}).ainvoke(messages)
        except Exception as err:
            if not _is_response_format_error(err):
                raise
            logger.info(f"[LLM] Model rejected response_format=json_object; retrying plain async completion.")
    if raw_resp is None:
        raw_resp = await llm.ainvoke(messages)

    parsed = parse_json_from_text(extract_message_text(raw_resp))
    return validator(parsed) if validator else parsed
