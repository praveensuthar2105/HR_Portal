# HR Portal — Small, Grounded Recruiting Workbench

A focused **FastAPI + SQLite + Vanilla HTML/CSS/JS** recruiting workbench built to replace messy recruiter spreadsheets with clean pipeline tracking, a Word/PDF/Markdown RAG copilot, and role-scoped Safe Actions requiring explicit human approval.

---

## Key Capabilities

1. **01 — Jobs & Candidates CRUD + Purposeful CSV Cleaner**
   - Full CRUD for **Jobs** and **Candidates**, with both **Table** and **6-stage Kanban** views (`applied` → `screening` → `interview` → `offer` → `hired` / `rejected`) and an **HR Check & Review Drawer** showing per-candidate audit history.
   - **Messy CSV Cleaner** ([csv_cleaner.py](app/csv_cleaner.py)): Starts with an **empty** jobs/candidates database so HR can upload any spreadsheet or load `sample_data/messy_candidates.csv`. Normalizes aliased headers, whitespace/casing, phone numbers, messy stage labels (`"phone screen"` → `screening`, `"Tech Round"` → `interview`), and availability strings (`"immediate"` → `0`, `"2 weeks"` → `14`, `"1 month"` → `30` days), flags malformed emails and duplicates, and renders an inspectable **Before → After** diff report before committing.

2. **02 — Vector RAG AI Chatbot (Word Policy + Live SQLite)**
   - On startup, automatically extracts and chunks **`sample_data/hiring_policy.docx`** (Microsoft Word policy doc) into SQLite (`policy_chunks`) and embeds chunks using your configured provider (`gemini`, `openai`, or `ollama`), while letting HR upload additional `.docx`, `.pdf`, `.md`, or `.txt` policies in the UI.
   - Without a valid API key in `.env`, the chatbot clearly prompts you to add `LLM_PROVIDER` and `LLM_API_KEY` in `.env` (no local heuristic answers).
   - With an active API key, combines **dense vector cosine similarity** over policy chunks with **live SQLite queries** to answer questions like *"Who can join soon?"* with exact clickable citations (`[Candidate #id: Name]`, `[Policy: hiring_policy.docx §2]`), and admits *"I don't know"* when information is missing.

3. **03 — Pre-Seeded HR Auth + Safe Actions**
   - **No registration needed**: Pre-seeded accounts with ID and password let HR sign in immediately and test role boundaries:
     - **HR Recruiter (Default)**: `hr@portal.local` (or `hr`) / `hr1234`
     - **Hiring Manager**: `manager@portal.local` / `manager123`
     - **Audit Viewer (Read-Only)**: `viewer@portal.local` / `viewer123`
   - **Two-Phase Safe Actions**: Asking the chatbot to make a change (e.g., *"Move Aarav Patel to interview"*) validates role permissions and protected fields first, then creates a `pending_actions` card showing the exact **Before → After** diff. **Zero database writes occur until an authorized user clicks Approve & Apply**, and every approved change is recorded in `audit_logs`.

---

## Project Structure

| File | Responsibility |
| :--- | :--- |
| `app/main.py` | FastAPI endpoints, startup seeding, static UI serving |
| `app/database.py` | SQLite schema, password hashing, pre-seeded role accounts |
| `app/auth.py` | Bearer token login/logout and session verification |
| `app/permissions.py` | Role allowlists (`recruiter`, `hiring_manager`, `viewer`) & protected fields |
| `app/actions.py` | Two-phase `pending_actions` propose/approve/reject + `audit_logs` |
| `app/csv_cleaner.py` | Messy CSV header aliasing, field normalization, duplicate detection, diff builder |
| `app/rag.py` | `.docx`/`.pdf`/`.md`/`.txt` extraction, section chunking, external embeddings & cosine search |
| `app/chatbot.py` | Safe-action routing, live DB + RAG context builder, LLM calls & citation extraction |
| `static/` | Single-page HR workbench (`index.html`, `styles.css`, `app.js`) |
| `sample_data/` | `messy_candidates.csv` (12 dirty rows) & `hiring_policy.docx` (Word policy doc) |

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

### 3. Configure LLM & Embedding API Key (`.env`)
Copy `.env.example` to `.env` and add your provider credentials:

```bash
cp .env.example .env
```

- **Gemini**:
  ```env
  DATABASE_PATH=hr_portal.db
  LLM_PROVIDER=gemini
  LLM_API_KEY=your-gemini-api-key
  LLM_MODEL=gemini-2.5-flash
  EMBEDDING_MODEL=gemini-embedding-001
  ```
- **OpenAI**:
  ```env
  DATABASE_PATH=hr_portal.db
  LLM_PROVIDER=openai
  LLM_API_KEY=sk-your-openai-key
  LLM_MODEL=gpt-4o-mini
  EMBEDDING_MODEL=text-embedding-3-small
  ```
- **Local Ollama**:
  ```env
  DATABASE_PATH=hr_portal.db
  LLM_PROVIDER=ollama
  LLM_BASE_URL=http://localhost:11434
  LLM_MODEL=llama3.2
  EMBEDDING_MODEL=nomic-embed-text
  ```

*(Without an API key, CRUD, Messy CSV Cleaning, Policy inspection, and Safe Action cards still run; the AI Copilot will prompt you to add a key in `.env`.)*

### 4. Run the Application
```bash
uvicorn app.main:app --reload
```
Open **[http://127.0.0.1:8000](http://127.0.0.1:8000)** in your browser.

---

## 3-Minute Reviewer Demo

1. **Sign In**: Click **Sign In** with the pre-filled default HR account (`hr@portal.local` / `hr1234`).
2. **Clean a Messy Spreadsheet**: Open **Messy CSV Cleaner** → click **Load Sample Messy CSV** (or upload your own `.csv`) → inspect the **Before → After** diffs & duplicate flags → click **Confirm & Import Clean Rows**.
3. **Check Candidates & Word Policy RAG**:
   - Inspect candidates in **Table** or **Kanban** view and open any row's **HR Check** drawer.
   - Open **Policy RAG & Audit** to inspect the pre-seeded `hiring_policy.docx` chunks (or upload another `.docx`/`.pdf`/`.md`/`.txt`).
4. **Test the Grounded AI Copilot** *(requires valid `.env` key)*:
   - Ask: *"Who can join soon?"* → cites matching live candidates and `hiring_policy.docx`.
   - Ask: *"What is the CEO's salary?"* → explicitly admits it does not know.
   - Ask: *"Move Aarav Patel to interview"* → review the Safe Action diff card → click **Approve & Apply** → verify stage change & audit log.
5. **Verify RBAC Boundaries**: Sign out and log in as `viewer@portal.local` / `viewer123` (or `manager@portal.local` / `manager123`) to confirm Viewer is read-only and Hiring Manager cannot approve `offer`/`hired` or edit jobs.

---

## Running Automated Tests

```bash
pytest -v
```
