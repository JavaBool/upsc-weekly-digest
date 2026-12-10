const STORAGE_KEY = "upsc_digest_state_v1";

const appState = {
  index: [],
  clusters: [],
  currentWeekId: null,
  currentData: null,
  allWeeksCache: null,
  user: loadUserState(),
};

function loadUserState() {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (raw) {
      const parsed = JSON.parse(raw);
      return {
        theme: parsed.theme || "dark",
        readWeeks: parsed.readWeeks || {},
        mcqAnswers: parsed.mcqAnswers || {},
        practicedMains: parsed.practicedMains || {},
      };
    }
  } catch {
    // ignore corrupted storage
  }
  return { theme: "dark", readWeeks: {}, mcqAnswers: {}, practicedMains: {} };
}

function saveUserState() {
  localStorage.setItem(STORAGE_KEY, JSON.stringify(appState.user));
}

function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function showError(msg) {
  const banner = document.getElementById("error-banner");
  if (!msg) {
    banner.classList.add("hidden");
    banner.textContent = "";
    return;
  }
  banner.textContent = msg;
  banner.classList.remove("hidden");
}

function applyTheme() {
  const theme = appState.user.theme;
  document.documentElement.setAttribute("data-theme", theme);
  document.getElementById("theme-toggle").textContent = theme === "dark" ? "Switch to Light Mode" : "Switch to Dark Mode";
}

function getEditionPaths(editionId) {
  const meta = appState.index.find((w) => w.archive_id === editionId);
  const folder = meta && meta.kind === "special" ? "data/special" : "data/weeks";
  return {
    jsonPath: `${folder}/${editionId}.json`,
    mdPath: `${folder}/${editionId}.md`,
    meta,
  };
}

async function fetchJson(path) {
  const res = await fetch(path, { cache: "no-cache" });
  if (!res.ok) throw new Error(`HTTP ${res.status} loading ${path}`);
  return res.json();
}

async function fetchText(path) {
  const res = await fetch(path, { cache: "no-cache" });
  if (!res.ok) throw new Error(`HTTP ${res.status} loading ${path}`);
  return res.text();
}

// --- Initialization ---

async function init() {
  applyTheme();
  bindStaticEvents();

  try {
    const [indexData, clustersData] = await Promise.all([
      fetchJson("data/index.json"),
      fetchJson("data/clusters.json").catch(() => ({ clusters: [] })),
    ]);

    appState.index = Array.isArray(indexData) ? indexData : [];
    appState.clusters = clustersData.clusters || [];

    populateClusterDropdown();
    populateWeekSelector();

    if (appState.index.length === 0) {
      showError("No weekly digests found in docs/data/index.json yet.");
      return;
    }

    const hashWeek = location.hash.replace("#", "").trim();
    const initialWeek = appState.index.some((w) => w.archive_id === hashWeek)
      ? hashWeek
      : appState.index[0].archive_id;

    document.getElementById("week-select").value = initialWeek;
    await loadWeek(initialWeek);
  } catch (err) {
    showError(
      `Could not load archive data (${err.message}). If testing locally, serve the docs/ folder via: python3 -m http.server 8000 --directory docs`
    );
  }
}

function populateWeekSelector() {
  const select = document.getElementById("week-select");
  const specials = appState.index.filter((w) => w.kind === "special");
  const weeklies = appState.index.filter((w) => w.kind !== "special");

  const buildOption = (w) => {
    const readMark = appState.user.readWeeks[w.archive_id] ? " ✓" : "";
    return `<option value="${escapeHtml(w.archive_id)}">${escapeHtml(w.archive_id)}${readMark}</option>`;
  };

  if (specials.length > 0 && weeklies.length > 0) {
    select.innerHTML =
      `<optgroup label="Special Editions">${specials.map(buildOption).join("")}</optgroup>` +
      `<optgroup label="Weekly Digests">${weeklies.map(buildOption).join("")}</optgroup>`;
  } else {
    select.innerHTML = appState.index.map(buildOption).join("");
  }
}

function populateClusterDropdown() {
  const select = document.getElementById("filter-cluster");
  const options = ['<option value="">All Clusters</option>'].concat(
    appState.clusters.map((c) => `<option value="${escapeHtml(c)}">${escapeHtml(c)}</option>`)
  );
  select.innerHTML = options.join("");
}

async function loadWeek(weekId) {
  showError("");
  appState.currentWeekId = weekId;
  history.replaceState(null, "", `#${weekId}`);

  try {
    const { jsonPath, mdPath } = getEditionPaths(weekId);
    const [weekJson, weekMd] = await Promise.all([
      fetchJson(jsonPath),
      fetchText(mdPath),
    ]);

    appState.currentData = weekJson;
    renderHeaderMeta(weekJson);
    renderReader(weekMd);
    renderMains(weekJson);
    renderPrelims(weekJson);
  } catch (err) {
    showError(`Failed to load edition ${weekId}: ${err.message}`);
  }
}

function renderHeaderMeta(data) {
  const dateObj = data.generated_at ? new Date(data.generated_at) : null;
  const dateStr =
    dateObj && !isNaN(dateObj)
      ? dateObj.toLocaleDateString("en-IN", { day: "numeric", month: "short", year: "numeric" })
      : "";
  const stats = data.stats || {};
  const prefix = data.kind === "special" ? "SPECIAL EDITION · " : "";

  document.getElementById("week-meta").textContent =
    `${prefix}${data.archive_id} · ${dateStr}\n${stats.topic_count ?? 0} topics · ${data.model || "Gemini"}`;
  document.getElementById("mains-pill").textContent = (data.mains_questions || []).length;
  document.getElementById("prelims-pill").textContent = (data.prelims_mcqs || []).length;

  updateReadButton();
}

function updateReadButton() {
  const btn = document.getElementById("mark-read-btn");
  const isRead = Boolean(appState.user.readWeeks[appState.currentWeekId]);
  btn.textContent = isRead ? "✓ Edition Marked Read" : "Mark Edition Read";
  btn.classList.toggle("btn-active", isRead);
}

// --- Tab 1: Weekly Reader ---

function renderReader(markdownText) {
  const container = document.getElementById("markdown-body");
  const tocList = document.getElementById("toc-list");

  const rawHtml = window.marked ? marked.parse(markdownText) : `<pre>${escapeHtml(markdownText)}</pre>`;
  const cleanHtml = window.DOMPurify ? DOMPurify.sanitize(rawHtml) : rawHtml;
  container.innerHTML = cleanHtml;

  container.querySelectorAll("a[href^='http']").forEach((a) => {
    a.setAttribute("target", "_blank");
    a.setAttribute("rel", "noopener noreferrer");
  });

  const headings = Array.from(container.querySelectorAll("h2"));
  tocList.innerHTML = headings
    .map((h, i) => {
      const id = `topic-sec-${i + 1}`;
      h.id = id;
      return `<li><a href="#${id}">${escapeHtml(h.textContent)}</a></li>`;
    })
    .join("");
}

// --- Tab 2: Ranked Mains Desk ---

function renderMains(data) {
  const questions = (data.mains_questions || []).slice().sort((a, b) => (a.rank || 99) - (b.rank || 99));
  const topContainer = document.getElementById("mains-top");
  const restContainer = document.getElementById("mains-rest");

  const topTwo = questions.filter((q, idx) => q.priority_tier === "Must Write (Top 2)" || idx < 2);
  const topIds = new Set(topTwo.map((q) => q.id));
  const rest = questions.filter((q) => !topIds.has(q.id));

  topContainer.innerHTML = topTwo.length
    ? topTwo.map((q) => buildMainsCard(q, true)).join("")
    : `<p class="muted">No Mains questions generated for this edition.</p>`;

  restContainer.innerHTML = rest.length
    ? rest.map((q) => buildMainsCard(q, false)).join("")
    : `<p class="muted">No additional lower-tier Mains questions for this edition.</p>`;

  updateMainsProgress(questions);

  document.querySelectorAll(".practice-toggle-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const qid = btn.dataset.qid;
      appState.user.practicedMains[qid] = !appState.user.practicedMains[qid];
      saveUserState();
      renderMains(appState.currentData);
    });
  });
}

function buildMainsCard(q, isPriority) {
  const practiced = Boolean(appState.user.practicedMains[q.id]);
  const ctx = q.generation_context || {};
  const outline = q.outline || {};
  const dims = (outline.body_dimensions || []).map((d) => `<li>${escapeHtml(d)}</li>`).join("");

  return `
    <article class="card ${isPriority ? "card-priority" : ""}">
      <div class="meta-row">
        <div class="tags">
          <span class="tag ${isPriority ? "tag-priority" : ""}">Rank #${escapeHtml(q.rank ?? "-")}</span>
          <span class="tag tag-paper">${escapeHtml(q.paper || "GS")}</span>
          <span class="tag">${escapeHtml(q.word_limit || 250)} Words</span>
          ${ctx.priority_domain ? `<span class="tag">${escapeHtml(ctx.priority_domain)}</span>` : ""}
          ${ctx.cluster ? `<span class="tag">${escapeHtml(ctx.cluster)}</span>` : ""}
        </div>
        <button class="btn btn-sm practice-toggle-btn ${practiced ? "btn-active" : ""}" data-qid="${escapeHtml(q.id)}" type="button">
          ${practiced ? "Practiced" : "Mark Practiced"}
        </button>
      </div>
      <p class="question-text">${escapeHtml(q.question)}</p>
      ${q.ranking_reason ? `<p class="reason-note"><strong>Examiner Note:</strong> ${escapeHtml(q.ranking_reason)}</p>` : ""}
      <details class="outline-box">
        <summary>Model Answer Outline — ${escapeHtml(q.angle || q.directive || "Structure")}</summary>
        <div class="outline-content">
          <p><strong>Introduction:</strong> ${escapeHtml(outline.intro || "")}</p>
          <p><strong>Body Dimensions:</strong></p>
          <ul>${dims}</ul>
          <p><strong>Way Forward:</strong> ${escapeHtml(outline.way_forward || "")}</p>
        </div>
      </details>
    </article>
  `;
}

function updateMainsProgress(questions) {
  const done = questions.filter((q) => appState.user.practicedMains[q.id]).length;
  document.getElementById("mains-progress").textContent = `${done} / ${questions.length} PRACTICED`;
}

// --- Tab 3: Prelims Sprint ---

function splitClosingPrompt(text) {
  const closingRe =
    /(?:^|\s)((?:How many of the|Which of the|Which one of the following|Select the correct answer)[\s\S]*)$/i;
  const match = text.match(closingRe);
  if (!match) return { body: text.trim(), closing: "" };
  return {
    body: text.slice(0, match.index).trim(),
    closing: match[1].trim(),
  };
}

function parseLabeledStatements(text) {
  const markerRe =
    /(?:^|[\s:])((?:Statement[-\s]*(?:I{1,3}|[1-3])|Assertion\s*\(A\)|Reason\s*\(R\))\s*:)\s*/gi;
  const matches = Array.from(text.matchAll(markerRe));
  if (matches.length < 2) return null;

  const leadIn = text.slice(0, matches[0].index).trim();
  const items = matches.map((m, idx) => {
    const start = m.index + m[0].length;
    const end = idx + 1 < matches.length ? matches[idx + 1].index : text.length;
    return { label: m[1].trim(), text: text.slice(start, end).trim() };
  });

  const { body, closing } = splitClosingPrompt(items[items.length - 1].text);
  items[items.length - 1].text = body;
  return { leadIn, items, closing };
}

function parseNumberedStatements(text, allowLooseBoundary) {
  const firstMatch = text.match(/(?:^|([.!?;:\n]))\s*1\.\s+/);
  if (!firstMatch) return null;

  const leadEnd = firstMatch.index + (firstMatch[1] ? firstMatch[1].length : 0);
  const leadIn = text.slice(0, leadEnd).trim();
  let cursor = firstMatch.index + firstMatch[0].length;

  const items = [];
  let expectedNum = 2;

  while (true) {
    const rest = text.slice(cursor);
    const strictRe = new RegExp(`(?:^|([.!?;:\\n]))\\s*${expectedNum}\\.\\s+`);
    let m = rest.match(strictRe);
    let itemEnd;

    if (m) {
      itemEnd = m.index + (m[1] ? m[1].length : 0);
    } else if (allowLooseBoundary) {
      const looseRe = new RegExp(`\\s+${expectedNum}\\.\\s+`);
      m = rest.match(looseRe);
      if (m) itemEnd = m.index;
    }

    if (!m) {
      items.push({ label: `${expectedNum - 1}.`, text: rest.trim() });
      break;
    }

    items.push({ label: `${expectedNum - 1}.`, text: rest.slice(0, itemEnd).trim() });
    cursor += m.index + m[0].length;
    expectedNum++;
  }

  if (items.length < 2) return null;

  const { body, closing } = splitClosingPrompt(items[items.length - 1].text);
  items[items.length - 1].text = body;
  return { leadIn, items, closing };
}

function formatPrelimsQuestion(rawText, questionType) {
  const text = String(rawText || "").trim();
  const isPairType =
    String(questionType || "").toLowerCase().includes("pair") || /\bpairs\b/i.test(text);

  const parsed = parseLabeledStatements(text) || parseNumberedStatements(text, isPairType);
  if (!parsed) {
    return `<p class="question-text">${escapeHtml(text)}</p>`;
  }

  const itemsHtml = parsed.items
    .map(
      (item) => `
        <li>
          <span class="stmt-num">${escapeHtml(item.label)}</span>
          <span class="stmt-text">${escapeHtml(item.text)}</span>
        </li>`
    )
    .join("");

  return `
    <div class="mcq-stem">
      ${parsed.leadIn ? `<p class="mcq-lead">${escapeHtml(parsed.leadIn)}</p>` : ""}
      <ol class="mcq-statements">${itemsHtml}</ol>
      ${parsed.closing ? `<p class="mcq-closing">${escapeHtml(parsed.closing)}</p>` : ""}
    </div>
  `;
}

function renderPrelims(data) {
  const mcqs = data.prelims_mcqs || [];
  const listEl = document.getElementById("prelims-list");

  listEl.innerHTML = mcqs.length
    ? mcqs.map((q, idx) => buildMcqCard(q, idx)).join("")
    : `<p class="muted">No Prelims MCQs generated for this edition.</p>`;

  listEl.querySelectorAll(".option-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const qid = btn.dataset.qid;
      const optIdx = Number(btn.dataset.optIdx);
      appState.user.mcqAnswers[qid] = optIdx;
      saveUserState();
      renderPrelims(appState.currentData);
    });
  });

  updateQuizScore(mcqs);

  const rfList = document.getElementById("rapid-fire-list");
  const bullets = data.prelims_rapid_fire || [];
  rfList.innerHTML = bullets.length
    ? bullets.map((b) => `<li>${escapeHtml(typeof b === "string" ? b : `${b.term}: ${b.fact}`)}</li>`).join("")
    : `<li class="muted">No rapid-fire pointers recorded.</li>`;
}

function buildMcqCard(mcq, idx) {
  const selected = appState.user.mcqAnswers[mcq.id];
  const answered = selected !== undefined;
  const labels = ["a", "b", "c", "d"];

  const optionsHtml = (mcq.options || [])
    .map((opt, optIdx) => {
      let cls = "option-btn";
      if (answered) {
        if (optIdx === mcq.answer_index) cls += " correct";
        else if (optIdx === selected) cls += " wrong";
      }
      return `
        <button class="${cls}" data-qid="${escapeHtml(mcq.id)}" data-opt-idx="${optIdx}" ${answered ? "disabled" : ""} type="button">
          <span class="option-label">(${labels[optIdx] || optIdx + 1})</span>
          <span>${escapeHtml(opt)}</span>
        </button>
      `;
    })
    .join("");

  const explanationHtml = answered
    ? `<div class="explanation-box"><strong>${selected === mcq.answer_index ? "Correct." : "Incorrect."}</strong> ${escapeHtml(mcq.explanation)}</div>`
    : "";

  return `
    <article class="card">
      <div class="meta-row">
        <div class="tags">
          <span class="tag tag-paper">Q.${idx + 1}</span>
          <span class="tag">${escapeHtml(mcq.subject || "General")}</span>
          <span class="tag">${escapeHtml(mcq.question_type || "MCQ")}</span>
        </div>
        <span class="qid-code">${escapeHtml(mcq.id)}</span>
      </div>
      ${formatPrelimsQuestion(mcq.question, mcq.question_type)}
      <div class="options-list">${optionsHtml}</div>
      ${explanationHtml}
    </article>
  `;
}

function updateQuizScore(mcqs) {
  let correct = 0;
  let attempted = 0;
  for (const q of mcqs) {
    const ans = appState.user.mcqAnswers[q.id];
    if (ans !== undefined) {
      attempted++;
      if (ans === q.answer_index) correct++;
    }
  }
  document.getElementById("quiz-score").textContent = `SCORE: ${correct} / ${mcqs.length} (${attempted} ATTEMPTED)`;
}

// --- Tab 4: Archive & Clusters ---

async function ensureAllWeeksLoaded() {
  if (appState.allWeeksCache) return appState.allWeeksCache;
  document.getElementById("archive-summary").textContent = "Loading all archived editions…";

  const results = await Promise.all(
    appState.index.map((w) => fetchJson(getEditionPaths(w.archive_id).jsonPath).catch(() => null))
  );
  appState.allWeeksCache = results.filter(Boolean);
  return appState.allWeeksCache;
}

async function renderArchive() {
  const weeks = await ensureAllWeeksLoaded();
  const query = document.getElementById("archive-search").value.trim().toLowerCase();
  const clusterFilter = document.getElementById("filter-cluster").value;
  const gsFilter = document.getElementById("filter-gs").value;
  const domainFilter = document.getElementById("filter-domain").value;

  const matchedTopics = [];
  for (const week of weeks) {
    for (const topic of week.topics || []) {
      const hay = [
        topic.title,
        topic.cluster,
        topic.priority_domain,
        ...(topic.keywords || []),
        ...(topic.gs_papers || []),
      ]
        .join(" ")
        .toLowerCase();

      if (query && !hay.includes(query)) continue;
      if (clusterFilter && topic.cluster !== clusterFilter) continue;
      if (gsFilter && !(topic.gs_papers || []).includes(gsFilter)) continue;
      if (domainFilter && topic.priority_domain !== domainFilter) continue;

      const linkedMains = (week.mains_questions || []).filter(
        (m) => (m.generation_context && m.generation_context.topic_id === topic.topic_id) || m.source_topic_id === topic.topic_id
      );

      matchedTopics.push({ weekId: week.archive_id, isSpecial: week.kind === "special", topic, linkedMains });
    }
  }

  document.getElementById("archive-summary").textContent =
    `SHOWING ${matchedTopics.length} TOPIC(S) ACROSS ${weeks.length} ARCHIVED EDITION(S)`;

  const container = document.getElementById("archive-results");
  if (!matchedTopics.length) {
    container.innerHTML = `<p class="muted">No archived topics match those filters.</p>`;
    return;
  }

  container.innerHTML = matchedTopics
    .map(({ weekId, isSpecial, topic, linkedMains }) => {
      const mainsHtml = linkedMains
        .map(
          (m) => `
            <div class="archive-mains-item">
              <span class="tag ${m.rank <= 2 ? "tag-priority" : ""}">Rank #${escapeHtml(m.rank ?? "-")}</span>
              <span class="tag tag-paper">${escapeHtml(m.paper)}</span>
              <span>${escapeHtml(m.question)}</span>
            </div>`
        )
        .join("");

      return `
        <article class="card">
          <div class="meta-row">
            <div class="tags">
              <span class="tag tag-paper">${escapeHtml(weekId)}</span>
              ${isSpecial ? `<span class="tag tag-priority">Special</span>` : ""}
              <span class="tag">${escapeHtml(topic.cluster || "Unclustered")}</span>
              <span class="tag">${escapeHtml(topic.priority_domain || "General")}</span>
              ${(topic.gs_papers || []).map((g) => `<span class="tag">${escapeHtml(g)}</span>`).join("")}
            </div>
            <button class="btn btn-sm jump-week-btn" data-week="${escapeHtml(weekId)}" type="button">Open Edition</button>
          </div>
          <h3 class="archive-topic-title">${escapeHtml(topic.title)}</h3>
          <p class="archive-keywords">Keywords: ${escapeHtml((topic.keywords || []).join(", "))}</p>
          ${mainsHtml}
        </article>
      `;
    })
    .join("");

  container.querySelectorAll(".jump-week-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const targetWeek = btn.dataset.week;
      document.getElementById("week-select").value = targetWeek;
      await loadWeek(targetWeek);
      switchTab("reader");
    });
  });
}

// --- Events & Progress Backup ---

function switchTab(tabName) {
  document.querySelectorAll(".tab").forEach((t) => {
    const active = t.dataset.tab === tabName;
    t.classList.toggle("active", active);
    t.setAttribute("aria-selected", String(active));
  });
  document.querySelectorAll(".tab-panel").forEach((p) => {
    p.classList.toggle("active", p.id === `tab-${tabName}`);
  });
  if (tabName === "archive") {
    renderArchive();
  }
}

function bindStaticEvents() {
  document.querySelectorAll(".tab").forEach((tab) => {
    tab.addEventListener("click", () => switchTab(tab.dataset.tab));
  });

  document.getElementById("week-select").addEventListener("change", (e) => {
    loadWeek(e.target.value);
  });

  document.getElementById("mark-read-btn").addEventListener("click", () => {
    if (!appState.currentWeekId) return;
    appState.user.readWeeks[appState.currentWeekId] = !appState.user.readWeeks[appState.currentWeekId];
    saveUserState();
    updateReadButton();
    populateWeekSelector();
    document.getElementById("week-select").value = appState.currentWeekId;
  });

  document.getElementById("theme-toggle").addEventListener("click", () => {
    appState.user.theme = appState.user.theme === "dark" ? "light" : "dark";
    saveUserState();
    applyTheme();
  });

  document.getElementById("reset-quiz-btn").addEventListener("click", () => {
    if (!appState.currentData) return;
    for (const q of appState.currentData.prelims_mcqs || []) {
      delete appState.user.mcqAnswers[q.id];
    }
    saveUserState();
    renderPrelims(appState.currentData);
  });

  document.addEventListener("click", (e) => {
    const menu = document.getElementById("options-menu");
    if (menu && menu.open && !menu.contains(e.target)) {
      menu.open = false;
    }
  });

  ["archive-search", "filter-cluster", "filter-gs", "filter-domain"].forEach((id) => {
    document.getElementById(id).addEventListener("input", renderArchive);
    document.getElementById(id).addEventListener("change", renderArchive);
  });

  document.getElementById("export-progress-btn").addEventListener("click", () => {
    const blob = new Blob([JSON.stringify(appState.user, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `upsc-digest-progress-${new Date().toISOString().slice(0, 10)}.json`;
    a.click();
    URL.revokeObjectURL(url);
  });

  document.getElementById("import-progress-input").addEventListener("change", async (e) => {
    const file = e.target.files?.[0];
    if (!file) return;
    try {
      const imported = JSON.parse(await file.text());
      appState.user = {
        theme: imported.theme || appState.user.theme,
        readWeeks: imported.readWeeks || {},
        mcqAnswers: imported.mcqAnswers || {},
        practicedMains: imported.practicedMains || {},
      };
      saveUserState();
      applyTheme();
      populateWeekSelector();
      if (appState.currentWeekId) {
        document.getElementById("week-select").value = appState.currentWeekId;
        await loadWeek(appState.currentWeekId);
      }
      alert("Progress imported successfully.");
    } catch {
      alert("Invalid progress JSON file.");
    } finally {
      e.target.value = "";
    }
  });
}

window.addEventListener("DOMContentLoaded", init);