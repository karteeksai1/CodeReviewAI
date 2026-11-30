// It coordinates GitHub, PostgreSQL, Redis, the LLM, deterministic analyzers, 
// and BullMQ retries to turn an incoming pull request into a persisted review with 
// AI-generated feedback posted back to GitHub.
import { Worker } from "bullmq";
import crypto from "crypto";
import { config } from "../config.js";
import { createIndexingJob, createReview, initDb, insertFindings, query, updateIndexingJob, updateReview, upsertAgentRuns, upsertPullRequest, upsertRepository } from "../db/index.js";
import { logger } from "../logger.js";
import { requestAgentIndex, requestAgentReview } from "../services/agent-bridge.js";
import { fetchPullRequestContext, postReviewSummary } from "../services/github.js";
import { runDeterministicChecks, deduplicateFindings, normalizeCategory } from "../services/deterministic-checks.js";
import { connection, REVIEW_QUEUE_NAME } from "./index.js";

await initDb();

function isNonRetryableError(err) {
  if (!err) return false;
  const status = err.status || err.statusCode || err.response?.status;
  if (status && status >= 400 && status < 500 && status !== 429) {
    return true;
  }
  const msg = (err.message || "").toLowerCase();
  if (msg.includes("unprocessable entity") || msg.includes("validation failed") || msg.includes("422") || msg.includes("400") || msg.includes("403") || msg.includes("401") || msg.includes("404")) {
    if (!msg.includes("429")) {
      return true;
    }
  }
  return false;
}

async function resolveRepoUserId(fullName, installationId) {
  const repoRes = await query("select user_id from repositories where full_name = $1", [fullName]).catch(() => ({ rows: [] }));
  if (repoRes.rows[0]?.user_id) {
    return repoRes.rows[0].user_id;
  }
  if (installationId) {
    const res = await query("select user_id from repositories where installation_id = $1 and user_id is not null limit 1", [installationId]).catch(() => ({ rows: [] }));
    if (res.rows[0]) return res.rows[0].user_id;
  }
  return null;
}

async function handleIndexingJob(job, payload) {
  const repository = payload.repository;
  const pullRequest = payload.pull_request;
  const installationId = payload.installation?.id;
  if (!repository?.full_name || !pullRequest?.merged) {
    return { skipped: true };
  }
  if (repository.default_branch && pullRequest.base?.ref && pullRequest.base.ref !== repository.default_branch) {
    logger.info({ jobId: job.id, repository: repository.full_name, baseRef: pullRequest.base.ref }, "skipping index refresh for non-default branch merge");
    return { skipped: true, reason: "non-default-branch" };
  }

  const userId = await resolveRepoUserId(repository.full_name, installationId);
  await upsertRepository(repository, installationId, userId);
  const indexingJob = await createIndexingJob(repository.full_name, userId);

  try {
    await updateIndexingJob(indexingJob?.id, { status: "indexing", message: `Refreshing index after PR #${pullRequest.number} merge` });
    const result = await requestAgentIndex({
      repoPath: repository.full_name,
      namespace: repository.full_name.replace("/", "__"),
      requestId: String(job.id),
      onProgress: async (status) => {
        await updateIndexingJob(indexingJob?.id, { status });
      }
    });
    await updateIndexingJob(indexingJob?.id, {
      status: "completed",
      chunks: result.chunks,
      embedded: result.chunks,
      message: `Codebase index refreshed after PR #${pullRequest.number} merge`
    });
    logger.info({ jobId: job.id, repository: repository.full_name, chunks: result.chunks }, "merged PR index refresh completed");
    return { indexed: true, chunks: result.chunks, namespace: result.namespace };
  } catch (err) {
    const message = err.message || String(err);
    if (isNonRetryableError(err)) {
      try {
        await job.discard();
      } catch (discardErr) {
        logger.error({ jobId: job.id, err: discardErr }, "failed to discard indexing job");
      }
    }
    await updateIndexingJob(indexingJob?.id, { status: "failed", message });
    throw err;
  }
}

const worker = new Worker(REVIEW_QUEUE_NAME, async (job) => {
  logger.info({ jobId: job.id, jobName: job.name }, "job received");
  const { eventName, payload } = job.data;
  if (job.name === "index" || (eventName === "pull_request" && payload.action === "closed" && payload.pull_request?.merged === true)) {
    return handleIndexingJob(job, payload);
  }
  if (eventName !== "pull_request") return { skipped: true };

  const repository = payload.repository;
  const pullRequest = payload.pull_request;
  const installationId = payload.installation?.id;
  const [owner, repo] = repository.full_name.split("/");

  const userId = await resolveRepoUserId(repository.full_name, installationId);
  
  const repoRow = await upsertRepository(repository, installationId, userId);
  const prRow = await upsertPullRequest(repoRow?.id, pullRequest);
  let review;
  const existingReviewRes = await query("select * from reviews where queue_job_id = $1", [String(job.id)]);
  if (existingReviewRes.rows[0]) {
    review = existingReviewRes.rows[0];
    const attempt = job.attemptsMade + 1;
    const maxAttempts = job.opts?.attempts || 5;
    const retryStatus = `retrying (attempt ${attempt}/${maxAttempts})`;
    await updateReview(review.id, { status: retryStatus, error: null, completedAt: null });
    await upsertAgentRuns(review.id, ["security", "performance", "style"].map((agent) => ({
      agent,
      status: retryStatus,
      error: null
    })));
    await query("delete from findings where review_id = $1", [review.id]);
    await updateReview(review.id, { status: "in_progress" });
    await upsertAgentRuns(review.id, ["security", "performance", "style"].map((agent) => ({
      agent,
      status: "running",
      startedAt: new Date()
    })));
  } else {
    review = await createReview({
      pullRequestId: prRow?.id,
      queueJobId: String(job.id),
      status: "in_progress",
      headSha: pullRequest.head?.sha,
      baseSha: pullRequest.base?.sha
    });
    await upsertAgentRuns(review?.id, ["security", "performance", "style"].map((agent) => ({
      agent,
      status: "running",
      startedAt: new Date()
    })));
  }

  const requestId = crypto.randomUUID();
  try {
    const context = await fetchPullRequestContext({ owner, repo, pullNumber: pullRequest.number, installationId });
    await updateReview(review?.id, {
      mergeable: context.pullRequest.mergeable,
      mergeableState: context.pullRequest.mergeableState,
      conflictDetails: context.pullRequest.conflictDetails
    });
    const totalPatchChars = (context.files || []).reduce((sum, f) => sum + (f.patch ? f.patch.length : 0), 0);
    logger.info(
      {
        jobId: job.id,
        pullNumber: pullRequest.number,
        fileCount: context.files?.length || 0,
        totalPatchChars,
        diffLength: context.diff?.length || 0,
        files: (context.files || []).map((f) => ({ path: f.path, status: f.status, patchLength: (f.patch || "").length }))
      },
      "Dispatching review payload to agent"
    );
    if (totalPatchChars < 15 && (!context.diff || context.diff.trim().length < 15)) {
      logger.warn(
        {
          jobId: job.id,
          pullNumber: pullRequest.number,
          totalPatchChars,
          diffLength: context.diff?.length || 0
        },
        "Diff resolved to empty or near-empty content; review may yield 0 findings"
      );
    }
    const agentResult = await requestAgentReview(context, requestId, async (status) => {
      await updateReview(review?.id, { status });
    });
    const rawFindings = agentResult.findings ?? [];
    const deterministicFindings = runDeterministicChecks(context.files);
    rawFindings.push(...deterministicFindings);
    const normalizedRaw = rawFindings.map((f) => ({
      ...f,
      category: normalizeCategory(f.category, f.title, f.body)
    }));
    const findings = deduplicateFindings(normalizedRaw);
    await insertFindings(review?.id, findings);
    const finalAgentRuns = (agentResult.agent_runs ?? []).map((run) => {
      let count = 0;
      if (run.agent === "security") {
        count = findings.filter((f) => f.category === "security").length;
      } else if (run.agent === "performance") {
        count = findings.filter((f) => f.category === "performance").length;
      } else if (run.agent === "style") {
        count = findings.filter((f) => f.category !== "security" && f.category !== "performance").length;
      } else {
        count = findings.filter((f) => f.category === run.agent).length;
      }
      return {
        ...run,
        finding_count: count
      };
    });
    await upsertAgentRuns(review?.id, finalAgentRuns);
    let finalSummary = agentResult.summary;
    let finalRiskScore = agentResult.risk_score;
    if (deterministicFindings.length > 0) {
      const severityWeights = { critical: 10, high: 7, medium: 4, low: 2, info: 0 };
      const sumWeights = findings.reduce((sum, item) => sum + (severityWeights[item.severity] ?? 0), 0);
      finalRiskScore = Math.min(100, Math.round((sumWeights / 3) * 100) / 100);
      const sorted = [...findings].sort((a, b) => (severityWeights[b.severity] ?? 0) - (severityWeights[a.severity] ?? 0));
      const highestPriority = sorted[0];
      finalSummary = `Detected ${findings.length} finding(s). Highest priority: ${highestPriority.severity} ${highestPriority.category} issue, ${highestPriority.title}.`;
    }
    if (findings.length === 0 && totalPatchChars < 15 && (!context.diff || context.diff.trim().length < 15)) {
      finalSummary = "Warning: Diff resolved to empty or near-empty content. No code was available to review.";
    }
    const posted = await postReviewSummary({ owner, repo, pullNumber: pullRequest.number, installationId, headSha: context.pullRequest.headSha, summary: finalSummary, findings, files: context.files });
    await updateReview(review?.id, { status: "completed", summary: finalSummary, riskScore: finalRiskScore, postedToGithub: posted, completedAt: new Date() });
    return { findings: findings.length, riskScore: finalRiskScore, posted };
  } catch (err) {
    let message = err.message || String(err);
    const nonRetryable = isNonRetryableError(err);
    if (nonRetryable) {
      message = `[unrecoverable] ${message}`;
      try {
        await job.discard();
      } catch (discardErr) {
        logger.error({ jobId: job.id, err: discardErr }, "failed to discard job");
      }
    }
    await upsertAgentRuns(review?.id, ["security", "performance", "style"].map((agent) => ({
      agent,
      status: "failed",
      completedAt: new Date(),
      error: message
    })));
    await updateReview(review?.id, { status: "failed", error: message, completedAt: new Date() });
    if (nonRetryable) {
      const wrappedErr = new Error(message);
      wrappedErr.status = err.status;
      throw wrappedErr;
    }
    throw err;
  }
}, {
  connection,
  concurrency: config.queueConcurrency,
  stalledInterval: 300000,
  maxStalledCount: 3,
  lockDuration: 300000
});

worker.on("completed", (job, result) => logger.info({ jobId: job.id, result }, "review job completed"));
worker.on("failed", (job, err) => logger.error({ jobId: job?.id, err }, "review job failed"));
logger.info({ concurrency: config.queueConcurrency }, "review worker started");
