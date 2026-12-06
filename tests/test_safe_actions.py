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


def test_create_and_delete_safe_actions_and_typo_suggestion(client):
    hr_headers = auth_headers(client, "hr@portal.local", "hr1234")
    hm_headers = auth_headers(client, "manager@portal.local", "manager123")

    # 1. Generic "add new job role" gives helpful guidance instead of "I do not know"
    prompt_hint = client.post("/api/chat", headers=hr_headers, json={"message": "add new job role"}).json()
    assert "include the title" in prompt_hint["answer"].lower()

    # 2. Create job with title via Safe Action approval
    create_prop = client.post(
        "/api/chat",
        headers=hr_headers,
        json={"message": "Create job: Data Engineer in Data Platform, Remote"},
    ).json()
    assert create_prop["proposed_action"]["action_type"] == "create"
    assert client.get("/api/jobs", headers=hr_headers).json() == []

    approve_create = client.post(
        f"/api/actions/{create_prop['proposed_action']['id']}/approve",
        headers=hr_headers,
    )
    assert approve_create.status_code == 200
    jobs = client.get("/api/jobs", headers=hr_headers).json()
    assert len(jobs) == 1
    assert jobs[0]["title"] == "Data Engineer"

    # 3. Hiring manager cannot delete job; HR can propose & approve delete
    hm_del = client.post("/api/chat", headers=hm_headers, json={"message": "Delete Data Engineer role"}).json()
    assert hm_del["permission_denied"] is True

    del_prop = client.post("/api/chat", headers=hr_headers, json={"message": "Delete Data Engineer role"}).json()
    assert del_prop["proposed_action"]["action_type"] == "delete"
    assert del_prop["proposed_action"]["after_state"] == {"deleted": True}

    approve_del = client.post(f"/api/actions/{del_prop['proposed_action']['id']}/approve", headers=hr_headers)
    assert approve_del.status_code == 200
    assert client.get("/api/jobs", headers=hr_headers).json() == []

    # 4. Typo in candidate name ("onkar") suggests "Omkar Kulkarni" instead of targeting candidate #1
    client.post(
        "/api/candidates",
        headers=hr_headers,
        json={"full_name": "Aarav Patel", "email": "aarav@example.com"},
    )
    client.post(
        "/api/candidates",
        headers=hr_headers,
        json={"full_name": "Omkar Kulkarni", "email": "omkar@example.com"},
    )
    typo_resp = client.post("/api/chat", headers=hr_headers, json={"message": "remove candidate name onkar"}).json()
    assert typo_resp["proposed_action"] is None
    assert "Omkar Kulkarni" in typo_resp["answer"]
    assert "already has those values" not in typo_resp["answer"]

    # 5. Natural phrasing "give omkar to offer" proposes Safe Action without executing yet
    give_offer = client.post("/api/chat", headers=hr_headers, json={"message": "give omkar to offer"}).json()
    assert give_offer["proposed_action"]["after_state"] == {"current_stage": "offer"}
