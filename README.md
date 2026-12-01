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

## 📁 Project Structure

```text
├── bootstrap.py                     # Local entry point (starts server at 127.0.0.1:5000)
├── requirements.txt                 # Python dependencies
├── vercel.json                      # Vercel serverless routing & function config
├── .env.example                     # Sample environment variables
├── api/
│   └── index.py                     # Vercel ASGI entrypoint
├── agent_core/
│   ├── navigation_driver.py         # Browser detection, CDP attachment, coordinators & directives
│   ├── provider_failover.py         # Multi-LLM failover, handoff history & chatbot routing
│   ├── document_context.py          # .txt/.md document store & missing-info pause coordinator
│   ├── stream_collector.py          # SSE log queue handler
│   └── repl_helpers/
│       └── agent_helpers.py         # smart_click, dom_overview, inspect_visual_grid, popup helpers
├── backend/
│   └── gateway.py                   # Starlette routes (/api/run, /api/chat, /api/document, /api/keys, etc.)
├── core_config/
│   ├── environment_loader.py        # .env & secret management
│   ├── history_db.py                # SQLite + Supabase task/handoff persistence
│   └── supabase_store.py            # Supabase PostgREST client
├── frontend/
│   ├── index.html                   # Main split workspace UI
│   ├── styles/theme.css             # Dark theme styles
│   ├── scripts/orchestrator_ui.js   # UI state, SSE client, browser detection & chat logic
│   └── media/brand_mark.png         # App logo
├── deployment/
│   ├── supabase_schema.sql          # Supabase tables (task_history, handoff_history, attached_documents)
│   ├── Dockerfile
│   ├── docker-compose.yml
│   └── launch_orchestrator.bat      # Windows one-click launcher
└── qa_suite/                        # Verification & regression tests
```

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
