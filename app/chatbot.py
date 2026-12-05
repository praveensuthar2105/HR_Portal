"""Grounded AI Chatbot combining Hybrid RAG policy retrieval, live SQLite data, and Safe Actions."""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

import httpx

from app import actions, rag
from app.config import Settings, get_settings
from app.models import HIRING_STAGES, JOB_STATUSES, ChatResponse, Citation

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

    # Full name or partial unique name match
    for c in candidates:
        if c["full_name"].lower() in lowered:
            return c
    for c in candidates:
        first = c["full_name"].split()[0].lower()
        if len(first) >= 3 and re.search(rf"\b{re.escape(first)}\b", lowered):
            return c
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

    # Guardrail: detect explicit requests to edit protected fields or delete records
    if re.search(r"\b(delete|remove|drop)\b", lowered):
        cand = _find_candidate_in_text(message, candidates)
        job = _find_job_in_text(message, jobs)
        target_type = "job" if job and not cand else "candidate"
        target_id = (job["id"] if target_type == "job" and job else (cand["id"] if cand else 1))
        _, denial = actions.propose_action(
            conn,
            role=role,
            action_type="delete",
            target_type=target_type,
            target_id=target_id,
            updates={},
            summary=f"Delete {target_type} #{target_id}",
        )
        if denial:
            return ChatResponse(
                answer=f"Action blocked: {denial}",
                mode="safe-action-guard",
                permission_denied=True,
            )
        return ChatResponse(
            answer="For safety, bulk or chatbot-triggered deletions are disabled. Please review and delete individual records from the UI if authorized.",
            mode="safe-action-guard",
            permission_denied=True,
        )

    if re.search(r"\b(change|set|update)\b.*\b(id|created_at|source)\b", lowered):
        return ChatResponse(
            answer="Action blocked: System fields (`id`, `created_at`, `updated_at`, `source`) are protected and cannot be modified by users or the chatbot.",
            mode="safe-action-guard",
            permission_denied=True,
        )

    # 1) Move candidate to stage: e.g., "move Priya Sharma to interview"
    move_match = re.search(
        r"\b(?:move|advance|set|update|promote|reject)\b.+\b(?:to|as|stage)\s+([a-z ]+?)(?:\s+stage)?[.!?]*$",
        lowered,
    )
    if move_match or ("move " in lowered and any(s in lowered for s in STAGE_SYNONYMS)):
        cand = _find_candidate_in_text(message, candidates)
        target_stage = None
        if move_match:
            candidate_stage_phrase = move_match.group(1).strip()
            target_stage = STAGE_SYNONYMS.get(candidate_stage_phrase)
        if not target_stage:
            for syn, canonical in STAGE_SYNONYMS.items():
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

    return None


def _extract_joining_threshold_from_rag(chunks: list[dict[str, Any]]) -> int:
    """Read notice-period threshold from retrieved policy chunks (default 30 days)."""
    for ch in chunks:
        text = ch["content"].lower()
        if "join soon" in text or "notice" in text or "fast-track" in text or "immediate" in text:
            m = re.search(r"(\d+)\s*days?", text)
            if m and ("soon" in text or "30" in text or "15" in text):
                # Prefer "30 days" if explicitly mentioned as "join soon" threshold
                soon_m = re.search(r"(?:join soon|short notice|within)\D{0,20}(\d+)\s*days?", text)
                if soon_m:
                    return int(soon_m.group(1))
    return 30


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
        for c in candidates[:30]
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


def _compose_local_rag_answer(
    query: str,
    candidates: list[dict[str, Any]],
    jobs: list[dict[str, Any]],
    chunks: list[dict[str, Any]],
) -> tuple[str, list[Citation]]:
    """Deterministic grounded answer builder combining live DB queries and RAG chunks."""
    lowered = query.lower()
    citations: list[Citation] = []

    def add_policy_citations() -> None:
        for ch in chunks:
            citations.append(
                Citation(
                    kind="policy",
                    id=f"{ch['document_id']}:{ch['section_ref']}",
                    label=f"Policy: {ch['filename']} {ch['section_ref']}",
                    detail=f"{ch['heading']} — {ch['content'][:160]}",
                    score=ch["score"],
                )
            )

    is_policy_question = any(kw in lowered for kw in ("policy", "rule", "rules", "buyout", "policy?", "guideline"))

    # Query type A: Candidate availability / joining within N days / "Who can join soon?"
    asks_about_people = any(w in lowered for w in ("who", "candidate", "candidates", "list", "anyone", "show", "write", "find", "which"))
    explicit_days_match = re.search(r"(?:in|within|under|<=|<|less than)?\s*(\d+)\s*(day|days|d|week|weeks|w|month|months)\b", lowered)
    asks_joining_time = any(kw in lowered for kw in ("join soon", "immediate", "asap", "earliest", "available soon")) or (
        any(kw in lowered for kw in ("join", "joining", "available", "notice", "start"))
        and (asks_about_people or explicit_days_match is not None)
    )
    if not is_policy_question and asks_joining_time:
        if explicit_days_match:
            num = int(explicit_days_match.group(1))
            unit = explicit_days_match.group(2)
            threshold = num * 7 if unit.startswith("w") else (num * 30 if unit.startswith("m") else num)
        elif any(kw in lowered for kw in ("immediate", "immediately", "asap")):
            threshold = 0
        else:
            threshold = _extract_joining_threshold_from_rag(chunks)
        eligible = [
            c
            for c in candidates
            if c["notice_period_days"] is not None
            and c["notice_period_days"] <= threshold
            and c["current_stage"] != "rejected"
        ]
        add_policy_citations()
        if not eligible:
            if chunks:
                top = chunks[0]
                return (
                    f"No active candidates in the live database can join within **{threshold} days** "
                    f"(checked against live pipeline data and **{top['filename']} {top['section_ref']}**).",
                    citations,
                )
            return (
                f"No active candidates in the live database currently have a recorded notice period <= {threshold} days.",
                citations,
            )

        lines = [
            f"Found **{len(eligible)} active candidate(s)** able to join within **{threshold} days** (per live pipeline data"
            + (f" and {chunks[0]['filename']} {chunks[0]['section_ref']}):" if chunks else "):")
        ]
        for c in eligible:
            notice_label = "Immediate (0 days)" if c["notice_period_days"] == 0 else f"{c['notice_period_days']} days"
            role_label = c.get("job_title") or "Unassigned"
            lines.append(
                f"- **{c['full_name']}** (`{c['current_stage']}`, {role_label}) — **{notice_label}** [Candidate #{c['id']}]"
            )
            citations.append(
                Citation(
                    kind="candidate",
                    id=str(c["id"]),
                    label=f"Candidate #{c['id']}: {c['full_name']}",
                    detail=f"Stage: {c['current_stage']} | Notice: {notice_label}",
                )
            )
        return "\n".join(lines), citations

    # Query type B: Pipeline summary / jobs / stage counts
    if not is_policy_question and any(kw in lowered for kw in ("pipeline", "summary", "how many", "open jobs", "open roles")):
        open_jobs = [j for j in jobs if j["status"] == "open"]
        by_stage: dict[str, int] = {}
        for c in candidates:
            by_stage[c["current_stage"]] = by_stage.get(c["current_stage"], 0) + 1
        stage_str = ", ".join(f"{s}: {by_stage.get(s, 0)}" for s in HIRING_STAGES if by_stage.get(s, 0) > 0) or "no candidates yet"
        for j in open_jobs:
            citations.append(
                Citation(
                    kind="job",
                    id=str(j["id"]),
                    label=f"Job #{j['id']}: {j['title']}",
                    detail=f"{j['status']} • {j['candidate_count']} candidate(s)",
                )
            )
        add_policy_citations()
        return (
            f"**Live Pipeline Summary**: {len(candidates)} total candidate(s) ({stage_str}) across {len(open_jobs)} open job(s): "
            + (", ".join(f"{j['title']} ({j['candidate_count']})" for j in open_jobs) or "none"),
            citations,
        )

    # Query type C: Candidate-specific or skill/stage lookup
    matched_cand = _find_candidate_in_text(query, candidates)
    if matched_cand:
        notice = (
            f"{matched_cand['notice_period_days']} days"
            if matched_cand["notice_period_days"] is not None
            else "Unknown"
        )
        citations.append(
            Citation(
                kind="candidate",
                id=str(matched_cand["id"]),
                label=f"Candidate #{matched_cand['id']}: {matched_cand['full_name']}",
                detail=f"{matched_cand['current_stage']} | Notice: {notice}",
            )
        )
        add_policy_citations()
        return (
            f"**{matched_cand['full_name']}** (`Candidate #{matched_cand['id']}`) is in stage **{matched_cand['current_stage']}** "
            f"for **{matched_cand.get('job_title') or 'Unassigned'}** | Notice: **{notice}** | "
            f"Skills: {matched_cand['skills'] or 'N/A'} | Notes: {matched_cand['notes'] or 'None'}.",
            citations,
        )

    # Skill / stage filter match across candidates
    q_tokens = set(rag.tokenize(query))
    skill_or_stage_matches = [
        c
        for c in candidates
        if q_tokens.intersection(rag.tokenize(f"{c['skills']} {c['current_stage']} {c.get('job_title') or ''}"))
        and len(q_tokens.intersection(rag.tokenize(f"{c['skills']} {c['current_stage']} {c.get('job_title') or ''}"))) >= 1
        and any(tok in f"{c['skills']} {c['current_stage']} {c.get('job_title') or ''}".lower() for tok in q_tokens)
    ]
    if skill_or_stage_matches and any(w in lowered for w in ("who", "which", "find", "list", "candidates", "skills", "stage")):
        lines = [f"Found **{len(skill_or_stage_matches)} matching candidate(s)** from live records:"]
        for c in skill_or_stage_matches[:8]:
            lines.append(f"- **{c['full_name']}** (`{c['current_stage']}`, skills: {c['skills'] or 'N/A'}) [Candidate #{c['id']}]")
            citations.append(
                Citation(kind="candidate", id=str(c["id"]), label=f"Candidate #{c['id']}: {c['full_name']}")
            )
        add_policy_citations()
        return "\n".join(lines), citations

    # Query type D: Policy RAG Q&A
    if chunks:
        add_policy_citations()
        top = chunks[0]
        bullets = "\n".join(
            f"- **{ch['filename']} {ch['section_ref']} ({ch['heading']})** *(RAG score {ch['score']})*: {ch['content']}"
            for ch in chunks[:2]
        )
        return f"Based on the uploaded policy document(s):\n{bullets}", citations

    # Honest Uncertainty Fallback — admit when we don't know and return zero fake citations!
    return (
        "I don't know — that information is not in the live candidate/job database or any uploaded policy document. "
        "Try uploading a relevant policy document (`.docx`, `.pdf`, `.md`, `.txt`) or asking about current candidates, jobs, or hiring policy rules.",
        [],
    )


def handle_chat(conn: sqlite3.Connection, message: str, role: str) -> ChatResponse:
    """Main chatbot entry point: Safe Actions first, then Hybrid RAG + Live SQLite answer."""
    candidates = _fetch_live_candidates(conn)
    jobs = _fetch_live_jobs(conn)

    # 1. Check if the user is requesting a mutation -> Safe Action proposal or RBAC refusal
    mutation_response = _try_detect_mutation(conn, message, role, candidates, jobs)
    if mutation_response is not None:
        return mutation_response

    # 2. Retrieve relevant policy chunks via Hybrid RAG
    settings = get_settings()
    chunks = rag.retrieve_chunks(conn, message, top_k=settings.rag_top_k, min_score=settings.rag_min_score)

    # 3. Try External LLM if configured; otherwise compose deterministic grounded RAG answer
    local_answer, citations = _compose_local_rag_answer(message, candidates, jobs, chunks)
    llm_answer, llm_error = _call_external_llm(settings, message, candidates, jobs, chunks)

    if llm_answer:
        # Ensure citations are still surfaced alongside LLM output unless LLM itself admitted uncertainty
        admitted_unknown = any(
            phrase in llm_answer.lower()
            for phrase in ("do not know", "don't know", "not mentioned", "not in the", "no information")
        )
        return ChatResponse(
            answer=llm_answer,
            mode=f"rag+{settings.llm_provider}",
            citations=[] if admitted_unknown and not chunks else citations,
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

    return ChatResponse(
        answer=local_answer,
        mode=f"local-rag ({llm_error})" if llm_error else "local-rag",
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
