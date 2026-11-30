import asyncio
import time
from datetime import datetime, timezone
from time import perf_counter
from typing import Any

import structlog

from graph.state import GraphState, merge_findings
from llm.groq import groq_json, request_id_var, token_usage_var

CATEGORY_AGENTS = ("security", "performance", "style")

logger = structlog.get_logger()

GRAPH = None


async def supervisor_node(state: GraphState) -> GraphState:
    req_id = request_id_var.get()
    start_time = time.perf_counter()
    tokens_before = token_usage_var.get()
    system = (
        "You are routing supervisor for CodeReviewAI. Return JSON only: {\"agent_plan\": [...]}. "
        "Available agents: 'security', 'performance', 'style'. "
        "Rules: "
        "- Include 'security' if diff touches auth, secrets, passwords, credentials, tokens, crypto, input validation, SQL, or shell commands. "
        "- Include 'performance' if diff touches database queries, caching, concurrency, resource allocation, file handles, or loops. "
        "- Always include 'style' for bugs, runtime errors, logic errors, and code quality. "
        "Select relevant agents."
    )
    diff_content = state.get("diff", "")
    if not diff_content:
        from llm.groq import diff_excerpt
        diff_content = diff_excerpt(state.get("files", []))
    user = f"Diff:\n{diff_content}"
    logger.info(
        "Supervisor dispatch diff prepared",
        request_id=req_id,
        diff_length=len(diff_content),
        diff_preview=diff_content[:300] if diff_content else "",
    )
    diff_lower = diff_content.lower()
    try:
        result = await groq_json(system, user)
        plan = result.get("agent_plan", ["security", "performance", "style"])
        if any(kw in diff_lower for kw in ["password", "secret", "token", "credential", "admin", "auth", "eval", "users/:id"]):
            if "security" not in plan:
                plan.append("security")
        if any(kw in diff_lower for kw in ["open(", "query", "database", "orders", "cache"]):
            if "performance" not in plan:
                plan.append("performance")
        if "style" not in plan:
            plan.append("style")
    except Exception as e:
        logger.exception("Supervisor routing failed, using fallback plan", error=str(e))
        plan = ["security", "performance", "style"]
    duration = int((time.perf_counter() - start_time) * 1000)
    tokens_used = token_usage_var.get() - tokens_before
    logger.info(
        "Agent completed",
        agent="supervisor",
        request_id=req_id,
        latency_ms=duration,
        token_usage=tokens_used,
        plan=plan
    )
    return {"agent_plan": plan}


async def _run_category_node(agent_name: str, loader, state: GraphState) -> dict[str, Any]:
    req_id = request_id_var.get()
    started_at = datetime.now(timezone.utc).isoformat()
    start_time = time.perf_counter()
    tokens_before = token_usage_var.get()
    findings = []
    dep_latency = 0
    status = "skipped"
    error_msg = None

    if agent_name in state.get("agent_plan", []):
        # Pass an isolated shallow copy so concurrent agents never mutate shared state.
        local_state = {**state, "dependency_latency_ms": 0}
        try:
            agent_fn = loader()
            findings = await agent_fn(local_state)
            dep_latency = int(local_state.get("dependency_latency_ms", 0) or 0)
            status = "completed"
        except Exception as exc:
            status = "failed"
            error_msg = str(exc)
            logger.exception("Category agent failed", agent=agent_name, request_id=req_id, error=error_msg)

    completed_at = datetime.now(timezone.utc).isoformat()
    duration = int((time.perf_counter() - start_time) * 1000)
    tokens_used = token_usage_var.get() - tokens_before
    logger.info(
        "Agent completed",
        agent=agent_name,
        status=status,
        request_id=req_id,
        latency_ms=duration,
        token_usage=tokens_used,
        findings_count=len(findings),
    )
    run_entry: dict[str, Any] = {
        "agent": agent_name,
        "status": status,
        "started_at": started_at,
        "completed_at": completed_at,
        "duration_ms": duration,
        "finding_count": len(findings),
    }
    if error_msg:
        run_entry["error"] = error_msg
    return {
        "findings": findings,
        "dependency_latency_ms": dep_latency,
        "agent_runs": {agent_name: run_entry},
    }


def _load_security_agent():
    from graph.agents.security import security_agent
    return security_agent


def _load_performance_agent():
    from graph.agents.performance import performance_agent
    return performance_agent


def _load_style_agent():
    from graph.agents.style import style_agent
    return style_agent


async def security_node(state: GraphState) -> dict[str, Any]:
    return await _run_category_node("security", _load_security_agent, state)


async def performance_node(state: GraphState) -> dict[str, Any]:
    return await _run_category_node("performance", _load_performance_agent, state)


async def style_node(state: GraphState) -> dict[str, Any]:
    return await _run_category_node("style", _load_style_agent, state)


async def aggregator_node(state: GraphState) -> GraphState:
    req_id = request_id_var.get()
    start_time = time.perf_counter()
    tokens_before = token_usage_var.get()
    from graph.nodes.aggregator import aggregate_findings
    result = aggregate_findings(state)
    duration = int((time.perf_counter() - start_time) * 1000)
    tokens_used = token_usage_var.get() - tokens_before
    logger.info(
        "Agent completed",
        agent="aggregator",
        request_id=req_id,
        latency_ms=duration,
        token_usage=tokens_used
    )
    return result


async def github_poster_node(state: GraphState) -> GraphState:
    req_id = request_id_var.get()
    start_time = time.perf_counter()
    tokens_before = token_usage_var.get()
    from graph.nodes.github_poster import prepare_github_post
    result = await prepare_github_post(state)
    duration = int((time.perf_counter() - start_time) * 1000)
    tokens_used = token_usage_var.get() - tokens_before
    logger.info(
        "Agent completed",
        agent="github_poster",
        request_id=req_id,
        latency_ms=duration,
        token_usage=tokens_used
    )
    return result


def route_agents(state: GraphState) -> list[str]:
    plan = state.get("agent_plan", list(CATEGORY_AGENTS))
    selected = [agent for agent in CATEGORY_AGENTS if agent in plan]
    return selected or ["aggregator"]


def get_graph():
    global GRAPH
    if GRAPH is not None:
        return GRAPH
    try:
        from langgraph.graph import END, START, StateGraph
    except Exception:
        return None
    workflow = StateGraph(GraphState)
    workflow.add_node("supervisor", supervisor_node)
    workflow.add_node("security", security_node)
    workflow.add_node("performance", performance_node)
    workflow.add_node("style", style_node)
    workflow.add_node("aggregator", aggregator_node)
    workflow.add_node("github_poster", github_poster_node)
    workflow.add_edge(START, "supervisor")
    workflow.add_conditional_edges("supervisor", route_agents, ["security", "performance", "style", "aggregator"])
    workflow.add_edge("security", "aggregator")
    workflow.add_edge("performance", "aggregator")
    workflow.add_edge("style", "aggregator")
    workflow.add_edge("aggregator", "github_poster")
    workflow.add_edge("github_poster", END)
    GRAPH = workflow.compile()
    return GRAPH


async def run_review(payload: dict[str, Any]) -> dict[str, Any]:
    started = datetime.now(timezone.utc)
    timer = perf_counter()
    state: GraphState = {
        "repository": payload["repository"],
        "pullRequest": payload["pullRequest"],
        "files": payload.get("files", []),
        "diff": payload.get("diff", ""),
        "findings": [],
        "agent_runs": {},
        "dependency_latency_ms": 0,
    }
    graph = get_graph()
    if graph is not None:
        final_state = await graph.ainvoke(state)
    else:
        from graph.nodes.aggregator import aggregate_findings
        from graph.nodes.github_poster import prepare_github_post
        state.update(await supervisor_node(state))
        plan = state.get("agent_plan", list(CATEGORY_AGENTS))
        node_map = {
            "security": security_node,
            "performance": performance_node,
            "style": style_node,
        }
        selected_nodes = [node_map[agent](state) for agent in CATEGORY_AGENTS if agent in plan]
        node_results = await asyncio.gather(*selected_nodes) if selected_nodes else []
        merged_findings = []
        merged_runs: dict[str, dict[str, Any]] = {}
        total_dep_latency = 0
        for res in node_results:
            merged_findings = merge_findings(merged_findings, res.get("findings", []))
            merged_runs.update(res.get("agent_runs", {}))
            total_dep_latency += int(res.get("dependency_latency_ms", 0) or 0)
        state["findings"] = merged_findings
        state["agent_runs"] = merged_runs
        state["dependency_latency_ms"] = total_dep_latency
        state.update(aggregate_findings(state))
        state.update(await prepare_github_post(state))
        final_state = state
    actual_code_chars = sum(len((f.get("patch") or "").strip()) for f in payload.get("files", []))
    diff_chars = len(payload.get("diff", "").strip())
    if actual_code_chars < 15 and diff_chars < 15:
        logger.warning(
            "Empty or near-empty diff detected for PR review",
            pr=payload.get("pullRequest", {}).get("number"),
            file_count=len(payload.get("files", [])),
            diff_length=diff_chars,
        )
    completed = datetime.now(timezone.utc)
    duration_ms = int((perf_counter() - timer) * 1000)
    planned = set(final_state.get("agent_plan", ["security", "performance", "style"]))
    findings = final_state.get("findings", [])
    dep_latency = final_state.get("dependency_latency_ms", 0)
    logger.info(
        "Review run complete",
        total_duration_ms=duration_ms,
        dependency_latency_ms=dep_latency,
        planned=list(planned)
    )
    recorded_runs = final_state.get("agent_runs", {})
    agent_runs = []
    for agent in CATEGORY_AGENTS:
        if agent in recorded_runs:
            run_data = dict(recorded_runs[agent])
            run_data["finding_count"] = len([item for item in findings if item.get("category") == agent])
            agent_runs.append(run_data)
        else:
            agent_runs.append({
                "agent": agent,
                "status": "completed" if agent in planned else "skipped",
                "started_at": started.isoformat(),
                "completed_at": completed.isoformat(),
                "duration_ms": 0 if agent not in planned else duration_ms,
                "finding_count": len([item for item in findings if item.get("category") == agent]),
            })
    summary = final_state.get("summary", "Review complete.")
    if not findings and actual_code_chars < 15 and diff_chars < 15:
        summary = "Warning: Empty or near-empty diff detected for this pull request. No files could be analyzed."
    return {
        "summary": summary,
        "risk_score": final_state.get("risk_score", 0),
        "findings": findings,
        "markdown": final_state.get("markdown", ""),
        "agent_plan": final_state.get("agent_plan", []),
        "agent_runs": agent_runs,
        "dependency_latency_ms": dep_latency,
    }
