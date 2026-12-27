# ApplAI

**Automated job application pipeline for AI/ML/Data Science roles.**

Scrapes job boards, scores relevance with LLMs, generates tailored CVs and cover letters, and collects ready-to-apply packages in a private dashboard for human review. For Greenhouse, Ashby, Lever, Personio, Recruitee and JOIN forms, Claude prepares every answer and a userscript in your own browser fills the form. You check it and click submit yourself: the system never submits, never logs into anything as you, and stores no passwords.

## Architecture

Two ways to run it:
- **Claude as the brain (remote).** Claude scores jobs and writes the documents through the [MCP server](mcp_server/README.md), connected to claude.ai as a custom connector. ApplAI does the rest: scraping, dedup, the database, LaTeX compilation and the dashboard. A Claude Code scheduled task runs the batch five times a day, and everything lives on an always-on host, so it works from any device with no laptop needed. See [`deploy/README.md`](deploy/README.md).
- **Standalone (local).** n8n triggers the phases every 12 hours, and ApplAI scores with Gemini and writes with Claude through their APIs. This is the diagram below.

<p align="center">
  <img src="docs/architecture.svg" alt="ApplAI Architecture" width="800"/>
</p>

## Pipeline Flow

<p align="center">
  <img src="docs/pipeline-flow.svg" alt="Pipeline Flow" width="700"/>
</p>

## Features

- **Multi-source scraping** — Bundesagentur für Arbeit (keyword search over all German postings, full descriptions), a **company watchlist** that reads the public job boards (Greenhouse, Lever, Ashby, SmartRecruiters, Personio, Recruitee, Workable) of companies you pick, Arbeitnow (Germany), EnglishJobs.de (English-speaking jobs in Germany), Remotive and RemoteOK (global remote), and Adzuna (DE/AE/NL/CH, optional API key), with an extensible scraper base class
- **Jobs from anywhere else** — through the MCP server, Claude adds jobs you paste, finds on the web or receives in LinkedIn, StepStone, Indeed or XING job alert emails. LinkedIn links are read from LinkedIn's public job page when it allows it; ApplAI never logs in to LinkedIn.
- **LLM-powered scoring** — Gemini 2.5 Flash (free tier) or Groq as Tier 1 scorer; configurable threshold (default 6.0/10)
- **AI keyword pre-filter** — Jobs without AI/ML keywords in title or description are auto-skipped before LLM scoring, saving API quota
- **Document generation** — Anthropic API tailors a LaTeX CV and a LaTeX cover letter, both compiled to PDF
- **Pending folder workflow** — Documents generated into `.pending/{app_id}/`, moved to `{country}/{company}/{role}/` once you applied, deleted when you dismiss the job
- **Dashboard** — One page for phone and computer: applications waiting for you (score, reasoning, job link, PDFs) with **Applied**, **Not for me** and **Job gone**, postings found closed set apart (checked daily after a scrape), interviews and offers, recent status changes, and every application with its history
- **Form filling** — For postings on Greenhouse, Ashby, Lever, Personio, Recruitee and JOIN (you log in to JOIN yourself), also when they come through Arbeitnow, ApplAI reads the form's questions from the ATS's public API or hosted application page and Claude answers all of them, salary included (researched for the company and city, never below your floor). If a form asks for answers without AI, its open questions are left to you. **Fill & open** in the dashboard opens the form, and the ApplAI userscript (Tampermonkey on a computer, the Userscripts app in Safari on an iPhone) fills it in your browser. Salary, notice period, start date, demographic questions and consent to future contact are filled only when the form requires them. You submit; the userscript sees the confirmation and ApplAI records the application as sent
- **Discord notifications** — One message per run with the new applications and a link to the dashboard
- **Security-first design** — 5-stage JD sanitizer, LaTeX safety checks, Ed25519 Discord signature verification, parameterized SQL
- **n8n orchestration** — 12-hour cron workflow triggers all pipeline phases via HTTP
- **Natural writing style** — Strict anti-AI-slop rules in prompts (no em dashes, no "leverage/spearheaded/synergy", direct tone)
- **Feedback loop** — Learns from the jobs you apply to and the ones you mark "Not for me" ("Job gone" doesn't count): extracts title/country/role preferences and injects them into future scoring prompts
- **Skipped jobs digest** — Periodic Discord digest of recently skipped jobs with Rescue buttons to recover false negatives
- **Keyword filter suggestions** — Analyzes rescued jobs to suggest new keywords for the AI pre-filter
- **Country-based output** — Documents saved in `{country}/{company}/{role}/` matching your existing job applications folder structure
- **Dual LLM provider support** — Anthropic (production) or Groq (testing) for document generation, selectable via env var

## Tech Stack

| Layer | Technology |
|-------|-----------|
| Orchestration | n8n 1.91.3 (self-hosted) |
| API | FastAPI + Uvicorn |
| Scoring (Tier 1) | Gemini 2.5 Flash / Groq (Llama 3.3 70B) |
| Documents (Tier 2) | Anthropic API (Claude Sonnet) |
| CV Compilation | pdflatex (texlive) |
| Cover Letters | pdflatex (texlive) |
| Database | SQLite |
| Dashboard | One static HTML page served by FastAPI |
| Notifications | Discord Bot API |
| Security | Ed25519 signatures, bleach, JD sanitizer |
| Container | Docker Compose |

## Quick Start

### Prerequisites

- Docker and Docker Compose
- API keys: Google AI (Gemini), Anthropic, Discord bot token
- A LaTeX CV template (`.tex` file) and a LaTeX cover letter template (`.tex` file)
- A profile summary (`profile_summary.md` in your working directory) — used for both scoring and document generation

### Setup

```bash
git clone https://github.com/Saad-Driouech/applai.git
cd applai

# Configure
cp config/.env.example config/.env
# Edit config/.env with your API keys and paths, and set APPLAI_API_KEY:
python -c "import secrets; print(secrets.token_urlsafe(32))"

# Start services
docker compose up -d --build

# Verify setup
chmod +x scripts/verify-setup.sh
./scripts/verify-setup.sh

# Open n8n, create the owner account, then add a Header Auth credential named
# "ApplAI API key" (Name: X-API-Key, Value: your APPLAI_API_KEY) and import
# n8n/workflows/pipeline.json via the UI
open http://localhost:5678
```

The dashboard at http://localhost:8000 asks for the API key once per browser and then uses a login cookie. On the remote host it is reachable over Tailscale only ([`deploy/`](deploy/README.md)).

### Discord Setup

1. Create a Discord application at [discord.com/developers](https://discord.com/developers/applications)
2. Create a bot, copy the token to `DISCORD_BOT_TOKEN`
3. Copy the application's public key to `DISCORD_PUBLIC_KEY`
4. Invite the bot to your server with the Send Messages permission
5. For the Rescue buttons in the skipped-jobs digest, set the Interactions Endpoint URL to your public URL + `/discord/interactions`
   - On the remote host it's the stable `https://hooks.<your-domain>/discord/interactions`; Caddy exposes only that path ([`deploy/`](deploy/README.md))
   - Locally, use [cloudflared](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/) for tunneling:
     ```bash
     cloudflared tunnel --url http://localhost:8000
     ```
   - Only `/discord/interactions` (signature-verified), `/health` and the dashboard's login page work without the API key
6. Optionally set `DISCORD_ALLOWED_USER_IDS` so only you can rescue jobs

## Configuration

All configuration is via environment variables in `config/.env`. See [`config/.env.example`](config/.env.example) for the full list.

| Variable | Purpose | Default |
|----------|---------|---------|
| `APPLAI_API_KEY` | Required `X-API-Key` for all API routes except `/health` and the Discord webhook; also the dashboard login | — |
| `DASHBOARD_URL` | Dashboard address linked in Discord notifications | — (no link) |
| `GOOGLE_AI_API_KEY`, `ANTHROPIC_API_KEY` | Keys for ApplAI's own scoring and document LLMs. Optional: without them, `/score`, `/generate`, `/jobs/score` and `/jobs/generate` return `503` and Claude does that work through the MCP server | — |
| `LLM_TIER1_PROVIDER` | Scoring LLM (`gemini`, `groq` or `ollama`) | `gemini` |
| `DOCUMENT_LLM_PROVIDER` | Document generation LLM (`anthropic` or `groq`) | `anthropic` |
| `SCORE_THRESHOLD` | Minimum score to queue a job (0-10) | `6.0` |
| `JOB_MAX_AGE_DAYS` | Unscored/ungenerated jobs older than this expire | `30` |
| `SCORE_BATCH_SIZE` | Max LLM scoring calls per run | `50` |
| `GENERATE_BATCH_SIZE` | Max document bundles generated per run | `10` |
| `PREFERENCES_SINCE` | Only decisions on or after this date (`YYYY-MM-DD`) feed the learned scoring preferences | — (all) |
| `DISCORD_ALLOWED_USER_IDS` | Comma-separated Discord user IDs allowed to rescue skipped jobs | anyone |
| `APPLAI_WORKING_DIR` | Directory for job applications and profile files | — |
| `APPLAI_CV_TEMPLATE` | Path to your LaTeX CV template. Tailored CVs may not have more pages than it; a `% ApplAI engine: xelatex` line at the top compiles it with XeLaTeX (pdfLaTeX otherwise). `% !TEX program = xelatex` works too, but editors such as LaTeX Workshop then call `xelatex` themselves | — |
| `APPLAI_CL_TEMPLATE` | Path to your LaTeX cover letter template | — |
| `CANDIDATE_NAME` | Your full name (used in cover letters) | — |
| `CANDIDATE_EMAIL` | Your email | — |
| `CANDIDATE_PHONE` | Your phone number | — |
| `CANDIDATE_ADDRESS` | Your address line | — |
| `CANDIDATE_CITY` | City you're writing from | — |
| `ADZUNA_APP_ID` | Adzuna API app ID (optional) | — |
| `ADZUNA_APP_KEY` | Adzuna API app key (optional) | — |

## API Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/health` | Liveness check |
| `GET` | `/stats` | Job counts grouped by status |
| `POST` | `/scrape` | Run all active scrapers |
| `POST` | `/score` | Score new jobs via Tier 1 LLM |
| `POST` | `/generate` | Generate CV + cover letter for queued jobs |
| `POST` | `/deliver` | Announce all ready applications in one Discord message |
| `POST` | `/digest` | Send skipped jobs digest to Discord for review |
| `GET` | `/feedback` | Approval stats, threshold recommendation, keyword suggestions |
| `POST` | `/discord/interactions` | Discord button webhook (Rescue) |
| `POST` | `/jobs/score` | Score one job (pasted text or public https URL) without storing it |
| `POST` | `/jobs/generate` | Generate a bundle for one job (`job_id` or a new job) into `.pending/`; it then waits in the dashboard |
| `GET` | `/jobs` | Jobs filtered by `status`, `country`, `company`, `since`, `min_score` |
| `GET` | `/jobs/duplicates` | Jobs matching a `company` + `title` after dedup normalization |
| `GET` | `/jobs/{job_id}` | One job with its description and latest application (`?clean=true` applies the prompt-injection filter) |

Dashboard:

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/` | The page |
| `POST` | `/login` | Exchange the API key for a login cookie (HttpOnly, SameSite=Strict) |
| `GET` | `/dashboard` | Waiting applications, interviews and offers, status changes of the last 7 days, and counts |
| `POST` | `/applications/{id}/status` | Record a status; the first one also files the generated documents |
| `POST` | `/applications/{id}/decision` | Dismiss an unsent application: `rejected` (not for me) or `gone` (posting closed) |
| `GET` | `/applications/{id}/documents/{cv\|cover_letter}` | The PDF, named for uploading (`previous_cv` and `previous_cover_letter`: the version before the last revision) |

Claude-authored flow (Claude scores and writes through the MCP server; ApplAI stores and renders):

| Method | Endpoint | Description |
|--------|----------|-------------|
| `POST` | `/jobs/resolve` | Fetch or take a posting, sanitize it, report the pre-filters and duplicates (no LLM) |
| `POST` | `/jobs/ingest` | Add up to 25 jobs Claude found as `new`; each comes back `inserted`, `duplicate`, `filtered` (resend with `keep`), `needs_text` (URL unreadable) or `rejected` |
| `GET` | `/scoring/context` | Scoring rubric, profile, learned preferences, threshold and target countries |
| `POST` | `/jobs/prefilter` | Expire stale jobs, then skip `new` jobs failing the location, title or keyword pre-filter |
| `GET` | `/jobs/to-score` | `new` jobs with sanitized descriptions (first 3000 characters), AI/ML titles first |
| `POST` | `/jobs/scores` | Store up to 30 scores: `queued` at or above the threshold, `skipped` otherwise |
| `GET` | `/generation/context` | CV template, CV and cover letter rules, and the profile; with a `job_id` whose application still waits, also its current documents |
| `POST` | `/drafts` | Render Claude's CV LaTeX and cover letter body into `.pending/<draft_id>/` and report page counts; the database is untouched |
| `GET` | `/drafts/{draft_id}` | A draft's job, score, page counts and warnings |
| `POST` | `/drafts/{draft_id}/commit` | Create or queue the job and register the draft as an application that waits in the dashboard. A draft made with `revise=true` replaces the documents of the application that waits instead, and keeps the replaced ones as `previous_*` |

Application forms (Claude answers, your browser fills, you submit):

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/applications/{id}/form` | The posting's form questions (read once from Greenhouse, Ashby, Lever, Personio, Recruitee or JOIN; `?refresh=true` reads again), the job, profile defaults, recorded answers and the answer rules; `unavailable` says why there is no form |
| `POST` | `/applications/{id}/form/answers` | Store Claude's answers after checking them against the fields (`revise=true` to replace); returns what will be filled, left empty, or left to you |
| `POST` | `/applications/{id}/fill-link` | The form's link with a token, valid 2 hours, for this application only; a new link replaces the old one |
| `GET` | `/fill/{token}` | What the userscript fills, plus `/fill/{token}/documents/{cv\|cover_letter}`, `POST /fill/{token}/submitted` (records the application as sent) and `POST /fill/{token}/fields` (fields on the page ApplAI didn't know) |
| `GET` | `/userscript/applai-fill.user.js` | The userscript; it holds no secret, only the dashboard's address |

Company watchlist (public ATS job boards that every scrape reads):

| Method | Endpoint | Description |
|--------|----------|-------------|
| `POST` | `/watchlist/detect` | Find a company's board from its careers URL (link or embedded board) or by guessing slugs from its name |
| `POST` | `/watchlist` | Watch a board after checking it has readable jobs |
| `GET` | `/watchlist` | Watched companies with the jobs found at the last read and the last error (`?include_inactive=true`) |
| `DELETE` | `/watchlist/{id}` | Stop watching a board |

To seed the watchlist from your application folders and `src/scrapers/watchlist_suggestions.txt`, run `docker compose exec applai-api python -m src.scrapers.seed_watchlist`. It writes a review file next to the database and changes nothing. Check the guessed boards (a guess can hit a different company with a similar name), set `"watch"` per entry, then run the command again with `--apply <file>`.

All routes except `/`, `/login`, `/health`, `/userscript/*`, `/fill/{token}/*` (the token is the credential) and `/discord/interactions` require the `X-API-Key` header or the login cookie. A phase that is already running returns `409`. The `/jobs/*`, `/scoring/*`, `/generation/*` and `/drafts/*` routes back the MCP server and use typed request/response models (see `/docs`).

### MCP server

[`mcp_server/`](mcp_server/README.md) lets Claude (Desktop or other MCP clients) do the LLM work: it scores postings and scraped jobs with the pipeline's rubric and writes the CV and cover letter, while ApplAI compiles them and shows them in the dashboard. It also lists applications across the pipeline and `job_applications/`, and runs phases, with writes behind a human confirmation gate. It runs over stdio for Claude Desktop, or over HTTP as a claude.ai connector with WorkOS sign-in ([`deploy/`](deploy/README.md)).

### Job statuses

`new` → `queued` → `generating` → `ready` → `delivered` (announced on Discord) → `approved` (you applied) / `rejected` (not for you).
Jobs leave the flow as `skipped` (with a `skip_reason`: `keyword_filter`, `title_filter`, `location`, `low_score`, `not_a_job`, `duplicate`, `expired`) or `failed` after 3 failed attempts (see `last_error`).

## Project Structure

```
applai/
├── Dockerfile
├── docker-compose.yml
├── docker-compose.remote.yml   # Remote host: + MCP connector, Caddy, Syncthing; no n8n
├── requirements.txt
├── automation/
│   ├── scheduled_run.md        # Playbook for the scheduled job search
│   └── status_check.md         # Playbook for the daily Gmail status check
├── deploy/
│   ├── Caddyfile               # TLS edge for mcp. and hooks.
│   └── README.md               # Remote deployment runbook
├── mcp_server/                 # MCP server (stdio + HTTP), own uv project and Dockerfile
├── config/
│   └── .env.example
├── src/
│   ├── api.py                  # FastAPI endpoints
│   ├── pipeline.py             # Pipeline orchestrator (4 phases)
│   ├── claude_bridge.py        # Safe Anthropic/Groq API bridge
│   ├── config.py               # Dataclass-based configuration
│   ├── database.py             # SQLite with parameterized queries
│   ├── logger.py               # Structured logging + audit trail
│   ├── scrapers/
│   │   ├── base.py             # Abstract base with retry + dedup
│   │   ├── arbeitsagentur.py   # Bundesagentur für Arbeit job search (public API)
│   │   ├── ats.py              # Public ATS job-board adapters and board detection
│   │   ├── watchlist.py        # Reads the boards of watched companies
│   │   ├── seed_watchlist.py   # Seeds the watchlist (review file, then --apply)
│   │   ├── single_url.py       # One posting from a URL (SSRF-checked; LinkedIn guest page)
│   │   ├── arbeitnow.py        # Germany jobs (general feed, no search API)
│   │   ├── englishjobs.py      # English-speaking jobs in Germany (HTML listing)
│   │   ├── remotive.py         # Global remote jobs (free API)
│   │   ├── remoteok.py         # Global remote jobs (free public API)
│   │   └── adzuna.py           # DE/AE/NL/CH jobs (free API key required)
│   ├── matching/
│   │   ├── scorer.py           # Scoring orchestrator + keyword pre-filter
│   │   ├── gemini_client.py    # Google Gemini integration
│   │   └── groq_client.py      # Groq integration
│   ├── documents/
│   │   ├── cv_generator.py     # LaTeX CV → PDF
│   │   └── cover_letter.py     # LaTeX cover letter → PDF
│   ├── static/
│   │   └── index.html          # Dashboard
│   ├── applications/
│   │   ├── decisions.py        # Applied / not for me / job gone, and what happens to the documents
│   │   └── folders.py          # Application folders in job_applications/
│   ├── delivery/
│   │   └── discord_bot.py      # Discord notifications + skipped-jobs digest
│   ├── feedback/
│   │   ├── analyzer.py         # Threshold recommendation from decisions
│   │   └── preferences.py      # Preference learning + keyword suggestions
│   └── utils/
│       ├── file_manager.py     # Pending/final document workflow
│       ├── jd_sanitizer.py     # 5-stage JD sanitization
│       ├── latex_safety.py     # LaTeX validation
│       └── sanitize.py         # Scraper input sanitization
├── scripts/
│   ├── backup-db.sh            # Online SQLite backup (remote host, daily cron)
│   ├── verify-setup.sh         # Post-deploy verification
│   └── import-n8n-workflows.sh # n8n workflow import via API
├── n8n/
│   └── workflows/
│       └── pipeline.json       # 12h cron workflow
├── tests/
│   ├── test_config.py
│   ├── test_database.py
│   ├── test_jd_sanitizer.py
│   └── test_latex_safety.py
└── data/                       # gitignored
    ├── db/                     # SQLite database
    └── n8n/                    # n8n persistent data
```

## Security

- **No auto-submission** — System prepares everything and the userscript fills the form in your own browser; you click submit. It never clicks submit, and it solves no CAPTCHA
- **Fill links** — Tailnet only, a random token valid 2 hours for one application, stored hashed; the userscript removes it from the address as soon as it starts (at document start)
- **JD sanitization** — 5-stage pipeline strips prompt injection, hidden Unicode, and LaTeX exploits before any LLM sees the text
- **API key** — All pipeline and data routes require `X-API-Key` (constant-time compare, fails closed when unset) or the dashboard's login cookie, which doesn't contain the key
- **Dashboard** — Loads nothing from other sites, escapes all job text, and serves only PDFs inside the working directory
- **LaTeX safety** — Generated `.tex` files scanned for file-I/O and code-execution primitives, then compiled by a sandboxed pdflatex (paranoid file access, no secrets in its environment, `--no-shell-escape`)
- **Discord verification** — Ed25519 signature verification, a 5-minute replay window, and an optional user allowlist
- **Unprivileged containers** — The API runs as a non-root user with all capabilities dropped
- **n8n hardened** — Environment variable access blocked, community packages disabled, capability drops, no-new-privileges
- **Parameterized SQL** — All database queries use parameterized statements
- **Localhost-only ports** — Both `8000` (API) and `5678` (n8n) bound to `127.0.0.1`
- **CI scanning** — `pip-audit`, `bandit` and `detect-secrets` run on every push

## Current Progress

- [x] Job scraping (Bundesagentur für Arbeit, company watchlist, Arbeitnow, EnglishJobs.de, Remotive, RemoteOK, Adzuna)
- [x] LLM scoring (Gemini Flash, Groq)
- [x] CV generation (LaTeX → PDF via Anthropic API)
- [x] Cover letter generation (LaTeX → PDF via Anthropic API)
- [x] Dashboard to decide on and track applications
- [x] Discord notifications and interactions endpoint (Ed25519 verified)
- [x] n8n 12h cron workflow
- [x] End-to-end pipeline tested
- [x] AI keyword pre-filter (saves LLM quota)
- [x] Feedback loop (preference learning, threshold recommendations)
- [x] Skipped jobs digest with rescue flow
- [x] Ollama fallback for offline/free LLM scoring
- [x] Additional scraper sources (RemoteOK, Adzuna)
- [x] Bundesagentur für Arbeit search and the company watchlist (public ATS job boards)
- [x] Jobs added by Claude: pasted, from web search and from job alert emails

## Cost

| Component | Cost |
|-----------|------|
| Gemini 2.5 Flash (scoring) | Free tier (1,000 req/day) |
| Anthropic API (documents) | ~$0.02–0.05 per CV+cover letter pair |
| n8n (orchestration) | Free (self-hosted) |
| Discord | Free |
| **Total** | **~$0–15/month** depending on volume |
