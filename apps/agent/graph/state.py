from typing import Annotated, Any, TypedDict

def merge_findings(left: list, right: list) -> list:
    combined = (left or []) + (right or [])
    deduped = {}
    for item in combined:
        key = (item.get("category"), item.get("severity"), item.get("path"), item.get("line"), item.get("title"))
        if key not in deduped or item.get("confidence", 0) > deduped[key].get("confidence", 0):
            deduped[key] = item
    return sorted(
        deduped.values(),
        key=lambda item: (
            str(item.get("category") or ""),
            str(item.get("severity") or ""),
            str(item.get("path") or ""),
            int(item.get("line") or 0),
            str(item.get("title") or ""),
        ),
    )


def merge_agent_runs(left: dict | None, right: dict | None) -> dict:
    return {**(left or {}), **(right or {})}


def sum_ints(left: int | None, right: int | None) -> int:
    return (left or 0) + (right or 0)


class Finding(TypedDict, total=False):
    category: str
    severity: str
    title: str
    body: str
    path: str | None
    line: int | None
    confidence: float
    metadata: dict[str, Any]


class GraphState(TypedDict, total=False):
    repository: dict[str, Any]
    pullRequest: dict[str, Any]
    files: list[dict[str, Any]]
    diff: str
    agent_plan: list[str]
    findings: Annotated[list[Finding], merge_findings]
    agent_runs: Annotated[dict[str, dict[str, Any]], merge_agent_runs]
    dependency_latency_ms: Annotated[int, sum_ints]
    summary: str
    risk_score: float
    markdown: str
