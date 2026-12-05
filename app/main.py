"""FastAPI application entrypoint for HR Portal."""

from __future__ import annotations

import json
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from fastapi import Depends, FastAPI, File, Header, HTTPException, Query, UploadFile, status
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app import actions, auth, csv_cleaner, rag
from app.actions import record_audit_log
from app.chatbot import handle_chat
from app.config import get_settings
from app.database import db_session, get_connection, init_db, utc_now
from app.models import (
    CandidateCreate,
    CandidateUpdate,
    ChatRequest,
    ChatResponse,
    CsvCommitRequest,
    JobCreate,
    JobUpdate,
    LoginRequest,
    LoginResponse,
    UserInfo,
)
from app.permissions import ROLE_CAPABILITIES, check_mutation, get_role_summary

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"
SAMPLE_DIR = BASE_DIR / "sample_data"


def _seed_default_policy_embeddings() -> None:
    """Pre-seed or refresh the sample Word policy document and its RAG embeddings on startup."""
    sample_path = SAMPLE_DIR / "hiring_policy.docx"
    if not sample_path.exists():
        return
    conn = get_connection()
    try:
        rows = conn.execute("SELECT id, filename, embedding_backend FROM policy_documents").fetchall()
        if not rows:
            rag.ingest_policy_document(conn, sample_path.name, sample_path.read_bytes())
        else:
            settings = get_settings()
            for r in rows:
                if r["filename"] == sample_path.name:
                    stale_table_order = conn.execute(
                        """
                        SELECT 1 FROM policy_chunks
                        WHERE document_id = ? AND heading LIKE '%Referrals%' AND content LIKE '%Notice Period%'
                        """,
                        (r["id"],),
                    ).fetchone()
                    needs_reembed = settings.has_external_llm and r["embedding_backend"] == "local-tfidf"
                    if stale_table_order or needs_reembed:
                        rag.delete_policy_document(conn, r["id"])
                        rag.ingest_policy_document(conn, sample_path.name, sample_path.read_bytes())
                    break
            rag._reindex_local_tfidf(conn)
            conn.commit()
    finally:
        conn.close()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    _seed_default_policy_embeddings()
    yield


app = FastAPI(title="HR Portal", version="1.0.0", lifespan=lifespan)

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _require_permission(role: str, target_type: str, action_type: str, updates: dict[str, Any] | None = None) -> None:
    check = check_mutation(role=role, target_type=target_type, action_type=action_type, updates=updates)
    if not check.allowed:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=check.reason)


@app.get("/")
def serve_index() -> FileResponse:
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="UI assets not found.")
    return FileResponse(str(index_path))


@app.get("/api/health")
def health() -> dict[str, Any]:
    settings = get_settings()
    return {
        "status": "ok",
        "llm_provider": settings.llm_provider if settings.has_external_llm else "local-rag",
        "rag_top_k": settings.rag_top_k,
        "rag_min_score": settings.rag_min_score,
    }


# ---------------------------------------------------------------------------
# Auth (Pre-seeded HR / Manager / Viewer accounts — zero registration needed)
# ---------------------------------------------------------------------------


@app.post("/api/auth/login", response_model=LoginResponse)
def login(payload: LoginRequest, conn: sqlite3.Connection = Depends(db_session)) -> LoginResponse:
    token, user = auth.authenticate_user(conn, payload.username, payload.password)
    return LoginResponse(token=token, user=user)


@app.post("/api/auth/logout")
def logout(
    authorization: Optional[str] = Header(default=None),
    conn: sqlite3.Connection = Depends(db_session),
) -> dict[str, str]:
    if authorization and authorization.lower().startswith("bearer "):
        auth.revoke_session(conn, authorization[7:].strip())
    return {"status": "signed_out"}


@app.get("/api/auth/me")
def me(user: UserInfo = Depends(auth.get_current_user)) -> dict[str, Any]:
    return {"user": user.model_dump(), "permissions": get_role_summary(user.role)}


# ---------------------------------------------------------------------------
# Jobs CRUD
# ---------------------------------------------------------------------------


@app.get("/api/jobs")
def list_jobs(
    _user: UserInfo = Depends(auth.get_current_user),
    conn: sqlite3.Connection = Depends(db_session),
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT j.*,
               (SELECT COUNT(*) FROM candidates c WHERE c.job_id = j.id) AS candidate_count
        FROM jobs j
        ORDER BY j.id DESC
        """
    ).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/jobs", status_code=status.HTTP_201_CREATED)
def create_job(
    payload: JobCreate,
    user: UserInfo = Depends(auth.get_current_user),
    conn: sqlite3.Connection = Depends(db_session),
) -> dict[str, Any]:
    updates = payload.model_dump()
    _require_permission(user.role, "job", "create", updates)
    now = utc_now()
    cur = conn.execute(
        """
        INSERT INTO jobs (title, department, location, status, headcount, description, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            payload.title.strip(),
            payload.department.strip(),
            payload.location.strip(),
            payload.status,
            payload.headcount,
            payload.description.strip(),
            now,
            now,
        ),
    )
    job_id = cur.lastrowid
    record_audit_log(
        conn,
        actor_role=user.role,
        via="ui",
        entity_type="job",
        entity_id=job_id,
        summary=f"Created job '{payload.title.strip()}'",
        before_state=None,
        after_state=updates,
    )
    conn.commit()
    row = conn.execute("SELECT *, 0 AS candidate_count FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return dict(row)


@app.patch("/api/jobs/{job_id}")
def update_job(
    job_id: int,
    payload: JobUpdate,
    user: UserInfo = Depends(auth.get_current_user),
    conn: sqlite3.Connection = Depends(db_session),
) -> dict[str, Any]:
    updates = payload.model_dump(exclude_unset=True)
    if not updates:
        raise HTTPException(status_code=400, detail="No fields provided for update.")
    _require_permission(user.role, "job", "update", updates)

    existing = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if not existing:
        raise HTTPException(status_code=404, detail="Job not found.")
    before = {k: existing[k] for k in updates}

    now = utc_now()
    assignments = ", ".join(f"{col} = ?" for col in updates)
    params = list(updates.values()) + [now, job_id]
    conn.execute(f"UPDATE jobs SET {assignments}, updated_at = ? WHERE id = ?", params)
    record_audit_log(
        conn,
        actor_role=user.role,
        via="ui",
        entity_type="job",
        entity_id=job_id,
        summary=f"Updated job #{job_id} ({existing['title']})",
        before_state=before,
        after_state=updates,
    )
    conn.commit()
    row = conn.execute(
        """
        SELECT j.*, (SELECT COUNT(*) FROM candidates c WHERE c.job_id = j.id) AS candidate_count
        FROM jobs j WHERE j.id = ?
        """,
        (job_id,),
    ).fetchone()
    return dict(row)


@app.delete("/api/jobs/{job_id}")
def delete_job(
    job_id: int,
    user: UserInfo = Depends(auth.get_current_user),
    conn: sqlite3.Connection = Depends(db_session),
) -> dict[str, str]:
    _require_permission(user.role, "job", "delete")
    existing = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if not existing:
        raise HTTPException(status_code=404, detail="Job not found.")
    conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
    record_audit_log(
        conn,
        actor_role=user.role,
        via="ui",
        entity_type="job",
        entity_id=job_id,
        summary=f"Deleted job #{job_id} ({existing['title']})",
        before_state=dict(existing),
        after_state=None,
    )
    conn.commit()
    return {"status": "deleted"}


# ---------------------------------------------------------------------------
# Candidates CRUD & HR Review Detail
# ---------------------------------------------------------------------------


@app.get("/api/candidates")
def list_candidates(
    stage: Optional[str] = Query(default=None),
    job_id: Optional[int] = Query(default=None),
    search: Optional[str] = Query(default=None),
    max_notice_days: Optional[int] = Query(default=None, ge=0),
    _user: UserInfo = Depends(auth.get_current_user),
    conn: sqlite3.Connection = Depends(db_session),
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if stage:
        clauses.append("c.current_stage = ?")
        params.append(stage)
    if job_id is not None:
        clauses.append("c.job_id = ?")
        params.append(job_id)
    if max_notice_days is not None:
        clauses.append("c.notice_period_days IS NOT NULL AND c.notice_period_days <= ?")
        params.append(max_notice_days)
    if search:
        like = f"%{search.strip().lower()}%"
        clauses.append("(lower(c.full_name) LIKE ? OR lower(COALESCE(c.email, '')) LIKE ? OR lower(c.skills) LIKE ?)")
        params.extend([like, like, like])

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"""
        SELECT c.*, j.title AS job_title
        FROM candidates c
        LEFT JOIN jobs j ON j.id = c.job_id
        {where_sql}
        ORDER BY c.id DESC
        """,
        params,
    ).fetchall()
    return [dict(r) for r in rows]


@app.get("/api/candidates/{candidate_id}")
def get_candidate_detail(
    candidate_id: int,
    _user: UserInfo = Depends(auth.get_current_user),
    conn: sqlite3.Connection = Depends(db_session),
) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT c.*, j.title AS job_title
        FROM candidates c
        LEFT JOIN jobs j ON j.id = c.job_id
        WHERE c.id = ?
        """,
        (candidate_id,),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Candidate not found.")
    history = conn.execute(
        """
        SELECT * FROM audit_logs
        WHERE entity_type = 'candidate' AND entity_id = ?
        ORDER BY id DESC LIMIT 20
        """,
        (candidate_id,),
    ).fetchall()
    return {
        "candidate": dict(row),
        "audit_history": [dict(h) for h in history],
    }


@app.post("/api/candidates", status_code=status.HTTP_201_CREATED)
def create_candidate(
    payload: CandidateCreate,
    user: UserInfo = Depends(auth.get_current_user),
    conn: sqlite3.Connection = Depends(db_session),
) -> dict[str, Any]:
    check_dict = payload.model_dump(exclude={"source"})
    _require_permission(user.role, "candidate", "create", check_dict)

    email = payload.email.strip().lower() if payload.email and payload.email.strip() else None
    if email:
        dup = conn.execute("SELECT id FROM candidates WHERE lower(email) = ?", (email,)).fetchone()
        if dup:
            raise HTTPException(status_code=409, detail=f"Candidate with email '{email}' already exists.")

    now = utc_now()
    cur = conn.execute(
        """
        INSERT INTO candidates (
            job_id, full_name, email, phone, location, current_stage,
            notice_period_days, available_from, skills, years_experience,
            source, notes, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            payload.job_id,
            payload.full_name.strip(),
            email,
            payload.phone.strip() if payload.phone else None,
            payload.location.strip() if payload.location else None,
            payload.current_stage,
            payload.notice_period_days,
            payload.available_from,
            payload.skills.strip(),
            payload.years_experience,
            payload.source.strip(),
            payload.notes.strip(),
            now,
            now,
        ),
    )
    cand_id = cur.lastrowid
    record_audit_log(
        conn,
        actor_role=user.role,
        via="ui",
        entity_type="candidate",
        entity_id=cand_id,
        summary=f"Created candidate '{payload.full_name.strip()}'",
        before_state=None,
        after_state={"full_name": payload.full_name.strip(), "current_stage": payload.current_stage},
    )
    conn.commit()
    row = conn.execute(
        "SELECT c.*, j.title AS job_title FROM candidates c LEFT JOIN jobs j ON j.id = c.job_id WHERE c.id = ?",
        (cand_id,),
    ).fetchone()
    return dict(row)


@app.patch("/api/candidates/{candidate_id}")
def update_candidate(
    candidate_id: int,
    payload: CandidateUpdate,
    user: UserInfo = Depends(auth.get_current_user),
    conn: sqlite3.Connection = Depends(db_session),
) -> dict[str, Any]:
    updates = payload.model_dump(exclude_unset=True)
    if not updates:
        raise HTTPException(status_code=400, detail="No fields provided for update.")
    if "email" in updates and updates["email"] is not None:
        updates["email"] = updates["email"].strip().lower() or None
    _require_permission(user.role, "candidate", "update", updates)

    existing = conn.execute("SELECT * FROM candidates WHERE id = ?", (candidate_id,)).fetchone()
    if not existing:
        raise HTTPException(status_code=404, detail="Candidate not found.")
    before = {k: existing[k] for k in updates}

    now = utc_now()
    assignments = ", ".join(f"{col} = ?" for col in updates)
    params = list(updates.values()) + [now, candidate_id]
    try:
        conn.execute(f"UPDATE candidates SET {assignments}, updated_at = ? WHERE id = ?", params)
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail="Duplicate candidate email.") from exc

    record_audit_log(
        conn,
        actor_role=user.role,
        via="ui",
        entity_type="candidate",
        entity_id=candidate_id,
        summary=f"Updated candidate #{candidate_id} ({existing['full_name']})",
        before_state=before,
        after_state=updates,
    )
    conn.commit()
    row = conn.execute(
        "SELECT c.*, j.title AS job_title FROM candidates c LEFT JOIN jobs j ON j.id = c.job_id WHERE c.id = ?",
        (candidate_id,),
    ).fetchone()
    return dict(row)


@app.delete("/api/candidates/{candidate_id}")
def delete_candidate(
    candidate_id: int,
    user: UserInfo = Depends(auth.get_current_user),
    conn: sqlite3.Connection = Depends(db_session),
) -> dict[str, str]:
    _require_permission(user.role, "candidate", "delete")
    existing = conn.execute("SELECT * FROM candidates WHERE id = ?", (candidate_id,)).fetchone()
    if not existing:
        raise HTTPException(status_code=404, detail="Candidate not found.")
    conn.execute("DELETE FROM candidates WHERE id = ?", (candidate_id,))
    record_audit_log(
        conn,
        actor_role=user.role,
        via="ui",
        entity_type="candidate",
        entity_id=candidate_id,
        summary=f"Deleted candidate #{candidate_id} ({existing['full_name']})",
        before_state=dict(existing),
        after_state=None,
    )
    conn.commit()
    return {"status": "deleted"}


# ---------------------------------------------------------------------------
# Messy CSV Cleaner
# ---------------------------------------------------------------------------


@app.post("/api/csv/preview")
async def preview_csv(
    file: UploadFile = File(...),
    user: UserInfo = Depends(auth.get_current_user),
    conn: sqlite3.Connection = Depends(db_session),
) -> dict[str, Any]:
    if not ROLE_CAPABILITIES[user.role]["can_import_csv"]:
        raise HTTPException(status_code=403, detail="Only HR Recruiter role may import CSV spreadsheets.")
    content = await file.read()
    return csv_cleaner.preview_messy_csv(conn, content, filename=file.filename or "upload.csv")


@app.post("/api/csv/load-sample")
def preview_sample_csv(
    user: UserInfo = Depends(auth.get_current_user),
    conn: sqlite3.Connection = Depends(db_session),
) -> dict[str, Any]:
    if not ROLE_CAPABILITIES[user.role]["can_import_csv"]:
        raise HTTPException(status_code=403, detail="Only HR Recruiter role may import CSV spreadsheets.")
    sample_path = SAMPLE_DIR / "messy_candidates.csv"
    if not sample_path.exists():
        raise HTTPException(status_code=404, detail="Sample messy CSV not found.")
    return csv_cleaner.preview_messy_csv(conn, sample_path.read_bytes(), filename=sample_path.name)


@app.post("/api/csv/commit")
def commit_csv(
    payload: CsvCommitRequest,
    user: UserInfo = Depends(auth.get_current_user),
    conn: sqlite3.Connection = Depends(db_session),
) -> dict[str, Any]:
    if not ROLE_CAPABILITIES[user.role]["can_import_csv"]:
        raise HTTPException(status_code=403, detail="Only HR Recruiter role may commit CSV imports.")
    return csv_cleaner.commit_cleaned_rows(
        conn,
        payload.rows,
        actor_role=user.role,
        create_missing_jobs=payload.create_missing_jobs,
    )


# ---------------------------------------------------------------------------
# Policy Documents & RAG Chunks
# ---------------------------------------------------------------------------


@app.get("/api/policies")
def list_policies(
    _user: UserInfo = Depends(auth.get_current_user),
    conn: sqlite3.Connection = Depends(db_session),
) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM policy_documents ORDER BY id DESC").fetchall()
    return [dict(r) for r in rows]


@app.get("/api/policies/{doc_id}/chunks")
def get_policy_chunks(
    doc_id: int,
    _user: UserInfo = Depends(auth.get_current_user),
    conn: sqlite3.Connection = Depends(db_session),
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT id, document_id, chunk_index, section_ref, heading, content, token_count
        FROM policy_chunks
        WHERE document_id = ?
        ORDER BY chunk_index ASC
        """,
        (doc_id,),
    ).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/policies/upload", status_code=status.HTTP_201_CREATED)
async def upload_policy(
    file: UploadFile = File(...),
    user: UserInfo = Depends(auth.get_current_user),
    conn: sqlite3.Connection = Depends(db_session),
) -> dict[str, Any]:
    if not ROLE_CAPABILITIES[user.role]["can_manage_policies"]:
        raise HTTPException(status_code=403, detail="Only HR Recruiter role may upload policy documents.")
    filename = file.filename or "policy.txt"
    ext = Path(filename).suffix.lower()
    if ext not in (".docx", ".pdf", ".md", ".txt"):
        raise HTTPException(status_code=400, detail="Supported policy formats: .docx, .pdf, .md, .txt")
    raw = await file.read()
    try:
        doc = rag.ingest_policy_document(conn, filename, raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    record_audit_log(
        conn,
        actor_role=user.role,
        via="ui",
        entity_type="policy_document",
        entity_id=doc["id"],
        summary=f"Indexed policy '{filename}' ({doc['chunk_count']} RAG chunks via {doc['embedding_backend']})",
        before_state=None,
        after_state={"filename": filename, "chunk_count": doc["chunk_count"]},
    )
    conn.commit()
    return doc


@app.post("/api/policies/load-sample", status_code=status.HTTP_201_CREATED)
def load_sample_policy(
    user: UserInfo = Depends(auth.get_current_user),
    conn: sqlite3.Connection = Depends(db_session),
) -> dict[str, Any]:
    if not ROLE_CAPABILITIES[user.role]["can_manage_policies"]:
        raise HTTPException(status_code=403, detail="Only HR Recruiter role may load policy documents.")
    sample_path = SAMPLE_DIR / "hiring_policy.docx"
    if not sample_path.exists():
        raise HTTPException(status_code=404, detail="Sample Word policy document not found.")
    existing = conn.execute("SELECT * FROM policy_documents WHERE filename = ?", (sample_path.name,)).fetchone()
    if existing:
        return dict(existing)
    doc = rag.ingest_policy_document(conn, sample_path.name, sample_path.read_bytes())
    record_audit_log(
        conn,
        actor_role=user.role,
        via="ui",
        entity_type="policy_document",
        entity_id=doc["id"],
        summary=f"Loaded sample Word policy '{sample_path.name}' ({doc['chunk_count']} RAG chunks)",
        before_state=None,
        after_state={"filename": sample_path.name, "chunk_count": doc["chunk_count"]},
    )
    conn.commit()
    return doc


@app.delete("/api/policies/{doc_id}")
def delete_policy(
    doc_id: int,
    user: UserInfo = Depends(auth.get_current_user),
    conn: sqlite3.Connection = Depends(db_session),
) -> dict[str, str]:
    if not ROLE_CAPABILITIES[user.role]["can_manage_policies"]:
        raise HTTPException(status_code=403, detail="Only HR Recruiter role may delete policy documents.")
    if not rag.delete_policy_document(conn, doc_id):
        raise HTTPException(status_code=404, detail="Policy document not found.")
    return {"status": "deleted"}


# ---------------------------------------------------------------------------
# Grounded RAG Chatbot & Safe Actions
# ---------------------------------------------------------------------------


@app.post("/api/chat", response_model=ChatResponse)
def chat(
    payload: ChatRequest,
    user: UserInfo = Depends(auth.get_current_user),
    conn: sqlite3.Connection = Depends(db_session),
) -> ChatResponse:
    return handle_chat(conn, payload.message, user.role)


@app.get("/api/actions")
def list_actions(
    status_filter: Optional[str] = Query(default=None, alias="status"),
    _user: UserInfo = Depends(auth.get_current_user),
    conn: sqlite3.Connection = Depends(db_session),
) -> list[dict[str, Any]]:
    return actions.list_actions(conn, status_filter=status_filter)


@app.post("/api/actions/{action_id}/approve")
def approve_action(
    action_id: int,
    user: UserInfo = Depends(auth.get_current_user),
    conn: sqlite3.Connection = Depends(db_session),
) -> dict[str, Any]:
    return actions.approve_action(conn, action_id, current_role=user.role)


@app.post("/api/actions/{action_id}/reject")
def reject_action(
    action_id: int,
    user: UserInfo = Depends(auth.get_current_user),
    conn: sqlite3.Connection = Depends(db_session),
) -> dict[str, Any]:
    return actions.reject_action(conn, action_id, current_role=user.role)


@app.get("/api/audit-logs")
def list_audit_logs(
    _user: UserInfo = Depends(auth.get_current_user),
    conn: sqlite3.Connection = Depends(db_session),
) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM audit_logs ORDER BY id DESC LIMIT 100").fetchall()
    out = []
    for r in rows:
        item = dict(r)
        item["before_state"] = json.loads(item.pop("before_json")) if item.get("before_json") else None
        item["after_state"] = json.loads(item.pop("after_json")) if item.get("after_json") else None
        out.append(item)
    return out
