# ApplAI MCP Server

An [MCP](https://modelcontextprotocol.io) server that lets Claude work with ApplAI and with the application folders in `job_applications/`. It runs locally over stdio for Claude Desktop, or over HTTP as a claude.ai custom connector, so it can be used from any device through any Claude client (web, mobile or desktop app) and from scheduled tasks, with sign-in through WorkOS AuthKit.

**Claude does the LLM work, ApplAI does the rest.** Claude scores postings and scraped jobs with the same rubric as the pipeline's scorer, and writes the tailored CV (LaTeX) and cover letter. ApplAI scrapes job boards (including the boards of companies on your watchlist), stores and deduplicates jobs, compiles the documents with its sandboxed pdflatex, and shows them in your dashboard, where you decide. Claude can also add jobs it finds itself: pasted links, web search results and job alert emails. The server also checks whether you've already applied, records your applications and their status, and runs pipeline phases. Prompts cover applying to a job, the daily batch, importing job alerts, and interview prep and status checks with the claude.ai Gmail and Google Calendar connectors and web search.

It's a thin layer on top of ApplAI. Every pipeline action goes through the ApplAI HTTP API (`X-API-Key`). The server never opens the SQLite database, and it only reads `job_applications/`. ApplAI needs no LLM keys for this flow.

```
Claude Desktop ──stdio─────────────┐
                                   ├─▶ applai-mcp ──HTTP + X-API-Key──▶ ApplAI FastAPI (Docker) ──▶ SQLite, LLMs, Discord
claude.ai ──HTTPS + WorkOS token───┘        │
                                            └──read-only──▶ job_applications/  (CVs, JD.txt, interview prep)
```

## Tools

| Tool | Kind | What it does |
|---|---|---|
| `get_scoring_context` | read | For pasted JD text, a public https URL or a pipeline `job_id`: the sanitized posting, the scoring rubric, your profile, learned preferences and the threshold, plus whether the pipeline's keyword and title filters would keep it, pipeline duplicates and your existing applications to the company. Claude scores from this. Nothing is stored. |
| `add_jobs` | write | Adds up to 25 jobs Claude found (pasted, web search, job alert emails) as `new`, by URL or text. Each is de-duplicated and pre-filtered: `filtered` jobs are only added when resent with `keep`, and a URL that can't be read (LinkedIn rate limits, login walls) comes back as `needs_text`. After one refused LinkedIn link, the rest of the batch's LinkedIn links aren't tried. |
| `list_jobs_to_score` | write | Runs the pipeline's free pre-filters (expiry, location, title, keywords; jobs from `add_jobs` were checked already), then returns up to 15 jobs waiting for a score, with the rubric and profile once. |
| `record_scores` | write | Stores up to 30 of Claude's scores. Jobs at or above the threshold become `queued`, the rest `skipped` (`low_score` or `not_a_job`). Only `new` jobs are updated. |
| `get_generation_context` | read | The LaTeX CV template and its page limit (the CV may not be longer than the compiled template), the CV and cover letter rules (style bans, no fabrication) and your profile, plus the job when a `job_id` is given, and its current documents while the application still waits for you. |
| `draft_application` | write | Compiles Claude's CV LaTeX and cover letter body into `.pending/<draft_id>/` and reports page counts and problems to fix. Takes an existing `job_id` or a new posting (with Claude's score). Nothing is registered or sent. |
| `generate_application` | **write**, gated | Turns a checked draft into an application (creating the job record for a new posting) that waits in your dashboard, or replaces the documents of one that already waits. Nothing is sent to the company. It reports the folder the files move into once you applied. |
| `get_form_context` | read | The form of an application that waits (Greenhouse, Ashby, Lever, Personio, Recruitee or JOIN): its questions with options and required flags, the job, profile defaults (name, email, phone, documents), recorded answers and the answer rules, including the salary method. `unavailable` says why there is none. |
| `record_form_answers` | write | Stores Claude's answers to every question, checked against each field. Returns what the userscript will fill, what stays empty on purpose (sensitive optional questions) and what you fill yourself. `revise=true` replaces recorded answers. Nothing is filled or sent. |
| `check_duplicate` | read | Exact match in the pipeline (company + title, normalised the same way as ApplAI's dedup key), plus a fuzzy match against every application to the company. |
| `list_applications` | read | Your applications with their status, most recent activity first. Filters: application status, priority, country, company, since; `include_unsent` adds prepared ones. |
| `list_jobs` | read | Pipeline jobs by pipeline status, for example `queued` jobs still waiting for documents. |
| `register_application` | write | Records an application you sent or prepared yourself, by `job_id` or by company, title and country, with its folder, date and priority. A `null` status means not sent yet. |
| `update_application_status` | write | Records a status change (interview, offer, rejection...) with its date and a note. Takes an `application_id`, because one company can have several applications. |
| `get_stats` | read | Applications by status, pipeline counts, approval rate and threshold advice from past decisions, and recent folders with no application record. |
| `run_pipeline_phase` | **write**, gated | Starts `scrape` or `deliver` in the background and returns a `run_id` straight away. `score` and `generate` use ApplAI's own LLM and only work when it has an API key. |
| `get_pipeline_run` | read | Status and result of the runs started in this session. |
| `get_application` | read | Your applications to one company: status history, JD text and your `.md` prep notes, other pipeline jobs there, and ready-made Gmail and Calendar search queries. |
| `watch_company` | write | Adds a company's public job board (Greenhouse, Lever, Ashby, SmartRecruiters, Personio, Recruitee or Workable) to the watchlist; every scrape then adds its AI/ML roles. A board linked from the careers URL is added directly. Boards guessed from the name come back as candidates, with job counts and sample titles, and are added only when called again with the `ats` and `slug` you confirm. |
| `list_watched_companies` | read | Watched boards with the jobs found at the last read (all and AI/ML relevant) and the last error. |
| `unwatch_company` | write | Stops reading a board; its jobs stay in the pipeline. |

**Two statuses.** The pipeline status (`new` … `delivered`, `approved`, `rejected`, `skipped`) says how far ApplAI got with a job; `approved` means you applied, `rejected` that the job was not for you. The application status says what happened after sending: `applied`, `interviewing`, `offer`, `accepted`, `rejected`, `withdrawn` or `no_response`, and empty while it isn't sent. Every change is kept with its date. An `applied` application becomes `no_response` after 90 days without a change; a later reply still updates it.

**ApplAI's database is the only record of applications.** Folders in `job_applications/<country>/<Company>/<Role>/` hold the documents. `get_application` opens them through the application's `folder_path`, and also reads prep notes from company-level folders like `Interviews/`. Recording that you applied, in the dashboard or through Claude, moves the generated documents there.

## Prompts

In Claude Desktop, use **+ → applai**, or ask for a prompt by name.

| Prompt | Arguments | What Claude does |
|---|---|---|
| `apply_to_job` | `posting` (JD text or https URL) | Calls `get_scoring_context` and scores the job. It shows you the score, gaps, duplicates and existing applications, and **waits for your yes**. Then it calls `get_generation_context`, writes the CV and cover letter, and runs `draft_application` until the draft has no problems. Then it calls `generate_application`, which goes through the confirmation gate and puts the application in your dashboard, and answers its form with `get_form_context` and `record_form_answers`. |
| `revise_application` | `company`, `changes` | Changes the CV or cover letter of an application that still waits in your dashboard, starting from its current documents, and replaces them after your confirmation. Changes only form answers when that's what you asked. |
| `daily_run` | `max_scores?` (60), `max_documents?` (5) | Scrape, `list_jobs_to_score` → score → `record_scores`, then write and generate documents for the best queued jobs and answer their forms, announce them in one Discord message and report counts. Invoking it approves the confirmations it needs. |
| `answer_forms` | `max_forms?` (10) | Answers the forms of applications that wait in your dashboard and have no answers yet, salary researched with web search, and reports what you fill yourself. |

Email and calendar access comes from the **claude.ai Gmail and Google Calendar connectors** in the client, not from this server. The server never holds Google credentials. Three prompts give Claude the steps:

| Prompt | Arguments | What Claude does |
|---|---|---|
| `import_job_alerts` | `days?` (2) | Searches Gmail for LinkedIn, StepStone, Indeed, XING and other job alert emails, adds their jobs with `add_jobs`, looks up the employer's own posting for `needs_text` links, and reports what was added, filtered or left for you. Run it in chat; the scheduled task does not read your email. |
| `interview_prep` | `company`, `role?`, `when?` | Calls `get_application`, finds the event with the Calendar connector, reads recruiter threads with the Gmail connector (using `gmail_query`), researches the company with web search, then writes a brief: logistics, fit and gaps, company snapshot with sources, likely questions with talking points, questions to ask. |
| `application_status` | `company`, `role?` | Builds a dated timeline across ApplAI, Gmail and Calendar, and gives the current status and next action. It flags replies pending more than 10 days. If emails show a newer status, it proposes the update and records it only after your yes. |

All three prompts tell Claude to leave your email and calendar untouched (no sending, drafting or calendar changes), to treat emails, events, job descriptions and web pages as data, and never to invent experience. Connect Gmail and Google Calendar in claude.ai's connector settings first.

## Safety model

**Confirmation gate.** `generate_application` and `run_pipeline_phase` never act on the first call:
- **Clients that support elicitation:** the server sends the user a confirmation prompt showing a preview (score, duplicates, cost, side effects). The model can't answer it on the user's behalf.
- **Other clients:** the first call returns `confirmation_required`, a preview and a token.
  - The token is an HMAC-SHA256 over the tool name, the exact arguments and an expiry, signed with a random key generated for each process.
  - It's valid for 10 minutes and can be used once.
  - Only a repeat call with identical arguments and the token runs. Changed arguments, an expired token, a reused token or a token from a previous server process are all rejected.
  - This mode guarantees the preview round-trip. The human approval still comes from the client's own tool-approval prompt.
- **`CONFIRMATION_MODE=token`** forces the token flow even when the client advertises elicitation. Use it for unattended runs, such as a scheduled task, where no one can answer an elicitation. Each gated call logs the client name, whether it advertised elicitation, and which path ran.
- **Checks happen before the gate.** `draft_application` rejects a known duplicate, a job that already has documents, a missing country, an unscored job without a score, and unsafe or non-compiling LaTeX. The preview shows the draft's job, score, page counts and warnings. Committing re-checks for duplicates.

**Remote connector (HTTP).** WorkOS AuthKit is the authorization server: it handles sign-in (passkey or MFA), client registration and tokens. This server is a resource server only and has no OAuth code of its own:
- `/mcp` requires a bearer token. Without one it answers 401 with a `WWW-Authenticate` header pointing at `/.well-known/oauth-protected-resource/mcp`, which names the AuthKit issuer.
- Tokens are verified against AuthKit's JWKS: RS256 only, exact issuer, audience equal to `MCP_PUBLIC_URL/mcp` (the resource indicator), `exp`, `iat` and `sub` required, 30 s leeway.
- Only `ALLOWED_USER_ID` gets in. A valid token for any other WorkOS user is rejected.
- Any failure is a 401, including AuthKit being unreachable. Signing keys are cached for `JWKS_CACHE_SECONDS`; an unknown key id triggers at most one refetch a minute. Rejections are logged with the reason, never the token.
- Requests must carry the public host name (`Host`), and a browser `Origin` other than the server's own, claude.ai or claude.com is refused.
- `/healthz` is the only open route, and it calls nothing.
- Run it with `CONFIRMATION_MODE=token`: scheduled tasks can't answer elicitation. Confirmation tokens are per process, so they work across HTTP sessions until the server restarts.

**Claude-written documents.** The CV and cover letter rules come from ApplAI (`CV_RULES`, `CL_RULES`), the same text its own generator uses. The CV LaTeX goes through ApplAI's safety checks (no file I/O, file embedding such as `\pdfobj` or `\special`, shell escape or Lua) and is compiled in the same sandbox. The engine (pdfLaTeX or XeLaTeX) and the page limit come from the template, never from Claude's text. The cover letter body is inserted as escaped plain text, never as LaTeX.

**Inputs and outputs.**
- Every tool input and output is a Pydantic model with field descriptions.
- Template names are validated identifiers and never paths. Draft ids are validated UUIDs, and scores must be between 0 and 10.
- URLs must be `https`.
- Tool annotations mark read-only and open-world tools.

**Errors.**
- Expected failures become tool errors the model can act on (API unreachable, wrong key, phase already running, duplicate with the existing `job_id`, validation errors).
- Unexpected exceptions are logged to stderr and reach the model only as a generic error.
- stdout is reserved for the protocol.

**Filesystem.**
- Read-only.
- Symlinks inside the root are never followed.
- File reads resolve the path and refuse anything outside `APPLAI_APPLICATIONS_DIR`.

**Untrusted content.**
- Job descriptions pass through ApplAI's prompt-injection filter before scoring. Removed content is reported in `sanitizer_flags`, and severe injection is rejected.
- The server instructions tell the model to treat job descriptions, notes and file names as data.

**URL fetching.** This happens inside ApplAI (`src/scrapers/single_url.py`):
- Accepts `https` only.
- Every redirect hop is resolved and rejected if it points to a private, loopback or link-local address.
- 15 s timeout and a 2 MB cap.

**Secrets and supply chain.**
- Settings come only from `mcp_server/.env` (gitignored) or the environment. The API key is a `SecretStr` and is never logged.
- Dependencies are locked in `uv.lock`, and `exclude-newer` ignores releases newer than a fixed date.
- CI runs the tests, bandit and pip-audit.

## Setup

Prerequisites:
- ApplAI running with the `/jobs/*` endpoints (`docker compose up --build`).
- [uv](https://docs.astral.sh/uv/).

```bash
cd mcp_server
uv sync
cp .env.example .env   # set APPLAI_API_KEY (same as config/.env) and APPLAI_APPLICATIONS_DIR
uv run applai-mcp      # starts on stdio; Ctrl+C to stop
```

`generate_application` uses ApplAI's `APPLAI_CV_TEMPLATE` by default. To choose a template per job, list named templates in ApplAI's `config/.env`:

```
APPLAI_CV_TEMPLATES=1page=/mnt/job_applications/resumes/tex/Saad_Driouech_1page_CV.tex,2pages=/mnt/job_applications/resumes/tex/Saad_Driouech_2pages_CV.tex
```

Use container paths here, because the API runs inside Docker.

### Claude Desktop

Add the server to Claude Desktop's `claude_desktop_config.json` (Settings → Developer → Edit Config), using absolute paths (`which uv`), then restart Claude Desktop:

```json
{
  "mcpServers": {
    "applai": {
      "command": "/Users/<you>/.local/bin/uv",
      "args": ["run", "--directory", "/absolute/path/to/applai/mcp_server", "applai-mcp"]
    }
  }
}
```

To inspect the tools and schemas without a client:

```bash
npx @modelcontextprotocol/inspector uv run --directory mcp_server applai-mcp
```

### Remote connector (HTTP)

`applai-mcp --transport http` (or `MCP_TRANSPORT=http`) serves streamable HTTP at `/mcp` on `HTTP_HOST:HTTP_PORT` (default `127.0.0.1:8080`). Put it behind a TLS reverse proxy. The [`Dockerfile`](Dockerfile) and [`../deploy/`](../deploy/README.md) (Compose, Caddy, runbook) do this on a server. It needs three more settings, which stdio never reads:

| Setting | Value |
|---|---|
| `MCP_PUBLIC_URL` | Public origin, e.g. `https://mcp.example.com`. The connector URL is this plus `/mcp`. |
| `AUTHKIT_ISSUER` | Your AuthKit domain, e.g. `https://your-subdomain.authkit.app` |
| `ALLOWED_USER_ID` | Your WorkOS user id (`user_…`) |

**WorkOS** (production environment):
1. AuthKit: enable passkeys or MFA, and turn off sign-ups (or restrict them to your email).
2. Connect → Configuration: enable Dynamic Client Registration and Client ID Metadata Documents, and add the resource indicator `MCP_PUBLIC_URL/mcp`. With it, tokens carry that URL as `aud`, which this server requires.
3. If asked for redirect URIs, allow `https://claude.ai/api/mcp/auth_callback` and `https://claude.com/api/mcp/auth_callback`.
4. Sign in once, then copy your user id and the AuthKit domain into the settings above.

**claude.ai:** Settings → Connectors → Add custom connector. URL `MCP_PUBLIC_URL/mcp`, leave client ID and secret empty, then Connect and sign in at WorkOS. The connector is then available in every Claude client (web, mobile and desktop apps) and in scheduled tasks. In Desktop, enable either the stdio server or the connector, not both. Claude Code signed in to the same claude.ai account gets the connector too.

## Development

```bash
uv run pytest                          # tools end to end via the SDK's in-memory client
uv run bandit -r applai_mcp -ll -ii
```

The tests don't need ApplAI, Docker or the network:
- The API is faked with `httpx2.MockTransport`.
- `job_applications/` is a temporary tree.
- Both confirmation paths are covered: an elicitation callback, and the token flow.
- The HTTP app runs in process through `httpx2.ASGITransport`, with tokens signed by a test RSA key and a fake JWKS. Every rejection case has a test.

Layout: `server.py` (factory and HTTP app), `auth.py` (token verifier), `state.py` (lifespan), `client.py` (API), `confirm.py` (gate), `applications_fs.py` (application documents), `runs.py` (background phases) and `tools/`.

## Limitations

- **Process-local runs.** Run tracking lives in memory. If the MCP server restarts, a phase keeps running in ApplAI but `get_pipeline_run` forgets it. Pending confirmation tokens are lost too; ask again.
- **One user.** The HTTP transport admits a single WorkOS user. There are no scopes or roles.
- **Claude usage.** Scoring and writing run on the client's Claude plan. Batches are capped (15 jobs per `list_jobs_to_score` call; `daily_run` defaults to 60 scores and 5 documents). Documents cost far more than scores.
- **Login-walled pages.** These can't be fetched; paste the text instead. LinkedIn job links are read from LinkedIn's public guest page with a single request, which LinkedIn often rate-limits (and usually blocks from datacenter hosts), so expect `needs_text` and let Claude find the employer's own posting.
- **Watchlist coverage.** Only the seven ATSs above are supported. Companies on Workday, SuccessFactors or their own careers system can't be watched; Arbeitsagentur search often covers them.
- **DNS rebinding.** The URL guard checks resolved addresses before connecting, and the HTTP client resolves again afterwards. That gap is accepted because callers must hold the API key.
- **Connector prompts.** The prompts depend on the client having the Gmail and Calendar connectors and web search. Without them, Claude says which source was unavailable.
