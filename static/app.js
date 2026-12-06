const STAGES = ["applied", "screening", "interview", "offer", "hired", "rejected"];

const state = {
  token: localStorage.getItem("hr_portal_token") || "",
  user: null,
  permissions: null,
  jobs: [],
  candidates: [],
  policies: [],
  actions: [],
  auditLogs: [],
  csvPreview: null,
  viewMode: "table",
};

const $ = (id) => document.getElementById(id);

function escapeHtml(val) {
  return String(val ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

// Escape HTML first to prevent XSS, then render simple bold/italic/code formatting.
function renderMarkdown(text) {
  let html = escapeHtml(text);
  html = html.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
  html = html.replace(/\*([^*]+?)\*/g, "<em>$1</em>");
  html = html.replace(/`([^`]+?)`/g, "<code>$1</code>");
  return html;
}

function showToast(msg, isError = false) {
  const el = $("toast");
  el.textContent = msg;
  el.style.background = isError ? "#dc2626" : "#0f172a";
  el.classList.remove("hidden");
  clearTimeout(showToast._timer);
  showToast._timer = setTimeout(() => el.classList.add("hidden"), 3200);
}

async function api(path, options = {}) {
  const headers = { ...(options.headers || {}) };
  if (state.token) {
    headers.Authorization = `Bearer ${state.token}`;
  }
  if (options.json !== undefined) {
    headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(options.json);
    delete options.json;
  }
  const resp = await fetch(path, { ...options, headers });
  const text = await resp.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = { detail: text };
  }
  if (!resp.ok) {
    if (resp.status === 401 && path !== "/api/auth/login") {
      signOutLocal();
    }
    throw new Error(data?.detail || `Request failed (${resp.status})`);
  }
  return data;
}

function signOutLocal() {
  state.token = "";
  state.user = null;
  state.permissions = null;
  localStorage.removeItem("hr_portal_token");
  $("app-shell").classList.add("hidden");
  $("login-screen").classList.remove("hidden");
}

function applyRoleUi() {
  if (!state.user || !state.permissions) return;
  $("user-display").textContent = state.user.display_name;
  $("user-role-chip").textContent = state.user.role;
  const p = state.permissions;

  const canMutate = p.can_mutate_ui;
  $("add-candidate-btn").disabled = state.user.role !== "recruiter";
  $("add-job-btn").disabled = p.job_fields.length === 0;
  $("csv-preview-btn").disabled = !p.can_import_csv;
  $("csv-sample-btn").disabled = !p.can_import_csv;
  $("policy-upload-btn").disabled = !p.can_manage_policies;
  $("policy-sample-btn").disabled = !p.can_manage_policies;

  if (state.user.role === "recruiter") {
    $("role-banner").textContent = "HR Recruiter: Full access to jobs, candidates, CSV imports, policies, and approval actions.";
  } else if (state.user.role === "hiring_manager") {
    $("role-banner").textContent = "Hiring Manager: Can add notes and move candidates up to 'interview'. Cannot edit jobs, issue offers, import CSVs, or delete records.";
  } else {
    $("role-banner").textContent = "Audit Viewer: Read-only access. Cannot edit records or approve AI actions.";
  }
  if (!canMutate) {
    $("cand-save-btn").disabled = true;
  }
}

async function refreshAll() {
  const [health, jobs, candidates, policies, actions, logs] = await Promise.all([
    api("/api/health"),
    api("/api/jobs"),
    api("/api/candidates"),
    api("/api/policies"),
    api("/api/actions"),
    api("/api/audit-logs"),
  ]);
  state.jobs = jobs;
  state.candidates = candidates;
  state.policies = policies;
  state.actions = actions;
  state.auditLogs = logs;

  $("rag-mode-badge").textContent =
    health.llm_provider === "api-key-required" ? "AI: API key needed" : `AI: ${health.llm_provider}`;
  renderKpis();
  renderJobSelectors();
  renderCandidates();
  renderJobs();
  renderPolicies();
  renderPendingActions();
  renderAuditLogs();
}

function renderKpis() {
  const openJobs = state.jobs.filter((j) => j.status === "open").length;
  const joinSoon = state.candidates.filter(
    (c) => c.notice_period_days !== null && c.notice_period_days <= 30 && c.current_stage !== "rejected"
  ).length;
  const pending = state.actions.filter((a) => a.status === "pending").length;

  $("kpi-jobs").textContent = openJobs;
  $("kpi-candidates").textContent = state.candidates.length;
  $("kpi-soon").textContent = joinSoon;
  $("kpi-pending").textContent = pending;
  $("kpi-pending-pill").classList.toggle("has-pending", pending > 0);
}

function renderJobSelectors() {
  const options = state.jobs
    .map((j) => `<option value="${j.id}">${escapeHtml(j.title)} (${escapeHtml(j.status)})</option>`)
    .join("");
  $("cand-job-filter").innerHTML = `<option value="">All Jobs</option>${options}`;
  $("cand-job").innerHTML = `<option value="">Unassigned</option>${options}`;
}

function isValidEmailFormat(email) {
  return Boolean(email && /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email));
}

function needsHrReview(c) {
  return !c.email || !isValidEmailFormat(c.email) || c.notice_period_days === null || c.notice_period_days === undefined;
}

function getFilteredCandidates() {
  const q = $("cand-search").value.trim().toLowerCase();
  const jobVal = $("cand-job-filter").value;
  const stageVal = $("cand-stage-filter").value;
  const soonOnly = $("cand-soon-filter").checked;
  const reviewOnly = $("cand-review-filter").checked;

  return state.candidates.filter((c) => {
    if (jobVal && String(c.job_id || "") !== jobVal) return false;
    if (stageVal && c.current_stage !== stageVal) return false;
    if (soonOnly && (c.notice_period_days === null || c.notice_period_days > 30 || c.current_stage === "rejected")) return false;
    if (reviewOnly && !needsHrReview(c)) return false;
    if (q) {
      const hay = `${c.full_name} ${c.email || ""} ${c.skills || ""} ${c.job_title || ""}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });
}

function formatNoticeBadge(days) {
  if (days === null || days === undefined) return `<span class="notice-badge">TBD</span>`;
  if (days === 0) return `<span class="notice-badge notice-soon">Immediate (0d)</span>`;
  if (days <= 30) return `<span class="notice-badge notice-soon">${days}d</span>`;
  return `<span class="notice-badge">${days}d</span>`;
}

function renderCandidates() {
  const list = getFilteredCandidates();
  const isEmptyAll = state.candidates.length === 0;
  $("candidates-empty").classList.toggle("hidden", !isEmptyAll);
  $("candidates-table-wrap").classList.toggle("hidden", isEmptyAll || state.viewMode !== "table");
  $("candidates-kanban").classList.toggle("hidden", isEmptyAll || state.viewMode !== "kanban");

  const allowedStages = state.permissions?.allowed_stages || [];
  const canMoveStage = state.permissions?.candidate_fields?.includes("current_stage");

  $("candidates-tbody").innerHTML = list.length
    ? list
        .map((c) => {
          const stageOptions = STAGES.map(
            (s) =>
              `<option value="${s}" ${c.current_stage === s ? "selected" : ""} ${
                !allowedStages.includes(s) ? "disabled" : ""
              }>${s}</option>`
          ).join("");
          const emailWarning =
            c.email && !isValidEmailFormat(c.email)
              ? `<span style="color:#b45309;">&#9888; ${escapeHtml(c.email)}</span>`
              : escapeHtml(c.email || "No email");
          const actionLabel = state.permissions?.can_mutate_ui ? "Check / Edit" : "View";
          return `
            <tr>
              <td>
                <strong>${escapeHtml(c.full_name)}</strong>
                <div class="muted">${emailWarning}</div>
              </td>
              <td>${escapeHtml(c.job_title || "Unassigned")}</td>
              <td>
                ${
                  canMoveStage
                    ? `<select class="stage-select" data-cand-id="${c.id}">${stageOptions}</select>`
                    : `<span class="stage-pill stage-${c.current_stage}">${c.current_stage}</span>`
                }
              </td>
              <td>${formatNoticeBadge(c.notice_period_days)}</td>
              <td>${escapeHtml(c.skills || "—")}</td>
              <td><code>${escapeHtml(c.source)}</code></td>
              <td>
                <button type="button" class="btn btn-secondary btn-sm inspect-cand-btn" data-id="${c.id}">${actionLabel}</button>
              </td>
            </tr>
          `;
        })
        .join("")
    : `<tr><td colspan="7" class="muted" style="text-align:center;padding:20px;">No candidates match your current filters.</td></tr>`;

  $("candidates-kanban").innerHTML = STAGES.map((stage) => {
    const colItems = list.filter((c) => c.current_stage === stage);
    const cards = colItems
      .map(
        (c) => `
        <div class="kanban-card inspect-cand-btn" data-id="${c.id}">
          <div class="kanban-card-title">${escapeHtml(c.full_name)}</div>
          <div class="muted">${escapeHtml(c.job_title || "Unassigned")}</div>
          <div style="margin-top:6px;display:flex;justify-content:space-between;align-items:center;">
            ${formatNoticeBadge(c.notice_period_days)}
            <span class="muted">#${c.id}</span>
          </div>
        </div>`
      )
      .join("");
    return `
      <div class="kanban-col">
        <div class="kanban-col-head">
          <span>${stage}</span>
          <span>${colItems.length}</span>
        </div>
        ${cards || '<div class="muted">Empty</div>'}
      </div>
    `;
  }).join("");
}

function renderJobs() {
  $("jobs-empty").classList.toggle("hidden", state.jobs.length > 0);
  const canEditJob = (state.permissions?.job_fields?.length || 0) > 0;
  $("jobs-grid").innerHTML = state.jobs
    .map(
      (j) => `
      <div class="job-card">
        <div class="job-card-head">
          <div>
            <strong>${escapeHtml(j.title)}</strong>
            <div class="muted">${escapeHtml(j.department)} • ${escapeHtml(j.location)}</div>
          </div>
          <span class="stage-pill">${escapeHtml(j.status)}</span>
        </div>
        <div class="muted">${escapeHtml(j.description || "No description")}</div>
        <div style="display:flex;justify-content:space-between;align-items:center;margin-top:auto;padding-top:6px;">
          <span class="muted">${j.candidate_count} candidate(s) • Headcount ${j.headcount}</span>
          ${
            canEditJob
              ? `<button type="button" class="btn btn-secondary btn-sm edit-job-btn" data-id="${j.id}">Edit</button>`
              : ""
          }
        </div>
      </div>
    `
    )
    .join("");
}

function renderPolicies() {
  if (state.policies.length === 0) {
    $("policies-list").innerHTML = `<div class="muted">No policy documents indexed yet.</div>`;
    return;
  }
  const canDelete = state.permissions?.can_manage_policies;
  $("policies-list").innerHTML = state.policies
    .map(
      (p) => `
      <div class="policy-item">
        <div>
          <strong>${escapeHtml(p.filename)}</strong>
          <div class="muted">${p.chunk_count} sections &bull; <code>${escapeHtml(
            p.embedding_backend === "api-key-required" ? "Needs API key in .env" : p.embedding_backend
          )}</code></div>
        </div>
        <div style="display:flex;gap:6px;">
          <button type="button" class="btn btn-secondary btn-sm view-chunks-btn" data-id="${p.id}">View Sections</button>
          ${
            canDelete
              ? `<button type="button" class="btn btn-ghost btn-sm del-policy-btn" data-id="${p.id}">Delete</button>`
              : ""
          }
        </div>
      </div>
    `
    )
    .join("");
}

function formatDiffStrip(beforeObj, afterObj) {
  const keys = new Set([...Object.keys(beforeObj || {}), ...Object.keys(afterObj || {})]);
  return [...keys]
    .map(
      (k) => `
      <span class="diff-strip">
        <strong>${escapeHtml(k)}:</strong>
        <span class="diff-raw">${escapeHtml(JSON.stringify(beforeObj?.[k] ?? null))}</span>
        <span>&rarr;</span>
        <span class="diff-clean">${escapeHtml(JSON.stringify(afterObj?.[k] ?? null))}</span>
      </span>`
    )
    .join("");
}

function renderPendingActions() {
  const list = state.actions.slice(0, 12);
  if (list.length === 0) {
    $("pending-actions-list").innerHTML = `<div class="muted">No proposed AI actions yet.</div>`;
    return;
  }
  const canApprove = state.user?.role !== "viewer";
  $("pending-actions-list").innerHTML = list
    .map(
      (a) => `
      <div class="approval-card ${a.status !== "pending" ? `resolved-${a.status}` : ""}">
        <div style="display:flex;justify-content:space-between;align-items:center;">
          <strong>#${a.id}: ${escapeHtml(a.summary)}</strong>
          <span class="tag">${escapeHtml(a.status)}</span>
        </div>
        <div style="margin-top:6px;">${formatDiffStrip(a.before_state, a.after_state)}</div>
        ${
          a.status === "pending" && canApprove
            ? `<div class="approval-actions">
                <button type="button" class="btn btn-approve btn-sm action-approve-btn" data-id="${a.id}">Approve &amp; Apply</button>
                <button type="button" class="btn btn-secondary btn-sm action-reject-btn" data-id="${a.id}">Reject</button>
              </div>`
            : ""
        }
      </div>
    `
    )
    .join("");
}

function renderAuditLogs() {
  $("audit-tbody").innerHTML = state.auditLogs
    .map(
      (l) => `
      <tr>
        <td><code>${escapeHtml(l.created_at.replace("T", " ").replace("+00:00", "Z"))}</code></td>
        <td><span class="tag">${escapeHtml(l.actor_role)}</span></td>
        <td><code>${escapeHtml(l.via)}</code></td>
        <td>${escapeHtml(l.entity_type)} #${escapeHtml(l.entity_id ?? "—")}</td>
        <td>${escapeHtml(l.summary)}</td>
        <td>${l.after_state ? formatDiffStrip(l.before_state || {}, l.after_state) : "—"}</td>
      </tr>
    `
    )
    .join("");
}

function updateCsvSummaryBar() {
  if (!state.csvPreview) return;
  const rows = state.csvPreview.rows;
  const readyCount = rows.filter((r) => r.status === "ready").length;
  const dupCount = rows.filter((r) => r.status === "duplicate").length;
  const invalidCount = rows.filter((r) => r.status === "invalid").length;
  state.csvPreview.summary.ready = readyCount;
  state.csvPreview.summary.duplicates = dupCount;
  state.csvPreview.summary.invalid = invalidCount;

  const s = state.csvPreview.summary;
  $("csv-summary-bar").innerHTML = `
    <span class="kpi-pill">File <strong>${escapeHtml(state.csvPreview.filename)}</strong></span>
    <span class="kpi-pill">Total Rows <strong>${s.total_rows}</strong></span>
    <span class="kpi-pill">Ready <strong>${s.ready}</strong></span>
    <span class="kpi-pill">Duplicates Flagged <strong>${s.duplicates}</strong></span>
    <span class="kpi-pill">Invalid <strong>${s.invalid}</strong></span>
    <span class="kpi-pill">Fields Cleaned <strong>${s.fields_cleaned}</strong></span>
  `;
}

function renderCsvReport(report) {
  state.csvPreview = report;
  $("csv-report").classList.remove("hidden");
  updateCsvSummaryBar();
  $("csv-header-map").innerHTML = Object.entries(report.header_mapping)
    .map(([raw, clean]) => `<span class="diff-strip"><span class="diff-raw">${escapeHtml(raw)}</span>&rarr;<span class="diff-clean">${escapeHtml(clean)}</span></span>`)
    .join("");

  $("csv-preview-tbody").innerHTML = report.rows
    .map((r, idx) => {
      const c = r.cleaned;
      const diffHtml = r.diffs.length
        ? r.diffs
            .map(
              (d) =>
                `<span class="diff-strip" title="${escapeHtml(d.reason)}"><strong>${escapeHtml(d.field)}:</strong> <span class="diff-raw">${escapeHtml(d.raw)}</span>&rarr;<span class="diff-clean">${escapeHtml(d.cleaned)}</span></span>`
            )
            .join("")
        : `<span class="muted">Already clean</span>`;
      const warnHtml = r.warnings.length
        ? `<div class="muted" style="color:#b45309;margin-top:4px;">&#9888; ${r.warnings.map(escapeHtml).join("; ")}</div>`
        : "";
      const stageOptions = STAGES.map(
        (s) => `<option value="${s}" ${c.current_stage === s ? "selected" : ""}>${s}</option>`
      ).join("");
      return `
        <tr data-csv-row="${idx}">
          <td><input type="checkbox" class="csv-row-check" data-idx="${idx}" ${r.include ? "checked" : ""} ${r.status !== "ready" ? "disabled" : ""} /></td>
          <td>#${r.row_number}</td>
          <td><span class="stage-pill csv-status-pill" data-idx="${idx}">${escapeHtml(r.status)}</span></td>
          <td>
            <div class="csv-edit-grid">
              <input type="text" class="csv-edit" data-idx="${idx}" data-field="full_name" value="${escapeHtml(c.full_name || "")}" placeholder="Full name *" title="Full Name" />
              <input type="text" class="csv-edit" data-idx="${idx}" data-field="email" value="${escapeHtml(c.email || "")}" placeholder="Email" title="Email" />
              <input type="text" class="csv-edit" data-idx="${idx}" data-field="phone" value="${escapeHtml(c.phone || "")}" placeholder="Phone" title="Phone" />
              <input type="text" class="csv-edit" data-idx="${idx}" data-field="job_title" value="${escapeHtml(c.job_title || "")}" placeholder="Role / Job" title="Job Opening" />
              <select class="csv-edit" data-idx="${idx}" data-field="current_stage" title="Stage">${stageOptions}</select>
              <input type="number" min="0" max="365" class="csv-edit" data-idx="${idx}" data-field="notice_period_days" value="${c.notice_period_days ?? ""}" placeholder="Notice (days)" title="Notice Period (days)" />
              <input type="text" class="csv-edit" data-idx="${idx}" data-field="location" value="${escapeHtml(c.location || "")}" placeholder="Location" title="Location" />
              <input type="text" class="csv-edit csv-edit-wide" data-idx="${idx}" data-field="skills" value="${escapeHtml(c.skills || "")}" placeholder="Skills" title="Skills" />
            </div>
            <input type="text" class="csv-edit" data-idx="${idx}" data-field="notes" value="${escapeHtml(c.notes || "")}" placeholder="Recruiter notes" title="Notes" />
            ${warnHtml}
          </td>
          <td>${diffHtml}</td>
        </tr>
      `;
    })
    .join("");
}

async function openCandidateDrawer(candId = null) {
  const form = $("candidate-form");
  form.reset();
  $("cand-id").value = candId ? String(candId) : "";

  const fields = state.permissions?.candidate_fields || [];
  const editableMap = {
    "cand-name": "full_name",
    "cand-job": "job_id",
    "cand-email": "email",
    "cand-phone": "phone",
    "cand-stage": "current_stage",
    "cand-notice": "notice_period_days",
    "cand-available": "available_from",
    "cand-location": "location",
    "cand-exp": "years_experience",
    "cand-skills": "skills",
    "cand-notes": "notes",
  };

  Object.entries(editableMap).forEach(([elId, field]) => {
    $(elId).disabled = !fields.includes(field);
  });
  $("cand-save-btn").disabled = !state.permissions?.can_mutate_ui;

  if (!candId) {
    $("drawer-title").textContent = "Add Candidate";
    $("drawer-subtitle").textContent = "Manual candidate entry";
    $("cand-delete-btn").classList.add("hidden");
    $("cand-audit-section").classList.add("hidden");
    $("candidate-drawer").classList.remove("hidden");
    return;
  }

  const detail = await api(`/api/candidates/${candId}`);
  const c = detail.candidate;
  $("drawer-title").textContent = `HR Check — ${c.full_name}`;
  $("drawer-subtitle").textContent = `Candidate #${c.id} • Source: ${c.source}`;
  $("cand-name").value = c.full_name || "";
  $("cand-job").value = c.job_id ? String(c.job_id) : "";
  $("cand-email").value = c.email || "";
  $("cand-phone").value = c.phone || "";
  $("cand-stage").value = c.current_stage || "applied";
  $("cand-notice").value = c.notice_period_days !== null ? String(c.notice_period_days) : "";
  $("cand-available").value = c.available_from || "";
  $("cand-location").value = c.location || "";
  $("cand-exp").value = c.years_experience !== null ? String(c.years_experience) : "";
  $("cand-skills").value = c.skills || "";
  $("cand-notes").value = c.notes || "";

  const canDelete = state.permissions?.can_delete;
  $("cand-delete-btn").classList.toggle("hidden", !canDelete);

  $("cand-audit-section").classList.remove("hidden");
  $("cand-audit-list").innerHTML = detail.audit_history.length
    ? detail.audit_history
        .map(
          (h) =>
            `<div class="audit-mini"><strong>${escapeHtml(h.actor_role)}</strong> via <code>${escapeHtml(h.via)}</code>: ${escapeHtml(h.summary)}</div>`
        )
        .join("")
    : `<div class="muted">No audit entries yet.</div>`;

  $("candidate-drawer").classList.remove("hidden");
}

function openJobModal(job = null) {
  $("job-form").reset();
  $("job-id").value = job ? String(job.id) : "";
  $("job-modal-title").textContent = job ? `Edit Job #${job.id}` : "New Job";
  if (job) {
    $("job-title").value = job.title;
    $("job-dept").value = job.department;
    $("job-loc").value = job.location;
    $("job-status").value = job.status;
    $("job-headcount").value = String(job.headcount);
    $("job-desc").value = job.description || "";
  }
  $("job-modal").classList.remove("hidden");
}

function appendChatMessage(roleType, content, meta = {}) {
  const container = $("chat-messages");
  const div = document.createElement("div");
  div.className = `msg ${roleType === "user" ? "msg-user" : "msg-bot"}`;

  if (roleType === "user") {
    div.innerHTML = `<div class="msg-meta"><span>You (${escapeHtml(state.user?.role || "")})</span></div><div class="msg-body">${escapeHtml(content)}</div>`;
  } else {
    const allCitations = meta.citations || [];
    const policyAndJob = allCitations.filter((c) => c.kind !== "candidate");
    const candCitations = allCitations.filter((c) => c.kind === "candidate");
    const visibleCands = candCitations.length > 4 ? candCitations.slice(0, 3) : candCitations;
    const hiddenCands = candCitations.length > 4 ? candCitations.slice(3) : [];

    const renderPill = (cit) =>
      `<button type="button" class="citation-pill" data-kind="${escapeHtml(cit.kind)}" data-id="${escapeHtml(cit.id)}" title="${escapeHtml(cit.detail || "")}">${escapeHtml(cit.label)}${
        cit.score ? ` • ${cit.score}` : ""
      }</button>`;

    const citationsHtml = allCitations.length
      ? `<div class="citations-section">
           <div class="citations-label">Sources</div>
           <div class="citations-row">
             ${[...policyAndJob, ...visibleCands].map(renderPill).join("")}
             ${
               hiddenCands.length
                 ? `<button type="button" class="citation-pill citation-more-btn">+${hiddenCands.length} more candidates</button>
                    <span class="hidden-cands hidden">${hiddenCands.map(renderPill).join("")}</span>`
                 : ""
             }
           </div>
         </div>`
      : "";
    let actionHtml = "";
    if (meta.proposed_action) {
      const a = meta.proposed_action;
      const canAct = state.user?.role !== "viewer";
      actionHtml = `
        <div class="approval-card" data-action-id="${a.id}">
          <div><strong>Safe Action #${a.id}:</strong> ${escapeHtml(a.summary)}</div>
          <div style="margin-top:6px;">${formatDiffStrip(a.before_state, a.after_state)}</div>
          ${
            canAct
              ? `<div class="approval-actions">
                  <button type="button" class="btn btn-approve btn-sm action-approve-btn" data-id="${a.id}">Approve &amp; Apply</button>
                  <button type="button" class="btn btn-secondary btn-sm action-reject-btn" data-id="${a.id}">Reject</button>
                </div>`
              : `<div class="muted">Viewer role cannot approve actions.</div>`
          }
        </div>
      `;
    }
    div.innerHTML = `
      <div class="msg-meta"><span>Copilot</span><span class="tag">${escapeHtml(meta.mode || "rag")}</span></div>
      <div class="msg-body">${renderMarkdown(content)}</div>
      ${citationsHtml}
      ${actionHtml}
    `;
  }
  container.appendChild(div);
  container.scrollTop = container.scrollHeight;
}

async function handleActionDecision(actionId, decision, cardEl = null) {
  try {
    const res = await api(`/api/actions/${actionId}/${decision}`, { method: "POST" });
    showToast(`Action #${actionId} ${res.status}.`);
    if (cardEl) {
      cardEl.classList.add(`resolved-${res.status}`);
      const btns = cardEl.querySelector(".approval-actions");
      if (btns) btns.innerHTML = `<span class="tag">${escapeHtml(res.status.toUpperCase())}</span>`;
    }
    await refreshAll();
  } catch (err) {
    showToast(err.message, true);
  }
}

async function bootstrapSession() {
  if (!state.token) return false;
  try {
    const info = await api("/api/auth/me");
    state.user = info.user;
    state.permissions = info.permissions;
    $("login-screen").classList.add("hidden");
    $("app-shell").classList.remove("hidden");
    applyRoleUi();
    await refreshAll();
    return true;
  } catch {
    signOutLocal();
    return false;
  }
}

document.addEventListener("DOMContentLoaded", async () => {
  document.querySelectorAll(".quick-pill").forEach((btn) => {
    btn.addEventListener("click", () => {
      $("login-username").value = btn.dataset.user;
      $("login-password").value = btn.dataset.pass;
    });
  });

  $("login-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    $("login-error").classList.add("hidden");
    try {
      const data = await api("/api/auth/login", {
        method: "POST",
        json: {
          username: $("login-username").value.trim(),
          password: $("login-password").value,
        },
      });
      state.token = data.token;
      localStorage.setItem("hr_portal_token", data.token);
      await bootstrapSession();
      showToast(`Signed in as ${data.user.display_name}`);
    } catch (err) {
      $("login-error").textContent = err.message;
      $("login-error").classList.remove("hidden");
    }
  });

  $("logout-btn").addEventListener("click", async () => {
    try {
      await api("/api/auth/logout", { method: "POST" });
    } catch {}
    signOutLocal();
  });

  // Tabs
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      $(`tab-${btn.dataset.tab}`).classList.add("active");
    });
  });

  $("goto-csv-btn").addEventListener("click", () => {
    document.querySelector('.tab-btn[data-tab="csv"]').click();
  });

  // Candidate Filters & View Switch
  ["cand-search", "cand-job-filter", "cand-stage-filter", "cand-soon-filter", "cand-review-filter"].forEach((id) => {
    $(id).addEventListener("input", renderCandidates);
    $(id).addEventListener("change", renderCandidates);
  });
  $("view-table-btn").addEventListener("click", () => {
    state.viewMode = "table";
    $("view-table-btn").classList.add("active");
    $("view-kanban-btn").classList.remove("active");
    renderCandidates();
  });
  $("view-kanban-btn").addEventListener("click", () => {
    state.viewMode = "kanban";
    $("view-kanban-btn").classList.add("active");
    $("view-table-btn").classList.remove("active");
    renderCandidates();
  });

  // Candidate CRUD & Drawer
  $("add-candidate-btn").addEventListener("click", () => openCandidateDrawer(null));
  $("drawer-close").addEventListener("click", () => $("candidate-drawer").classList.add("hidden"));
  $("drawer-backdrop").addEventListener("click", () => $("candidate-drawer").classList.add("hidden"));

  $("candidate-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const id = $("cand-id").value;
    const fields = state.permissions?.candidate_fields || [];
    const payload = {};
    const allValues = {
      full_name: $("cand-name").value.trim(),
      job_id: $("cand-job").value ? Number($("cand-job").value) : null,
      email: $("cand-email").value.trim() || null,
      phone: $("cand-phone").value.trim() || null,
      current_stage: $("cand-stage").value,
      notice_period_days: $("cand-notice").value !== "" ? Number($("cand-notice").value) : null,
      available_from: $("cand-available").value.trim() || null,
      location: $("cand-location").value.trim() || null,
      years_experience: $("cand-exp").value !== "" ? Number($("cand-exp").value) : null,
      skills: $("cand-skills").value.trim(),
      notes: $("cand-notes").value.trim(),
    };
    fields.forEach((f) => {
      if (f in allValues) payload[f] = allValues[f];
    });
    try {
      if (id) {
        await api(`/api/candidates/${id}`, { method: "PATCH", json: payload });
        showToast("Candidate updated.");
      } else {
        await api("/api/candidates", { method: "POST", json: payload });
        showToast("Candidate created.");
      }
      $("candidate-drawer").classList.add("hidden");
      await refreshAll();
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $("cand-delete-btn").addEventListener("click", async () => {
    const id = $("cand-id").value;
    if (!id) return;
    try {
      await api(`/api/candidates/${id}`, { method: "DELETE" });
      $("candidate-drawer").classList.add("hidden");
      showToast("Candidate deleted.");
      await refreshAll();
    } catch (err) {
      showToast(err.message, true);
    }
  });

  // Jobs Modal
  $("add-job-btn").addEventListener("click", () => openJobModal(null));
  $("job-close").addEventListener("click", () => $("job-modal").classList.add("hidden"));
  $("job-backdrop").addEventListener("click", () => $("job-modal").classList.add("hidden"));

  $("job-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const id = $("job-id").value;
    const payload = {
      title: $("job-title").value.trim(),
      department: $("job-dept").value.trim() || "Engineering",
      location: $("job-loc").value.trim() || "Remote",
      status: $("job-status").value,
      headcount: Number($("job-headcount").value) || 1,
      description: $("job-desc").value.trim(),
    };
    try {
      if (id) {
        await api(`/api/jobs/${id}`, { method: "PATCH", json: payload });
        showToast("Job updated.");
      } else {
        await api("/api/jobs", { method: "POST", json: payload });
        showToast("Job created.");
      }
      $("job-modal").classList.add("hidden");
      await refreshAll();
    } catch (err) {
      showToast(err.message, true);
    }
  });

  // Messy CSV Cleaner
  $("csv-sample-btn").addEventListener("click", async () => {
    try {
      const report = await api("/api/csv/load-sample", { method: "POST" });
      renderCsvReport(report);
      showToast("Loaded sample messy CSV & generated cleaning report.");
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $("csv-preview-btn").addEventListener("click", async () => {
    const file = $("csv-file-input").files[0];
    if (!file) {
      showToast("Choose a CSV file first.", true);
      return;
    }
    const fd = new FormData();
    fd.append("file", file);
    try {
      const report = await api("/api/csv/preview", { method: "POST", body: fd });
      renderCsvReport(report);
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $("csv-commit-btn").addEventListener("click", async () => {
    if (!state.csvPreview) return;
    const selected = [];
    document.querySelectorAll(".csv-row-check").forEach((cb) => {
      if (cb.checked) {
        selected.push(state.csvPreview.rows[Number(cb.dataset.idx)]);
      }
    });
    if (selected.length === 0) {
      showToast("No clean rows selected for import.", true);
      return;
    }
    try {
      const res = await api("/api/csv/commit", {
        method: "POST",
        json: {
          rows: selected,
          create_missing_jobs: $("csv-create-jobs").checked,
        },
      });
      showToast(`Imported ${res.imported} candidate(s), created ${res.created_jobs.length} job(s).`);
      $("csv-report").classList.add("hidden");
      await refreshAll();
      document.querySelector('.tab-btn[data-tab="candidates"]').click();
    } catch (err) {
      showToast(err.message, true);
    }
  });

  // Policy Upload & RAG Chunk Inspection
  $("policy-upload-btn").addEventListener("click", async () => {
    const file = $("policy-file-input").files[0];
    if (!file) {
      showToast("Choose a .docx, .pdf, .md, or .txt policy file first.", true);
      return;
    }
    const fd = new FormData();
    fd.append("file", file);
    try {
      const doc = await api("/api/policies/upload", { method: "POST", body: fd });
      showToast(`Indexed '${doc.filename}' (${doc.chunk_count} RAG chunks).`);
      await refreshAll();
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $("policy-sample-btn").addEventListener("click", async () => {
    try {
      const doc = await api("/api/policies/load-sample", { method: "POST" });
      showToast(`Policy '${doc.filename}' ready (${doc.chunk_count} RAG chunks).`);
      await refreshAll();
    } catch (err) {
      showToast(err.message, true);
    }
  });

  // Copilot Chat
  document.querySelectorAll(".chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      $("chat-input").value = chip.dataset.prompt;
      $("chat-form").requestSubmit();
    });
  });

  $("chat-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const message = $("chat-input").value.trim();
    if (!message) return;
    $("chat-input").value = "";
    appendChatMessage("user", message);
    try {
      const res = await api("/api/chat", { method: "POST", json: { message } });
      appendChatMessage("bot", res.answer, res);
      if (res.proposed_action) {
        await refreshAll();
      }
    } catch (err) {
      appendChatMessage("bot", `Error: ${err.message}`, { mode: "error" });
    }
  });

  // Delegated inline editing in CSV Preview table before commit
  document.body.addEventListener("input", (e) => {
    if (!e.target.classList.contains("csv-edit") || !state.csvPreview) return;
    const idx = Number(e.target.dataset.idx);
    const field = e.target.dataset.field;
    const row = state.csvPreview.rows[idx];
    if (!row) return;

    if (field === "notice_period_days") {
      row.cleaned[field] = e.target.value.trim() === "" ? null : Number(e.target.value);
    } else if (field === "email" || field === "phone" || field === "location") {
      row.cleaned[field] = e.target.value.trim() || null;
    } else {
      row.cleaned[field] = e.target.value;
    }

    if (field === "full_name") {
      const hasName = Boolean(e.target.value.trim());
      const cb = document.querySelector(`.csv-row-check[data-idx="${idx}"]`);
      const pill = document.querySelector(`.csv-status-pill[data-idx="${idx}"]`);
      if (hasName && row.status === "invalid") {
        row.status = "ready";
        row.include = true;
        if (cb) {
          cb.disabled = false;
          cb.checked = true;
        }
      } else if (!hasName && row.status === "ready") {
        row.status = "invalid";
        row.include = false;
        if (cb) {
          cb.disabled = true;
          cb.checked = false;
        }
      }
      if (pill) pill.textContent = row.status;
      updateCsvSummaryBar();
    }
  });

  // Delegated clicks & stage changes
  document.body.addEventListener("change", async (e) => {
    if (e.target.classList.contains("csv-row-check") && state.csvPreview) {
      const idx = Number(e.target.dataset.idx);
      if (state.csvPreview.rows[idx]) {
        state.csvPreview.rows[idx].include = e.target.checked;
      }
      return;
    }
    if (e.target.classList.contains("csv-edit") && e.target.tagName === "SELECT" && state.csvPreview) {
      const idx = Number(e.target.dataset.idx);
      const field = e.target.dataset.field;
      if (state.csvPreview.rows[idx]) {
        state.csvPreview.rows[idx].cleaned[field] = e.target.value;
      }
      return;
    }
    if (e.target.classList.contains("stage-select")) {
      const candId = e.target.dataset.candId;
      try {
        await api(`/api/candidates/${candId}`, {
          method: "PATCH",
          json: { current_stage: e.target.value },
        });
        showToast("Stage updated.");
        await refreshAll();
      } catch (err) {
        showToast(err.message, true);
        renderCandidates();
      }
    }
  });

  document.body.addEventListener("click", async (e) => {
    const inspectBtn = e.target.closest(".inspect-cand-btn");
    if (inspectBtn) {
      await openCandidateDrawer(Number(inspectBtn.dataset.id));
      return;
    }
    const editJobBtn = e.target.closest(".edit-job-btn");
    if (editJobBtn) {
      const job = state.jobs.find((j) => j.id === Number(editJobBtn.dataset.id));
      if (job) openJobModal(job);
      return;
    }
    const chunksBtn = e.target.closest(".view-chunks-btn");
    if (chunksBtn) {
      const chunks = await api(`/api/policies/${chunksBtn.dataset.id}/chunks`);
      $("policy-chunks-box").classList.remove("hidden");
      $("policy-chunks-box").innerHTML = chunks
        .map(
          (ch) => `
          <div class="chunk-item">
            <strong>${escapeHtml(ch.section_ref)} — ${escapeHtml(ch.heading)}</strong>
            <span class="muted">(${ch.token_count} tokens)</span>
            <div>${escapeHtml(ch.content)}</div>
          </div>`
        )
        .join("");
      return;
    }
    const delPolicyBtn = e.target.closest(".del-policy-btn");
    if (delPolicyBtn) {
      await api(`/api/policies/${delPolicyBtn.dataset.id}`, { method: "DELETE" });
      $("policy-chunks-box").classList.add("hidden");
      showToast("Policy deleted.");
      await refreshAll();
      return;
    }
    const approveBtn = e.target.closest(".action-approve-btn");
    if (approveBtn) {
      await handleActionDecision(Number(approveBtn.dataset.id), "approve", approveBtn.closest(".approval-card"));
      return;
    }
    const rejectBtn = e.target.closest(".action-reject-btn");
    if (rejectBtn) {
      await handleActionDecision(Number(rejectBtn.dataset.id), "reject", rejectBtn.closest(".approval-card"));
      return;
    }
    const moreBtn = e.target.closest(".citation-more-btn");
    if (moreBtn) {
      const hiddenSpan = moreBtn.nextElementSibling;
      if (hiddenSpan) hiddenSpan.classList.remove("hidden");
      moreBtn.remove();
      return;
    }
    const citPill = e.target.closest(".citation-pill");
    if (citPill) {
      if (citPill.dataset.kind === "candidate") {
        await openCandidateDrawer(Number(citPill.dataset.id));
      } else if (citPill.dataset.kind === "policy") {
        showToast(citPill.title || citPill.textContent);
      }
    }
  });

  await bootstrapSession();
});
