"""Grounded AI Chatbot combining Hybrid RAG policy retrieval, live SQLite data, and Safe Actions."""

from __future__ import annotations

import difflib
import json
import re
import sqlite3
from typing import Any

import httpx

from app import actions, rag
from app.config import Settings, get_settings
from app.models import HIRING_STAGES, JOB_STATUSES, ChatResponse, Citation
from app.permissions import check_mutation

STAGE_SYNONYMS: dict[str, str] = {
    "applied": "applied",
    "screen": "screening",
    "screening": "screening",
    "phone screen": "screening",
    "interview": "interview",
    "interviews": "interview",
    "tech round": "interview",
    "offer": "offer",
    "offered": "offer",
    "hired": "hired",
    "hire": "hired",
    "reject": "rejected",
    "rejected": "rejected",
}


def _fetch_live_candidates(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT c.*, j.title AS job_title, j.status AS job_status
        FROM candidates c
        LEFT JOIN jobs j ON j.id = c.job_id
        ORDER BY COALESCE(c.notice_period_days, 9999) ASC, c.id ASC
        """
    ).fetchall()
    return [dict(r) for r in rows]


def _fetch_live_jobs(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT j.*,
               (SELECT COUNT(*) FROM candidates c WHERE c.job_id = j.id) AS candidate_count
        FROM jobs j
        ORDER BY j.id ASC
        """
    ).fetchall()
    return [dict(r) for r in rows]


def _find_candidate_in_text(text: str, candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
    lowered = text.lower()
    # Check candidate #<id>
    id_match = re.search(r"candidate\s*#?(\d+)", lowered)
    if id_match:
        cid = int(id_match.group(1))
        for c in candidates:
            if c["id"] == cid:
                return c

    # Full name or partial unique name match (first or last name)
    for c in candidates:
        if c["full_name"].lower() in lowered:
            return c
    for c in candidates:
        for part in c["full_name"].split():
            if len(part) >= 3 and re.search(rf"\b{re.escape(part.lower())}\b", lowered):
                return c
    return None


def _suggest_candidate(text: str, candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return closest candidate on minor typos (e.g. 'onkar' -> 'Omkar Kulkarni')."""
    words = [w for w in re.findall(r"[a-z]{3,}", text.lower()) if w not in {"remove", "delete", "drop", "candidate", "name", "move", "update", "fix"}]
    if not words:
        return None
    part_map: dict[str, dict[str, Any]] = {}
    for c in candidates:
        for part in c["full_name"].lower().split():
            if len(part) >= 3:
                part_map[part] = c
    for w in words:
        matches = difflib.get_close_matches(w, list(part_map.keys()), n=1, cutoff=0.75)
        if matches:
            return part_map[matches[0]]
    return None


def _find_job_in_text(text: str, jobs: list[dict[str, Any]]) -> dict[str, Any] | None:
    lowered = text.lower()
    id_match = re.search(r"job\s*#?(\d+)", lowered)
    if id_match:
        jid = int(id_match.group(1))
        for j in jobs:
            if j["id"] == jid:
                return j
    for j in jobs:
        if j["title"].lower() in lowered:
            return j
    return None


def _try_detect_mutation(
    conn: sqlite3.Connection,
    message: str,
    role: str,
    candidates: list[dict[str, Any]],
    jobs: list[dict[str, Any]],
) -> ChatResponse | None:
    """Detect simple mutation requests and route them strictly through Safe Actions."""
    lowered = message.strip().lower()

    # Guardrail + Safe Action: delete candidate or job (requires recruiter role + explicit approval)
    if re.search(r"\b(delete|remove|drop)\b", lowered):
        cand = _find_candidate_in_text(message, candidates)
        job = _find_job_in_text(message, jobs)
        wants_job = bool(job) or any(w in lowered for w in ("job", "role", "position", "opening"))

        if job and (not cand or wants_job):
            proposed, denial = actions.propose_action(
                conn,
                role=role,
                action_type="delete",
                target_type="job",
                target_id=job["id"],
                updates={},
                summary=f"Delete job #{job['id']} ({job['title']})",
            )
            if denial:
                return ChatResponse(
                    answer=f"Permission denied: {denial}",
                    mode="safe-action-guard",
                    citations=[Citation(kind="job", id=str(job["id"]), label=f"Job #{job['id']}: {job['title']}")],
                    permission_denied=True,
                )
            return ChatResponse(
                answer=f"I prepared a Safe Action to **delete job '{job['title']}'**. Review carefully and click **Approve & Apply** to confirm.",
                mode="safe-action-proposal",
                citations=[Citation(kind="job", id=str(job["id"]), label=f"Job #{job['id']}: {job['title']}")],
                proposed_action=proposed,
            )

        if cand:
            proposed, denial = actions.propose_action(
                conn,
                role=role,
                action_type="delete",
                target_type="candidate",
                target_id=cand["id"],
                updates={},
                summary=f"Delete candidate #{cand['id']} ({cand['full_name']})",
            )
            if denial:
                return ChatResponse(
                    answer=f"Permission denied: {denial}",
                    mode="safe-action-guard",
                    citations=[Citation(kind="candidate", id=str(cand["id"]), label=f"Candidate #{cand['id']}: {cand['full_name']}")],
                    permission_denied=True,
                )
            return ChatResponse(
                answer=f"I prepared a Safe Action to **delete candidate '{cand['full_name']}'**. Review carefully and click **Approve & Apply** to confirm.",
                mode="safe-action-proposal",
                citations=[Citation(kind="candidate", id=str(cand["id"]), label=f"Candidate #{cand['id']}: {cand['full_name']}")],
                proposed_action=proposed,
            )

        suggestion = _suggest_candidate(message, candidates)
        hint = f" Did you mean **{suggestion['full_name']}** (`Candidate #{suggestion['id']}`)?" if suggestion else ""
        return ChatResponse(
            answer=f"I couldn't find that exact {'job' if wants_job else 'candidate'} in the live database.{hint}",
            mode="safe-action-guard",
            permission_denied=False,
        )

    # Safe Action: create a new job role
    if re.search(r"\b(add|create|open|post)\b", lowered) and re.search(r"\b(job|role|position|opening)\b", lowered):
        perm = check_mutation(role=role, target_type="job", action_type="create", updates={"title": "check"})
        if not perm.allowed:
            return ChatResponse(
                answer=f"Permission denied: {perm.reason}",
                mode="safe-action-guard",
                permission_denied=True,
            )
        title_match = re.search(
            r"(?:\b(?:job|role|position|opening)\b\s*(?::|-|called|named)?\s+|\b(?:add|create|open|post)\s+(?:a\s+|new\s+)?(?:job|role|position|opening)?\s*(?::|-)?\s*)([A-Za-z0-9][A-Za-z0-9 ,/&+\-]{2,100})$",
            message.strip(),
            re.IGNORECASE,
        )
        raw_title = title_match.group(1).strip() if title_match else ""
        # Filter out generic words like "role" / "new job role" when no real title was supplied
        if not raw_title or raw_title.lower() in {"job", "role", "job role", "new job", "new job role", "a job", "a new job", "position", "opening"}:
            return ChatResponse(
                answer="To create a job via Safe Actions, include the title (for example: `Create job: Data Analyst` or `Add new job Staff Engineer`), or click **+ New Job** in the **Jobs** tab.",
                mode="safe-action-guard",
            )
        dept = "Engineering"
        loc = "Remote"
        in_match = re.search(r"\s+in\s+([^,]+?)(?:,\s*(.+))?$", raw_title, re.IGNORECASE)
        if in_match:
            raw_title = raw_title[: in_match.start()].strip()
            dept = in_match.group(1).strip() or dept
            if in_match.group(2):
                loc = in_match.group(2).strip() or loc
        updates = {
            "title": raw_title,
            "department": dept,
            "location": loc,
            "status": "open",
            "headcount": 1,
        }
        proposed, denial = actions.propose_action(
            conn,
            role=role,
            action_type="create",
            target_type="job",
            target_id=None,
            updates=updates,
            summary=f"Create new job '{raw_title}' ({dept}, {loc})",
        )
        if denial:
            return ChatResponse(answer=f"Permission denied: {denial}", mode="safe-action-guard", permission_denied=True)
        return ChatResponse(
            answer=f"I prepared a Safe Action to create the job **{raw_title}** (`{dept}`, `{loc}`). Click **Approve & Apply** to add it.",
            mode="safe-action-proposal",
            proposed_action=proposed,
        )

    if re.search(r"\b(change|set|update)\b.*\b(id|created_at|source)\b", lowered):
        return ChatResponse(
            answer="Action blocked: System fields (`id`, `created_at`, `updated_at`, `source`) are protected and cannot be modified by users or the chatbot.",
            mode="safe-action-guard",
            permission_denied=True,
        )

    # 1) Move candidate to stage: e.g., "move Priya Sharma to interview", "give omkar to offer"
    is_question = "?" in lowered or re.match(r"^(can|should|could|would|what|who|which|why|when|how|is|are|does|do)\b", lowered) is not None
    move_match = re.search(
        r"\b(?:move|advance|set|update|promote|give|put|send|shift|transition|mark|hire|reject)\b.+\b(?:to|in|into|as|for|stage)\s+([a-z ]+?)(?:\s+(?:stage|phase|round))?[.!]*$",
        lowered,
    )
    has_stage_verb = re.search(r"\b(?:move|advance|promote|give|put|send|shift|transition|mark|hire|reject)\b", lowered) is not None
    if not is_question and (move_match or (has_stage_verb and any(re.search(rf"\b{re.escape(s)}\b", lowered) for s in STAGE_SYNONYMS))):
        cand = _find_candidate_in_text(message, candidates)
        target_stage = None
        if move_match:
            candidate_stage_phrase = move_match.group(1).strip()
            target_stage = STAGE_SYNONYMS.get(candidate_stage_phrase)
        if not target_stage:
            for syn, canonical in sorted(STAGE_SYNONYMS.items(), key=lambda kv: len(kv[0]), reverse=True):
                if re.search(rf"\b{re.escape(syn)}\b", lowered):
                    target_stage = canonical
                    break
        if cand and target_stage and target_stage in HIRING_STAGES:
            proposed, denial = actions.propose_action(
                conn,
                role=role,
                action_type="update",
                target_type="candidate",
                target_id=cand["id"],
                updates={"current_stage": target_stage},
                summary=f"Move {cand['full_name']} from '{cand['current_stage']}' to '{target_stage}'",
            )
            if denial:
                return ChatResponse(
                    answer=f"Permission denied: {denial}",
                    mode="safe-action-guard",
                    citations=[Citation(kind="candidate", id=str(cand["id"]), label=f"Candidate #{cand['id']}: {cand['full_name']}")],
                    permission_denied=True,
                )
            return ChatResponse(
                answer=f"I prepared a Safe Action to move **{cand['full_name']}** to `{target_stage}`. Review the diff below and click **Approve & Apply** to save it.",
                mode="safe-action-proposal",
                citations=[Citation(kind="candidate", id=str(cand["id"]), label=f"Candidate #{cand['id']}: {cand['full_name']}")],
                proposed_action=proposed,
            )

    # 2) Add/update note on candidate: e.g., "add note to Priya: strong FastAPI"
    note_match = re.search(r"\b(?:add|append|set|update)\s+(?:a\s+)?notes?\s+(?:to|for|on)\s+.+?[:\-]\s*(.+)$", message, re.IGNORECASE)
    if note_match:
        cand = _find_candidate_in_text(message, candidates)
        new_note = note_match.group(1).strip()
        if cand and new_note:
            combined_notes = f"{cand['notes']}\n{new_note}".strip() if cand["notes"] else new_note
            proposed, denial = actions.propose_action(
                conn,
                role=role,
                action_type="update",
                target_type="candidate",
                target_id=cand["id"],
                updates={"notes": combined_notes},
                summary=f"Add note to {cand['full_name']}",
            )
            if denial:
                return ChatResponse(
                    answer=f"Permission denied: {denial}",
                    mode="safe-action-guard",
                    permission_denied=True,
                )
            return ChatResponse(
                answer=f"I prepared a note update for **{cand['full_name']}**. Please review and approve before it is written.",
                mode="safe-action-proposal",
                citations=[Citation(kind="candidate", id=str(cand["id"]), label=f"Candidate #{cand['id']}: {cand['full_name']}")],
                proposed_action=proposed,
            )

    # 3) Update notice period: e.g., "update Aarav notice period to 10 days"
    notice_match = re.search(r"\b(?:notice(?:\s+period)?|availability)\b.*\bto\s+(\d+)\s*(?:day|days|d)?", lowered)
    if notice_match:
        cand = _find_candidate_in_text(message, candidates)
        days = int(notice_match.group(1))
        if cand:
            proposed, denial = actions.propose_action(
                conn,
                role=role,
                action_type="update",
                target_type="candidate",
                target_id=cand["id"],
                updates={"notice_period_days": days},
                summary=f"Update {cand['full_name']} notice period to {days} days",
            )
            if denial:
                return ChatResponse(
                    answer=f"Permission denied: {denial}",
                    mode="safe-action-guard",
                    permission_denied=True,
                )
            return ChatResponse(
                answer=f"I prepared an availability update for **{cand['full_name']}** (`{days} days`). Please approve to apply.",
                mode="safe-action-proposal",
                citations=[Citation(kind="candidate", id=str(cand["id"]), label=f"Candidate #{cand['id']}: {cand['full_name']}")],
                proposed_action=proposed,
            )

    # 4) Update job status: e.g., "close Backend Engineer job" or "pause Product Designer"
    job_status_match = re.search(r"\b(open|reopen|pause|close)\b", lowered)
    if job_status_match and ("job" in lowered or _find_job_in_text(message, jobs)):
        job = _find_job_in_text(message, jobs)
        verb = job_status_match.group(1)
        status_map = {"open": "open", "reopen": "open", "pause": "paused", "close": "closed"}
        target_status = status_map.get(verb)
        if job and target_status in JOB_STATUSES:
            proposed, denial = actions.propose_action(
                conn,
                role=role,
                action_type="update",
                target_type="job",
                target_id=job["id"],
                updates={"status": target_status},
                summary=f"Set job '{job['title']}' status to '{target_status}'",
            )
            if denial:
                return ChatResponse(
                    answer=f"Permission denied: {denial}",
                    mode="safe-action-guard",
                    citations=[Citation(kind="job", id=str(job["id"]), label=f"Job #{job['id']}: {job['title']}")],
                    permission_denied=True,
                )
            return ChatResponse(
                answer=f"I prepared a status update for **{job['title']}** (`{target_status}`). Approve below to apply.",
                mode="safe-action-proposal",
                citations=[Citation(kind="job", id=str(job["id"]), label=f"Job #{job['id']}: {job['title']}")],
                proposed_action=proposed,
            )

    # 5) Fix/update candidate contact, skills, location, or name fields after CSV import
    field_patterns = [
        ("email", r"\b(?:update|fix|set|change)\b.+?\bemail\s*(?:to|:|=)\s*([^\s,;]+)", lambda v: v.strip().lower()),
        ("phone", r"\b(?:update|fix|set|change)\b.+?\b(?:phone|mobile)\s*(?:to|:|=)\s*([+\d][\d\s\-()]{5,})", lambda v: v.strip()),
        ("location", r"\b(?:update|fix|set|change)\b.+?\b(?:location|city)\s*(?:to|:|=)\s*(.+?)$", lambda v: v.strip()),
        ("skills", r"\b(?:update|fix|set|change)\b.+?\bskills\s*(?:to|:|=)\s*(.+?)$", lambda v: v.strip()),
        ("full_name", r"\b(?:rename|fix name|update name|change name)\b.+?\b(?:to|:|=)\s*(.+?)$", lambda v: v.strip()),
    ]
    for field_name, pattern, normalizer in field_patterns:
        f_match = re.search(pattern, message.strip(), re.IGNORECASE)
        if f_match:
            cand = _find_candidate_in_text(message, candidates)
            new_val = normalizer(f_match.group(1))
            if cand and new_val:
                proposed, denial = actions.propose_action(
                    conn,
                    role=role,
                    action_type="update",
                    target_type="candidate",
                    target_id=cand["id"],
                    updates={field_name: new_val},
                    summary=f"Update {cand['full_name']} {field_name} to '{new_val}'",
                )
                if denial:
                    return ChatResponse(
                        answer=f"Permission denied: {denial}",
                        mode="safe-action-guard",
                        citations=[Citation(kind="candidate", id=str(cand["id"]), label=f"Candidate #{cand['id']}: {cand['full_name']}")],
                        permission_denied=True,
                    )
                return ChatResponse(
                    answer=f"I prepared an update to **{cand['full_name']}**'s `{field_name}` (`{new_val}`). Review the diff below and click **Approve & Apply** to save it.",
                    mode="safe-action-proposal",
                    citations=[Citation(kind="candidate", id=str(cand["id"]), label=f"Candidate #{cand['id']}: {cand['full_name']}")],
                    proposed_action=proposed,
                )

    return None


def _build_citations_from_answer(
    answer: str,
    candidates: list[dict[str, Any]],
    jobs: list[dict[str, Any]],
    chunks: list[dict[str, Any]],
) -> list[Citation]:
    """Extract clickable source citations for live records and retrieved RAG policy chunks."""
    citations: list[Citation] = []
    lowered = answer.lower()

    for c in candidates:
        if f"candidate #{c['id']}" in lowered or c["full_name"].lower() in lowered:
            notice = (
                "Immediate (0 days)"
                if c["notice_period_days"] == 0
                else (f"{c['notice_period_days']} days" if c["notice_period_days"] is not None else "TBD")
            )
            citations.append(
                Citation(
                    kind="candidate",
                    id=str(c["id"]),
                    label=f"Candidate #{c['id']}: {c['full_name']}",
                    detail=f"Stage: {c['current_stage']} | Notice: {notice}",
                )
            )

    for j in jobs:
        if f"job #{j['id']}" in lowered or j["title"].lower() in lowered:
            citations.append(
                Citation(
                    kind="job",
                    id=str(j["id"]),
                    label=f"Job #{j['id']}: {j['title']}",
                    detail=f"{j['status']} • {j['candidate_count']} candidate(s)",
                )
            )

    seen_policy_keys: set[str] = set()
    for ch in chunks:
        if ch["section_ref"] in answer or ch["filename"].lower() in lowered:
            pkey = f"{ch['document_id']}:{ch['section_ref']}"
            if pkey in seen_policy_keys:
                continue
            seen_policy_keys.add(pkey)
            citations.append(
                Citation(
                    kind="policy",
                    id=pkey,
                    label=f"Policy: {ch['filename']} {ch['section_ref']}",
                    detail=f"{ch['heading']} — {ch['content'][:160]}",
                    score=ch["score"],
                )
            )
    return citations


def handle_chat(conn: sqlite3.Connection, message: str, role: str) -> ChatResponse:
    """Main chatbot entry point: Safe Actions first, then external-LLM RAG (or API-key fallback)."""
    candidates = _fetch_live_candidates(conn)
    jobs = _fetch_live_jobs(conn)

    # 1. Intercept mutation requests first -> create Safe Action card (never writes DB directly).
    mutation_response = _try_detect_mutation(conn, message, role, candidates, jobs)
    if mutation_response is not None:
        return mutation_response

    # 2. Require a configured LLM API key/provider before answering Q&A.
    settings = get_settings()
    if not settings.has_external_llm:
        return ChatResponse(
            answer=(
                "AI Copilot requires an API key. Please add `LLM_PROVIDER` (`gemini`, `openai`, or `ollama`) "
                "and `LLM_API_KEY` in `.env` and restart the server."
            ),
            mode="api-key-required",
            citations=[],
            retrieved_chunks=[],
        )

    # 3. Retrieve relevant policy chunks via vector RAG + call external LLM
    chunks = rag.retrieve_chunks(conn, message, top_k=settings.rag_top_k, min_score=settings.rag_min_score)
    llm_answer, llm_error = _call_external_llm(settings, message, candidates, jobs, chunks)

    if not llm_answer:
        return ChatResponse(
            answer=(
                f"Could not generate an answer from `{settings.llm_provider}` ({llm_error}). "
                "Please add or update a valid `LLM_API_KEY` (with active quota) in `.env` and restart the server."
            ),
            mode="llm-error",
            citations=[],
            retrieved_chunks=[],
        )

    admitted_unknown = any(
        phrase in llm_answer.lower()
        for phrase in ("do not know", "don't know", "not mentioned", "not in the", "no information")
    )
    citations = [] if admitted_unknown else _build_citations_from_answer(llm_answer, candidates, jobs, chunks)
    return ChatResponse(
        answer=llm_answer,
        mode=f"rag+{settings.llm_provider}",
        citations=citations,
        retrieved_chunks=[
            {
                "filename": ch["filename"],
                "section_ref": ch["section_ref"],
                "heading": ch["heading"],
                "score": ch["score"],
                "snippet": ch["content"][:200],
            }
            for ch in chunks
        ],
    )


def _call_external_llm(
    settings: Settings,
    query: str,
    candidates: list[dict[str, Any]],
    jobs: list[dict[str, Any]],
    chunks: list[dict[str, Any]],
) -> tuple[str | None, str | None]:
    """Call OpenAI, Gemini, or Ollama with strict RAG + live DB grounding instructions."""
    if not settings.has_external_llm:
        return None, None

    cand_lines = [
        f"- Candidate #{c['id']}: {c['full_name']} | stage={c['current_stage']} | "
        f"notice_days={c['notice_period_days']} | job={c.get('job_title') or 'Unassigned'} | "
        f"skills={c['skills'] or 'N/A'} | location={c['location'] or 'N/A'} | notes={c['notes'] or 'None'}"
        for c in candidates[:100]
    ]
    job_lines = [
        f"- Job #{j['id']}: {j['title']} | dept={j['department']} | status={j['status']} | candidates={j['candidate_count']}"
        for j in jobs[:20]
    ]
    chunk_lines = [
        f"- [{ch['filename']} {ch['section_ref']} - {ch['heading']} | score={ch['score']}]: {ch['content']}"
        for ch in chunks
    ]

    system_prompt = (
        "You are an HR Recruiting Copilot. Answer ONLY from the LIVE DATABASE and RETRIEVED POLICY CHUNKS below. "
        "Always name exact sources like [Candidate #id: Name], [Job #id: Title], and [Policy: filename §section]. "
        "If the answer is not present in the live database or retrieved policy chunks, clearly say: "
        "'I do not know based on the current recruiting database and uploaded policy documents.' "
        "Never guess or invent facts."
    )
    user_prompt = (
        f"QUESTION: {query}\n\n"
        f"LIVE JOBS:\n" + ("\n".join(job_lines) or "(none)") + "\n\n"
        f"LIVE CANDIDATES:\n" + ("\n".join(cand_lines) or "(none)") + "\n\n"
        f"RETRIEVED POLICY CHUNKS (RAG):\n" + ("\n".join(chunk_lines) or "(no matching policy sections)")
    )

    provider = settings.llm_provider.lower()
    try:
        with httpx.Client(timeout=25.0) as client:
            if provider == "openai":
                base = (settings.llm_base_url or "https://api.openai.com/v1").rstrip("/")
                model = settings.llm_model or "gpt-4o-mini"
                resp = client.post(
                    f"{base}/chat/completions",
                    headers={"Authorization": f"Bearer {settings.llm_api_key}"},
                    json={
                        "model": model,
                        "temperature": 0.1,
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt},
                        ],
                    },
                )
                resp.raise_for_status()
                return resp.json()["choices"][0]["message"]["content"].strip(), None

            if provider == "gemini":
                model = settings.llm_model or "gemini-2.5-flash"
                resp = client.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                    params={"key": settings.llm_api_key},
                    json={
                        "systemInstruction": {"parts": [{"text": system_prompt}]},
                        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                        "generationConfig": {"temperature": 0.1},
                    },
                )
                if resp.status_code == 404 and not settings.llm_model:
                    resp = client.post(
                        "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent",
                        params={"key": settings.llm_api_key},
                        json={
                            "systemInstruction": {"parts": [{"text": system_prompt}]},
                            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                            "generationConfig": {"temperature": 0.1},
                        },
                    )
                resp.raise_for_status()
                return resp.json()["candidates"][0]["content"]["parts"][0]["text"].strip(), None

            if provider == "ollama":
                base = (settings.llm_base_url or "http://localhost:11434").rstrip("/")
                model = settings.llm_model or "llama3.2"
                resp = client.post(
                    f"{base}/api/chat",
                    json={
                        "model": model,
                        "stream": False,
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt},
                        ],
                    },
                )
                resp.raise_for_status()
                return resp.json()["message"]["content"].strip(), None
    except httpx.HTTPStatusError as exc:
        return None, f"{provider} HTTP {exc.response.status_code}"
    except Exception as exc:
        return None, f"{provider} {type(exc).__name__}"
    return None, None
