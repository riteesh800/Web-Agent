# 🌐 Web Agent — Autonomous Browser & AI Assistant

A full-stack web application that combines **autonomous browser automation** (supporting **Google Chrome**, **Microsoft Edge**, and **Brave**) with a **multi-provider AI chatbot**. The browser agent opens a new tab in your browser, navigates websites, performs research/automation tasks, and returns structured results — which can then be discussed with the built-in AI assistant.

## Supported Browsers

| Browser | Status | Notes |
|---------|--------|-------|
| **Google Chrome** (Desktop) | ✅ Supported | Uses `chrome://inspect/#remote-debugging` |
| **Microsoft Edge** (Desktop) | ✅ Supported | Uses `edge://inspect/#remote-debugging` |
| **Brave** (Desktop) | ✅ Supported | Uses `brave://inspect/#remote-debugging` |
| **Mozilla Firefox / Safari / Samsung Internet / Mobile** | ❌ Not Supported | Friendly UI prompt advises switching to Chrome, Edge, or Brave |

## Features

- **Multi-Browser Automation** — Supports **Google Chrome**, **Microsoft Edge**, and **Brave** via CDP, automatically detecting the visitor's browser and showing simple step-by-step setup instructions.
- **New-Tab Execution on Enter** — Press `Enter` after typing a task to open a new tab in your same browser without disturbing the Web Agent UI or your existing tabs.
- **Multi-Provider AI Failover** — Automatically falls back between Gemini → Groq → OpenRouter if any provider hits rate limits or errors.
- **AI Chatbot** — Conversational assistant powered by Gemini, Groq & OpenRouter capable of discussing browser research results.
- **Live Streaming Logs** — Real-time SSE-based terminal showing browser agent activity.
- **Supabase + Local SQLite Persistence** — Uses Supabase PostgreSQL (`SUPABASE_URL` + key) when deployed, or local `task_history.db` offline.
- **Vercel + Local Browser Connector Ready** — Includes `vercel.json`, `api/index.py`, and CORS + Private Network Access headers so a Vercel-hosted frontend can connect to your local browser runner (`python bootstrap.py`).

## Tech Stack

| Layer | Technology |
|-------|-----------|
| Backend | Python, Starlette, Uvicorn |
| Browser Engine | browser-use (CDP), Google Chrome / Microsoft Edge / Brave |
| Database | Supabase (PostgreSQL REST) / SQLite fallback |
| AI Providers | Google Gemini, Groq, OpenRouter, OpenAI, Anthropic |
| Frontend | HTML, CSS, JavaScript |
| Deployment | Vercel (`api/index.py`), Supabase, Docker |

## Project Structure

```
├── bootstrap.py              # Entry point
├── dependencies.txt           # Python dependencies
├── .env                      # API keys (gitignored)
├── agent_core/
│   ├── navigation_driver.py   # Browser session management
│   ├── provider_failover.py   # Multi-LLM failover logic
│   └── stream_collector.py    # Log streaming handler
├── backend/
│   └── gateway.py             # Starlette API server & routes
├── core_config/
│   └── environment_loader.py  # Config & secret management
├── frontend/
│   ├── index.html             # Main UI
│   ├── styles/theme.css       # Dark theme stylesheet
│   └── scripts/orchestrator_ui.js  # Frontend logic
├── deployment/
│   ├── Dockerfile
│   ├── docker-compose.yml
│   └── launch_orchestrator.bat
└── qa_suite/                  # Unit tests
    ├── test_settings.py
    ├── test_fault_detection.py
    ├── test_failover_engine.py
    └── test_http_gateway.py
```

## Quick Start (Local)

1. **Install dependencies**
   ```bash
   pip install -r requirements.txt
   ```

2. **Configure API keys** — Add your keys to `.env`:
   ```env
   OPENROUTER_API_KEY=sk-or-v1-...
   GOOGLE_API_KEY=your-gemini-key
   GROQ_API_KEY=gsk_...
   ```

3. **Run the app**
   ```bash
   python bootstrap.py
   ```
   Opens automatically at `http://127.0.0.1:5000`

## Deploying to Vercel + Supabase

1. **Supabase Setup**:
   - Create a Supabase project and run [deployment/supabase_schema.sql](deployment/supabase_schema.sql) in the **Supabase SQL Editor**.
   - Copy your Project URL (`SUPABASE_URL`) and `service_role` or `anon` key (`SUPABASE_SERVICE_ROLE_KEY` or `SUPABASE_ANON_KEY`).

2. **Vercel Setup**:
   - Push this repo to GitHub and import it in Vercel (uses [vercel.json](vercel.json) and [api/index.py](api/index.py)).
   - Add Environment Variables in Vercel Project Settings:
     - `GOOGLE_API_KEY` / `GROQ_API_KEY` / `OPENROUTER_API_KEY`
     - `SUPABASE_URL`
     - `SUPABASE_SERVICE_ROLE_KEY`
     - Optional: `BROWSER_USE_API_KEY` (for Cloud Browser mode when no local browser connector is running).

3. **Using Your Own Chrome / Edge / Brave Browser with the Vercel Site**:
   - Because cloud servers cannot directly access ports on your personal laptop, run `python bootstrap.py` on your laptop as the Local Browser Connector (it runs at `http://127.0.0.1:5000` with CORS & Private Network Access enabled), allow your browser's local-network prompt if asked, and follow the step-by-step on-screen permission instructions.

## Docker

```bash
cd deployment
docker-compose up --build
```

## Running Tests

```bash
python -m qa_suite.run_verification
```

## License

This project is for educational and personal use.
