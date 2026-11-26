# Reusable workflows

These workflows are adapted from CodeReviewAI. Paths and commands marked **project-specific example** should be replaced when applying them elsewhere.

## Add an API endpoint

**Trigger:** A new dashboard or integration capability needs an HTTP contract.

**Steps:**

1. Define validation and response/error behavior in the appropriate route module (**project-specific example:** `apps/api/src/routes/reviews.js` or `auth.js`).
2. Add `requireJwt` and an ownership predicate for user-scoped data; use parameterized DB queries (**project-specific example:** `apps/api/src/middleware/auth.js` and `db/index.js`).
3. Mount the router in the service entry point if it is new (**project-specific example:** `apps/api/src/server.js`).
4. Add the client function and types (**project-specific example:** `apps/web/lib/api.ts`) before wiring UI state.
5. Run the API syntax check and client typecheck (**project-specific example:** `npm run lint`).

**Validation:** Exercise success, malformed input, missing/invalid auth, not-found, and cross-user access cases. If no test harness exists, record the manual checks and add focused tests when introducing one.

## Change the review/agent workflow

**Trigger:** Review routing, a category agent, finding normalization, aggregation, or output format changes.

**Steps:**

1. Trace the request shape from the API worker into the agent endpoint (**project-specific example:** `requestAgentReview` → `apps/agent/main.py`).
2. Update `GraphState` and its reducer if state shape or merge semantics change (**project-specific example:** `apps/agent/graph/state.py`).
3. Change routing/graph order in the supervisor and category logic in the relevant agent module.
4. Preserve finding fields (`category`, `severity`, `title`, `body`, `path`, `line`, `confidence`, `metadata`) and aggregator risk/summary behavior unless the API/DB/UI contracts are updated together.
5. Check deterministic checks and worker-side normalization/deduplication, not only the LLM prompt.

**Validation:** Start the agent (**project-specific example:** `cd apps/agent && uvicorn main:app --host 127.0.0.1 --port 8000`), run a representative `/review`, inspect agent runs and findings, then run the benchmark workflow below.

## Update retrieval or indexing

**Trigger:** Chunking, embeddings, Pinecone metadata, repository indexing, or cross-file context changes.

**Steps:**

1. Inspect `index_repository`, `embed_text`, `chunk_text`, and `retrieve_context` (**project-specific example:** `apps/agent/rag.py`).
2. Preserve namespace isolation and extension/path metadata. Keep the embedding dimension aligned with `EMBEDDING_DIMENSIONS` and the Pinecone index.
3. If changing fallback behavior, verify both configured Hugging Face/Pinecone mode and missing-credential mode.
4. Re-index a small repository or benchmark fixture before relying on retrieval results.

**Validation:** Confirm `/index` reports chunk counts, retrieval returns only the requested namespace/extension, and review logs show the expected context. Do not claim retrieval quality improvements without benchmark evidence.

## Add or update an evaluation

**Trigger:** A detector/prompt/retrieval change needs regression measurement.

**Steps:**

1. Add fixed fixtures and ground truth (**project-specific example:** `evals/datasets/` and `evals/ground_truth.json`); include clean files to measure false positives.
2. Keep the prediction schema compatible with the evaluator: file, line, category, severity, and description.
3. Run the agent and create a review (**project-specific example:** `python evals/run_eval.py --dataset evals/datasets/`).
4. Evaluate by review ID (**project-specific example:** `python evals/evaluate.py --review-id <id>`) or an exported predictions file.
5. Compare precision, recall, F1, severity accuracy, and recall by category. Do not edit ground truth merely to improve a result.

**Validation:** Record the dataset, review ID, command, and metrics. Treat changes in matching, path normalization, or category mapping as evaluator changes requiring review.

## Change GitHub webhook or posting behavior

**Trigger:** New webhook events, changed event filtering, diff extraction, inline comments, or review posting.

**Steps:**

1. Update `shouldQueue`/signature handling (**project-specific example:** `apps/api/src/routes/webhook.js`) and keep raw-body verification before JSON parsing.
2. Trace installation identity and repository ownership through queue payloads and DB upserts.
3. Update changed-line parsing and posting payloads (**project-specific example:** `apps/api/src/services/github.js`).
4. Verify non-retryable GitHub 4xx handling in the worker.

**Validation:** Test ignored events, accepted events, missing/invalid HMAC, missing installation ID, empty/invalid payloads, and posting-disabled mode without using real credentials in fixtures.
