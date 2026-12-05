"""Pydantic schemas and domain constants for HR Portal."""

from __future__ import annotations

from typing import Any, Literal, Optional
from pydantic import BaseModel, Field

HIRING_STAGES = ("applied", "screening", "interview", "offer", "hired", "rejected")
JOB_STATUSES = ("open", "paused", "closed")
ROLES = ("recruiter", "hiring_manager", "viewer")

HiringStage = Literal["applied", "screening", "interview", "offer", "hired", "rejected"]
JobStatus = Literal["open", "paused", "closed"]
UserRole = Literal["recruiter", "hiring_manager", "viewer"]


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, description="User login ID (e.g., hr@portal.local or hr)")
    password: str = Field(..., min_length=1)


class UserInfo(BaseModel):
    id: int
    username: str
    display_name: str
    role: UserRole


class LoginResponse(BaseModel):
    token: str
    user: UserInfo


class JobCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=160)
    department: str = Field(default="Engineering", max_length=120)
    location: str = Field(default="Remote", max_length=120)
    status: JobStatus = "open"
    headcount: int = Field(default=1, ge=1, le=500)
    description: str = ""


class JobUpdate(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=160)
    department: Optional[str] = Field(default=None, max_length=120)
    location: Optional[str] = Field(default=None, max_length=120)
    status: Optional[JobStatus] = None
    headcount: Optional[int] = Field(default=None, ge=1, le=500)
    description: Optional[str] = None


class CandidateCreate(BaseModel):
    job_id: Optional[int] = None
    full_name: str = Field(..., min_length=1, max_length=160)
    email: Optional[str] = Field(default=None, max_length=200)
    phone: Optional[str] = Field(default=None, max_length=60)
    location: Optional[str] = Field(default=None, max_length=120)
    current_stage: HiringStage = "applied"
    notice_period_days: Optional[int] = Field(default=None, ge=0, le=365)
    available_from: Optional[str] = Field(default=None, max_length=40)
    skills: str = ""
    years_experience: Optional[float] = Field(default=None, ge=0, le=60)
    source: str = Field(default="Manual Entry", max_length=80)
    notes: str = ""


class CandidateUpdate(BaseModel):
    job_id: Optional[int] = None
    full_name: Optional[str] = Field(default=None, min_length=1, max_length=160)
    email: Optional[str] = Field(default=None, max_length=200)
    phone: Optional[str] = Field(default=None, max_length=60)
    location: Optional[str] = Field(default=None, max_length=120)
    current_stage: Optional[HiringStage] = None
    notice_period_days: Optional[int] = Field(default=None, ge=0, le=365)
    available_from: Optional[str] = Field(default=None, max_length=40)
    skills: Optional[str] = None
    years_experience: Optional[float] = Field(default=None, ge=0, le=60)
    notes: Optional[str] = None


class CsvCommitRequest(BaseModel):
    rows: list[dict[str, Any]]
    create_missing_jobs: bool = True


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=2000)


class Citation(BaseModel):
    kind: Literal["candidate", "job", "policy"]
    id: str
    label: str
    detail: Optional[str] = None
    score: Optional[float] = None


class ChatResponse(BaseModel):
    answer: str
    mode: str
    citations: list[Citation] = []
    retrieved_chunks: list[dict[str, Any]] = []
    proposed_action: Optional[dict[str, Any]] = None
    permission_denied: bool = False
