<h1 align="center">AI-Based Exam Evaluation System</h1>

<p align="center">
  <a href="./LICENSE"><img src="https://img.shields.io/badge/License-MIT-blue.svg" alt="License: MIT" /></a>
  <a href="https://react.dev/"><img src="https://img.shields.io/badge/React-19-61DAFB?logo=react&logoColor=white" alt="React 19" /></a>
  <a href="https://vitejs.dev/"><img src="https://img.shields.io/badge/Vite-7-646CFF?logo=vite&logoColor=white" alt="Vite 7" /></a>
  <a href="https://nodejs.org/"><img src="https://img.shields.io/badge/Node.js-18+-339933?logo=nodedotjs&logoColor=white" alt="Node.js 18+" /></a>
  <a href="https://expressjs.com/"><img src="https://img.shields.io/badge/Express-5-000000?logo=express&logoColor=white" alt="Express 5" /></a>
  <a href="https://www.mongodb.com/"><img src="https://img.shields.io/badge/MongoDB-8-47A248?logo=mongodb&logoColor=white" alt="MongoDB" /></a>
  <a href="https://fastapi.tiangolo.com/"><img src="https://img.shields.io/badge/FastAPI-0.115+-009688?logo=fastapi&logoColor=white" alt="FastAPI" /></a>
  <a href="https://www.langchain.com/langgraph"><img src="https://img.shields.io/badge/LangGraph-Agent-1C3C3C?logo=langchain&logoColor=white" alt="LangGraph" /></a>
  <a href="https://tailwindcss.com/"><img src="https://img.shields.io/badge/Tailwind_CSS-4-06B6D4?logo=tailwindcss&logoColor=white" alt="Tailwind CSS 4" /></a>
</p>

<p align="center">
  A microservice-driven examination and automated assessment platform for educators and students. It pairs a <b>LangGraph conversational AI agent</b> for drafting exams from uploaded classroom materials with a <b>Hybrid Dense + BM25 Strict-RAG evaluation pipeline</b> for transparent, source-grounded subjective grading.
</p>

<p align="center">
  <a href="https://ai-based-exam-evaluation-system.vercel.app"><b>🌐 Live Demo</b></a> •
  <a href="#-getting-started"><b>🚀 Getting Started</b></a> •
  <a href="#-api-guide"><b>📡 API Guide</b></a> •
  <a href="#-contributing"><b>🤝 Contributing</b></a> •
  <a href="./LICENSE"><b>📄 License</b></a>
</p>

---

## 📑 Table of Contents

- [Core Features](#-core-features)
- [How It Works](#-how-it-works)
- [System Design Principles](#-system-design-principles)
- [AI Architecture Deep Dive](#-ai-architecture-deep-dive)
- [Tech Stack](#-tech-stack)
- [Project Layout](#-project-layout)
- [API Guide](#-api-guide)
- [Getting Started](#-getting-started)
- [Deployment](#-deployment)
- [Contributing](#-contributing)
- [License](#-license)

---

## ✨ Core Features

### 🤖 Smart AI Integration
* **Conversational Exam Generation:** Upload classroom materials in **PDF, DOCX, DOC, PPTX, PPT, or TXT** format (up to 10 MB per file). Chat with the LangGraph agent via real-time SSE streams to draft MCQ + subjective exams from selected materials and iteratively refine questions, difficulty, and marks.
* **Three-Tier Strict-RAG Evaluation:** Subjective answers are evaluated against retrieved study chunks (`strict_rag` for AI/material-grounded exams), teacher reference answers (`reference_only`), or general coherence (`ungrounded` only when neither exists), returning marks, justification, source citations (`used_docs`), and a verbatim `grounded_quote`.
* **Resilient Multi-Provider Fallback:** Automatically rotates across free-tier and hosted inference endpoints (**Groq**, **OpenRouter**, **Cerebras**, and **HuggingFace Inference Router**) with thread-safe circuit-breaker cooldowns, `<think>` tag stripping, JSON schema validation, and a Node-side heuristic fallback if all external AI providers are unreachable.

### 🎓 Classroom, Question Bank & Exam Management
* **Classroom Hub:** Teachers create classrooms with auto-generated **8-character alphanumeric join codes**, share invite previews, approve/reject student join requests, upload/delete/re-embed course materials, and generate signed raw download URLs.
* **Question Bank & Exam Builder:** Manage reusable MCQ and subjective questions with difficulty levels and tags, bulk-import questions, reorder via drag-and-drop (`@hello-pangea/dnd`), duplicate drafts, or build exams step-by-step.
* **Full Exam Lifecycle Control:** Exams transition through **Draft → Scheduled/Active → Live → Completed** (and support **Cancelled**, **End Now**, **Extend Time**, and search-code regeneration), while submissions progress through **In-Progress → Evaluating → Evaluated → Published** (gated until teacher release or optional auto-publish).

### 🛡️ Proctoring, Analytics, Disputes & Security
* **Exam Proctoring & Resilience:** Live countdown timer clamped cleanly against both exam duration and scheduled `endTime`, debounced answer autosave with generation guards, fullscreen enforcement, and violation logging with automatic submission upon threshold breach or expiry.
* **AI Provenance & Grade Overrides:** Teachers inspect per-question AI insights (strict mode, provider, citations, fallback notice), adjust marks/remarks, publish single results or entire exams in bulk, and export profiles, exam histories, and grade sheets as CSV.
* **Real-Time Issue Resolution:** Students can raise evaluation, technical, or question disputes against submissions; teachers track issues with private internal notes, single/bulk resolve workflows, and live Socket.IO notifications.
* **Secure Access & Analytics:** Email/password auth with bcrypt hashing, mandatory email verification flows, Google OAuth sign-in, rotating JWT access/refresh tokens in `HttpOnly` cookies, and Recharts score-distribution analytics.

---

## 🔄 How It Works

### Authentication & Verification Flow
Users authenticate via native email/password registration or Google OAuth. Native accounts receive verification emails and can request password resets; active sessions use rotating short-lived access tokens and `HttpOnly` refresh cookies.

```mermaid
flowchart LR
    Start([Login / Signup]) --> AuthChoice{Method}
    AuthChoice -->|Email & Password| Native[Validate & Hash Password]
    AuthChoice -->|Google SSO| OAuth[Verify Google ID Token]
    Native --> Token[Issue JWT + Refresh Cookie]
    OAuth --> Token
    Token --> Dashboard([Student / Teacher Dashboard])
```

### Exam & Evaluation Lifecycle
Every exam and student submission follows strict state and ownership transitions enforced on the backend:

```mermaid
stateDiagram-v2
    direction LR
    Draft --> Active: Teacher Publishes
    Draft --> Cancelled: Discard / Cancel
    Active --> Evaluating: Student Submits / Auto-Submit
    Evaluating --> Evaluated: BullMQ / AI Worker Completes
    Evaluated --> Published: Teacher Publishes (or Auto-Publish)
```

---

## ⚙️ System Design Principles

* **Microservice API Gateway:** The Express 5 backend handles authentication, role-based access control, validation (`express-validator`), Cloudinary storage, MongoDB persistence, and SSE proxying, delegating LLM + vector workloads to the detached Python/FastAPI `agent-service`.
* **Asynchronous Evaluation Queue:** Submissions enqueue background evaluation jobs via **BullMQ** (backed by **Upstash Redis** when configured, falling back automatically to an in-memory queue for local development), allowing instant API responses and concurrent question grading.
* **Persistent Hybrid Vector Hydration:** Extracted chunks and dense embeddings (`sentence-transformers/all-MiniLM-L6-v2` via HuggingFace Inference Router) are persisted in MongoDB (`MaterialKnowledge`) alongside local **ChromaDB** collections. After cold restarts, `agent-service` auto-hydrates missing vectors from Node's internal endpoint (`/api/internal/knowledge/:classroomId`).
* **Distributed Rate Limiting & Caching:** Granular Upstash Redis token-bucket/sliding-window limiters protect global routes, auth/email triggers, exam submissions, AI evaluations, and exports (failing open when Redis is unconfigured), paired with Upstash/node-cache caching.
* **Real-Time Room Events:** **Socket.IO** emits authenticated, room-scoped updates for evaluation completion (`submission-updated`), exam updates (`exam-created`, `exam-updated`, `exam-deleted`), material status (`material-updated`), and disputes (`new-issue`, `issue-update`, `issues-updated`, `issue-deleted`).

---

## 🧠 AI Architecture Deep Dive

### 1. LangGraph Exam Drafting & Refinement Workflow
Exam creation runs as two compiled **LangGraph** state machines with SSE step streaming (`start`, `step`, `node_complete`, `complete`, `error`) and MongoDB session recovery:

```mermaid
flowchart TD
    T[Teacher opens AI Generator] --> C[Configure: title, counts, difficulty, materials]
    C --> S[POST /api/v1/agent/sessions]
    S --> G[GET SSE /sessions/:id/generate/stream]

    subgraph GENERATE["GENERATE Graph (LangGraph)"]
        G1[Retrieve Node] -->|"Hybrid Dense + BM25<br/>from ChromaDB"| G2[Generate Node]
        G2 -->|"LLM drafts JSON<br/>from retrieved chunks"| G3[Format Output Node]
        G3 -->|"Validate schema & bounds"| G4{Valid?}
        G4 -->|No, retry with feedback| G2
        G4 -->|Yes| G5[Return Draft & Provenance]
    end

    G --> G1
    G5 --> D[Draft appears in Chat UI]

    D --> R[Teacher sends refinement message]
    R --> M[POST /api/v1/agent/sessions/:id/message]

    subgraph REFINE["REFINE Graph (LangGraph)"]
        R1[Parse Intent Node] -->|"Zero-token RegEx match?"| R2{Simple Edit?}
        R2 -->|"Yes (title/marks/swap)"| R3[Direct State Update]
        R2 -->|"No (complex instruction)"| R4[Apply Changes Node]
        R3 --> R5[Format Output Node]
        R4 --> R5
    end

    M --> R1
    R5 --> D

    D --> SAVE[POST /api/v1/agent/sessions/:id/save]
    SAVE --> EXAM[Persists Questions + Exam in MongoDB]
```

### 2. Multi-Provider & Multi-Model Fallback Chain
`agent-service/llm_factory.py` orchestrates an ordered catalog with explicit HTTP timeouts, zero SDK retries (to avoid blocking during outages), and per-target cooldowns:
* **Groq:** `qwen/qwen3.8-27b`, `openai/gpt-oss-120b`, `openai/gpt-oss-20b`
* **OpenRouter:** `openrouter/free`, `google/gemma-4-31b-it:free`
* **Cerebras:** `gpt-oss-120b`, `qwen-3.8-27b`
* **HuggingFace Inference Router:** `Qwen/Qwen3.8-27B`, `google/gemma-4-31B-it`

Transient failures (`5xx`/timeouts), rate limits (`429`), quota exhaustion (`402`), auth errors (`401`/`403`), and retired models (`404`) place only the affected `provider:model` target on timed cooldowns while keeping healthy fallbacks active.

### 3. Hybrid Strict-RAG Pipeline
* **Document Ingestion (`rag/loader.py`):** Streams files from Cloudinary with magic-byte verification and extracts structured Markdown from PDF (`pymupdf4llm`), DOCX/DOC (`python-docx`, `legacy-doc`), PPTX/PPT (`python-pptx`, `olefile`), and TXT without local OCR/PyTorch overhead (designed to run comfortably inside a 512 MB container).
* **Structure-Aware Chunking (`rag/chunker.py`):** Splits along headings, slide boundaries, paragraphs, and sentences (`CHUNK_SIZE=850`, `CHUNK_OVERLAP=140`) while keeping fenced code blocks and Markdown tables intact with hierarchical breadcrumbs.
* **Hybrid Retrieval & Grading (`rag/store.py` & `routers/evaluate.py`):** Embeds chunks via HuggingFace Inference Router (`all-MiniLM-L6-v2`), combines ChromaDB cosine search (`RAG_DISTANCE_THRESHOLD=0.65`) with pure-Python **BM25 lexical reranking** and document diversity sampling, and automatically falls back to pure BM25 lexical scoring if dense query embeddings fail.

```mermaid
flowchart TD
    SUB[Student Submits Exam] --> Q[BullMQ / Queue Job]
    Q --> MCQ{MCQ Questions?}
    MCQ -->|Yes| SCORE[Score MCQs Deterministically]

    Q --> SUBJ{Subjective Questions?}
    SUBJ -->|Yes| RAG[Hybrid Strict-RAG Retrieval]

    RAG --> FILTER{Exam Type?}
    FILTER -->|Manual Exam| F1["Filter by selected classroom materials"]
    FILTER -->|AI-Generated Exam| F2["Filter by session used_doc_ids"]

    F1 --> CONTEXT[Inject retrieved context + teacher policy]
    F2 --> CONTEXT

    CONTEXT --> LLM["LLM Evaluates<br/>(Groq → OpenRouter → Cerebras → HF)"]
    LLM --> PARSE{Finite Score JSON?}
    PARSE -->|Yes| EXTRACT["Extract score, review & grounded_quote"]
    PARSE -->|No / Unreachable| FALLBACK["Node Heuristic Fallback<br/>(Flagged for Teacher Review)"]

    EXTRACT --> AGG[Aggregate Total Marks]
    FALLBACK --> AGG
    SCORE --> AGG

    AGG --> SAVE["Save Submission: evaluated (or auto-published)"]
    SAVE --> NOTIFY["Socket.IO: submission-updated"]
```

---

## 🛠️ Tech Stack

* **Frontend:** React 19, Vite 7, Tailwind CSS 4, React Router 7, Recharts 3, Framer Motion, `@hello-pangea/dnd`, Lucide React, Socket.IO Client, `@react-oauth/google`, `@vercel/analytics`, `@vercel/speed-insights`.
* **Backend API Gateway:** Node.js 18+, Express 5, Mongoose 8 (MongoDB Atlas), Socket.IO 4, BullMQ, Upstash Redis (`@upstash/redis`, `@upstash/ratelimit`, `ioredis`), `node-cache`, Cloudinary, Multer, Nodemailer, Google Auth Library, `json2csv`.
* **AI Microservice:** Python 3.11+ (`python:3.12-slim` in Docker), FastAPI, Uvicorn, SSE-Starlette, LangGraph, LangChain (`langchain-core`, `langchain-openai`), ChromaDB, PyMuPDF (`pymupdf`, `pymupdf4llm`), `python-docx`, `python-pptx`, `olefile`, `legacy-doc`.

---

## 📂 Project Layout

```text
AI-Based-Exam-Evaluation-System/
├── client/                         # React 19 + Vite 7 Frontend
│   ├── src/
│   │   ├── components/             # UI primitives, forms, question editors, charts, AgentChat
│   │   ├── context/                # AuthContext, SocketContext, ThemeContext
│   │   ├── hooks/                  # useAuth, useExamLogic, useAgentSession, useSocket, useTheme
│   │   ├── pages/                  # Auth pages + student/ & teacher/ portals
│   │   ├── routes/                 # AppRoutes, ProtectedRoutes
│   │   ├── services/               # Axios api client, studentServices, teacherServices, apiServices
│   │   └── utils/                  # Token & CSV export helpers
│   ├── vercel.json                 # Vercel SPA rewrite configuration
│   └── vite.config.js
│
├── server/                         # Node.js + Express 5 Backend
│   ├── src/
│   │   ├── controllers/            # Auth, Classroom, Exam, Question, Submission, Issue, Agent, Teacher, Student
│   │   ├── middlewares/            # JWT auth, CORS, Upstash rate limiters, Multer/Cloudinary uploads, validation
│   │   ├── models/                 # User, Classroom, MaterialKnowledge, Question, Exam, Submission, Issue, AgentSession
│   │   ├── routes/                 # /api/v1 domain routers + /api/internal hydration router
│   │   ├── services/               # Auth, Email, Cache, Cloudinary, Evaluation, Exam, JobQueue, Knowledge, Export
│   │   ├── socket/                 # Authenticated Socket.IO initialization & room authorization
│   │   ├── utils/                  # ApiError, ApiResponse, asyncHandler, googleAuth
│   │   ├── app.js                  # Express middleware & route wiring
│   │   ├── db.js                   # MongoDB & Cloudinary configuration
│   │   └── server.js               # HTTP server, Socket.IO & graceful shutdown
│   └── package.json
│
├── agent-service/                  # Python + FastAPI AI Microservice
│   ├── agent/                      # LangGraph generate_graph, refine_graph, state & nodes/
│   ├── prompts/                    # Exam generation, refinement & strict-RAG evaluation prompts
│   ├── rag/                        # loader.py, chunker.py, embedder.py & store.py (Hybrid Dense + BM25)
│   ├── routers/                    # evaluate.py (/api/v1/ai/evaluate)
│   ├── session/                    # In-memory SSE session manager & Pydantic models
│   ├── config.py                   # Model defaults, RAG chunking & service configuration
│   ├── llm_factory.py              # Multi-provider fallback chain & circuit-breaker cooldowns
│   ├── main.py                     # FastAPI app (/health, /embed, /hydrate, /sessions, /providers/reset)
│   ├── Dockerfile                  # python:3.12-slim container image
│   └── requirements.txt
│
├── render.yaml                     # Render deployment blueprint for backend
├── LICENSE                         # MIT License
└── Readme.md
```

---

## 📡 API Guide

The Node.js backend exposes RESTful endpoints under `/api/v1` (alongside `/api/health`, `/api/v1/health`, and internal `/api/internal/*`). Protected endpoints accept an `Authorization: Bearer <token>` header or `HttpOnly` auth cookies.

### 🔑 Auth (`/api/v1/auth`)
| Method | Endpoint | Description | Auth |
| :--- | :--- | :--- | :---: |
| `POST` | `/register` | Register a student or teacher account | ❌ |
| `POST` | `/login` | Authenticate with email/username & password | ❌ |
| `POST` | `/google-login` | Authenticate via Google OAuth ID token | ❌ |
| `POST` | `/logout` | Invalidate session & clear auth cookies | ✅ |
| `POST` | `/refresh-token` | Rotate access & refresh JWT tokens | ❌ |
| `POST` | `/verify-email` | Verify user email using token | ❌ |
| `POST` | `/resend-verification` | Re-send verification email | ✅ |
| `POST` | `/forgot-password` | Request password-reset email | ❌ |
| `POST` | `/reset-password` | Reset password with token | ❌ |

### 🏫 Classrooms (`/api/v1/classrooms`)
| Method | Endpoint | Description | Role |
| :--- | :--- | :--- | :---: |
| `POST` | `/` | Create a classroom with an 8-char alphanumeric join code | Teacher |
| `GET` | `/my` | List classrooms for the current user | Any |
| `GET` | `/preview/:joinCode` | Preview classroom details before joining | Any |
| `POST` | `/join` | Request to join a classroom using join code | Student |
| `POST` | `/:id/approve/:studentId` | Approve a pending student request | Teacher |
| `POST` | `/:id/reject/:studentId` | Reject a pending student request | Teacher |
| `POST` | `/:id/materials` | Upload material (PDF/DOCX/DOC/PPTX/PPT/TXT) & embed | Teacher |
| `POST` | `/:id/materials/:materialId/re-embed` | Re-trigger chunking & vector embedding | Teacher |
| `GET` | `/:id/materials/:materialId/download` | Generate signed raw download URL | Any |
| `PUT` | `/:id/join-code` | Regenerate classroom join code | Teacher |

### 📝 Questions (`/api/v1/questions`) & Exams (`/api/v1/exams`)
| Method | Endpoint | Description | Role |
| :--- | :--- | :--- | :---: |
| `POST` | `/questions/create` | Create a reusable MCQ or subjective question | Teacher |
| `GET` | `/questions/my` | List teacher's question bank (`q`, `type`, `page`, `limit`) | Teacher |
| `POST` | `/questions/bulk` | Bulk-create questions from array payload | Teacher |
| `POST` | `/exams/create` | Create a new exam draft | Teacher |
| `GET` | `/exams/my` / `/exams/all` | List exams with derived live/scheduled status | Teacher / Any |
| `GET` | `/exams/stats` | Get exam status counts for teacher dashboard | Teacher |
| `GET` | `/exams/search/:code` | Look up an active exam by share code | Student |
| `POST` | `/exams/:id/publish` | Publish a draft exam to active/scheduled | Teacher |
| `PATCH` | `/exams/:id/questions/set` | Replace exam question set (`questionIds`) | Teacher |
| `PATCH` | `/exams/:id/reorder` | Reorder questions inside a draft exam | Teacher |
| `POST` | `/exams/:id/duplicate` | Clone an exam into a new draft | Teacher |
| `POST` | `/exams/:id/end-now` / `/cancel` | End a live exam immediately or cancel scheduled exam | Teacher |
| `PATCH` | `/exams/:id/extend` | Extend active exam deadline | Teacher |

### 📥 Submissions, Grading & Disputes (`/api/v1/submissions`, `/api/v1/issues`)
| Method | Endpoint | Description | Role |
| :--- | :--- | :--- | :---: |
| `POST` | `/submissions/start` | Start an exam attempt & initialize timer | Student |
| `PATCH` | `/submissions/:id/answers` | Auto-save in-progress answers & review flags | Student |
| `POST` | `/submissions/:id/violation` | Log a fullscreen/tab-switch proctoring violation | Student |
| `POST` | `/submissions/submit` (`/:id/submit`) | Submit exam & enqueue BullMQ evaluation | Student |
| `GET` | `/submissions/results/:id` | Get published breakdown & citations for student | Student |
| `GET` | `/submissions/exam/:id` / `/teacher/:id` | List exam submissions / inspect grading detail | Teacher |
| `POST` | `/submissions/:id/evaluate-auto` | Trigger Strict-RAG AI evaluation | Teacher |
| `PUT` | `/submissions/:id/evaluate` / `PATCH /:id/override` | Save teacher grades or override AI marks | Teacher |
| `POST` | `/submissions/:id/publish` / `/exam/:examId/publish-all` | Publish individual or all exam results | Teacher |
| `GET` | `/submissions/exam/:id/export` | Export exam submissions & grades to CSV | Teacher |
| `POST` | `/issues/create` | Raise a dispute against a submission | Student |
| `PATCH` | `/issues/:id/resolve` / `POST /issues/bulk-resolve` | Resolve one or multiple student disputes | Teacher |

### 🤖 AI Agent & Microservice Endpoints
| Service | Endpoint | Description | Auth / Role |
| :--- | :--- | :--- | :---: |
| Node (`/api/v1/agent`) | `POST /sessions` | Create a persistent LangGraph agent session | Teacher |
| Node (`/api/v1/agent`) | `GET /sessions/:sessionId/generate/stream` | Stream exam generation progress via SSE | Teacher |
| Node (`/api/v1/agent`) | `POST /sessions/:sessionId/message` | Stream conversational draft refinement via SSE | Teacher |
| Node (`/api/v1/agent`) | `POST /sessions/:sessionId/save` | Convert finalized draft into Questions + Exam | Teacher |
| Node (`/api/internal`) | `GET /knowledge/:classroomId` | Return persisted chunks & vectors for Chroma hydration | `x-internal-key` |
| Python (`agent-service`) | `GET /health` (`?probe=true`) | Service uptime & live LLM provider statuses | Internal |
| Python (`agent-service`) | `POST /providers/reset` | Clear cooldowns & re-probe configured providers | Internal |
| Python (`agent-service`) | `POST /embed`, `DELETE /embed`, `POST /hydrate` | Ingest documents, clear collections & hydrate vectors | Internal |
| Python (`agent-service`) | `POST /api/v1/ai/evaluate` | Execute Strict-RAG subjective evaluation | Internal |

---

## 🚀 Getting Started

### 1. Prerequisites
* **Node.js** `>= 18.0.0` (Node 18/20/22 supported)
* **Python** `3.11+` (`3.12` used in Docker)
* **MongoDB** (local instance or MongoDB Atlas cluster)
* **Cloudinary** account (for classroom study material storage)
* At least one **LLM API key**: **Groq**, **OpenRouter**, **Cerebras**, or **HuggingFace Inference Router**
* *(Optional)* **Upstash Redis** (for distributed rate limiting, response caching, and BullMQ persistence; falls back automatically to in-memory cache/queue and fail-open limits in local dev) & **SMTP** credentials (for email verification & password resets)

### 2. Backend Setup (`server/`)
```bash
cd server
npm install
```

Create `server/.env`:
```env
PORT=8000
NODE_ENV=development

# Database & Auth
MONGODB_URI=mongodb+srv://<user>:<pass>@<cluster>/<db>
ACCESS_TOKEN_SECRET=replace_with_long_random_secret
REFRESH_TOKEN_SECRET=replace_with_long_random_secret
ACCESS_TOKEN_EXPIRY=15m
REFRESH_TOKEN_EXPIRY=7d
GOOGLE_CLIENT_ID=<your_google_oauth_client_id>

# CORS & Frontend
FRONTEND_URL=http://localhost:5173
CORS_ORIGINS=http://localhost:5173

# Microservice Bridge
AGENT_SERVICE_URL=http://127.0.0.1:8001
INTERNAL_API_KEY=<shared_secret_matching_agent_service>

# Cloudinary (required for study material uploads)
CLOUDINARY_CLOUD_NAME=<cloud_name>
CLOUDINARY_API_KEY=<api_key>
CLOUDINARY_API_SECRET=<api_secret>

# Optional Upstash Redis (Caching, Rate Limiting & BullMQ)
UPSTASH_REDIS_REST_URL=
UPSTASH_REDIS_REST_TOKEN=
UPSTASH_REDIS_URL=

# Optional Email (Verification & Password Resets)
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_SECURE=false
SMTP_USER=
SMTP_PASS=
EMAIL_FROM=

# Optional Evaluation & Exam Tuning
EVAL_MAX_CONCURRENT=3
EVAL_TIMEOUT_MS=30000
EVAL_MAX_RETRIES=1
EVAL_RETRY_DELAY_MS=1000
EXAM_LOCK_WINDOW=15
```

Start the backend server:
```bash
npm run dev
```

### 3. Agent Microservice Setup (`agent-service/`)
```bash
cd agent-service
python -m venv venv
# Windows: venv\Scripts\activate
# macOS/Linux: source venv/bin/activate
pip install -r requirements.txt
```

Copy `agent-service/.env.example` to `agent-service/.env` and configure your keys:
```env
GROQ_API_KEY=<your_groq_api_key>
OPENROUTER_API_KEY=<your_openrouter_api_key>
CEREBRAS_API_KEY=<your_cerebras_api_key>
HF_API_KEY=<your_huggingface_api_key>

AGENT_SERVICE_HOST=0.0.0.0
AGENT_SERVICE_PORT=8001
NODE_BACKEND_URL=http://localhost:8000
INTERNAL_API_KEY=<shared_secret_matching_server>

CHROMA_PERSIST_DIR=./chroma_data
EMBEDDING_MODEL=all-MiniLM-L6-v2
RAG_DISTANCE_THRESHOLD=0.65
```

Start the AI microservice:
```bash
python -m uvicorn main:app --host 0.0.0.0 --port 8001 --reload
```

### 4. Frontend Setup (`client/`)
```bash
cd client
npm install
```

Create `client/.env`:
```env
VITE_API_BASE_URL=http://localhost:8000
VITE_GOOGLE_CLIENT_ID=<your_google_oauth_client_id>
```

Start the development server:
```bash
npm run dev
```

### 5. Build & Verification Commands
```bash
# Client lint & production bundle
npm --prefix client run lint
npm --prefix client run build

# Agent service bytecode compile check (PowerShell / Bash)
python -m py_compile agent-service/main.py agent-service/llm_factory.py agent-service/config.py
```

---

## 🌍 Deployment

* **Frontend (`client/`):** Deployed to **Vercel** (`client/vercel.json` handles client-side SPA rewrites).
* **Backend (`server/`):** Configured via [`render.yaml`](./render.yaml) on **Render** (`rootDir: server`, `npm install`, `npm start`).
* **AI Agent (`agent-service/`):** Containerized via [`agent-service/Dockerfile`](./agent-service/Dockerfile) (`python:3.12-slim`, exposing port `8001`, lightweight dependencies without PyTorch for 512 MB RAM plans).

Ensure environment variables across Vercel, Render, and the `agent-service` container stay synchronized (especially `FRONTEND_URL`, `AGENT_SERVICE_URL`, `NODE_BACKEND_URL`, and `INTERNAL_API_KEY`).

---

## 🤝 Contributing

Contributions, bug reports, and improvements are welcome!

1. **Fork** this repository.
2. **Create a feature branch** (`git checkout -b feature/your-feature`).
3. **Commit** your changes cleanly.
4. **Push** to your branch (`git push origin feature/your-feature`).
5. **Open a Pull Request** describing what changed and how you verified it.

---

## 📝 License

This project is licensed under the **MIT License** — see the [LICENSE](./LICENSE) file for full details.

<p align="center">
  Built with ❤️ for better education.
</p>
