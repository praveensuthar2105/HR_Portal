"""Tests for Jobs & Candidates CRUD, initial empty DB, and Messy CSV cleaning."""

from __future__ import annotations

from tests.conftest import auth_headers


def test_initial_state_has_no_preseeded_jobs_or_candidates(client):
    headers = auth_headers(client, "hr@portal.local", "hr1234")
    jobs = client.get("/api/jobs", headers=headers).json()
    cands = client.get("/api/candidates", headers=headers).json()
    assert jobs == []
    assert cands == []


def test_jobs_and_candidates_crud_and_stage_progression(client):
    headers = auth_headers(client, "hr@portal.local", "hr1234")

    # Create job
    job_resp = client.post(
        "/api/jobs",
        headers=headers,
        json={"title": "Backend Engineer", "department": "Platform", "location": "Remote", "headcount": 2},
    )
    assert job_resp.status_code == 201
    job = job_resp.json()
    assert job["title"] == "Backend Engineer"

    # Create candidate linked to job
    cand_resp = client.post(
        "/api/candidates",
        headers=headers,
        json={
            "job_id": job["id"],
            "full_name": "Neha Kapoor",
            "email": "neha@example.com",
            "current_stage": "applied",
            "notice_period_days": 15,
            "skills": "Python, FastAPI, SQLite",
        },
    )
    assert cand_resp.status_code == 201
    cand = cand_resp.json()
    assert cand["current_stage"] == "applied"

    # Move candidate through stages and verify audit history in HR Check detail endpoint
    patch_resp = client.patch(
        f"/api/candidates/{cand['id']}",
        headers=headers,
        json={"current_stage": "interview", "notes": "Strong system design"},
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["current_stage"] == "interview"

    detail = client.get(f"/api/candidates/{cand['id']}", headers=headers).json()
    assert detail["candidate"]["notes"] == "Strong system design"
    assert len(detail["audit_history"]) >= 2


def test_messy_csv_preview_and_commit_cleans_on_purpose(client):
    headers = auth_headers(client, "hr@portal.local", "hr1234")

    # Preview bundled messy sample CSV
    preview_resp = client.post("/api/csv/load-sample", headers=headers)
    assert preview_resp.status_code == 200
    report = preview_resp.json()

    assert report["summary"]["total_rows"] == 12
    assert report["summary"]["duplicates"] >= 1
    assert report["summary"]["invalid"] >= 1
    assert report["summary"]["fields_cleaned"] > 10

    rows_by_row_num = {r["row_number"]: r for r in report["rows"]}

    # Row 1: "  AARAV   patel " -> "Aarav Patel", "phone screen" -> "screening", "immediate" -> 0
    r1 = rows_by_row_num[1]
    assert r1["status"] == "ready"
    assert r1["cleaned"]["full_name"] == "Aarav Patel"
    assert r1["cleaned"]["email"] == "aarav.patel@gmail.com"
    assert r1["cleaned"]["current_stage"] == "screening"
    assert r1["cleaned"]["notice_period_days"] == 0
    assert len(r1["diffs"]) >= 4

    # Row 2: "2 weeks" -> 14, "Tech Round" -> "interview"
    r2 = rows_by_row_num[2]
    assert r2["cleaned"]["full_name"] == "Priya Sharma"
    assert r2["cleaned"]["notice_period_days"] == 14
    assert r2["cleaned"]["current_stage"] == "interview"

    # Row 5: duplicate email of Aarav Patel
    assert rows_by_row_num[5]["status"] == "duplicate"

    # Row 6: "60 days" must parse as 60, NOT 0 ("0 day" substring bug regression check)
    assert rows_by_row_num[6]["cleaned"]["notice_period_days"] == 60

    # Row 12: missing candidate name -> HR can fill it in before commit
    assert rows_by_row_num[12]["status"] == "invalid"
    rows_by_row_num[12]["cleaned"]["full_name"] = "Maya Lin"
    rows_by_row_num[12]["include"] = True

    # HR can also fix Kabir's malformed email in preview before commit
    rows_by_row_num[8]["cleaned"]["email"] = "kabir.preimport@gmail.com"

    # Commit ready rows (including edited Row 12) and auto-create missing jobs
    ready_rows = [r for r in report["rows"] if r["include"]]
    commit_resp = client.post(
        "/api/csv/commit",
        headers=headers,
        json={"rows": ready_rows, "create_missing_jobs": True},
    )
    assert commit_resp.status_code == 200
    commit_data = commit_resp.json()
    assert commit_data["imported"] == len(ready_rows)
    assert len(commit_data["created_jobs"]) >= 2

    cands = client.get("/api/candidates", headers=headers).json()
    assert len(cands) == len(ready_rows)
    assert any(c["full_name"] == "Maya Lin" for c in cands)
    kabir_pre = next(c for c in cands if c["full_name"] == "Kabir Singh")
    assert kabir_pre["email"] == "kabir.preimport@gmail.com"

    # HR can also fix candidate info after CSV upload via Check / Edit drawer
    fix_resp = client.patch(
        f"/api/candidates/{kabir_pre['id']}",
        headers=headers,
        json={
            "email": "kabir.singh@gmail.com",
            "phone": "+918800112233",
            "notice_period_days": 20,
            "available_from": "2026-12-25",
        },
    )
    assert fix_resp.status_code == 200
    fixed = fix_resp.json()
    assert fixed["email"] == "kabir.singh@gmail.com"
    assert fixed["notice_period_days"] == 20
    assert fixed["available_from"] == "2026-12-25"
