"""
Phase 1 Codebase RAG Helper for Support Desk Specialists
-------------------------------------------------------
Connects Support Desk agents (`frontend_agent`, `backend_api_agent`, `deploy_agent`, `question_agent`)
to the project-aware hybrid code index via `backend/cloud/factories.py` (`local` or `gcp`).
Returns redacted `file:line` citations and a concise suspected-area summary.
"""

import logging
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from backend.support.security import redact_secrets

logger = logging.getLogger("support_code_rag")

FRONTEND_PATH_HINTS = ("frontend/", ".jsx", ".tsx", ".css", "components/")
BACKEND_PATH_HINTS = ("backend/", "mcp_server/", "pipelines/", "project_init/", "infra/", ".py", ".sql")


_EXPLICIT_FILE_RE = re.compile(
    r"[A-Za-z0-9_./-]*[A-Za-z0-9_-]+\.(?:py|jsx|tsx|js|ts|mjs|css|sql|ya?ml)\b",
    re.IGNORECASE,
)


def _extract_file_hints(text: str) -> List[str]:
    seen: List[str] = []
    for match in _EXPLICIT_FILE_RE.findall(text or ""):
        clean = match.strip("./").lower()
        if clean and clean not in seen:
            seen.append(clean)
    return seen


def _extract_query_terms(text: str) -> set[str]:
    stop = {
        "the", "and", "for", "with", "when", "that", "this", "from", "into",
        "returns", "return", "error", "issue", "broken", "please", "check",
    }
    return {
        tok.lower()
        for tok in re.findall(r"[A-Za-z0-9_./-]{3,}", text or "")
        if tok.lower() not in stop
    }


def _score_relevance(query: str, chunk: Dict[str, Any], agent_role: str) -> float:
    base_score = float(chunk.get("score") or 0.0)
    path = str(chunk.get("file_path") or "").lower()
    haystack = f"{path} {chunk.get('symbol_name', '')} {chunk.get('summary', '')} {chunk.get('snippet', '')}".lower()

    terms = _extract_query_terms(query)
    hits = sum(1 for t in terms if t in haystack)
    bonus = min(hits * 0.12, 0.45)

    for file_hint in _extract_file_hints(query):
        basename = file_hint.rsplit("/", 1)[-1]
        if file_hint in path:
            bonus += 0.50
        elif basename and basename in path:
            bonus += 0.35

    if agent_role == "frontend_agent" and any(h in path for h in FRONTEND_PATH_HINTS):
        bonus += 0.15
    elif agent_role == "backend_api_agent" and any(h in path for h in BACKEND_PATH_HINTS):
        bonus += 0.10

    if agent_role != "question_agent":
        from project_init.retriever import is_code_file_path
        if not is_code_file_path(path):
            bonus -= 0.35

    return base_score + bonus


def build_suspected_area_summary(
    linked_code: List[Dict[str, Any]],
    target_project: str = "fixdesk",
    agent_role: str = "backend_api_agent",
) -> str:
    """Create a factual suspected-area summary citing only verified indexed file:line entries."""
    if not linked_code:
        return (
            f"No relevant code chunks were found in the indexed codebase for project '{target_project}'. "
            "Run project indexing if this repository has recently changed."
        )

    top_citations = [c["citation"] for c in linked_code[:3] if c.get("citation")]
    lead = linked_code[0]
    lead_symbol = f" around `{lead['symbol_name']}`" if lead.get("symbol_name") else ""
    lead_summary = redact_secrets(str(lead.get("summary") or "")).strip()
    role_label = agent_role.replace("_", " ")

    summary = (
        f"Routed to {role_label} for project '{target_project}'. "
        f"Suspected code area includes {', '.join(top_citations)}"
        f"{lead_symbol}."
    )
    if lead_summary:
        summary += f" {lead_summary}"
    return summary.strip()


def retrieve_code_context_for_ticket(
    message: str,
    target_project: str = "fixdesk",
    agent_role: str = "backend_api_agent",
    top_k: int = 4,
    search_fn: Optional[Callable[..., List[Dict[str, Any]]]] = None,
) -> Tuple[List[Dict[str, Any]], str]:
    """
    Query the Phase 1 Codebase RAG for relevant files and line ranges.
    Always handles unindexed/empty repos cleanly without failing ticket triage.
    """
    clean_query = redact_secrets((message or "").strip())
    if not clean_query:
        return [], f"No query text available to search codebase for project '{target_project}'."

    want_code_only = agent_role != "question_agent"
    file_hints = _extract_file_hints(clean_query)
    try:
        if search_fn is None:
            from project_init.retriever import search_codebase as default_search
            raw_hits = list(
                default_search(
                    project=target_project,
                    query=clean_query,
                    top_k=max(top_k * 2, 6),
                    code_only=want_code_only,
                )
                or []
            )
            if file_hints:
                seen_paths = {str(item.get("file_path") or "").lower() for item in raw_hits}
                missing_hints = [
                    h.rsplit("/", 1)[-1]
                    for h in file_hints
                    if not any(h in p or h.rsplit("/", 1)[-1] in p for p in seen_paths)
                ]
                if missing_hints:
                    hint_hits = default_search(
                        project=target_project,
                        query=" ".join(missing_hints),
                        top_k=max(top_k, 4),
                        code_only=want_code_only,
                    )
                    if hint_hits:
                        raw_hits.extend(hint_hits)
        else:
            try:
                raw_hits = search_fn(
                    project=target_project,
                    query=clean_query,
                    top_k=max(top_k * 2, 6),
                    code_only=want_code_only,
                )
            except TypeError:
                raw_hits = search_fn(project=target_project, query=clean_query, top_k=max(top_k * 2, 6))
    except Exception as exc:
        logger.warning(f"Code RAG lookup unavailable for project '{target_project}': {redact_secrets(str(exc))}")
        return [], (
            f"No relevant code chunks were retrieved for project '{target_project}' "
            "(codebase index unavailable or not yet initialized)."
        )

    if not raw_hits:
        return [], f"No relevant code chunks were found in the indexed codebase for project '{target_project}'."

    q_terms = _extract_query_terms(clean_query)
    scored: List[Tuple[float, Dict[str, Any]]] = []
    for item in raw_hits:
        file_path = redact_secrets(str(item.get("file_path") or "")).strip()
        if not file_path:
            continue
        start_line = int(item.get("start_line") or 1)
        end_line = int(item.get("end_line") or start_line)
        haystack = f"{file_path} {item.get('symbol_name', '')} {item.get('summary', '')} {item.get('snippet', '')}".lower()
        overlap = sum(1 for t in q_terms if t in haystack)
        raw_score = float(item.get("score") or 0.0)
        # Filter out pure noise if neither lexical terms nor vector score cross baseline relevance.
        if overlap == 0 and raw_score < 0.35:
            continue
        adj_score = _score_relevance(clean_query, item, agent_role)
        scored.append(
            (
                adj_score,
                {
                    "file_path": file_path,
                    "start_line": start_line,
                    "end_line": end_line,
                    "symbol_name": redact_secrets(str(item.get("symbol_name") or "")),
                    "citation": f"{file_path}:{start_line}-{end_line}",
                    "summary": redact_secrets(str(item.get("summary") or ""))[:220],
                    "score": round(raw_score, 4),
                },
            )
        )

    if not scored:
        return [], f"No relevant code chunks were found in the indexed codebase for project '{target_project}'."

    scored.sort(key=lambda pair: pair[0], reverse=True)
    linked: List[Dict[str, Any]] = []
    seen_citations = set()
    for _, entry in scored:
        cit = entry["citation"]
        if cit in seen_citations:
            continue
        seen_citations.add(cit)
        linked.append(entry)
        if len(linked) >= top_k:
            break

    summary = build_suspected_area_summary(linked, target_project=target_project, agent_role=agent_role)
    return linked, summary
