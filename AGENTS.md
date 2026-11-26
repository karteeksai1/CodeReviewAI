# CodeReviewAI agent guide

This file is repository-specific guidance. Read it with `README.md`, `FEATURES.md`, and the relevant package manifest before changing code.

## What the application does

CodeReviewAI accepts GitHub pull-request webhooks, queues review work, runs a multi-agent review, persists findings, and optionally posts a review back to GitHub. It also provides a dashboard for authentication, review lookup, queue status, agent runs, repository indexing, and service health.

The repository is a JavaScript/Python monorepo, not a single framework application:

- `apps/api/` is an ES-module Express API. `src/server.js` mounts `/webhook`, `/auth`, and `/reviews`, initializes Neon/Postgres, starts health checks, and imports the BullMQ worker.
- `apps/api/src/queue/` uses BullMQ with Redis. `worker.js` fetches GitHub PR context, invokes the agent service, adds deterministic checks, deduplicates findings, writes review data, and posts the result.
- `apps/api/src/db/index.js` is the PostgreSQL/Neon data-access layer and runs idempotent schema initialization when enabled.
- `apps/agent/` is a FastAPI service. `main.py` exposes `/health`, `/warmup`, `/review`, and `/index`; `graph/supervisor.py` routes to security, performance, and style agents, then aggregates and formats findings.
- `apps/agent/rag.py` indexes supported source files into Pinecone using Hugging Face embeddings (or a deterministic hash fallback) and retrieves context using Pinecone metadata filtering.
- `apps/web/` is a Next.js 15 dashboard using React 19 and TypeScript. `app/` contains routes/UI; `lib/api.ts` contains API calls and types; `lib/auth.tsx` contains client auth state.
- `evals/` contains the current 30-file benchmark runner/evaluator. `code_review_eval_dataset/` is a second, standalone dataset/evaluator copy.

## Verified stack and integrations

- Node.js `>=20` for `apps/api`; Python `3.12.8` is declared in `apps/agent/runtime.txt`.
- Express, `@octokit/rest`/`@octokit/auth-app`, BullMQ, ioredis, pg, bcryptjs, jsonwebtoken, pino, dotenv, and TypeScript are declared by the API.
- FastAPI, Uvicorn, Pydantic, LangGraph, Pinecone client, rank-bm25, httpx, python-dotenv, and structlog are declared by the agent. Groq is called through its OpenAI-compatible HTTP endpoint in `apps/agent/llm/groq.py`.
- Runtime services named by the code/configuration: GitHub App, Redis, Neon/Postgres, Groq, Hugging Face inference, Pinecone, Render, and Vercel.
- `render.yaml` defines separate Render API, worker, and agent services. `apps/web/vercel.json` identifies the web app as Next.js.

## Where to make changes

- Webhook acceptance, event filtering, HMAC verification: `apps/api/src/routes/webhook.js`.
- Login/signup/JWT behavior: `apps/api/src/routes/auth.js` and `apps/api/src/middleware/auth.js`.
- Review and indexing API behavior: `apps/api/src/routes/reviews.js`.
- Queue identity, retry/backoff, and deduplication: `apps/api/src/queue/index.js`; job processing and retry classification: `apps/api/src/queue/worker.js`.
- GitHub API context, changed-line handling, and comment posting: `apps/api/src/services/github.js`.
- Agent HTTP boundary: `apps/api/src/services/agent-bridge.js`; environment defaults: `apps/api/src/config.js`.
- Tables, migrations, ownership scoping, and persistence queries: `apps/api/src/db/index.js`.
- Agent request models/endpoints: `apps/agent/main.py`; routing/graph order: `apps/agent/graph/supervisor.py`; state/deduplication: `apps/agent/graph/state.py`.
- Category-specific detection/prompts: `apps/agent/graph/agents/security.py`, `performance.py`, and `style.py`.
- Ranking, deduplication, risk score, and summary: `apps/agent/graph/nodes/aggregator.py`.
- Embedding, chunking, indexing, and retrieval: `apps/agent/rag.py`.
- Dashboard API contracts: `apps/web/lib/api.ts`; pages/components/styles: `apps/web/app/`.

## Commands verified from repository files

From the repository root:

```bash
npm install
npm run dev:api
npm run dev:worker
npm run dev:web
npm run lint
npm run start:api
npm run start:worker
```

The agent setup/run commands documented by `README.md` are:

```bash
python -m venv apps/agent/.venv
source apps/agent/.venv/bin/activate
pip install -r apps/agent/requirements.txt
cd apps/agent && uvicorn main:app --reload --port 8000
```

The web production commands are defined in `apps/web/package.json`:

```bash
npm --workspace apps/web run build
npm --workspace apps/web run start
```

There is no package `test` script, Jest/Vitest configuration, ESLint configuration, or repository test directory. `npm run lint` is the verified root check: API `node --check` plus web `tsc --noEmit`. `python3 -m compileall` is not a clean check in this checkout because existing nested `__pycache__` paths are not writable; use a temporary bytecode prefix if Python syntax checking is needed.

## Conventions, boundaries, and pitfalls

- Preserve the service boundaries: the API owns GitHub webhooks, auth, queueing, persistence, and posting; the agent owns review analysis/indexing; the web app calls the API through `lib/api.ts`.
- Webhook bodies must remain raw until HMAC verification. Production requires `GITHUB_WEBHOOK_SECRET`; non-production can skip verification only when the secret is empty or `replace-me`.
- Protect secrets. Use environment variables; never commit `.env`, PEM files, API keys, database URLs, or tokens. The `.gitignore` explicitly excludes `.env` and `*.pem`.
- Keep authenticated review/indexing operations scoped by `req.user.sub`; preserve parameterized SQL in the DB layer. Do not weaken `requireJwt` or replace ownership predicates with unscoped queries.
- Queue jobs use exponential backoff (five attempts by default). Worker 4xx/validation/auth/not-found failures are treated as non-retryable; do not turn those into infinite retries.
- The agent graph currently runs supervisor → security → performance → style → aggregator → GitHub poster. The graph is sequential even though agent findings are merged/deduplicated; preserve state keys and the `GraphState` reducer when adding a node.
- Finding paths/lines must point to added diff lines where possible. Categories are normalized in the API worker; severities and finding shape must remain compatible with `GraphState`, DB columns, and `apps/web/lib/api.ts`.
- RAG namespaces are derived from the repository full name. Keep repository/extension metadata filters intact when changing retrieval to avoid unrelated context.
- `config.js` defaults the API port to `3000`; local README examples use `3001`, which requires `API_PORT`/`PORT` or `.env` to override the default. Confirm the effective environment before changing clients or deployment config.
- Recommendation: add or update focused tests alongside changed behavior when introducing a test harness; keep new environment variables documented in `README.md` and `render.yaml`; use existing structured logging and error middleware rather than ad hoc output.

## Change-validation checklist

1. Read the target service manifest and the relevant route/worker/agent/UI code.
2. Keep secrets out of diffs and preserve auth, repository ownership, raw webhook verification, and parameterized SQL.
3. Run `npm run lint`; run the web build when the environment permits it.
4. For agent changes, run the agent locally and exercise `/health` or the relevant `/review`/`/index` path with configured dependencies.
5. For review behavior, run the benchmark workflow in `SKILLS.md`/`evals/README.md` and compare precision, recall, F1, severity accuracy, and category recall.
6. Inspect `git diff --check` and `git status --short`; confirm only intended files changed.
