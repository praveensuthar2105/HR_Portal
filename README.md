# HR Portal — Small, Grounded Recruiting Workbench

A focused **FastAPI + SQLite + Vanilla HTML/CSS/JS** recruiting workbench built to replace messy recruiter spreadsheets with clean pipeline tracking, a Hybrid RAG policy/data copilot, and role-scoped Safe Actions requiring explicit approval.

---

## Key Capabilities

1. **01 — Jobs & Candidates CRUD + Purposeful CSV Cleaner**
   - Full CRUD for **Jobs** and **Candidates**, with both **Table** and **6-stage Kanban** views (`applied` → `screening` → `interview` → `offer` → `hired` / `rejected`) and an **HR Check & Review Drawer** with per-candidate audit history.
   - **Messy CSV Cleaner** (`app/csv_cleaner.py`): Starts with an **empty** jobs/candidates database so HR can upload any spreadsheet or load `sample_data/messy_candidates.csv`. Normalizes aliased headers, whitespace/casing, phone numbers, messy stage labels (`"phone screen"` → `screening`, `"Tech Round"` → `interview`), and availability strings (`"immediate"` → `0`, `"2 weeks"` → `14`, `"1 month"` → `30` days), flags malformed emails and duplicates, and renders an inspectable **Before → After** diff report before committing.

2. **02 — Hybrid RAG AI Chatbot (Pre-Seeded Word Policy + Live SQLite)**
   - On startup, automatically extracts, chunks, and stores embeddings for **`sample_data/hiring_policy.docx`** (Microsoft Word policy doc) in SQLite (`policy_chunks`), while letting HR upload additional `.docx`, `.pdf`, `.md`, or `.txt` policies from the UI.
   - Combines **Hybrid RAG** (Vector Cosine + BM25 Reciprocal Rank Fusion) with **live SQLite queries** to answer questions like *"Who can join soon?"* with exact clickable citations (`[Candidate #id: Name]`, `[Policy: hiring_policy.docx §1]`).
   - **Honest Uncertainty**: Admits *"I don't know"* with zero fabricated citations when a question falls outside live data and uploaded policy documents.
   - Works out-of-the-box in **`local-rag`** mode (zero API keys required), or optionally with **OpenAI / Gemini / Ollama** via `.env`.

3. **03 — Pre-Seeded HR Auth + Safe Actions**
   - **No registration needed**: Pre-seeded accounts with ID and password let HR sign in immediately and test role boundaries:
     - **HR Recruiter (Default)**: `hr@portal.local` (or `hr`) / `hr1234`
     - **Hiring Manager**: `manager@portal.local` / `manager123`
     - **Audit Viewer (Read-Only)**: `viewer@portal.local` / `viewer123`
   - **Two-Phase Safe Actions**: Asking the chatbot to make a change (e.g., *"Move Aarav Patel to interview"*) validates role permissions and protected fields first, then creates a `pending_actions` card showing the exact **Before → After** diff. **Zero database writes occur until an authorized user clicks Approve & Apply**, and every approved change is recorded in `audit_logs`.

---

## Quick Start & Run Steps

### Prerequisites
- Python **3.11+** (tested on Python 3.13)

### 1. Clone & Set Up Virtual Environment
```bash
git clone <your-repo-url>
cd HR_Portal
python -m venv .venv
```

Activate the virtual environment:
- **Windows (PowerShell)**:
  ```powershell
  .\.venv\Scripts\Activate.ps1
  ```
- **macOS / Linux**:
  ```bash
  source .venv/bin/activate
  ```

### 2. Install Dependencies
```bash
pip install -r requirements.txt
```

### 3. (Optional) Configure External LLM / Embeddings
By default, the app runs in zero-key `local-rag` mode. To use OpenAI, Gemini, or local Ollama instead:
```bash
cp .env.example .env
# Edit .env with LLM_PROVIDER=openai|gemini|ollama and LLM_API_KEY=...
```

### 4. Run the Application
```bash
uvicorn app.main:app --reload
```
Open **[http://127.0.0.1:8000](http://127.0.0.1:8000)** in your browser.

---

## 3-Minute Reviewer Demo

1. **Sign In**: Click **Sign In** with the pre-filled default HR account (`hr@portal.local` / `hr1234`).
2. **Clean a Messy Spreadsheet**: Open **Messy CSV Cleaner** → click **Load Sample Messy CSV** (or upload your own `.csv`) → inspect the **Before → After** diffs & duplicate flags → click **Confirm & Import Clean Rows**.
3. **Check Candidates & Pre-Seeded Word Policy RAG**:
   - Inspect candidates in **Table** or **Kanban** view and open any row's **HR Check** drawer.
   - Open **Policy RAG & Audit** to inspect the pre-seeded `hiring_policy.docx` chunks (or upload another `.docx`/`.pdf`/`.md`/`.txt`).
4. **Test the Grounded AI Copilot**:
   - Ask: *"Who can join soon?"* → cites matching live candidates and `hiring_policy.docx`.
   - Ask: *"What is the CEO's salary?"* → explicitly admits it does not know.
   - Ask: *"Move Aarav Patel to interview"* → review the Safe Action diff card → click **Approve & Apply** → verify stage change & audit log.
5. **Verify RBAC Boundaries**: Sign out and log in as `viewer@portal.local` / `viewer123` (or `manager@portal.local` / `manager123`) to confirm Viewer is read-only and Hiring Manager cannot approve `offer`/`hired` or edit jobs.

---

## Running Automated Tests

```bash
pytest -v
```
