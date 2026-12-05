"""Tests for pre-seeded Word policy RAG embeddings, document upload, grounded answers & 'I don't know'."""

from __future__ import annotations

import io
from docx import Document

from tests.conftest import auth_headers


def test_preseeded_word_policy_embeddings_exist_on_startup(client):
    headers = auth_headers(client, "hr@portal.local", "hr1234")
    policies = client.get("/api/policies", headers=headers).json()
    assert len(policies) == 1
    assert policies[0]["filename"] == "hiring_policy.docx"
    assert policies[0]["content_type"] == "docx"
    assert policies[0]["chunk_count"] >= 4

    chunks = client.get(f"/api/policies/{policies[0]['id']}/chunks", headers=headers).json()
    assert len(chunks) == policies[0]["chunk_count"]
    assert any("join soon" in c["content"].lower() for c in chunks)


def test_chatbot_answers_who_can_join_soon_from_live_data_and_word_policy(client):
    headers = auth_headers(client, "hr@portal.local", "hr1234")

    # Add two candidates directly: one immediate (0d), one slow (60d)
    client.post(
        "/api/candidates",
        headers=headers,
        json={
            "full_name": "Aarav Patel",
            "email": "aarav@example.com",
            "current_stage": "screening",
            "notice_period_days": 0,
            "skills": "Python, FastAPI",
        },
    )
    client.post(
        "/api/candidates",
        headers=headers,
        json={
            "full_name": "Rohan Verma",
            "email": "rohan@example.com",
            "current_stage": "applied",
            "notice_period_days": 60,
            "skills": "Java",
        },
    )

    resp = client.post("/api/chat", headers=headers, json={"message": "Who can join soon?"})
    assert resp.status_code == 200
    data = resp.json()
    assert "Aarav Patel" in data["answer"]
    assert "Rohan Verma" not in data["answer"]
    assert data["mode"] == "local-rag"

    # Explicit day threshold query: "write all candidate who can join in 5 days"
    client.post(
        "/api/candidates",
        headers=headers,
        json={
            "full_name": "Priya Sharma",
            "email": "priya@example.com",
            "current_stage": "interview",
            "notice_period_days": 14,
        },
    )
    five_day = client.post("/api/chat", headers=headers, json={"message": "write all candidate who can join in 5 days"}).json()
    assert "Aarav Patel" in five_day["answer"]
    assert "Priya Sharma" not in five_day["answer"]
    assert "within 5 days" in five_day["answer"].replace("**", "")

    citation_labels = [c["label"] for c in data["citations"]]
    assert any("Candidate #1: Aarav Patel" in lbl for lbl in citation_labels)
    assert any("hiring_policy.docx" in lbl for lbl in citation_labels)


def test_chatbot_admits_when_it_does_not_know(client):
    headers = auth_headers(client, "hr@portal.local", "hr1234")
    resp = client.post("/api/chat", headers=headers, json={"message": "What is the CEO's salary and Wi-Fi password?"})
    assert resp.status_code == 200
    data = resp.json()
    assert "don't know" in data["answer"].lower() or "do not know" in data["answer"].lower()
    assert data["citations"] == []


def test_upload_custom_word_docx_policy_in_ui_and_query_rag(client):
    headers = auth_headers(client, "hr@portal.local", "hr1234")

    doc = Document()
    doc.add_heading("Relocation Stipend Addendum", level=1)
    doc.add_paragraph("Approved engineering hires relocating more than 100 km receive a $3,500 relocation stipend.")
    buf = io.BytesIO()
    doc.save(buf)
    buf.seek(0)

    up_resp = client.post(
        "/api/policies/upload",
        headers=headers,
        files={"file": ("relocation_policy.docx", buf.getvalue(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
    )
    assert up_resp.status_code == 201

    chat_resp = client.post("/api/chat", headers=headers, json={"message": "What is the relocation stipend?"})
    assert chat_resp.status_code == 200
    data = chat_resp.json()
    assert "$3,500" in data["answer"]
    assert any("relocation_policy.docx" in c["label"] for c in data["citations"])


def test_policy_questions_route_to_rag_chunks_not_candidate_summary(client):
    headers = auth_headers(client, "hr@portal.local", "hr1234")

    fast_track = client.post("/api/chat", headers=headers, json={"message": "What is our fast-track joining policy?"}).json()
    assert "48 hours" in fast_track["answer"] or "Fast-Track" in fast_track["answer"]
    assert "Employee referrals" not in fast_track["answer"]
    assert any("hiring_policy.docx" in c["label"] for c in fast_track["citations"])

    referral = client.post("/api/chat", headers=headers, json={"message": "What is the referral policy?"}).json()
    assert "2 business days" in referral["answer"] or "referrals" in referral["answer"].lower()
    assert any("hiring_policy.docx" in c["label"] for c in referral["citations"])
