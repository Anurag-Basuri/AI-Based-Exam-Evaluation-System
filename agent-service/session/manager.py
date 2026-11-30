"""
Session manager for Agentic Exam Generation.
Handles state persistence, cold-start session restoration, and non-blocking graph execution.
"""

import asyncio
import copy
import logging
import time
import uuid
from typing import AsyncGenerator, Dict, Optional

from agent.generate_graph import build_generate_graph
from agent.nodes.retrieve import is_broad_topic
from agent.refine_graph import build_refine_graph
from agent.state import AgentState
from session.models import CreateSessionRequest, RestoreSessionRequest

logger = logging.getLogger(__name__)


async def _stream_graph_async(graph, state: AgentState) -> AsyncGenerator[dict, None]:
    """Run synchronous LangGraph .stream() off the event loop and yield node outputs as they arrive."""
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()

    def _worker():
        try:
            for item in graph.stream(state):
                loop.call_soon_threadsafe(queue.put_nowait, ("chunk", item))
        except Exception as err:
            loop.call_soon_threadsafe(queue.put_nowait, ("error", err))
        finally:
            loop.call_soon_threadsafe(queue.put_nowait, ("done", None))

    worker_task = asyncio.create_task(asyncio.to_thread(_worker))
    try:
        while True:
            kind, payload = await queue.get()
            if kind == "chunk":
                yield payload
            elif kind == "error":
                raise payload
            elif kind == "done":
                break
    finally:
        await worker_task


class SessionManager:
    def __init__(self):
        self.sessions: Dict[str, AgentState] = {}
        self.generate_graph = build_generate_graph()
        self.refine_graph = build_refine_graph()

    def create_session(self, req: CreateSessionRequest) -> str:
        """Initializes a new session state."""
        session_id = str(uuid.uuid4())

        self.sessions[session_id] = {
            "session_id": session_id,
            "classroom_id": req.classroom_id,
            "teacher_id": req.teacher_id,
            "config": req.config.model_dump(),
            "context_chunks": [],
            "used_doc_ids": [],
            "used_chunk_ids": [],
            "questions": [],
            "validation_errors": [],
            "retry_count": 0,
            "messages": [],
            "current_intent": None,
            "steps_log": [],
            "token_usage": {},
        }

        logger.info(f"[Session] Created session {session_id} for teacher {req.teacher_id}")
        return session_id

    def restore_session(self, session_id: str, req: RestoreSessionRequest) -> AgentState:
        """
        Restore a session from MongoDB snapshot if Python memory was wiped by a container restart,
        rehydrating relevant context chunks from ChromaDB so refinement continues seamlessly.
        """
        from rag.store import store

        existing = self.sessions.get(session_id)
        if existing:
            return existing

        selected_materials = req.config.get("selectedMaterials") or req.used_doc_ids or []
        topic = req.config.get("topicFocus") or req.config.get("title") or ""
        context_chunks: list[str] = []

        if req.classroom_id:
            try:
                if topic.strip() and not is_broad_topic(topic):
                    results = store.search(
                        req.classroom_id,
                        query=topic,
                        n_results=8,
                        doc_ids=selected_materials or None,
                        diverse_docs=True,
                    )
                else:
                    results = store.sample_diverse_chunks(
                        req.classroom_id,
                        n_results=8,
                        doc_ids=selected_materials or None,
                    )
                context_chunks = [
                    f"[Source: {r.get('metadata', {}).get('source', 'unknown')}"
                    + (
                        f" | Section: {r.get('metadata', {}).get('section_title')}"
                        if r.get("metadata", {}).get("section_title")
                        else ""
                    )
                    + f"]\n{r['text']}"
                    for r in results
                ]
            except Exception as err:
                logger.warning(f"[Session] Could not warm context while restoring {session_id}: {err}")

        restored_used_docs = (
            list(req.used_doc_ids)
            if req.used_doc_ids is not None
            else list(selected_materials)
        )
        restored_state: AgentState = {
            "session_id": session_id,
            "classroom_id": req.classroom_id,
            "teacher_id": req.teacher_id,
            "config": req.config,
            "context_chunks": context_chunks,
            "used_doc_ids": restored_used_docs,
            "used_chunk_ids": list(req.used_chunk_ids or []),
            "questions": list(req.draft or []),
            "validation_errors": [],
            "retry_count": 0,
            "messages": list(req.messages or []),
            "current_intent": None,
            "steps_log": [],
            "token_usage": {},
        }
        self.sessions[session_id] = restored_state
        logger.info(f"[Session] Restored session {session_id} ({len(req.draft)} questions)")
        return restored_state

    def get_session(self, session_id: str) -> Optional[AgentState]:
        return self.sessions.get(session_id)

    async def run_generate(self, session_id: str) -> AsyncGenerator[dict, None]:
        """Runs the GENERATE graph off the event loop and yields Server-Sent Events (SSE)."""
        state = self.sessions.get(session_id)
        if not state:
            yield {"event": "error", "data": "Session not found"}
            return

        yield {"event": "start", "data": "Starting exam generation pipeline"}

        run_state = copy.deepcopy(state)
        run_state["steps_log"] = []
        run_state["validation_errors"] = []
        run_state["retry_count"] = 0
        emitted_count = 0

        try:
            async for output in _stream_graph_async(self.generate_graph, run_state):
                for node_name, updated_state in output.items():
                    self.sessions[session_id] = copy.deepcopy(updated_state)
                    logs = list(updated_state.get("steps_log") or [])
                    for log in logs[emitted_count:]:
                        yield {"event": "step", "data": log}
                    emitted_count = len(logs)
                    yield {"event": "node_complete", "data": node_name}

            final_state = self.sessions[session_id]
            errors = final_state.get("validation_errors") or []
            questions = final_state.get("questions") or []
            if errors or not questions:
                err_msg = "; ".join(str(e) for e in errors) if errors else "No valid questions generated."
                yield {"event": "error", "data": err_msg}
                return

            yield {
                "event": "complete",
                "data": {
                    "questions": questions,
                    "used_doc_ids": final_state.get("used_doc_ids", []),
                    "used_chunk_ids": final_state.get("used_chunk_ids", []),
                },
            }

        except Exception as e:
            logger.error(f"[Session] Generate error: {e}")
            yield {"event": "error", "data": str(e)}

    async def run_refine(self, session_id: str, message: str) -> AsyncGenerator[dict, None]:
        """Runs the REFINE graph off the event loop with the teacher's new message."""
        state = self.sessions.get(session_id)
        if not state:
            yield {"event": "error", "data": "Session not found"}
            return

        pre_refine_questions = copy.deepcopy(state.get("questions") or [])
        state["messages"].append({
            "role": "teacher",
            "content": message,
            "timestamp": time.time(),
        })

        run_state = copy.deepcopy(state)
        run_state["steps_log"] = []
        run_state["validation_errors"] = []
        run_state["retry_count"] = 0
        emitted_count = 0

        yield {"event": "start", "data": "Processing refinement request"}

        try:
            async for output in _stream_graph_async(self.refine_graph, run_state):
                for node_name, updated_state in output.items():
                    self.sessions[session_id] = copy.deepcopy(updated_state)
                    logs = list(updated_state.get("steps_log") or [])
                    for log in logs[emitted_count:]:
                        yield {"event": "step", "data": log}
                    emitted_count = len(logs)
                    yield {"event": "node_complete", "data": node_name}

            final_state = self.sessions[session_id]
            errors = final_state.get("validation_errors") or []
            if errors:
                # Roll back partial corrupted draft on failure and report error rather than false success
                final_state["questions"] = pre_refine_questions
                yield {"event": "error", "data": "; ".join(str(e) for e in errors)}
                return

            self.sessions[session_id]["messages"].append({
                "role": "agent",
                "content": "Draft updated.",
                "timestamp": time.time(),
            })

            yield {
                "event": "complete",
                "data": {
                    "questions": final_state.get("questions", []),
                    "used_doc_ids": final_state.get("used_doc_ids", []),
                    "used_chunk_ids": final_state.get("used_chunk_ids", []),
                },
            }

        except Exception as e:
            state["questions"] = pre_refine_questions
            self.sessions[session_id] = state
            logger.error(f"[Session] Refine error: {e}")
            yield {"event": "error", "data": str(e)}


session_manager = SessionManager()
