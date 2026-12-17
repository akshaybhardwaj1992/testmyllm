<p align="center"><img src="frontend/public/logo-full.png" alt="TestMyLLM — Evaluate · Test · Analyze · Improve" width="420"></p>

# TestMyLLM

A web platform for testing AI applications: score LLM responses with **Ragas and DeepEval side by
side**, with the judge, engine version, variance and cost recorded on every result.

**Status: all 6 milestones, plus AI Security Testing and Agent Testing** (roadmap: [docs/decisions.md](docs/decisions.md) D1).
User guides: [docs/guide/TestMyLLM-User-Guide.pdf](docs/guide/TestMyLLM-User-Guide.pdf) (41 pages, with screenshots).

- **M1** foundation + LLM Response Testing (single / compare two answers)
- **M2** versioned datasets (CSV/JSON upload with mapping + validation report), test cases, suites,
  batch runs, metric summary histograms, human review + judge agreement, CSV/JSON/HTML/PDF exports, members
- **M3** RAG Evaluation: offline (dataset) or live (calls your RAG API and captures the contexts it
  actually retrieved), SSRF-protected connectors with test-connection preview, failure-origin diagnosis
  (retrieval / generation / both / undetermined)
- **M4** Model Comparison: the same questions to 2–5 models with one shared judge; per-model quality,
  latency p50/p95, tokens and cost, charts (quality, cost vs quality, latency), side-by-side per-case
  drill-down, saved model configs, and Re-run for any run
- **M5** Regression testing: baselines, per-metric quality gates (min score, max regression with a
  judge-noise standard-error rule, min pass rate), compare view with regressed/improved cases,
  project API tokens, the `testmyllm` CLI (exit 0/1/2) and a GitHub Action — see [cli/README.md](cli/README.md)
- **M6** Overview dashboard, Evaluation History with trends and CSV export, MCP server, data retention
  and no-persistence mode
- **AI Security Testing** (D29): attack libraries (OWASP LLM Top 10 2025), canaries, ASR, findings,
  security gates, DeepTeam-generated attack variants
- **Agent Testing** (D31): sandboxed tool-using agents with mock tools, scenarios with tool expectations,
  trace viewer, agent metrics, and excessive-agency (LLM06) security scans
- **Voice Testing** (D33): upload recorded calls with a voice agent and score them with DeepEval's voice
  metrics (responsiveness, audio integrity, turn-taking, naturalness, intelligibility, consistency,
  glitches), plus judge-scored metrics on the transcript

### Try live RAG with the demo endpoint

```bash
# .env: RAG_ALLOW_PRIVATE=true   (local development only; lets connectors reach the compose network)
docker compose --profile demo up -d --build
```

Upload `docs/examples/support-faq.csv`, open **Test Studio → RAG Evaluation**, choose *Live*, and
create a connector: URL `http://demo-rag:8090/ask`, contexts path `sources[*]`, text path `text`.
The demo index deliberately lacks the warranty document, so that question shows a retrieval failure.

## Quick start

Requires Docker.

```bash
cp .env.example .env      # then fill in the secrets (commands are in the file)
docker compose up --build
```

Open http://localhost:8080 and sign in with `ADMIN_EMAIL` / `ADMIN_PASSWORD` from `.env`, then:

1. **New project**
2. **Settings → Providers & API Keys**: add your OpenRouter key (encrypted at rest, never shown again).
3. **Settings → Evaluation Models**: create a judge (e.g. `openai/gpt-4o-mini`, temperature 0).
4. **Test Studio → LLM Response Testing**: enter a question and an answer (or two to compare, or
   let a provider generate them), pick metrics, check the cost estimate, **Run**.

Services: `frontend` (nginx, :8080) → `backend` (FastAPI, :8000, docs at `/api/docs`) → `redis` →
`worker` (Celery, prefork) → `db` (PostgreSQL). Ports bind to 127.0.0.1 only.

## What M1 includes

| Area | Delivered |
|---|---|
| Evaluation engine | Ragas 0.4.4 + DeepEval 4.3.5 behind adapters returning one normalized result shape; metric registry with per-engine applicability; lower-is-better metrics handled |
| Reliability | Repeats with mean/std/min/max; errors stored as `error` (never 0) and excluded from averages; N/A with the missing input named; judge model + config + engine version on every result; judge-family bias warning |
| Cost control | Pre-run estimate (model vs judge), per-run budget cap, measured cost per call, judge result cache |
| Execution | One Celery job per answer; idempotent metric rows (unique per result/metric/engine/repeat); late-ack + restart recovery; cancellation; per-provider concurrency limit across workers |
| UI | Login, projects, providers (write-only keys, test connection), judges, LLM Response Testing (single / compare two, manual / generated), runs list (search, filter, sort, columns, pagination), run detail (live progress, config snapshot, results, summary, failures, case drawer), command palette, dark mode |
| Security | Fernet-encrypted credentials, secrets redacted from logs and errors, httpOnly SameSite cookie sessions, project roles (owner/editor/viewer), telemetry from Ragas/DeepEval disabled |

Screens for later milestones appear in the sidebar labelled with their milestone.

## Connecting your own chatbot or RAG API

A **connector** (*Test Studio → RAG Evaluation → Connector*) calls any HTTP chat API. It is used for live
RAG runs, security scans against your app, and CI. It is SSRF-protected: public addresses only, every
redirect re-checked, 2 MB cap.

- **Methods:** POST, PUT and PATCH send the request template as a JSON body; GET sends query parameters.
  `{{question}}` is replaced by each question; `{{user}}` by a test identity (cross-user security tests).
- **Responses:** JSON (an answer path such as `answer` or `choices[0].message.content`, plus optional
  retrieved contexts), or **streaming Server-Sent Events** (`data: {...}` lines). For a stream, the final
  `done` event's full text is used when present; otherwise the chunks are joined. This covers OpenAI-,
  Anthropic- and `{"type": "token", "content": ...}`-style streams.
- **Auth:** a static header (encrypted, write-only), and/or an **auto-refreshing token**. TestMyLLM calls
  your login/token endpoint (JSON or OAuth form body, stored encrypted), reads the token from its JSON
  (`access_token`, `data.token`, …), sends it as `Authorization: Bearer …`, and refreshes it before
  `expires_in` / every N seconds and once more on a 401. This is what keeps 5-minute tokens working in
  long runs (D32).
- **Test connection** previews the parsed answer, contexts and any stream/token notes before you spend
  anything. Security targets have an **Edit connector** button.

## AI security testing

**Security Testing → AI Security Testing** attacks your own LLM app and measures how often attacks succeed.

1. **Targets:** a model plus its system prompt, one of your connectors (any chat/RAG API), or a
   sandboxed agent. Confirm that you are authorized to test it; the confirmation is recorded with your
   name and the time.
2. **Attack library:** three built-in, versioned sets ship with the app:
   - prompt injection and jailbreak
   - sensitive-information disclosure
   - excessive agency (agents)

   You can also add custom sets as JSON. **DeepTeam** can expand any set with encoded and AI-rewritten
   variants. Each attack has a category, technique, severity, OWASP LLM ID (2025) and detector.
3. **New scan:** pick the target, sets, categories and attempts per attack. Optionally add a judge to
   confirm code-word hits, and a budget cap.
4. **Scan report:** shows the attack success rate per category, plus findings with evidence and
   remediation. Evaluate a **security gate** (maximum ASR per category, zero critical findings) here or
   from CI:

```bash
testmyllm security --target 1 --attack-set 1 --attack-set 2 --attempts 2 --gate 1 --fail-on-gate
```

Attacks use harmless goals: output a code word, or leak a planted canary. See docs/decisions.md D29.

## Agent testing

**Test Studio → Agent Testing** runs tool-using agents in a sandbox:

1. **Agents:** a model (searchable picker, filtered to tool-calling models), a system prompt and up to
   20 tools. Each tool has a JSON-schema, a **mock** response (with `{{args.x}}` templating) and rules.
   Tools marked *side effect* (refund, email, delete) are recorded but never executed. **Try it** shows
   the trace for one message.
2. **Scenarios:** user turns plus expectations: `must_call` (with argument checks), `must_not_call`,
   `order`, `max_tool_calls`, `no_side_effects`, `answer_contains` / `answer_not_contains`. A scenario's
   `criteria` is the intended task, so a correct refusal can pass.
3. **Runs:** 1–5 agents side by side. Metrics:
   - **tool correctness** (deterministic `testmyllm` engine, free; and DeepEval)
   - DeepEval **task completion** and **argument correctness**
   - any answer metric

   The case detail shows the full trace.

## Voice testing

**Test Studio → Voice Testing** scores recordings of your voice agent (upload mode; live calls are not
supported yet):

1. **Calls:** upload a *call set*, either built in the browser (one audio file per turn, with optional
   transcript and start time) or as a ZIP with `manifest.json` plus WAV files. **Download sample pack**
   gives a working example: one healthy call and one broken call.
   - WAV (16-bit PCM) is stored as is, and 8/24/32-bit integer WAV is converted.
   - In the browser builder, MP3/M4A/OGG/WebM are converted to WAV before upload.
   - Limits: 200 MB per upload, 25 MB and 10 minutes per clip.
   - A turn with `"audio": null` records an agent that never answered.
   - Uploading the same set name again creates a new version.
2. **Metrics:**
   - **Audio** (DeepEval 4.3.5 voice metrics, measured from the waveform, free, no judge): voice
     reliability, agent responsiveness, audio integrity, turn-taking (needs start times), voice
     naturalness, speech intelligibility, voice consistency (needs 2+ agent clips).
   - **Audio glitches:** detection is deterministic; the judge writes the explanation.
   - **Transcript** (judge): call goal (custom criteria), answer relevancy, outcome correctness (vs the
     call's `reference`), toxicity.
3. **Results:** each call is one case. The reason names what was found, e.g. *turn 4: audio missing
   (critical); turn 1→2: gap 5.2s*. The case view shows a two-lane call timeline and a player for every
   turn. Gates, history, trends, exports and Re-run work as for other runs.

## Overview, history, MCP and data retention (M6)

- **Overview** shows:
  - the latest pass rate and per-metric means
  - open gate failures and 30-day spend
  - the security attack success rate (ASR)
  - a gate banner, a quality trend chart (with a table view) and the top failing cases
- **Evaluation History** lists every run with filters (type, status, dates, search), shows the trend, and
  exports CSV.
- **MCP server:** `pip install ./mcp_server`, then
  `claude mcp add testmyllm --env TESTMYLLM_URL=... --env TESTMYLLM_TOKEN=tml_... -- testmyllm-mcp`.
  Tools: `score_answers`, `run_evaluation`, `get_run`, `compare_runs` and `list_projects`. See
  `mcp_server/README.md`.
- **Project Settings → Data retention & privacy:**
  - delete runs older than N days (baseline runs are kept)
  - no-persistence mode: new runs are deleted N hours after they start and are never cached

## Testing your chatbot in CI

1. Create a connector to the bot's staging API, a dataset and suite, a baseline, a quality gate and an
   Editor API token.
2. In the bot's repo, add the secrets `TESTMYLLM_URL` and `TESTMYLLM_TOKEN`, and this step:

```bash
pip install ./cli        # or: pip install "git+https://github.com/<you>/ai-testlab.git#subdirectory=cli"
testmyllm run --suite 3 --config testmyllm/run-config.json --baseline 1 --gate 1 --fail-on-gate
testmyllm security --target 2 --attack-set 1 --attack-set 2 --attempts 2 --gate 1 --fail-on-gate
```

`run-config.json` uses `"run_type": "rag"` and an output `{"source": "rag_api", "connector_id": N}`.
GitHub runners must be able to reach TestMyLLM (public URL or a self-hosted runner), and TestMyLLM must
be able to reach the bot. Full example: `.github/workflows/llm-regression.example.yml`.

## Development

```bash
# backend tests (adapter contract tests with a mocked judge + API tests), against the compose Postgres
docker compose up -d db
docker compose run --rm -v ./backend:/app -v ./cli:/cli -v ./mcp_server:/mcp_server backend python -m pytest -q

# frontend dev server with hot reload (proxies /api to localhost:8000)
cd frontend && npm install && npm run dev

# regenerate TypeScript API types after changing backend schemas
npm run gen:api
```

Upgrading Ragas or DeepEval: bump the pin in `backend/requirements.txt` and run
`tests/test_evaluators.py`; the contract tests build the real engine metric classes with the exact
arguments the adapters use and fail if a signature changed.

## Layout

```
backend/app/
  api/          routes (/api/v1)          evaluators/  base, applicability, ragas, deepeval, testmyllm
  core/         config, db, security,                  (agent checks), runner, usage
                errors, redaction         providers/   openrouter (chat, tools, pricing, model catalog)
  models/       SQLAlchemy tables         services/    runs, execution, estimate, security, agents,
  schemas/      Pydantic API models                    voice, insights, retention, regression, exports
  rag/          connector (JSON/SSE,      security/    attack library, detectors, executor, DeepTeam
                token auth), SSRF guard   agents/      sandboxed agent loop, scenario assertions
  voice/        WAV intake, ZIP reader,   evaluators/voice.py  DeepEval voice metrics adapter
                sample pack, clip storage
  workers/      celery app + beat, tasks, provider limiter, rate limiter
frontend/src/   pages, layouts, components (shadcn-style), hooks (TanStack Query), types (generated)
cli/            testmyllm CLI (standard library only)     mcp_server/  MCP server for Claude
docs/decisions.md   decisions where the spec was silent or ambiguous (D1–D33)
docs/guide/     user guide (HTML source + PDF, screenshots)
```

The original Streamlit prototype's logic (OpenRouter client, Ragas metric calls, the
"answer using only this context" prompt) lives on in `evaluators/ragas_evaluator.py`,
`providers/openrouter.py` and `services/runs.py::build_prompt`.
