"""
Configuration for the Agent Service.
Loads environment variables, model defaults, and RAG tuning parameters.
"""

import os
from dotenv import load_dotenv

load_dotenv()

AGENT_HOST: str = os.getenv("AGENT_SERVICE_HOST", "0.0.0.0")
AGENT_PORT: int = int(os.getenv("AGENT_SERVICE_PORT", "8001"))
NODE_BACKEND_URL: str = os.getenv("NODE_BACKEND_URL", "http://localhost:8000")
INTERNAL_API_KEY: str = os.getenv("INTERNAL_API_KEY", "")

CHROMA_PERSIST_DIR: str = os.getenv("CHROMA_PERSIST_DIR", "./chroma_data")
EMBEDDING_MODEL: str = os.getenv("EMBEDDING_MODEL", "all-MiniLM-L6-v2")
HF_API_KEY: str = os.getenv("HF_API_KEY", "")
LLM_TEMPERATURE: float = float(os.getenv("LLM_TEMPERATURE", "0.3"))
LLM_MAX_TOKENS: int = int(os.getenv("LLM_MAX_TOKENS", "4096"))
LLM_REQUEST_TIMEOUT: float = float(os.getenv("LLM_REQUEST_TIMEOUT", "22.0"))

# Per-provider primary model overrides (optional)
GROQ_MODEL: str = os.getenv("GROQ_MODEL", "qwen/qwen3.8-27b")
CEREBRAS_MODEL: str = os.getenv("CEREBRAS_MODEL", "gpt-oss-120b")
OPENROUTER_MODEL: str = os.getenv("OPENROUTER_MODEL", "openrouter/free")
HF_MODEL: str = os.getenv("HF_MODEL", "Qwen/Qwen3.8-27B")

# RAG chunking & retrieval tuning
# 850 chars fits safely inside all-MiniLM-L6-v2's 256-WordPiece-token window (~900-1000 prose chars).
CHUNK_SIZE: int = int(os.getenv("CHUNK_SIZE", "850"))
CHUNK_OVERLAP: int = int(os.getenv("CHUNK_OVERLAP", "140"))
RAG_DISTANCE_THRESHOLD: float = float(os.getenv("RAG_DISTANCE_THRESHOLD", "0.65"))
EMBEDDING_BATCH_SIZE: int = int(os.getenv("EMBEDDING_BATCH_SIZE", "16"))


def get_available_providers() -> list[dict]:
    """Return configured providers along with primary model and live runtime state."""
    from llm_factory import get_provider_statuses
    return get_provider_statuses()
