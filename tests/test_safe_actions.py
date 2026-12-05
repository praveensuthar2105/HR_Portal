"""Tests for pre-seeded HR login, RBAC permissions, and two-phase Safe Actions."""

from __future__ import annotations

from tests.conftest import auth_headers


def test_preseeded_login_and_auth_guards(client):
    # Unauthenticated access is rejected
    assert client.get("/api/candidates").status_code == 401

    # Invalid password is rejected
    bad = client.post("/api/auth/login", json={"username": "hr@portal.local", "password": "wrong"})
    assert bad.status_code == 401

    # Short alias 'hr' works without registration
    good = client.post("/api/auth/login", json={"username": "hr", "password": "hr1234"})
    assert good.status_code == 200
    assert good.json()["user"]["role"] == "recruiter"


def test_safe_action_requires_explicit_approval_before_db_write(client):
    hr_headers = auth_headers(client, "hr@portal.local", "hr1234")

    cand = client.post(
        "/api/candidates",
        headers=hr_headers,
        json={"full_name": "Priya Sharma", "email": "priya@example.com", "current_stage": "screening"},
    ).json()

    # Propose move via chatbot -> MUST NOT mutate DB yet
    chat_resp = client.post(
        "/api/chat",
        headers=hr_headers,
        json={"message": "Move Priya Sharma to interview"},
    ).json()
    assert chat_resp["proposed_action"] is not None
    action_id = chat_resp["proposed_action"]["id"]
    assert chat_resp["proposed_action"]["before_state"] == {"current_stage": "screening"}
    assert chat_resp["proposed_action"]["after_state"] == {"current_stage": "interview"}

    still_screening = client.get(f"/api/candidates/{cand['id']}", headers=hr_headers).json()["candidate"]
    assert still_screening["current_stage"] == "screening"

    # Explicit Approve applies the change and writes audit log
    approve_resp = client.post(f"/api/actions/{action_id}/approve", headers=hr_headers)
    assert approve_resp.status_code == 200
    assert approve_resp.json()["status"] == "approved"

    now_interview = client.get(f"/api/candidates/{cand['id']}", headers=hr_headers).json()["candidate"]
    assert now_interview["current_stage"] == "interview"

    logs = client.get("/api/audit-logs", headers=hr_headers).json()
    assert any(l["via"] == "chatbot_approved" and l["entity_id"] == cand["id"] for l in logs)


def test_safe_action_reject_leaves_database_unchanged(client):
    hr_headers = auth_headers(client, "hr@portal.local", "hr1234")
    cand = client.post(
        "/api/candidates",
        headers=hr_headers,
        json={"full_name": "Aarav Patel", "email": "aarav@example.com", "current_stage": "applied"},
    ).json()

    chat_resp = client.post("/api/chat", headers=hr_headers, json={"message": "Move Aarav Patel to offer"}).json()
    action_id = chat_resp["proposed_action"]["id"]

    rej_resp = client.post(f"/api/actions/{action_id}/reject", headers=hr_headers)
    assert rej_resp.status_code == 200
    assert rej_resp.json()["status"] == "rejected"

    after = client.get(f"/api/candidates/{cand['id']}", headers=hr_headers).json()["candidate"]
    assert after["current_stage"] == "applied"


def test_role_boundaries_for_viewer_hiring_manager_and_protected_fields(client):
    hr_headers = auth_headers(client, "hr@portal.local", "hr1234")
    hm_headers = auth_headers(client, "manager@portal.local", "manager123")
    viewer_headers = auth_headers(client, "viewer@portal.local", "viewer123")

    cand = client.post(
        "/api/candidates",
        headers=hr_headers,
        json={"full_name": "Sara Khan", "email": "sara@example.com", "current_stage": "screening"},
    ).json()

    # Viewer cannot propose or mutate
    v_chat = client.post("/api/chat", headers=viewer_headers, json={"message": "Move Sara Khan to interview"}).json()
    assert v_chat["permission_denied"] is True
    assert v_chat["proposed_action"] is None

    # Hiring manager CAN propose move to interview, CANNOT move to offer
    hm_ok = client.post("/api/chat", headers=hm_headers, json={"message": "Move Sara Khan to interview"}).json()
    assert hm_ok["proposed_action"] is not None

    hm_blocked = client.post("/api/chat", headers=hm_headers, json={"message": "Move Sara Khan to offer"}).json()
    assert hm_blocked["permission_denied"] is True
    assert hm_blocked["proposed_action"] is None

    # Protected fields blocked even for HR recruiter
    prot = client.post("/api/chat", headers=hr_headers, json={"message": "Change Sara Khan id to 99"}).json()
    assert prot["permission_denied"] is True

    # Viewer cannot approve an existing pending action proposed by Hiring Manager
    action_id = hm_ok["proposed_action"]["id"]
    forbidden = client.post(f"/api/actions/{action_id}/approve", headers=viewer_headers)
    assert forbidden.status_code == 403


def test_hr_can_fix_candidate_email_via_safe_action_while_manager_is_blocked(client):
    hr_headers = auth_headers(client, "hr@portal.local", "hr1234")
    hm_headers = auth_headers(client, "manager@portal.local", "manager123")

    cand = client.post(
        "/api/candidates",
        headers=hr_headers,
        json={"full_name": "Kabir Singh", "email": "kabir.bad-email", "current_stage": "applied"},
    ).json()

    # Hiring manager cannot edit candidate email
    hm_denied = client.post(
        "/api/chat",
        headers=hm_headers,
        json={"message": "Fix Kabir Singh email to kabir.singh@gmail.com"},
    ).json()
    assert hm_denied["permission_denied"] is True

    # HR can propose and approve the email fix
    hr_prop = client.post(
        "/api/chat",
        headers=hr_headers,
        json={"message": "Fix Kabir Singh email to kabir.singh@gmail.com"},
    ).json()
    assert hr_prop["proposed_action"]["after_state"] == {"email": "kabir.singh@gmail.com"}

    client.post(f"/api/actions/{hr_prop['proposed_action']['id']}/approve", headers=hr_headers)
    updated = client.get(f"/api/candidates/{cand['id']}", headers=hr_headers).json()["candidate"]
    assert updated["email"] == "kabir.singh@gmail.com"
