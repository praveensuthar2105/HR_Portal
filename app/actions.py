"""Two-phase Safe Actions engine (Propose -> Approve/Reject) and audit logging."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from fastapi import HTTPException, status

from app.database import utc_now
from app.permissions import check_mutation


def record_audit_log(
    conn: sqlite3.Connection,
    *,
    actor_role: str,
    via: str,
    entity_type: str,
    entity_id: int | None,
    summary: str,
    before_state: Any = None,
    after_state: Any = None,
) -> None:
    """Append an immutable entry to audit_logs."""
    conn.execute(
        """
        INSERT INTO audit_logs (actor_role, via, entity_type, entity_id, summary, before_json, after_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            actor_role,
            via,
            entity_type,
            entity_id,
            summary,
            json.dumps(before_state) if before_state is not None else None,
            json.dumps(after_state) if after_state is not None else None,
            utc_now(),
        ),
    )


def _fetch_entity(conn: sqlite3.Connection, target_type: str, target_id: int) -> dict[str, Any]:
    table = "candidates" if target_type == "candidate" else "jobs"
    row = conn.execute(f"SELECT * FROM {table} WHERE id = ?", (target_id,)).fetchone()
    if not row:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"{target_type.title()} #{target_id} not found.",
        )
    return dict(row)


def _row_to_action_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "action_type": row["action_type"],
        "target_type": row["target_type"],
        "target_id": row["target_id"],
        "summary": row["summary"],
        "before_state": json.loads(row["before_json"]),
        "after_state": json.loads(row["after_json"]),
        "requested_by_role": row["requested_by_role"],
        "status": row["status"],
        "created_at": row["created_at"],
        "resolved_at": row["resolved_at"],
    }


def propose_action(
    conn: sqlite3.Connection,
    *,
    role: str,
    action_type: str,
    target_type: str,
    target_id: int | None,
    updates: dict[str, Any],
    summary: str,
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate permissions and store a pending_action without mutating candidates/jobs.

    Returns (action_dict, denial_reason). Exactly one is non-None.
    """
    perm = check_mutation(role=role, target_type=target_type, action_type=action_type, updates=updates)
    if not perm.allowed:
        return None, perm.reason

    if target_type not in ("candidate", "job"):
        return None, f"Unsupported target type '{target_type}'."

    if action_type == "create":
        before_subset: dict[str, Any] = {}
        after_subset = dict(updates)
        target_id = None
    else:
        if target_id is None:
            return None, f"Target {target_type} ID is required."
        current = _fetch_entity(conn, target_type, target_id)
        if action_type == "delete":
            label_key = "full_name" if target_type == "candidate" else "title"
            state_key = "current_stage" if target_type == "candidate" else "status"
            before_subset = {
                label_key: current.get(label_key),
                state_key: current.get(state_key),
            }
            after_subset = {"deleted": True}
        else:
            before_subset = {k: current.get(k) for k in updates}
            after_subset = dict(updates)
            if before_subset == after_subset:
                return None, f"No changes needed: {target_type} #{target_id} already has those values."

    now = utc_now()
    cursor = conn.execute(
        """
        INSERT INTO pending_actions (
            action_type, target_type, target_id, summary,
            before_json, after_json, requested_by_role, status, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)
        """,
        (
            action_type,
            target_type,
            target_id,
            summary,
            json.dumps(before_subset),
            json.dumps(after_subset),
            role,
            now,
        ),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM pending_actions WHERE id = ?", (cursor.lastrowid,)).fetchone()
    return _row_to_action_dict(row), None


def list_actions(conn: sqlite3.Connection, status_filter: str | None = None) -> list[dict[str, Any]]:
    """Return pending/resolved actions ordered newest first."""
    if status_filter:
        rows = conn.execute(
            "SELECT * FROM pending_actions WHERE status = ? ORDER BY id DESC",
            (status_filter,),
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM pending_actions ORDER BY id DESC LIMIT 50").fetchall()
    return [_row_to_action_dict(r) for r in rows]


def approve_action(conn: sqlite3.Connection, action_id: int, current_role: str) -> dict[str, Any]:
    """Re-verify current user's permissions, apply the approved mutation atomically, and log audit."""
    row = conn.execute("SELECT * FROM pending_actions WHERE id = ?", (action_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Pending action not found.")
    if row["status"] != "pending":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Action #{action_id} is already '{row['status']}'.",
        )

    updates: dict[str, Any] = json.loads(row["after_json"])
    before_state: dict[str, Any] = json.loads(row["before_json"])

    # Re-check permissions at approval time so switching to a lower role cannot bypass RBAC.
    perm = check_mutation(
        role=current_role,
        target_type=row["target_type"],
        action_type=row["action_type"],
        updates=updates,
    )
    if not perm.allowed:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=perm.reason)

    table = "candidates" if row["target_type"] == "candidate" else "jobs"
    target_id = row["target_id"]
    now = utc_now()

    if row["action_type"] == "delete":
        _fetch_entity(conn, row["target_type"], target_id)
        conn.execute(f"DELETE FROM {table} WHERE id = ?", (target_id,))
    elif row["action_type"] == "create" and row["target_type"] == "job":
        cur = conn.execute(
            """
            INSERT INTO jobs (title, department, location, status, headcount, description, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                updates.get("title", "New Role"),
                updates.get("department", "Engineering"),
                updates.get("location", "Remote"),
                updates.get("status", "open"),
                updates.get("headcount", 1),
                updates.get("description", ""),
                now,
                now,
            ),
        )
        target_id = cur.lastrowid
        conn.execute("UPDATE pending_actions SET target_id = ? WHERE id = ?", (target_id, action_id))
    else:
        _fetch_entity(conn, row["target_type"], target_id)
        assignments = ", ".join(f"{col} = ?" for col in updates)
        params = list(updates.values()) + [now, target_id]
        conn.execute(f"UPDATE {table} SET {assignments}, updated_at = ? WHERE id = ?", params)

    conn.execute(
        "UPDATE pending_actions SET status = 'approved', resolved_at = ? WHERE id = ?",
        (now, action_id),
    )
    record_audit_log(
        conn,
        actor_role=current_role,
        via="chatbot_approved",
        entity_type=row["target_type"],
        entity_id=target_id,
        summary=f"Approved action #{action_id}: {row['summary']}",
        before_state=before_state,
        after_state=updates,
    )
    conn.commit()

    updated_action = conn.execute("SELECT * FROM pending_actions WHERE id = ?", (action_id,)).fetchone()
    return _row_to_action_dict(updated_action)


def reject_action(conn: sqlite3.Connection, action_id: int, current_role: str) -> dict[str, Any]:
    """Reject a pending action without mutating candidate/job records."""
    if current_role == "viewer":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Audit Viewer role cannot approve or reject actions.",
        )
    row = conn.execute("SELECT * FROM pending_actions WHERE id = ?", (action_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Pending action not found.")
    if row["status"] != "pending":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Action #{action_id} is already '{row['status']}'.",
        )

    now = utc_now()
    conn.execute(
        "UPDATE pending_actions SET status = 'rejected', resolved_at = ? WHERE id = ?",
        (now, action_id),
    )
    record_audit_log(
        conn,
        actor_role=current_role,
        via="chatbot_rejected",
        entity_type=row["target_type"],
        entity_id=row["target_id"],
        summary=f"Rejected action #{action_id}: {row['summary']}",
        before_state=json.loads(row["before_json"]),
        after_state=None,
    )
    conn.commit()
    updated = conn.execute("SELECT * FROM pending_actions WHERE id = ?", (action_id,)).fetchone()
    return _row_to_action_dict(updated)
