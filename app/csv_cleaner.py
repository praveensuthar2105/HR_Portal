"""Purposeful CSV cleaner for messy recruiter spreadsheets with field-level diff reporting."""

from __future__ import annotations

import csv
import io
import re
import sqlite3
from typing import Any

from app.actions import record_audit_log
from app.database import utc_now
from app.models import HIRING_STAGES

HEADER_ALIASES: dict[str, str] = {
    "full_name": "full_name",
    "name": "full_name",
    "candidate_name": "full_name",
    "candidate": "full_name",
    "applicant": "full_name",
    "email": "email",
    "e_mail": "email",
    "email_address": "email",
    "mail": "email",
    "phone": "phone",
    "phone_number": "phone",
    "phone_#": "phone",
    "mobile": "phone",
    "contact": "phone",
    "location": "location",
    "city": "location",
    "current_stage": "current_stage",
    "stage": "current_stage",
    "status": "current_stage",
    "pipeline_status": "current_stage",
    "notice_period_days": "notice_period_days",
    "notice": "notice_period_days",
    "notice_period": "notice_period_days",
    "notice_availability": "notice_period_days",
    "availability": "notice_period_days",
    "available_from": "available_from",
    "start_date": "available_from",
    "skills": "skills",
    "tech_stack": "skills",
    "key_skills": "skills",
    "years_experience": "years_experience",
    "experience": "years_experience",
    "exp": "years_experience",
    "exp_yrs": "years_experience",
    "yrs_exp": "years_experience",
    "job_title": "job_title",
    "role": "job_title",
    "role_applied": "job_title",
    "position": "job_title",
    "job": "job_title",
    "notes": "notes",
    "comments": "notes",
    "recruiter_notes": "notes",
    "source": "source",
}

STAGE_ALIASES: dict[str, str] = {
    "new": "applied",
    "applied": "applied",
    "application": "applied",
    "inbound": "applied",
    "screen": "screening",
    "screening": "screening",
    "phone screen": "screening",
    "phone_screen": "screening",
    "hr call": "screening",
    "hr screen": "screening",
    "intro call": "screening",
    "interview": "interview",
    "interviewing": "interview",
    "tech round": "interview",
    "technical": "interview",
    "technical round": "interview",
    "onsite": "interview",
    "panel": "interview",
    "offer": "offer",
    "offered": "offer",
    "offer sent": "offer",
    "hired": "hired",
    "joined": "hired",
    "accepted": "hired",
    "rejected": "rejected",
    "reject": "rejected",
    "declined": "rejected",
    "drop": "rejected",
    "dropped": "rejected",
}

EMPTY_TOKENS = {"", "n/a", "na", "none", "null", "-", "--", "tbd", "unknown", "?"}
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")


def _normalize_header(raw_header: str) -> str:
    cleaned = re.sub(r"[^a-z0-9#]+", "_", raw_header.strip().lower()).strip("_")
    return HEADER_ALIASES.get(cleaned, cleaned)


def _clean_name(raw: str) -> tuple[str, list[dict[str, str]]]:
    diffs: list[dict[str, str]] = []
    collapsed = re.sub(r"\s+", " ", raw.strip().strip('"').strip("'"))
    if not collapsed:
        return "", diffs
    # Preserve mixed-case surnames like McDonald while fixing ALL CAPS / all lowercase.
    tokens = []
    for part in collapsed.split(" "):
        if part.isupper() or part.islower():
            tokens.append(part.capitalize())
        else:
            tokens.append(part)
    cleaned = " ".join(tokens)
    if cleaned != raw:
        diffs.append(
            {
                "field": "full_name",
                "raw": raw,
                "cleaned": cleaned,
                "reason": "Trimmed whitespace & normalized casing",
            }
        )
    return cleaned, diffs


def _clean_email(raw: str) -> tuple[str | None, list[dict[str, str]], list[str]]:
    diffs: list[dict[str, str]] = []
    warnings: list[str] = []
    stripped = re.sub(r"\s+", "", raw.strip()).lower()
    if stripped in EMPTY_TOKENS:
        if raw.strip():
            diffs.append({"field": "email", "raw": raw, "cleaned": "(empty)", "reason": "Removed placeholder"})
        return None, diffs, warnings
    if not EMAIL_RE.match(stripped):
        warnings.append(f"Malformed email '{raw.strip()}' kept for review")
    if stripped != raw:
        diffs.append({"field": "email", "raw": raw, "cleaned": stripped, "reason": "Lowercased & removed spaces"})
    return stripped, diffs, warnings


def _clean_phone(raw: str) -> tuple[str | None, list[dict[str, str]]]:
    diffs: list[dict[str, str]] = []
    text = raw.strip()
    if text.lower() in EMPTY_TOKENS:
        if text:
            diffs.append({"field": "phone", "raw": raw, "cleaned": "(empty)", "reason": "Removed placeholder"})
        return None, diffs
    has_plus = text.startswith("+")
    digits = re.sub(r"\D", "", text)
    if len(digits) < 7:
        return None, diffs
    cleaned = f"+{digits}" if has_plus else digits
    if cleaned != raw:
        diffs.append({"field": "phone", "raw": raw, "cleaned": cleaned, "reason": "Standardized phone digits"})
    return cleaned, diffs


def _clean_notice_days(raw: str) -> tuple[int | None, list[dict[str, str]], list[str]]:
    diffs: list[dict[str, str]] = []
    warnings: list[str] = []
    text = re.sub(r"\s+", " ", raw.strip().lower())
    if text in EMPTY_TOKENS:
        if raw.strip():
            warnings.append(f"Availability '{raw.strip()}' needs confirmation")
            diffs.append({"field": "notice_period_days", "raw": raw, "cleaned": "null", "reason": "Unknown availability"})
        return None, diffs, warnings

    # Parse explicit "immediate/asap" first; numeric "0 days" falls through to the regex below
    # so values like "60 days" are never mismatched by a substring check.
    if any(k in text for k in ("immediate", "asap", "right away", "available now")):
        days = 0
    else:
        match = re.search(r"(\d+(?:\.\d+)?)\s*(d|day|days|w|wk|wks|week|weeks|m|mo|mos|month|months)?", text)
        if not match:
            warnings.append(f"Could not parse availability '{raw.strip()}'")
            return None, diffs, warnings
        num = float(match.group(1))
        unit = (match.group(2) or "d").lower()
        if unit.startswith("w"):
            days = round(num * 7)
        elif unit.startswith("m"):
            days = round(num * 30)
        else:
            days = round(num)

    days = max(0, min(365, days))
    if str(days) != raw.strip():
        diffs.append(
            {
                "field": "notice_period_days",
                "raw": raw,
                "cleaned": f"{days} days",
                "reason": "Normalized availability text to integer days",
            }
        )
    return days, diffs, warnings


def _clean_stage(raw: str) -> tuple[str, list[dict[str, str]], list[str]]:
    diffs: list[dict[str, str]] = []
    warnings: list[str] = []
    key = re.sub(r"\s+", " ", raw.strip().lower())
    if not key:
        diffs.append({"field": "current_stage", "raw": "(blank)", "cleaned": "applied", "reason": "Defaulted blank stage"})
        return "applied", diffs, warnings
    mapped = STAGE_ALIASES.get(key)
    if mapped:
        if mapped != raw.strip():
            diffs.append(
                {
                    "field": "current_stage",
                    "raw": raw,
                    "cleaned": mapped,
                    "reason": "Mapped messy stage label to canonical pipeline stage",
                }
            )
        return mapped, diffs, warnings
    if key in HIRING_STAGES:
        return key, diffs, warnings
    warnings.append(f"Unrecognized stage '{raw.strip()}', defaulted to 'applied'")
    diffs.append({"field": "current_stage", "raw": raw, "cleaned": "applied", "reason": "Unknown stage fallback"})
    return "applied", diffs, warnings


def _clean_skills(raw: str) -> tuple[str, list[dict[str, str]]]:
    diffs: list[dict[str, str]] = []
    if raw.strip().lower() in EMPTY_TOKENS:
        return "", diffs
    parts = [re.sub(r"\s+", " ", p.strip()) for p in re.split(r"[,;|/]+", raw) if p.strip()]
    seen: set[str] = set()
    unique: list[str] = []
    for p in parts:
        key = p.lower()
        if key not in seen:
            seen.add(key)
            unique.append(p)
    cleaned = ", ".join(unique)
    if cleaned != raw.strip() and raw.strip():
        diffs.append({"field": "skills", "raw": raw, "cleaned": cleaned, "reason": "Normalized delimiters & deduplicated"})
    return cleaned, diffs


def _clean_experience(raw: str) -> tuple[float | None, list[dict[str, str]]]:
    diffs: list[dict[str, str]] = []
    text = raw.strip().lower()
    if text in EMPTY_TOKENS:
        return None, diffs
    match = re.search(r"(\d+(?:\.\d+)?)", text)
    if not match:
        return None, diffs
    val = float(match.group(1))
    if str(val) != raw.strip() and str(int(val)) != raw.strip():
        diffs.append({"field": "years_experience", "raw": raw, "cleaned": str(val), "reason": "Extracted numeric years"})
    return val, diffs


def _clean_job_title(raw: str) -> tuple[str, list[dict[str, str]]]:
    diffs: list[dict[str, str]] = []
    collapsed = re.sub(r"\s+", " ", raw.strip())
    if not collapsed or collapsed.lower() in EMPTY_TOKENS:
        return "", diffs
    alias_map = {
        "backend eng": "Backend Engineer",
        "backend dev": "Backend Engineer",
        "backend engineer": "Backend Engineer",
        "ai intern": "Agentic AI Intern",
        "agentic ai intern": "Agentic AI Intern",
        "ml intern": "Agentic AI Intern",
        "product designer": "Product Designer",
        "ui/ux designer": "Product Designer",
    }
    cleaned = alias_map.get(collapsed.lower(), " ".join(w.capitalize() if w.islower() or w.isupper() else w for w in collapsed.split(" ")))
    if cleaned != raw:
        diffs.append({"field": "job_title", "raw": raw, "cleaned": cleaned, "reason": "Normalized job title"})
    return cleaned, diffs


def preview_messy_csv(conn: sqlite3.Connection, csv_bytes: bytes, filename: str = "upload.csv") -> dict[str, Any]:
    """Parse a deliberately messy CSV, normalize fields, detect duplicates, and return a diff report."""
    text = csv_bytes.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        return {
            "filename": filename,
            "header_mapping": {},
            "summary": {"total_rows": 0, "ready": 0, "duplicates": 0, "invalid": 0, "fields_cleaned": 0},
            "rows": [],
        }

    header_mapping = {raw: _normalize_header(raw) for raw in reader.fieldnames}
    existing_emails = {
        row["email"].lower()
        for row in conn.execute("SELECT email FROM candidates WHERE email IS NOT NULL AND email != ''").fetchall()
    }
    existing_phones = {
        row["phone"]
        for row in conn.execute("SELECT phone FROM candidates WHERE phone IS NOT NULL AND phone != ''").fetchall()
    }

    seen_csv_emails: set[str] = set()
    seen_csv_phones: set[str] = set()
    rows_out: list[dict[str, Any]] = []
    stats = {"total_rows": 0, "ready": 0, "duplicates": 0, "invalid": 0, "fields_cleaned": 0}

    for idx, raw_row in enumerate(reader, start=1):
        # Skip completely blank lines
        if not any((v or "").strip() for v in raw_row.values()):
            continue

        stats["total_rows"] += 1
        mapped: dict[str, str] = {}
        for raw_key, val in raw_row.items():
            if raw_key is None:
                continue
            target_key = header_mapping.get(raw_key, raw_key)
            if target_key not in mapped or not mapped[target_key]:
                mapped[target_key] = val or ""

        diffs: list[dict[str, str]] = []
        warnings: list[str] = []

        full_name, d_name = _clean_name(mapped.get("full_name", ""))
        diffs.extend(d_name)

        email, d_email, w_email = _clean_email(mapped.get("email", ""))
        diffs.extend(d_email)
        warnings.extend(w_email)

        phone, d_phone = _clean_phone(mapped.get("phone", ""))
        diffs.extend(d_phone)

        notice_days, d_notice, w_notice = _clean_notice_days(mapped.get("notice_period_days", ""))
        diffs.extend(d_notice)
        warnings.extend(w_notice)

        stage, d_stage, w_stage = _clean_stage(mapped.get("current_stage", ""))
        diffs.extend(d_stage)
        warnings.extend(w_stage)

        skills, d_skills = _clean_skills(mapped.get("skills", ""))
        diffs.extend(d_skills)

        years_exp, d_exp = _clean_experience(mapped.get("years_experience", ""))
        diffs.extend(d_exp)

        job_title, d_job = _clean_job_title(mapped.get("job_title", ""))
        diffs.extend(d_job)

        location_raw = mapped.get("location", "")
        location = re.sub(r"\s+", " ", location_raw.strip())
        if location.lower() in EMPTY_TOKENS:
            location = ""
        elif location != location_raw:
            diffs.append({"field": "location", "raw": location_raw, "cleaned": location, "reason": "Trimmed whitespace"})

        notes = re.sub(r"\s+", " ", mapped.get("notes", "").strip())
        available_from = mapped.get("available_from", "").strip() or None
        source = mapped.get("source", "").strip() or f"CSV: {filename}"

        row_status = "ready"
        duplicate_reason = None

        if not full_name:
            row_status = "invalid"
            warnings.append("Missing required candidate name")
        elif email and (email in existing_emails or email in seen_csv_emails):
            row_status = "duplicate"
            duplicate_reason = f"Duplicate email ({email})"
        elif not email and phone and (phone in existing_phones or phone in seen_csv_phones):
            row_status = "duplicate"
            duplicate_reason = f"Duplicate phone ({phone})"

        if email:
            seen_csv_emails.add(email)
        if phone:
            seen_csv_phones.add(phone)

        if row_status == "ready":
            stats["ready"] += 1
        elif row_status == "duplicate":
            stats["duplicates"] += 1
            warnings.append(duplicate_reason or "Duplicate candidate")
        else:
            stats["invalid"] += 1

        stats["fields_cleaned"] += len(diffs)

        rows_out.append(
            {
                "row_number": idx,
                "status": row_status,
                "include": row_status == "ready",
                "cleaned": {
                    "full_name": full_name,
                    "email": email,
                    "phone": phone,
                    "location": location or None,
                    "current_stage": stage,
                    "notice_period_days": notice_days,
                    "available_from": available_from,
                    "skills": skills,
                    "years_experience": years_exp,
                    "job_title": job_title,
                    "source": source,
                    "notes": notes,
                },
                "diffs": diffs,
                "warnings": warnings,
            }
        )

    return {
        "filename": filename,
        "header_mapping": header_mapping,
        "summary": stats,
        "rows": rows_out,
    }


def commit_cleaned_rows(
    conn: sqlite3.Connection,
    rows: list[dict[str, Any]],
    *,
    actor_role: str,
    create_missing_jobs: bool = True,
) -> dict[str, Any]:
    """Persist cleaned CSV rows into SQLite candidates/jobs with audit logging."""
    now = utc_now()
    existing_jobs = {
        row["title"].strip().lower(): row["id"]
        for row in conn.execute("SELECT id, title FROM jobs").fetchall()
    }
    imported = 0
    skipped = 0
    created_jobs: list[str] = []

    for item in rows:
        data = item.get("cleaned", item)
        full_name = (data.get("full_name") or "").strip()
        if not full_name:
            skipped += 1
            continue

        email = (data.get("email") or "").strip().lower() or None
        if email:
            dup = conn.execute("SELECT id FROM candidates WHERE lower(email) = ?", (email,)).fetchone()
            if dup:
                skipped += 1
                continue

        job_id = data.get("job_id")
        job_title = (data.get("job_title") or "").strip()
        if not job_id and job_title:
            job_key = job_title.lower()
            if job_key in existing_jobs:
                job_id = existing_jobs[job_key]
            elif create_missing_jobs:
                cur = conn.execute(
                    """
                    INSERT INTO jobs (title, department, location, status, headcount, description, created_at, updated_at)
                    VALUES (?, 'General', 'Remote', 'open', 1, 'Auto-created during CSV import', ?, ?)
                    """,
                    (job_title, now, now),
                )
                job_id = cur.lastrowid
                existing_jobs[job_key] = job_id
                created_jobs.append(job_title)

        stage = data.get("current_stage") or "applied"
        if stage not in HIRING_STAGES:
            stage = "applied"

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
                job_id,
                full_name,
                email,
                data.get("phone"),
                data.get("location"),
                stage,
                data.get("notice_period_days"),
                data.get("available_from"),
                data.get("skills") or "",
                data.get("years_experience"),
                data.get("source") or "CSV Import",
                data.get("notes") or "",
                now,
                now,
            ),
        )
        imported += 1
        record_audit_log(
            conn,
            actor_role=actor_role,
            via="csv_import",
            entity_type="candidate",
            entity_id=cur.lastrowid,
            summary=f"Imported cleaned CSV row for {full_name}",
            before_state=None,
            after_state={"full_name": full_name, "current_stage": stage, "notice_period_days": data.get("notice_period_days")},
        )

    conn.commit()
    return {
        "imported": imported,
        "skipped": skipped,
        "created_jobs": created_jobs,
    }
