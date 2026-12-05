"""Tests for Word policy RAG embeddings, API-key fallback, grounded LLM answers & 'I don't know'."""

from __future__ import annotations

import io
from docx import Document

from app import chatbot, rag
from tests.conftest import auth_headers


def test_preseeded_word_policy_chunks_exist_on_startup(client):
    headers = auth_headers(client, "hr@portal.local", "hr1234")
    policies = client.get("/api/policies", headers=headers).json()
    assert len(policies) == 1
    assert policies[0]["filename"] == "hiring_policy.docx"
    assert policies[0]["content_type"] == "docx"
    assert policies[0]["chunk_count"] >= 4

    chunks = client.get(f"/api/policies/{policies[0]['id']}/chunks", headers=headers).json()
    assert len(chunks) == policies[0]["chunk_count"]
    assert any("join soon" in c["content"].lower() for c in chunks)


def test_chatbot_without_api_key_prompts_to_add_api_key(client):
    headers = auth_headers(client, "hr@portal.local", "hr1234")
    resp = client.post("/api/chat", headers=headers, json={"message": "Who can join soon?"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["mode"] == "api-key-required"
    assert "api key" in data["answer"].lower()
    assert ".env" in data["answer"]
    assert data["citations"] == []


def test_chatbot_llm_error_prompts_to_update_api_key(client, monkeypatch):
    headers = auth_headers(client, "hr@portal.local", "hr1234")
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setattr(rag, "_embed_external", lambda texts, _s: [[1.0, 0.0] for _ in texts])
    monkeypatch.setattr(chatbot, "_call_external_llm", lambda *_a, **_kw: (None, "gemini HTTP 429"))

    resp = client.post("/api/chat", headers=headers, json={"message": "Who can join soon?"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["mode"] == "llm-error"
    assert "429" in data["answer"]
    assert "api_key" in data["answer"].lower() or "api key" in data["answer"].lower()


def test_rag_with_configured_llm_returns_grounded_citations_and_admits_unknown(client, monkeypatch):
    headers = auth_headers(client, "hr@portal.local", "hr1234")
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("LLM_API_KEY", "sk-test")

    # Mock dense embeddings so upload & query use deterministic vectors
    def fake_embed(texts, _settings):
        vecs = []
        for t in texts:
            low = t.lower()
            if "relocation" in low or "stipend" in low:
                vecs.append([0.0, 1.0])
            else:
                vecs.append([1.0, 0.0])
        return vecs

    monkeypatch.setattr(rag, "_embed_external", fake_embed)

    # Re-embed preseeded doc and upload a custom Word .docx policy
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
    assert up_resp.json()["embedding_backend"] == "openai-embeddings"

    client.post(
        "/api/candidates",
        headers=headers,
        json={
            "full_name": "Aarav Patel",
            "email": "aarav@example.com",
            "current_stage": "screening",
            "notice_period_days": 0,
        },
    )

    def fake_llm(_settings, query, _cands, _jobs, chunks):
        if "ceo" in query.lower():
            return "I do not know based on the current recruiting database and uploaded policy documents.", None
        if "relocation" in query.lower():
            return f"Approved hires receive a $3,500 stipend per {chunks[0]['filename']} {chunks[0]['section_ref']}.", None
        return "Aarav Patel [Candidate #1] can join immediately (0 days).", None

    monkeypatch.setattr(chatbot, "_call_external_llm", fake_llm)

    # 1. Grounded candidate query
    c_resp = client.post("/api/chat", headers=headers, json={"message": "Who can join soon?"}).json()
    assert c_resp["mode"] == "rag+openai"
    assert any("Aarav Patel" in c["label"] for c in c_resp["citations"])

    # 2. Grounded Word .docx RAG query
    r_resp = client.post("/api/chat", headers=headers, json={"message": "What is the relocation stipend?"}).json()
    assert "$3,500" in r_resp["answer"]
    assert any("relocation_policy.docx" in c["label"] for c in r_resp["citations"])

    # 3. Unknown question returns zero citations
    u_resp = client.post("/api/chat", headers=headers, json={"message": "What is the CEO salary?"}).json()
    assert "do not know" in u_resp["answer"].lower()
    assert u_resp["citations"] == []
