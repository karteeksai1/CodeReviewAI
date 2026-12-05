# CodeReviewAI

Async PR reviewer with an Express webhook/API, Redis-backed BullMQ workers, a FastAPI + LangGraph agent layer, Groq-powered review agents, Hugging Face embeddings, Pinecone RAG, and Neon Postgres persistence.

No Docker is required. The intended deployment target is Render for the API, worker, agent, and Redis, Neon for Postgres, Pinecone for vectors, Groq for the LLM, Hugging Face for embeddings, and Vercel for the web dashboard.

## Structure

```text
apps/api      Express webhook, REST API, BullMQ queue, worker, GitHub App services
apps/agent    FastAPI + LangGraph supervisor, Groq agents, aggregation, Hugging Face codebase RAG
apps/web      Next.js dashboard for Vercel
render.yaml   Render blueprint
```

## Local Setup

```bash
cp .env.example .env
npm install
python -m venv apps/agent/.venv
source apps/agent/.venv/bin/activate
pip install -r apps/agent/requirements.txt
```

Set these core values in `.env`:

```bash
NEON_DATABASE_URL="postgresql://user:pass@ep-example.us-east-1.aws.neon.tech/codereviewai?sslmode=require"
REDIS_URL="redis://..."
GROQ_API_KEY="gsk_..."
GROQ_MODEL="llama-3.3-70b-versatile"
HUGGINGFACE_API_KEY="hf_..."
HUGGINGFACE_EMBEDDING_MODEL="sentence-transformers/all-MiniLM-L6-v2"
EMBEDDING_DIMENSIONS=384
PINECONE_API_KEY="..."
PINECONE_INDEX="codereviewai"
GITHUB_APP_INSTALL_URL="https://github.com/apps/your-app-name/installations/new"
```

Create the Pinecone index with the same dimension as the Hugging Face model output. The default `sentence-transformers/all-MiniLM-L6-v2` model uses `384` dimensions.

Run services in separate terminals:

```bash
npm run dev:api    # Express API on http://localhost:3001
npm run dev:worker
cd apps/agent && uvicorn main:app --reload --port 8000
npm run dev:web    # Next.js dashboard on http://localhost:3000
```

Open the dashboard at `http://localhost:3000/login`. Default credentials are `admin@codereviewai.local` / `changeme`.

The GitHub webhook endpoint is `POST /webhook`. It verifies the HMAC signature and returns `202 Accepted` after enqueueing review work.

## Deploy

Use `render.yaml` for Render services. Add `NEON_DATABASE_URL` from Neon to both the API and worker services. Add `GROQ_API_KEY`, `HUGGINGFACE_API_KEY`, `PINECONE_API_KEY`, and `PINECONE_INDEX` to the agent service.

Deploy `apps/web` separately to Vercel and set `NEXT_PUBLIC_API_URL` to your Render API URL.

## Evaluation Benchmark

The multi-agent review pipeline is evaluated against a 30-file benchmark dataset covering BUG, SECURITY, PERFORMANCE, and STYLE categories.

| Metric | Baseline (Review 94) | Latest (Review 100) |
|--------|----------------------|---------------------|
| **Overall Recall** | 29.73% | **83.78%** |
| **Precision** | 75.86% | 79.60% |
| **F1 Score** | 42.72% | **62.31%** |
| **Bug Recall** | 26.67% | **93.33%** |
| **Performance Recall** | 16.67% | **77.78%** |
| **Security Recall** | 63.64% | **86.36%** |
| **Style Recall** | 5.26% | **78.95%** |

See [`evals/README.md`](evals/README.md) for benchmark setup and evaluation workflows.

## Incremental embedding and safe publication

Index refreshes reuse vectors when chunk text, path, and embedding configuration are unchanged. Source parsing and metadata are rebuilt to capture dependency changes. Each refresh uploads a complete staging namespace and waits for its records to become readable before publishing its pointer in Pinecone's `__index_catalog` namespace. Retrieval resolves that pointer; legacy indexes remain readable until the first successful publication. Deleted and renamed chunks are omitted from the new generation. Embedding API failures abort publication.

This saves embedding calls; it still scans the repository and uploads all vectors for safe snapshot publication. Index writers are serialized per repository on one agent host (including multiple processes). Deploy a single indexing host; multiple hosts require a distributed lock. Old generations are retained to protect in-flight readers and allow recovery; operators should remove unused generations after a retention window. Staging failures retain the previous published index.

## Review risk score

New reviews persist a versioned `risk_details` explanation alongside the numeric score. The API always computes it from final normalized, deduplicated findings. The dashboard shows severity counts and contributions before the cap. The existing formula remains `min(100, sum(weights)/3)` with critical/high/medium/low/info weights 100/80/55/25/10. This is an uncalibrated prioritization heuristic, not a probability. Historical reviews retain their original score and show no saved breakdown. Calibration requires labeled historical PR outcomes; no measured calibration is claimed.
