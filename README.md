# 🌐 Web Agent — Autonomous Browser & AI Orchestrator

A full-stack web application combining **autonomous browser automation** (for **Google Chrome**, **Microsoft Edge**, and **Brave**) with a **multi-provider AI chatbot**. The agent opens a new tab in your browser, navigates websites, fills forms from attached documents, handles visual pickers and OAuth popups, streams live logs, and lets you discuss the results with the built-in AI assistant.

---

## ✨ Features

- **Multi-Browser Automation (Chrome, Edge & Brave)** — Automatically detects your desktop browser and connects via CDP (`chrome://inspect/#remote-debugging`, `edge://inspect/#remote-debugging`, or `brave://inspect/#remote-debugging`). Unsupported browsers (Firefox, Safari, mobile browsers) get a clear notice while still allowing access to the AI Chatbot.
- **Open Browser, Background & Cloud Modes** — Run tasks in a dedicated new tab inside your already logged-in browser (without disturbing the Web Agent UI tab), in an isolated/headless Chromium window, or via Browser-Use Cloud (`BROWSER_USE_API_KEY`).
- **Document Context Sidebar (`.txt` / `.md` Form Filling)** — Upload a `.txt` or `.md` profile/document (up to 512 KB) in the left sidebar and toggle **"Use attached document to fill details"** ON/OFF (even mid-run). The agent matches fields semantically and never guesses missing values.
- **Interactive Pause & Resume (CAPTCHA & Missing Info)** — Automatically pauses and alerts you in the UI when a CAPTCHA/2FA challenge appears (**Done — Continue Task**) or when a form asks for info not in your attached document (**Continue** after you type it in the browser).
- **Tri-Engine AI Failover & Handoff** — Automatically falls back across **Google Gemini → Groq → OpenRouter** (plus OpenAI & Anthropic support) with step-history handoff so a switched model resumes seamlessly without restarting.
- **Smart Browser Helpers** — Built-in REPL helpers (`smart_click`, `dom_overview`, `inspect_visual_grid`, `wait_for_new_tab`, `dismiss_overlays`) for sticky headers, seat maps/calendars, and Google/SSO login popups.
- **AI Chatbot & Result Handoff** — Built-in AI Research Assistant with one-click **"Ask AI Chatbot About This Result"** to load browser findings directly into chat memory.
- **In-App API Key Manager** — Test and save API keys for OpenRouter, Google Gemini, Groq, OpenAI, and Anthropic right from the top bar.
- **Live Execution Stream & Controls** — Real-time SSE terminal, live active-model badge, `Enter` to run, instant **Stop** button, quick task templates, and **Recent Executions** history (latest 10 tasks).
- **Supabase + SQLite Persistence** — Stores task history, model handoff snapshots, and attached document state in Supabase PostgreSQL when configured, with automatic local SQLite (`task_history.db`) fallback.

---

## 🛠 Tech Stack

| Layer | Technology |
|-------|-----------|
| **Backend & API** | Python, Starlette, Uvicorn |
| **Browser Engine** | `browser-use` (CDP), Chrome / Edge / Brave |
| **AI Providers** | Google Gemini, Groq, OpenRouter, OpenAI, Anthropic |
| **Database** | Supabase (PostgreSQL REST) / SQLite (`task_history.db`) |
| **Frontend** | HTML, CSS, JavaScript (`marked.js`) |
| **Deployment** | Vercel (`api/index.py`, `vercel.json`), Supabase, Docker |

---

## 🏗️ Low-Level System Design

```mermaid
flowchart TB
    subgraph UI["Frontend (frontend/index.html + orchestrator_ui.js)"]
        BrowserUI["Browser Agent UI & SSE Terminal"]
        DocUI["Document Context Sidebar (.txt / .md)"]
        ChatUI["AI Chatbot & API Key Modal"]
    end

    subgraph Gateway["API Gateway (backend/gateway.py & api/index.py)"]
        CORS["LocalBridgeCorsMiddleware (CORS + Private Network Access)"]
        Routes["Starlette Routes: /api/run (SSE), /api/stop, /api/chat, /api/document, /api/keys, /api/history, /api/browser-status"]
    end

    subgraph AgentCore["Agent Core (agent_core/)"]
        TaskCoord["TaskExecutionCoordinator (Run/Stop Control)"]
        SessionMgr["BrowserSessionManager (navigation_driver.py)\nCDP Attached Tab | Isolated Chromium | Cloud"]
        Repl["REPL Helpers (agent_helpers.py)\nsmart_click, dom_overview, inspect_visual_grid"]
        PauseCoord["Pause Coordinators\nHumanVerificationCoordinator & MissingInfoCoordinator"]
        DocStore["AttachedDocumentStore (document_context.py)"]
        Failover["ResilientModelBridge (provider_failover.py)\nGemini -> Groq -> OpenRouter + ExecutionHandoffHistory"]
        LogStream["ConsoleLogCollector (stream_collector.py) -> SSE Queue"]
    end

    subgraph Storage["Config & Persistence (core_config/)"]
        Env["ConfigRegistry & VaultManager (.env / Env Vars)"]
        DB["TaskHistoryDatabase (history_db.py)"]
        Supa["SupabaseStore (PostgREST: task_history, handoff_history, attached_documents)"]
        SQLite["Local SQLite (task_history.db)"]
    end

    BrowserUI -->|"SSE /api/run & REST"| CORS
    DocUI -->|"POST/DELETE /api/document"| CORS
    ChatUI -->|"POST /api/chat & /api/keys"| CORS
    CORS --> Routes

    Routes --> TaskCoord
    Routes --> DocStore
    Routes --> Failover
    Routes --> DB

    TaskCoord --> SessionMgr
    SessionMgr --> Repl
    SessionMgr --> PauseCoord
    DocStore -.->|"Live Context Hook"| Failover
    Failover --> LogStream
    PauseCoord -.->|"Pause / Resume Events"| LogStream
    LogStream -.->|"SSE Stream"| BrowserUI

    Failover --> Env
    Failover -->|"Save Handoff"| DB
    DocStore -->|"Sync Doc State"| Supa
    DB -->|"Configured"| Supa
    DB -->|"Offline Fallback"| SQLite
```

### How It Works
- **Request & Streaming Layer**: The frontend connects to Starlette (`backend/gateway.py`, wrapped by `api/index.py` on Vercel) through `LocalBridgeCorsMiddleware`, enabling a cloud-hosted UI to talk to a local `python bootstrap.py` runner over CORS + Private Network Access. Tasks stream real-time logs, model switches, and pause alerts over SSE (`/api/run`).
- **Browser & Pause Coordination**: `BrowserSessionManager` attaches to your active Chrome/Edge/Brave tab via CDP (or launches isolated/cloud Chromium) and injects `agent_helpers.py` for resilient clicking and visual grid inspection. `HumanVerificationCoordinator` and `MissingInfoCoordinator` pause execution on CAPTCHAs or missing document fields until you click **Done** or **Continue** in the UI.
- **Failover & Persistence**: `ResilientModelBridge` routes calls across Gemini, Groq, and OpenRouter (plus OpenAI/Anthropic), trimming context or stripping screenshots when needed and saving step snapshots in `ExecutionHandoffHistory` so a fallback model continues seamlessly. `TaskHistoryDatabase` and `AttachedDocumentStore` persist state to Supabase via `SupabaseStore` or fall back to local SQLite (`task_history.db`).

---

## 💻 Run Locally

1. **Install dependencies**
   ```bash
   pip install -r requirements.txt
   ```

2. **Configure environment variables** — Copy `.env.example` to `.env` and add at least one AI provider key (`GOOGLE_API_KEY`, `GROQ_API_KEY`, `OPENROUTER_API_KEY`, `OPENAI_API_KEY`, or `ANTHROPIC_API_KEY`).

3. **Start the app**
   ```bash
   python bootstrap.py
   ```
   The app opens automatically at `http://127.0.0.1:5000` (on Windows, you can also run `deployment\launch_orchestrator.bat`).

---

## 🚀 Deploy to Vercel + Supabase

1. Run [deployment/supabase_schema.sql](deployment/supabase_schema.sql) in your **Supabase SQL Editor** to create the persistence tables.
2. Import this repository into **Vercel** and add your environment variables (`GOOGLE_API_KEY` / `GROQ_API_KEY` / `OPENROUTER_API_KEY`, `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`, and optionally `BROWSER_USE_API_KEY`).
3. To control your own desktop browser from the Vercel site, run `python bootstrap.py` locally as the **Local Browser Connector** and connect it in the UI banner.

---

## 🧪 Running Tests

```bash
python -m qa_suite.run_verification
```
