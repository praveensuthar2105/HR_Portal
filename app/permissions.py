"""Role-based access control (RBAC) and field allowlists for Safe Actions and CRUD."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.models import HIRING_STAGES, JOB_STATUSES


@dataclass(frozen=True)
class PermissionCheck:
    allowed: bool
    reason: str = ""


# System-managed fields that neither users nor the chatbot may overwrite directly.
PROTECTED_FIELDS = frozenset({"id", "created_at", "updated_at", "source"})

# Per-role allowlists enforced on both UI CRUD endpoints and chatbot Safe Actions.
ROLE_CAPABILITIES: dict[str, dict[str, Any]] = {
    "viewer": {
        "label": "Audit Viewer",
        "can_mutate_ui": False,
        "can_import_csv": False,
        "can_manage_policies": False,
        "can_delete": False,
        "candidate_fields": frozenset(),
        "allowed_stages": frozenset(),
        "job_fields": frozenset(),
    },
    "hiring_manager": {
        "label": "Hiring Manager",
        "can_mutate_ui": True,
        "can_import_csv": False,
        "can_manage_policies": False,
        "can_delete": False,
        "candidate_fields": frozenset({"current_stage", "notes"}),
        "allowed_stages": frozenset({"applied", "screening", "interview"}),
        "job_fields": frozenset(),
    },
    "recruiter": {
        "label": "HR Recruiter",
        "can_mutate_ui": True,
        "can_import_csv": True,
        "can_manage_policies": True,
        "can_delete": True,
        "candidate_fields": frozenset(
            {
                "job_id",
                "full_name",
                "email",
                "phone",
                "location",
                "current_stage",
                "notice_period_days",
                "available_from",
                "skills",
                "years_experience",
                "notes",
            }
        ),
        "allowed_stages": frozenset(HIRING_STAGES),
        "job_fields": frozenset({"title", "department", "location", "status", "headcount", "description"}),
    },
}


def get_role_summary(role: str) -> dict[str, Any]:
    """Return serializable capability summary for UI display."""
    caps = ROLE_CAPABILITIES.get(role, ROLE_CAPABILITIES["viewer"])
    return {
        "role": role,
        "label": caps["label"],
        "can_mutate_ui": caps["can_mutate_ui"],
        "can_import_csv": caps["can_import_csv"],
        "can_manage_policies": caps["can_manage_policies"],
        "can_delete": caps["can_delete"],
        "candidate_fields": sorted(caps["candidate_fields"]),
        "allowed_stages": sorted(caps["allowed_stages"]),
        "job_fields": sorted(caps["job_fields"]),
    }


def check_mutation(
    role: str,
    target_type: str,
    action_type: str,
    updates: dict[str, Any] | None = None,
) -> PermissionCheck:
    """Validate whether a role may perform the requested action and field updates."""
    caps = ROLE_CAPABILITIES.get(role)
    if not caps:
        return PermissionCheck(False, f"Unknown role '{role}'.")

    if role == "viewer":
        return PermissionCheck(
            False,
            "Audit Viewer role is read-only and cannot create, modify, or approve changes.",
        )

    updates = updates or {}

    if action_type == "delete":
        if not caps["can_delete"]:
            return PermissionCheck(
                False,
                f"Role '{caps['label']}' is not permitted to delete {target_type} records.",
            )
        return PermissionCheck(True)

    if action_type == "create" and target_type == "job" and not caps["job_fields"]:
        return PermissionCheck(
            False,
            f"Role '{caps['label']}' cannot create or modify job postings.",
        )

    if action_type == "create" and target_type == "candidate" and role != "recruiter":
        return PermissionCheck(
            False,
            f"Role '{caps['label']}' cannot create new candidate records.",
        )

    for field in updates:
        if field in PROTECTED_FIELDS:
            return PermissionCheck(
                False,
                f"Field '{field}' is protected and cannot be modified by users or the chatbot.",
            )

    if target_type == "candidate":
        allowed_fields = caps["candidate_fields"]
        disallowed = [f for f in updates if f not in allowed_fields]
        if disallowed:
            return PermissionCheck(
                False,
                f"Role '{caps['label']}' cannot modify candidate field(s): {', '.join(disallowed)}.",
            )
        if "current_stage" in updates:
            stage = updates["current_stage"]
            if stage not in HIRING_STAGES:
                return PermissionCheck(False, f"Invalid hiring stage '{stage}'.")
            if stage not in caps["allowed_stages"]:
                return PermissionCheck(
                    False,
                    f"Role '{caps['label']}' cannot move candidates to '{stage}' (allowed: {', '.join(sorted(caps['allowed_stages']))}).",
                )
        return PermissionCheck(True)

    if target_type == "job":
        allowed_fields = caps["job_fields"]
        if not allowed_fields:
            return PermissionCheck(
                False,
                f"Role '{caps['label']}' cannot modify job postings.",
            )
        disallowed = [f for f in updates if f not in allowed_fields]
        if disallowed:
            return PermissionCheck(
                False,
                f"Role '{caps['label']}' cannot modify job field(s): {', '.join(disallowed)}.",
            )
        if "status" in updates and updates["status"] not in JOB_STATUSES:
            return PermissionCheck(False, f"Invalid job status '{updates['status']}'.")
        return PermissionCheck(True)

    return PermissionCheck(False, f"Unsupported target type '{target_type}'.")
