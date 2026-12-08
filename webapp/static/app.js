/* 无构建单页（docs/frontend-plan.md 第 4 节）。三个视图：输入 / 历史 / 详情。
 * POST /api/plan 是阻塞的（响应体即 final_plan），等待期间轮询 /api/job/running 报进度。 */

const ICON = {
  attraction: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 21s-6-5.2-6-10a6 6 0 1 1 12 0c0 4.8-6 10-6 10z"/><circle cx="12" cy="11" r="2.2"/></svg>',
  meal: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M7 3v8M5 3v5a2 2 0 0 0 4 0V3M7 11v10M17 3c-1.6 1.4-2 3.4-2 5.6 0 1.6.8 2.4 2 2.4v10"/></svg>',
  hotel: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M3 18v-6h18v6M3 12V7M21 12v-2a3 3 0 0 0-3-3h-6v5"/></svg>',
  transit: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M6 8h12l1 6v3H5v-3z"/><circle cx="8.5" cy="14" r="1"/><circle cx="15.5" cy="14" r="1"/></svg>',
};
const KIND = { attraction: "景点", meal: "餐饮", transit: "交通", hotel: "住宿" };
const AVA = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M12 3 14.3 9.7 21 12l-6.7 2.3L12 21l-2.3-6.7L3 12l6.7-2.3z"/></svg>';

function weatherIcon(text) {
  const t = String(text || "");
  if (/雨|雷/.test(t)) return '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><path d="M7 15a4 4 0 0 1-.5-8A5.5 5.5 0 0 1 17 6.5 3.8 3.8 0 0 1 17 15z"/><path d="m9 18-1 3M13 18l-1 3M17 18l-1 3"/></svg>';
  if (/雪/.test(t)) return '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><path d="M12 4v16M5 8l14 8M19 8 5 16"/></svg>';
  if (/云|阴/.test(t)) return '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><path d="M7 18a4 4 0 0 1-.6-8A5.5 5.5 0 0 1 17 8.5 3.8 3.8 0 0 1 17.5 18z"/></svg>';
  return '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><circle cx="12" cy="12" r="4"/><path d="M12 3v2M12 19v2M3 12h2M19 12h2M5.6 5.6l1.4 1.4M17 17l1.4 1.4M18.4 5.6 17 7M7 17l-1.4 1.4"/></svg>';
}

const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g,
  (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmtWhen = (s) => String(s || "").replace("T", " ").slice(0, 16);

const views = { input: $("#view-input"), history: $("#view-history"), plan: $("#view-plan") };
let lastStages = [];
let enterTimer = null;

function show(name) {
  Object.entries(views).forEach(([k, el]) => { el.hidden = k !== name; });
  document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b.dataset.view === name));
  const el = views[name];
  el.classList.remove("is-enter");
  void el.offsetWidth;                 // 强制回流，切视图时重放入场动效
  el.classList.add("is-enter");
  clearTimeout(enterTimer);
  enterTimer = setTimeout(() => el.classList.remove("is-enter"), 1700);
  window.scrollTo({ top: 0 });
}

async function api(path, opts) {
  const res = await fetch(path, opts);
  const text = await res.text();
  let body;
  try { body = text ? JSON.parse(text) : {}; }
  catch { throw new Error(`服务端返回不是 JSON（HTTP ${res.status}）：${text.slice(0, 120)}`); }
  if (!res.ok) throw new Error(body.detail || `HTTP ${res.status}`);
  return body;
}

function fail(msg) {
  const el = $("#error");
  el.hidden = false;
  el.textContent = msg;
}

/* ------------------------------------------------------------------ 输入页 */

function setProgress(stages, elapsed) {
  const ol = $("#progress");
  ol.hidden = stages.length === 0;
  ol.innerHTML = stages.map((s, i) => {
    const cls = i === stages.length - 1 ? "is-active" : "done";
    return `<li class="${cls}">${esc(s)}</li>`;
  }).join("");
  if (elapsed != null) {
    $("#timer").hidden = false;
    $("#timer").textContent = `已用 ${elapsed.toFixed(1)} s`;
  }
}

/* ------------------------------------------------------------- 多轮澄清对话 */

const CHAT = { sid: null, turns: [], ready: false, missing: [], questions: [], needs: null, filled: {}, busy: false };

const SLOT_VALUE = {
  "目的地": (n) => n.destination_city || "已确认",
  "起点": (n) => n.origin || "本地",
  "时间": (n, s) => (n.days ? `${n.days} 天` : (s === "waived" ? "不限" : "已确认")),
  "预算": (n, s) => (n.budget_yuan != null && n.budget_yuan !== ""
    ? `¥${Number(n.budget_yuan).toLocaleString("zh-CN")}` : (s === "waived" ? "不限" : "已确认")),
  "偏好": (n, s) => {
    const v = [].concat(n.themes || [], n.must_visit || []).filter(Boolean);
    return v.length ? v.join("、") : (s === "waived" ? "都行" : "已确认");
  },
};

function updateSlots() {
  const filled = CHAT.filled || {};
  const needs = CHAT.needs || {};
  document.querySelectorAll("#slots .slot").forEach((el) => {
    const slot = el.dataset.slot;
    const state = String(filled[slot] || "unknown").toLowerCase();
    const known = state === "stated" || state === "waived";
    el.classList.toggle("is-set", known);
    el.classList.toggle("is-waived", state === "waived");
    const val = known ? (SLOT_VALUE[slot] || (() => "已确认"))(needs, state) : "待确认";
    el.querySelector("b").textContent = val;
    el.title = `${slot}：${val}`;
  });
}

function addBubble(who, html) {
  const row = document.createElement("div");
  row.className = `msg ${who}`;
  row.innerHTML = `${who === "agent" ? `<span class="ava" aria-hidden="true">${AVA}</span>` : ""}`
    + `<div class="bub ${who}">${html}</div>`;
  const log = $("#chat-log");
  log.appendChild(row);
  log.scrollTop = log.scrollHeight;
  return row;
}

function replyHtml(r) {
  if (r.ready) {
    const n = r.needs || {};
    const bits = [
      n.destination_city ? `目的地 ${n.destination_city}` : "",
      n.origin ? `起点 ${n.origin}` : "起点 本地",
      `时间 ${n.days || 1} 天`,
      `预算 ${n.budget_yuan ? `${Number(n.budget_yuan).toLocaleString("zh-CN")} 元` : "不限"}`,
      `偏好 ${(n.themes || []).concat(n.must_visit || []).join("、") || "都行"}`,
    ].filter(Boolean);
    return `<p>信息齐了，可以开始了。</p>
      <div class="brief-chips">${bits.map((b) => `<span class="brief-chip">${esc(b)}</span>`).join("")}</div>`;
  }
  const qs = (r.questions || []).map((q) => `
    <p class="q"><b>${esc(q.slot)}</b> ${esc(q.text)}</p>
    ${(q.options || []).length
      ? `<div class="chips">${q.options.map((o) => `<button class="chip" type="button" data-reply="${esc(o)}">${esc(o)}</button>`).join("")}</div>`
      : ""}`).join("");
  return `<p>还差 <b>${esc((r.missing || []).join("、"))}</b>，说一下就能继续：</p>${qs}
          <p class="meta">点上面的短答案，或在下面自己写。</p>`;
}

function bindChips(scope) {
  scope.querySelectorAll("[data-reply]").forEach((b) =>
    b.addEventListener("click", () => sendChat(b.dataset.reply)));
}

function setSubmitState() {
  $("#submit").disabled = !CHAT.ready || CHAT.busy;
  $("#asked").textContent = CHAT.ready ? "五项已确认"
    : CHAT.turns.length ? `还缺：${(CHAT.missing || []).join("、") || "接着回答上面"}` : "";
}

async function sendChat(text, { echo = true } = {}) {
  const msg = String(text || "").trim();
  if (!msg || CHAT.busy) return;
  CHAT.busy = true;
  $("#error").hidden = true;
  if (echo) addBubble("me", esc(msg));
  const typing = addBubble("agent", '<span class="typing" role="status" aria-label="正在思考"><i></i><i></i><i></i></span>');
  setSubmitState();
  try {
    const r = await api("/api/chat", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ sid: CHAT.sid, message: msg, date: $("#date").value || null }),
    });
    CHAT.sid = r.sid; CHAT.turns = r.turns || []; CHAT.ready = !!r.ready;
    CHAT.missing = r.missing || []; CHAT.questions = r.questions || []; CHAT.needs = r.needs || null;
    CHAT.filled = r.filled || {};
    localStorage.setItem("chat_sid", r.sid);
    typing.remove();
    bindChips(addBubble("agent", replyHtml(r)));
  } catch (err) {
    typing.remove();
    addBubble("agent", "刚才那句我没听清。");
    fail(`追问没走通：${err.message}`);
  } finally {
    CHAT.busy = false;
    setSubmitState();
    updateSlots();
  }
}

// 改了起始日期就用最后那句重判一次：服务端对连续重复的消息不重复计入，只是拿新日期再跑一遍判定。
function reask() {
  if (CHAT.turns.length) sendChat(CHAT.turns[CHAT.turns.length - 1], { echo: false });
}

function greet() {
  addBubble("agent", "想去哪儿玩？一句话说清<b>出发地、目的地、几天、预算、想玩什么</b>，"
    + "缺什么我会接着问，问齐了才开始规划。");
}

async function startPlan() {
  if (!CHAT.ready || !CHAT.needs || !CHAT.turns.length || CHAT.busy) return;
  const offline = $("#offline").checked;
  const btn = $("#submit");
  const btnLabel = btn.querySelector("span");
  $("#error").hidden = true;
  $("#manifest").hidden = true;
  btn.disabled = true;
  btnLabel.textContent = offline ? "预演中…" : "规划中…";
  btn.classList.add("is-busy");
  lastStages = ["已提交，等待任务开始…"];
  setProgress(lastStages, 0);

  const started = performance.now();
  const tick = setInterval(() => setProgress(lastStages, (performance.now() - started) / 1000), 300);
  const poll = setInterval(async () => {
    try {
      const s = await api("/api/job/running");
      if (s.running && s.stages.length) lastStages = s.stages;
    } catch { /* 进度只是附加信息，拿不到就沿用上一条 */ }
  }, 1000);

  try {
    const res = await api("/api/plan", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        question: CHAT.turns[0], date: $("#date").value || null, offline,
        needs: CHAT.needs, turns: CHAT.turns.slice(1),
      }),
    });
    if (res.offline) { renderManifest(res); return; }
    if (res.clarify) {
      // 服务端说还没问齐（多半是标签页里缓存的旧脚本提交的）：退回未确认状态，接着问。
      CHAT.ready = false; CHAT.needs = res.clarify.needs || null;
      CHAT.missing = res.clarify.missing || []; CHAT.questions = res.clarify.questions || [];
      bindChips(addBubble("agent", replyHtml(res.clarify)));
      return;
    }
    renderPlan(res); show("plan");
  } catch (err) {
    fail(err.message);
  } finally {
    clearInterval(tick); clearInterval(poll);
    btnLabel.textContent = "开始规划";
    btn.classList.remove("is-busy");
    setSubmitState();
    $("#timer").hidden = true;
    lastStages = [];
    $("#progress").hidden = true;
    $("#progress").innerHTML = "";
  }
}

$("#chat-send").addEventListener("click", () => {
  const el = $("#chat-input");
  const v = el.value; el.value = "";
  sendChat(v);
});
$("#chat-input").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.isComposing) {
    e.preventDefault();
    const v = e.target.value; e.target.value = "";
    sendChat(v);
  }
});
$("#submit").addEventListener("click", startPlan);
$("#date").addEventListener("change", reask);
$("#chat-reset").addEventListener("click", () => {
  Object.assign(CHAT, { sid: null, turns: [], ready: false, missing: [], questions: [], needs: null, filled: {} });
  localStorage.removeItem("chat_sid");
  $("#chat-log").innerHTML = "";
  greet();
  setSubmitState();
  updateSlots();
});

(async function restoreChat() {
  const sid = localStorage.getItem("chat_sid");
  if (!sid) { greet(); return; }
  try {
    const r = await api(`/api/chat/${encodeURIComponent(sid)}`);
    CHAT.sid = sid; CHAT.turns = r.turns || []; CHAT.ready = !!r.ready;
    CHAT.missing = r.missing || []; CHAT.questions = r.questions || []; CHAT.needs = r.needs || null;
    CHAT.filled = r.filled || {};
    if (!CHAT.turns.length) { greet(); return; }
    CHAT.turns.forEach((t) => addBubble("me", esc(t)));
    bindChips(addBubble("agent", replyHtml(r)));
  } catch {
    localStorage.removeItem("chat_sid");
    greet();
  } finally {
    updateSlots();
  }
})();
setSubmitState();
updateSlots();

function renderManifest(m) {
  $("#manifest").hidden = false;
  $("#manifest-meta").textContent =
    `外部调用 0 次 ｜ 模型 ${m.llm_calls} 次（只为抽需求）｜ 目的地 ${m.needs.destination_city || "?"} ｜ ` +
    `命中 wiki ${m.wiki_pages.length} 页 ｜ 起始日 ${m.start_date}`;
  $("#manifest-list").innerHTML = m.planned_calls.map((c) =>
    `<li><b>${esc(c.tool)}</b><br><code>${esc(JSON.stringify(c.args))}</code></li>`).join("");
}

/* ------------------------------------------------------------------ 详情页 */

function stayMinutes(it) {
  const toMin = (t) => {
    const m = /^(\d{1,2}):(\d{2})$/.exec(String(t || "").trim());
    return m ? +m[1] * 60 + +m[2] : null;
  };
  const a = toMin(it.start_time), b = toMin(it.end_time);
  return a != null && b != null && b > a ? b - a : null;
}

function detailRows(it) {
  const rows = [];
  if (it.open_time) rows.push(["开放时间", esc(it.open_time)]);
  rows.push(["参考费用", it.cost == null ? '<span style="color:var(--warn)">待核实</span>'
    : `${Number(it.cost).toFixed(0)} 元`]);
  if (it.price_evidence) rows.push(["核价证据", `${esc(it.price_evidence.match_status || "待核实")}${it.price_evidence.query
    ? ` · ${esc(it.price_evidence.query)}` : ""}${it.price_evidence.snippet
    ? `<br>${esc(it.price_evidence.snippet)}` : ""}`]);
  if (it.requires_budget_check) rows.push(["预算状态", "该费用仍需核实并另行预留"]);
  const src = it.intro_source || it.price_source || it.source || "none";
  rows.push(["来源", `<b>${esc(src)}</b>${it.intro_source
    ? " ｜ 景点介绍据 wiki 原文生成" : ""}${it.location
    ? ` ｜ 坐标 ${Number(it.location.lng).toFixed(5)}, ${Number(it.location.lat).toFixed(5)}`
    : " ｜ 无坐标"}`]);
  if (it.path && it.path.length) rows.push(["实测折线", `${it.path.length} 个点`]);
  return rows.map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join("");
}

function photoBlock(it) {
  if (!it.photo) return "";
  return `<img src="${esc(it.photo)}" alt="" loading="lazy"
    onerror="this.replaceWith(Object.assign(document.createElement('div'),{className:'no-photo',textContent:'照片暂时加载不出来'}))">`;
}

function stopCard(it, i = 0) {
  const stay = stayMinutes(it);
  const editButtons = EDIT.enabled && it.item_id ? `<div class="edit-buttons">
    <button type="button" data-edit="up" data-id="${esc(it.item_id)}">上移</button>
    <button type="button" data-edit="down" data-id="${esc(it.item_id)}">下移</button>
    <button type="button" data-edit="remove" data-id="${esc(it.item_id)}">删除</button>
    ${(PLAN.edit_candidates || []).some(c => c.type === it.type && c.name !== it.name)
      ? `<select data-replace="${esc(it.item_id)}"><option value="">替换候选…</option>${PLAN.edit_candidates.filter(c => c.type === it.type && c.name !== it.name).map(c => `<option value="${esc(c.candidate_id)}">${esc(c.name)}</option>`).join("")}</select>` : ""}
  </div>` : "";
  const warn = !it.verified
    ? `<p class="stop-warning">待核实 · ${it.cost == null ? "金额没取到" : "依据为本次现查"}（来源 ${esc(it.source || "none")}）</p>`
    : "";
  const thumb = it.photo
    ? `<img class="thumb" src="${esc(it.photo)}" alt="" loading="lazy"
         onerror="this.remove()">` : "";
  return `<div class="stop" style="--d:${Math.min(i, 8)}">
    <div class="stop-when"><strong>${esc(it.start_time || "待定")}</strong>
      ${it.end_time ? `<span>${esc(it.end_time)}</span>` : ""}</div>
    <div class="stop-node ${esc(it.type)}" aria-hidden="true">${ICON[it.type] || ICON.attraction}</div>
    <div class="stop-card ${it.type === "meal" ? "is-meal" : ""}" data-toggle data-mk="${it.__i}"
         role="button" tabindex="0" aria-expanded="false"
         title="展开看照片、开放时间、评分与坐标；有坐标时顺带在地图上定位">
      <div class="stop-meta">
        <span>${KIND[it.type] || esc(it.type)}</span>
        <span class="tag ${it.verified ? "" : "unverified"}">${it.verified ? "已核实" : "待核实"}</span>
        ${stay ? `<span class="stay">建议停留 ${(stay / 60).toFixed(1)} 小时</span>` : ""}
      </div>
      <h4 class="stop-name">${esc(it.name)}</h4>
      ${editButtons}
      <div class="stop-row">${thumb}
        ${it.tip ? `<p class="stop-summary">${esc(it.tip)}</p>` : ""}
      </div>
      ${warn}
      <div class="detail">
        ${it.photo && it.type !== "transit" ? `<figure>${photoBlock(it)}</figure>`
          : (it.type === "transit" ? "" : `<figure><div class="no-photo">暂无景点照片</div></figure>`)}
        <dl>${detailRows(it)}</dl>
        ${it.transport ? `<p class="tips">${esc(it.transport)}</p>` : ""}
      </div>
    </div>
  </div>`;
}

function transferPill(it, i = 0) {
  const measured = Boolean(it.path && it.path.length);
  const text = it.transport || it.name || "";
  // transport 里常常已经写着"票5元"，再拼一次 cost 就成了"5元 · 5 元"。
  const dupCost = it.cost != null && /(\d+(?:\.\d+)?)\s*元/.test(text)
    && RegExp(`${Number(it.cost)}\\s*元`).test(text);
  const cost = it.cost == null || dupCost ? "" : ` · <b>${Number(it.cost).toFixed(0)}</b> 元`;
  return `<div class="stop" style="--d:${Math.min(i, 8)}"><div class="stop-when"><strong>${esc(it.start_time || "待定")}</strong></div>
    <div class="stop-node transit" aria-hidden="true">${ICON.transit}</div>
    <div class="transfer" data-mk="${it.__i}" title="点击在地图上画出这段实测路线">
      <span class="pill ${measured ? "measured" : ""}">${esc(text)}${cost}</span>
      <span class="pill">${measured ? `实测 ${it.path.length} 点折线`
        : (it.path_status === "cross_city" ? "城际段不实测折线" : "路线待实测")}</span>
      ${it.verified ? "" : '<span class="pill" style="color:var(--warn)">班次/票价待核实</span>'}
    </div>
  </div>`;
}

const EDIT = { enabled: false, original: null, operations: [] };

function renderBudget(p) {
  const box = $("#budget"), b = p.budget_summary;
  box.hidden = !b;
  if (!b) return;
  const names = { attractions: "景点", meals: "餐饮", lodging: "住宿", local_transport: "市内交通", intercity_transport: "城际交通" };
  const party = b.party_size || p.party_size || 1;
  box.innerHTML = `<h2>预算明细 <small>${party > 1 ? `${party} 人合计 · ` : ""}已知费用，不含待核实项</small></h2>
    <div class="budget-grid">${Object.entries(b.categories || {}).map(([k, v]) =>
      `<div><span>${names[k] || k}</span><b>¥${esc(v.known_subtotal)}</b>
       <small>${v.unknown_item_ids.length ? `${v.unknown_item_ids.length} 项待询价` : "金额齐全"}</small></div>`).join("")}</div>
    <p class="budget-total">已知至少 <b>¥${esc(b.known_total)}</b>${party > 1 ? `（${party} 人）` : ""} / 预算 ¥${esc(b.target || 0)}
    <span>另有 ${(b.unknown_item_ids || []).length} 项待询价</span></p>
    ${b.over_budget ? '<p class="quality-warning">已知费用已超过预算；待核实费用尚未计入。</p>' : ""}`;
}

function renderQuality(p) {
  const box = $("#quality"), issues = (p.quality || {}).issues || [];
  box.hidden = false;
  box.innerHTML = `<h2>行程校验 <small>${p.degraded ? "降级草案，不宜原样执行" : "未发现硬约束错误"}</small></h2><ul>${issues.map(i =>
    `<li><b>${i.severity === "error" ? "需处理" : "提示"}</b> ${esc(i.message)}</li>`).join("") || "<li>结构可解析；未知费用仍需预留。</li>"}</ul>`;
}

function setEditMode(enabled) {
  EDIT.enabled = enabled;
  EDIT.operations = [];
  $("#edit-plan").hidden = enabled;
  $("#save-plan").hidden = !enabled;
  $("#cancel-edit").hidden = !enabled;
  $("#edit-note").hidden = !enabled;
  if (enabled) EDIT.original = JSON.parse(JSON.stringify(PLAN));
  else if (EDIT.original) renderPlan(EDIT.original);
}

async function saveRevision() {
  if (!EDIT.operations.length) { setEditMode(false); return; }
  const p = await api(`/api/plans/${encodeURIComponent(PLAN.plan_id)}/revisions`, {
    method: "PUT", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ base_revision: PLAN.revision || 0, operations: EDIT.operations }),
  });
  EDIT.enabled = false;
  EDIT.original = null;
  renderPlan(p);
  setEditMode(false);
}

function bindPlanActions() {
  $("#edit-plan").addEventListener("click", () => { setEditMode(true); renderPlan(PLAN); });
  $("#cancel-edit").addEventListener("click", () => setEditMode(false));
  $("#days").addEventListener("change", (event) => {
    const select = event.target.closest("[data-replace]");
    if (!select || !EDIT.enabled || !select.value) return;
    const candidate = PLAN.edit_candidates.find(c => c.candidate_id === select.value);
    EDIT.operations.push({ op: "replace_item", item_id: select.dataset.replace, candidate });
    PLAN.days.forEach(d => d.timeline.forEach(item => {
      if (item.item_id === select.dataset.replace) Object.assign(item, candidate);
    }));
    renderPlan(PLAN);
  });
  $("#save-plan").addEventListener("click", () => saveRevision().catch(fail));
  $("#days").addEventListener("click", (event) => {
    const button = event.target.closest("[data-edit]");
    if (!button || !EDIT.enabled) return;
    event.stopPropagation();
    const id = button.dataset.id;
    if (button.dataset.edit === "remove") {
      EDIT.operations.push({ op: "remove_item", item_id: id });
      PLAN.days.forEach(d => { d.timeline = d.timeline.filter(i => i.item_id !== id); });
    } else {
      EDIT.operations.push({ op: "move_item", item_id: id, direction: button.dataset.edit });
      for (const d of PLAN.days) {
        const idx = d.timeline.findIndex(i => i.item_id === id);
        const to = idx + (button.dataset.edit === "up" ? -1 : 1);
        if (idx >= 0 && to >= 0 && to < d.timeline.length) {
          [d.timeline[idx], d.timeline[to]] = [d.timeline[to], d.timeline[idx]];
          break;
        }
      }
    }
    renderPlan(PLAN);
  });
}

function renderPlan(p) {
  const dash = (v) => (v == null || v === "" ? "—" : v);
  PLAN = p;
  const view = { ...p, items: [] };
  view.days = (p.days || []).map(d => ({ ...d, timeline: d.timeline.map(it => ({ ...it })) }));
  view.days.forEach((d) => d.timeline.forEach((it) => {
    it.__i = view.items.length;
    view.items.push(it);
  }));
  VIEW_MODEL = view;
  renderBudget(p);
  renderQuality(p);
  $("#plan-title").textContent = p.destination
    ? `${p.destination} ${p.days_count || ""} 日`.trim()
    : String(p.question || "方案").slice(0, 40);
  const range = p.start_date
    ? `${p.start_date}${p.end_date && p.end_date !== p.start_date ? ` – ${p.end_date}` : ""}`
    : "日期待定";
  $("#plan-meta").textContent =
    `${p.origin ? `${p.origin} → ` : ""}${dash(p.destination)} ｜ ${range} ｜ ` +
    `预算 ${p.budget_yuan ? `${Number(p.budget_yuan).toLocaleString("zh-CN")} 元` : "未给"}`;
  const s = p.sources || {};
  $("#plan-chips").innerHTML = [
    `<span class="chip">外部调用 ${esc(s.external_calls)} 次</span>`,
    `<span class="chip">模型 ${esc(s.llm_calls)} 轮</span>`,
    `<span class="chip">耗时 ${esc(s.seconds)} s</span>`,
    `<span class="chip">wiki ${esc((s.wiki_pages || []).length)} 页</span>`,
    `<span class="chip">${(s.failures || []).length ? `失败 ${s.failures.length} 次` : "外部调用全成功"}</span>`,
  ].join("");

  const wx = {};
  (p.weather_forecast || []).forEach((w) => { wx[w.date] = w; });

  $("#days").innerHTML = view.days.map((d) => {
    const stops = d.timeline.filter((i) => i.type !== "transit");
    const w = wx[d.date];
    return `<section class="day">
      <div class="day-head">
        <span class="day-index" aria-hidden="true">${String(d.day || 1).padStart(2, "0")}</span>
        <div class="day-head-main">
          <div class="day-title-row">
            <span class="dnum">第 ${esc(d.day)} 天</span>
            ${d.theme ? `<span class="dtheme">${esc(d.theme)}</span>` : ""}
          </div>
          <span class="dsub">${esc(d.date)} · ${stops.length} 个安排</span>
        </div>
        ${w ? `<span class="day-wx">${weatherIcon(w.day)}
          <span><b>${esc(w.day)}</b> / ${esc(w.night)} · ${esc(w.temp_range)}${w.wind ? ` · 风 ${esc(w.wind)}` : ""}</span></span>` : ""}
      </div>
      <div class="timeline">${d.timeline.map((it, i) =>
        it.type === "transit" ? transferPill(it, i) : stopCard(it, i)).join("")}</div>
    </section>`;
  }).join("");

  document.querySelectorAll("#days .transfer[data-mk]").forEach((row) => {
    row.addEventListener("click", () => focusItem(Number(row.dataset.mk)));
  });

  document.querySelectorAll("#days [data-toggle]").forEach((card) => {
    const toggle = () => {
      if (!card.querySelector(".detail")) return;
      const open = card.classList.toggle("open");
      card.setAttribute("aria-expanded", String(open));
    };
    const onActivate = () => {
      toggle();
      // 点卡片顺带在地图上定位这一站（有 location 或实测 path 才有意义）
      focusItem(Number(card.dataset.mk));
    };
    card.addEventListener("click", onActivate);
    card.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); onActivate(); }
    });
  });

  const deg = $("#degraded");
  deg.hidden = !p.degraded;
  if (p.degraded) {
    $("#degraded-reason").textContent = p.reason || "存在需处理的硬约束错误；这是降级草案，不宜原样执行";
    $("#degraded-text").textContent = p.markdown || "";
  }

  const fails = s.failures || [];
  $("#sources").innerHTML = `
    <h2>来源与用量</h2>
    <p class="meta">${esc(p.question || "")}</p>
    <h3>知识库命中页（可追溯，带 raw 快照）</h3>
    <ul class="src-chips">${(s.wiki_pages || []).map((x) => `<li>${esc(x)}</li>`).join("") || "<li>无</li>"}</ul>
    <h3>失败的外部调用（不静默吞）</h3>
    <ul class="${fails.length ? "fail" : ""}">${fails.length
      ? fails.map((f) => `<li>${esc(f.tool)} · ${esc(f.error_code)} · ${esc(f.error_msg)}<br><code>${esc(f.args)}</code></li>`).join("")
      : "<li>无</li>"}</ul>
    <h3>时效</h3>
    <p class="meta">${esc(p.weather_note || "")}。本次现查只反映查询时获得的信息；价格、班次与营业时间请按条目证据再次核实。</p>`;

  const hasGeo = (p.days || []).some((d) => d.timeline.some((i) => i.location
    || (i.path && i.path.length)));
  const box = $("#map-block");
  box.hidden = !hasGeo;
  if (hasGeo) {
    // 小屏默认收起：手机上时间线才是主角，地图想看再展开。
    const collapse = window.innerWidth <= 560;
    box.classList.toggle("collapsed", collapse);
    $("#map-toggle").textContent = collapse ? "展开" : "收起";
    $("#map-toggle").setAttribute("aria-expanded", String(!collapse));
    drawMap(view);                       // 地图已就绪就直接画
    if (!MAP.tried) ensureMap();      // 首次进入详情才拉 loader.js，别一开页就打外网
  }
}

/* ------------------------------------------------------------------ 地图块（M4） */

const MAP = { AMap: null, map: null, info: null, overlays: [], fitTargets: [],
  markerByIdx: {}, lineByIdx: {}, tried: false, ok: false };
const FIT_MAX_KM = 20;   // 离质心超过这个距离的站点不参与初始视野
let PLAN = null;   // 原始方案，导出/保存用；地图只读 VIEW_MODEL，不向原对象写字段。
let VIEW_MODEL = null;

function injectScript(src) {
  return new Promise((resolve, reject) => {
    const el = document.createElement("script");
    el.src = src;
    el.async = true;
    el.onload = resolve;
    el.onerror = () => reject(new Error(`脚本加载不出来：${src}`));
    document.head.appendChild(el);
  });
}

function withTimeout(promise, ms, label) {
  let timer;
  return Promise.race([
    promise.finally(() => clearTimeout(timer)),
    new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error(`${label}：${ms / 1000} 秒内没响应`)), ms);
    }),
  ]);
}

function mapNote(msg) { $("#map-note").textContent = msg; }

async function ensureMap() {
  if (MAP.tried) return MAP.ok;
  MAP.tried = true;                       // 只试一次：key 被白名单拒时别反复打网络
  mapNote("地图加载中…");
  try {
    const cfg = await api("/api/config");
    if (!cfg.amap_js_key) {
      mapNote("未配置 AMAP_JS_KEY（.env 的 AMAP_JS_KEY / AMAP_JS_SECURITY_CODE），地图块留空。");
      return false;
    }
    // 安全密钥必须在 loader 之前挂到 window 上，否则 2.0 会报 INVALID_USER_SCODE。
    window._AMapSecurityConfig = { securityJsCode: cfg.amap_js_security_code || "" };
    // key 不对时 AMapLoader.load 既不 resolve 也不 reject（实测停在"加载中"不动），必须自己超时。
    await withTimeout(injectScript("https://webapi.amap.com/loader.js"), 8000, "loader.js");
    const AMap = await withTimeout(
      window.AMapLoader.load({ key: cfg.amap_js_key, version: "2.0", plugins: ["AMap.Scale"] }),
      12000, "高德 SDK");
    MAP.AMap = AMap;
    MAP.map = new AMap.Map("map-canvas", { viewMode: "2D", zoom: 11, mapStyle: "amap://styles/whitesmoke" });
    MAP.map.addControl(new AMap.Scale());
    MAP.info = new AMap.InfoWindow({ offset: new AMap.Pixel(0, -30) });
    MAP.ok = true;
    mapNote("marker 出自条目 location，折线出自本次实测 path");
    if (VIEW_MODEL) drawMap(VIEW_MODEL);
    return true;
  } catch (err) {
    mapNote(`地图没起来：${err.message}（不影响下面的时间线）`);
    return false;
  }
}

function infoHtml(it) {
  return `<div class="iw"><b>${esc(it.name)}</b>
    <span>${esc(it.start_time || "")}${it.end_time ? `–${esc(it.end_time)}` : ""} ·
      ${KIND[it.type] || esc(it.type)}</span>
    <span>${it.cost == null ? "费用待核实" : `${Number(it.cost).toFixed(0)} 元`} ·
      ${it.verified ? "已核实" : "待核实"}（${esc(it.source || "none")}）</span>
    ${it.transport ? `<span>${esc(it.transport)}</span>` : ""}</div>`;
}

function focusItem(idx) {
  if (!MAP.ok || !VIEW_MODEL) return;
  const m = MAP.markerByIdx[idx];
  const line = MAP.lineByIdx[idx];
  if (m) {
    const pos = m.getPosition();
    MAP.map.panTo(pos);
    MAP.info.setContent(infoHtml(VIEW_MODEL.items[idx]));
    MAP.info.open(MAP.map, pos);
  } else if (line) {
    MAP.map.setFitView([line], false, [50, 50, 50, 50]);
  }
}

function overlayPoint(o) {
  const p = o.getPosition ? o.getPosition() : (o.getPath ? o.getPath()[0] : null);
  if (!p) return null;
  // AMap 的 LngLat 只保证 getLng/getLat，直接取 .lng 会拿到 undefined（算出 NaN 就整批走兜底）。
  const lng = Number(typeof p.getLng === "function" ? p.getLng() : p.lng);
  const lat = Number(typeof p.getLat === "function" ? p.getLat() : p.lat);
  return Number.isFinite(lng) && Number.isFinite(lat) ? [lng, lat] : null;
}

// 初始视野排除离群点：一份三日方案里 40 km 外的机场会把 zoom 拉到 9.85，
// 实测市中心与熊猫基地各自 4~5 个点叠在 11 px 内，只剩最上面那个看得见。
function pickFitTargets(overlays) {
  const pts = overlays.map(overlayPoint).filter(Boolean);
  if (pts.length < 3) return { kept: overlays.slice(), dropped: 0 };
  const med = (i) => pts.map((p) => p[i]).slice().sort((a, b) => a - b)[Math.floor(pts.length / 2)];
  const [mlng, mlat] = [med(0), med(1)];
  const kept = overlays.filter((o) => {
    const p = overlayPoint(o);
    if (!p) return true;
    const dx = (p[0] - mlng) * 111 * Math.cos((mlat * Math.PI) / 180);
    return Math.hypot(dx, (p[1] - mlat) * 111) <= FIT_MAX_KM;
  });
  return kept.length ? { kept, dropped: overlays.length - kept.length } : { kept: overlays.slice(), dropped: 0 };
}

function drawMap(p) {
  if (!MAP.ok) return;
  const AMap = MAP.AMap;
  MAP.map.remove(MAP.overlays);
  MAP.overlays = []; MAP.fitTargets = [];
  MAP.markerByIdx = {}; MAP.lineByIdx = {};
  let n = 0;
  (p.days || []).forEach((d) => d.timeline.forEach((it) => {
    const idx = it.__i;
    if (it.location) {
      const pos = [it.location.lng, it.location.lat];
      n += 1;
      const marker = new AMap.Marker({
        position: pos,
        content: `<div class="mk ${esc(it.type)}">${n}</div>`,
        anchor: "center",
        zIndex: 30,
      });
      marker.on("click", () => {
        MAP.info.setContent(infoHtml(it));
        MAP.info.open(MAP.map, pos);
      });
      MAP.map.add(marker);
      MAP.overlays.push(marker);
      MAP.markerByIdx[idx] = marker;
    }
    if (it.path && it.path.length > 1) {
      const path = it.path.map((c) => c.slice());
      // 先铺一条纸色底线再画赤陶色路线，折线在浅色底图上更清楚。
      const casing = new AMap.Polyline({
        path,
        strokeColor: "#fffdf8",
        strokeWeight: 10,
        strokeOpacity: 1,
        lineJoin: "round",
        zIndex: 20,
      });
      const line = new AMap.Polyline({
        path,
        strokeColor: "#bf5b3b",
        strokeWeight: 4.5,
        strokeOpacity: .9,
        lineJoin: "round",
        showDir: true,
        bubble: true,
        zIndex: 21,
      });
      MAP.map.add(casing);
      MAP.map.add(line);
      casing.__casing = true;          // 只用于描边，视野拟合时不重复算一次
      MAP.overlays.push(casing, line);
      MAP.lineByIdx[idx] = line;
    }
  }));
  const fit = pickFitTargets(MAP.overlays.filter((o) => !o.__casing));
  MAP.fitTargets = fit.kept;
  if (MAP.fitTargets.length) MAP.map.setFitView(MAP.fitTargets, false, [46, 46, 46, 46]);
  mapNote(`${n} 个 marker ｜ ${Object.keys(MAP.lineByIdx).length} 条实测折线`
    + (fit.dropped ? `｜ 视野按 ${FIT_MAX_KM} km 内的站点算，${fit.dropped} 个远点没框进来` : ""));
}

$("#map-toggle").addEventListener("click", () => {
  const box = $("#map-block");
  const collapsed = box.classList.toggle("collapsed");
  const btn = $("#map-toggle");
  btn.textContent = collapsed ? "展开" : "收起";
  btn.setAttribute("aria-expanded", String(!collapsed));
  // 收起时容器是 display:none，零尺寸下 setFitView 算不出视野；
  // 所以必须在展开之后先 resize 再重算一次，否则地图会停在错的缩放上。
  if (!collapsed && MAP.map) {
    setTimeout(() => {
      MAP.map.resize();
      if (MAP.fitTargets.length) MAP.map.setFitView(MAP.fitTargets, false, [46, 46, 46, 46]);
    }, 30);
  }
});

/* ------------------------------------------------------------------ 历史页 */

async function loadHistory() {
  show("history");
  $("#history-meta").textContent = "加载中…";
  try {
    const { plans, total } = await api("/api/plans");
    $("#history-meta").textContent = `共 ${total ?? plans.length} 份，列出最近 ${plans.length} 份`;
    $("#history-list").innerHTML = plans.length ? plans.map((r, i) => `
      <li style="--d:${Math.min(i, 8)}">
        <a class="hcard" href="#" data-id="${esc(r.plan_id)}">
          <span class="hc-kicker">TRIP / ${r.days_count ? `${esc(r.days_count)} DAYS` : "PLAN"}</span>
          <span class="dest">${esc(r.destination || r.plan_id)}</span>
          <span class="hc-dates">${esc(r.start_date || "日期待定")}${r.end_date ? ` → ${esc(r.end_date)}` : ""}</span>
          <span class="hc-stats">
            ${r.external_calls != null ? `<span>外部调用 ${esc(r.external_calls)}</span>` : ""}
            ${r.seconds != null ? `<span>${esc(r.seconds)} s</span>` : ""}
            ${r.degraded ? "<span>结构化降级</span>" : ""}
          </span>
          <span class="hc-foot">${esc(fmtWhen(r.created))}${r.error ? ` ｜ ${esc(r.error)}` : ""}</span>
          <span class="hc-arrow" aria-hidden="true">→</span>
        </a>
      </li>`).join("") : `
      <li class="empty-state">
        <span class="empty-art" aria-hidden="true">
          <svg viewBox="0 0 64 64" fill="none" stroke="currentColor" stroke-width="1.6">
            <circle cx="32" cy="32" r="25" stroke-dasharray="3 4"/>
            <path d="M32 18 35.5 28.5 46 32 35.5 35.5 32 46 28.5 35.5 18 32 28.5 28.5Z"/>
          </svg>
        </span>
        <b>还没有落盘的方案</b>
        先把第一道题跑出来，方案会留在这里。
        <div style="margin-top:12px"><button class="ghost" type="button" data-goto="input">去新规划</button></div>
      </li>`;
    $("#history-list").querySelectorAll("a[data-id]").forEach((a) => {
      a.addEventListener("click", async (e) => {
        e.preventDefault();
        try { renderPlan(await api(`/api/plans/${encodeURIComponent(a.dataset.id)}`)); show("plan"); }
        catch (err) { fail(err.message); show("input"); }
      });
    });
    const go = $("#history-list").querySelector("[data-goto]");
    if (go) go.addEventListener("click", () => show("input"));
  } catch (err) {
    $("#history-meta").textContent = `读不动：${err.message}`;
  }
}

document.querySelectorAll(".tab").forEach((b) => {
  b.addEventListener("click", () => (b.dataset.view === "history" ? loadHistory() : show("input")));
});
$(".back").addEventListener("click", () => show("input"));
bindPlanActions();

show("input");
