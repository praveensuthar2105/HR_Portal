"""Session-based authentication with pre-seeded HR, Hiring Manager, and Viewer accounts."""

from __future__ import annotations

import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import Depends, Header, HTTPException, status

from app.database import db_session, utc_now, verify_password
from app.models import UserInfo

SESSION_TTL_HOURS = 24

# Allow short convenience aliases alongside full email IDs so HR can type "hr" or "hr@portal.local".
USERNAME_ALIASES = {
    "hr": "hr@portal.local",
    "recruiter": "hr@portal.local",
    "manager": "manager@portal.local",
    "viewer": "viewer@portal.local",
}


def authenticate_user(conn: sqlite3.Connection, username: str, password: str) -> tuple[str, UserInfo]:
    """Verify pre-seeded credentials and create a persistent SQLite session token."""
    normalized = USERNAME_ALIASES.get(username.strip().lower(), username.strip().lower())
    row = conn.execute(
        "SELECT id, username, display_name, role, password_hash FROM users WHERE lower(username) = ?",
        (normalized,),
    ).fetchone()
    if not row or not verify_password(password, row["password_hash"]):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid user ID or password.",
        )

    token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    expires = now + timedelta(hours=SESSION_TTL_HOURS)
    conn.execute(
        "INSERT INTO sessions (token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
        (token, row["id"], now.isoformat(), expires.isoformat()),
    )
    conn.commit()
    return token, UserInfo(
        id=row["id"],
        username=row["username"],
        display_name=row["display_name"],
        role=row["role"],
    )


def revoke_session(conn: sqlite3.Connection, token: str) -> None:
    """Delete an active session token on logout."""
    conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
    conn.commit()


def _extract_bearer_token(authorization: Optional[str]) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required. Sign in with your HR ID and password.",
        )
    token = authorization[7:].strip()
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing session token.",
        )
    return token


def resolve_user_from_token(conn: sqlite3.Connection, token: str) -> UserInfo:
    """Lookup user for a valid non-expired session token."""
    row = conn.execute(
        """
        SELECT u.id, u.username, u.display_name, u.role, s.expires_at
        FROM sessions s
        JOIN users u ON u.id = s.user_id
        WHERE s.token = ?
        """,
        (token,),
    ).fetchone()
    if not row:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session expired or invalid. Please sign in again.",
        )
    if row["expires_at"] < utc_now():
        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
        conn.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session expired. Please sign in again.",
        )
    return UserInfo(
        id=row["id"],
        username=row["username"],
        display_name=row["display_name"],
        role=row["role"],
    )


def get_current_user(
    authorization: Optional[str] = Header(default=None),
    conn: sqlite3.Connection = Depends(db_session),
) -> UserInfo:
    """FastAPI dependency returning the authenticated user."""
    token = _extract_bearer_token(authorization)
    return resolve_user_from_token(conn, token)
