"""
Agent Service — FastAPI Application
Entry point for the Python microservice that powers AI exam generation and evaluation.
"""

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from config import AGENT_HOST, AGENT_PORT, get_available_providers, CHROMA_PERSIST_DIR
from llm_factory import get_llm, probe_all_providers, reset_llm_cache, LLMProviderExhaustedError
from rag.embedder import process_and_store_document
from session.models import CreateSessionRequest, RestoreSessionRequest, SendMessageRequest
from session.manager import session_manager
from routers.evaluate import router as evaluate_router

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("agent-service")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup and shutdown logic."""
    logger.info("🚀 Agent Service starting...")
    logger.info(f"📂 ChromaDB persist dir: {CHROMA_PERSIST_DIR}")

    # Log available providers
    providers = get_available_providers()
    for p in providers:
        status = "✅ configured" if p["configured"] else "⬜ not configured"
        logger.info(f"   LLM [{p['name']}] {p['model']} — {status}")

    configured_count = sum(1 for p in providers if p["configured"])
    if configured_count == 0:
        logger.warning("⚠️  No LLM providers configured! Set at least one API key in .env")
    else:
        logger.info(f"   {configured_count} provider(s) ready in fallback chain")

    yield

    logger.info("Agent Service shutting down.")


app = FastAPI(
    title="AI Exam Agent Service",
    description="LangGraph-powered exam generation and evaluation agent",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:8000",
        "http://localhost:5173",
        "http://localhost:3000",
        "https://ai-based-exam-evaluation-system.onrender.com",
        "https://ai-based-exam-evaluation-system.vercel.app"
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(evaluate_router, prefix="/api/v1/ai", tags=["Evaluate"])


class HealthResponse(BaseModel):
    status: str
    uptime_seconds: float
    providers: list[dict]
    active_provider: Optional[str] = None
    error: Optional[str] = None

_start_time = time.time()

@app.get("/health", response_model=HealthResponse)
async def health_check(probe: bool = False):
    """Health check endpoint with LLM provider status. Pass ?probe=true for live API probes."""
    error = None
    active = None

    if probe:
        probe_results = await asyncio.to_thread(probe_all_providers)
        healthy_targets = [r["target"] for r in probe_results if r.get("status") == "healthy"]
        if healthy_targets:
            active = healthy_targets[0]
        else:
            error = "; ".join(f"{r['target']}: {r.get('status')}" for r in probe_results) or "No LLM providers configured."
    else:
        try:
            _, provider_name = get_llm()
            active = provider_name
        except LLMProviderExhaustedError as e:
            error = str(e)

    providers = get_available_providers()
    all_blocked = bool(providers) and all(
        (not p["configured"]) or p.get("status") in ("quota_exhausted", "auth_error", "model_unavailable")
        for p in providers
    )
    if all_blocked:
        active = None
        status = "degraded"
        if not error:
            error = "All configured LLM providers are blocked (quota/auth/model error)."
    else:
        status = "healthy" if active else "degraded"

    return HealthResponse(
        status=status,
        uptime_seconds=round(time.time() - _start_time, 2),
        providers=providers,
        active_provider=active,
        error=error,
    )


@app.post("/providers/reset")
async def reset_providers():
    """Clear provider cooldowns and probe the live fallback chain."""
    reset_llm_cache(clear_cooldowns=True)
    probe_results = await asyncio.to_thread(probe_all_providers)
    healthy = [r for r in probe_results if r.get("status") == "healthy"]
    if not healthy:
        raise HTTPException(
            status_code=503,
            detail={
                "message": "No working LLM providers found during live probe.",
                "results": probe_results,
            },
        )
    return {
        "status": "ok",
        "active_provider": healthy[0]["target"],
        "results": probe_results,
    }


class EmbedRequest(BaseModel):
    classroom_id: str
    doc_id: str
    file_url: str
    original_name: str

@app.post("/embed")
async def embed_document(req: EmbedRequest):
    """Embed a document into ChromaDB for RAG retrieval."""
    try:
        result = await process_and_store_document(
            req.classroom_id, req.doc_id, req.file_url, req.original_name
        )
        return result
    except Exception as e:
        logger.error(f"Embed failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

class DeleteEmbedRequest(BaseModel):
    classroom_id: str
    doc_id: Optional[str] = None

@app.delete("/embed")
async def delete_embedding(req: DeleteEmbedRequest):
    """Remove a document's embeddings (or entire classroom collection) from ChromaDB."""
    from rag.store import store
    try:
        if req.doc_id:
            await asyncio.to_thread(store.delete_document, req.classroom_id, req.doc_id)
        else:
            await asyncio.to_thread(store.delete_collection, req.classroom_id)
        return {"status": "success"}
    except Exception as e:
        logger.error(f"Delete embed failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


class HydrateRequest(BaseModel):
    classroom_id: str
    documents: list[dict] = Field(default_factory=list)


@app.post("/hydrate")
async def hydrate_classroom(req: HydrateRequest):
    """Restore precomputed chunks and embeddings into ChromaDB from persisted MongoDB records."""
    import asyncio
    from rag.store import store
    try:
        restored = await asyncio.to_thread(
            store.hydrate_from_precomputed, req.classroom_id, req.documents
        )
        return {"status": "success", "restored_chunks": restored}
    except Exception as e:
        logger.error(f"Hydrate failed for classroom {req.classroom_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/embed/stats/{classroom_id}")
async def embedding_stats(classroom_id: str):
    """Inspect ChromaDB chunk counts and indexed doc_ids for a classroom."""
    from rag.store import store
    try:
        return await asyncio.to_thread(store.get_collection_stats, classroom_id)
    except Exception as e:
        logger.error(f"Stats failed for classroom {classroom_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


from sse_starlette.sse import EventSourceResponse
import json

@app.post("/sessions")
async def create_session(req: CreateSessionRequest):
    """Create a new agent session."""
    try:
        session_id = session_manager.create_session(req)
        return {"status": "success", "session_id": session_id}
    except Exception as e:
        logger.error(f"Session creation failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/sessions/{session_id}/generate/stream")
async def stream_generate(session_id: str):
    """Stream the generation process via SSE."""
    
    async def event_generator():
        async for event in session_manager.run_generate(session_id):
            yield {
                "event": event["event"],
                "data": json.dumps(event["data"]) if isinstance(event["data"], (dict, list)) else event["data"]
            }
            
    return EventSourceResponse(event_generator())

@app.post("/sessions/{session_id}/message")
async def send_message(session_id: str, req: SendMessageRequest):
    """Refine session based on a message from the teacher."""
    
    async def event_generator():
        async for event in session_manager.run_refine(session_id, req.content):
            yield {
                "event": event["event"],
                "data": json.dumps(event["data"]) if isinstance(event["data"], (dict, list)) else event["data"]
            }
            
    return EventSourceResponse(event_generator())

@app.get("/sessions/{session_id}")
async def get_session(session_id: str):
    """Get current session state and draft."""
    state = session_manager.get_session(session_id)
    if not state:
        raise HTTPException(status_code=404, detail="Session not found")

    return {
        "session_id": state["session_id"],
        "draft": state.get("questions", []),
        "messages": state.get("messages", []),
        "used_doc_ids": state.get("used_doc_ids", []),
        "used_chunk_ids": state.get("used_chunk_ids", []),
    }


@app.post("/sessions/{session_id}/restore")
async def restore_session(session_id: str, req: RestoreSessionRequest):
    """Restore an in-memory session snapshot from MongoDB after a service restart."""
    try:
        state = await asyncio.to_thread(session_manager.restore_session, session_id, req)
        return {
            "status": "success",
            "session_id": state["session_id"],
            "draft": state.get("questions", []),
            "used_doc_ids": state.get("used_doc_ids", []),
            "used_chunk_ids": state.get("used_chunk_ids", []),
        }
    except Exception as e:
        logger.error(f"Session restore failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "main:app",
        host=AGENT_HOST,
        port=AGENT_PORT,
        reload=False,
        log_level="info",
    )
