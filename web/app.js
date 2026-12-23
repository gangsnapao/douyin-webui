/* 抖音下载台 · 前端逻辑（原生 JS，无构建依赖） */
"use strict";

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const state = {
  tasks: [],
  summary: {}, historyPage: 1, historyPages: 0, historyTotal: 0,
  historyStatus: "history", taskQuery: "", selected: new Set(),
  taskRefreshInFlight: false, taskRefreshPending: false, taskRefreshFailures: 0,
  subscriptionRefreshInFlight: false, subscriptionRefreshPending: false,
  subscriptionPollTimer: null, subscriptionRefreshFailures: 0,
  subscriptions: [],
  health: null, healthPollTimer: null, healthRefreshInFlight: false,
  healthRefreshPending: false, healthRefreshFailures: 0,
  seenWarnings: new Set(),
  settings: null,
  openLogs: new Set(),
  openFiles: new Set(),
  filesCache: new Map(),
  deleteTarget: null,
  completedOpen: false,
  subscriptionsOpen: false,
  currentPage: "download",
  pollTimer: null,
};
let tokenPrompt = null;

function getApiToken() {
  return sessionStorage.getItem("webui_api_token") || "";
}

async function requestApiToken() {
  if (tokenPrompt) return tokenPrompt;
  tokenPrompt = Promise.resolve().then(() => {
    const value = window.prompt("此 WebUI 需要 API Bearer token：", getApiToken());
    if (value === null || !value.trim()) return "";
    sessionStorage.setItem("webui_api_token", value.trim());
    return value.trim();
  }).finally(() => { tokenPrompt = null; });
  return tokenPrompt;
}

const STATUS_LABEL = {
  queued: "排队中",
  running: "进行中",
  success: "已完成",
  partial: "部分完成",
  failed: "失败",
  cancelled: "已取消",
  interrupted: "中断",
};

const MODE_LABEL = { post: "作品", like: "点赞", collect: "收藏", mix: "合集", music: "音乐", collectmix: "收藏夹" };

/* ---------------- 工具 ---------------- */
function escapeHtml(value) {
  const map = {
    "&": "\u0026amp;",
    "<": "\u0026lt;",
    ">": "\u0026gt;",
    '"': "\u0026quot;",
    "'": "\u0026#39;",
  };
  return String(value ?? "").replace(/[&<>"']/g, (ch) => map[ch]);
}

function formatBytes(bytes) {
  const n = Number(bytes) || 0;
  if (n < 1024) return n + " B";
  const units = ["KB", "MB", "GB", "TB"];
  let value = n / 1024;
  let i = 0;
  while (value >= 1024 && i < units.length - 1) { value /= 1024; i += 1; }
  return value.toFixed(value >= 100 ? 0 : 1) + " " + units[i];
}

function formatTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const pad = (x) => String(x).padStart(2, "0");
  return `${d.getMonth() + 1}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function extractUrls(text) {
  const found = String(text || "").match(/https?:\/\/[^\s"'<>\\]+/g) || [];
  const cleaned = [];
  for (let url of found) {
    url = url.replace(/[.,;:!?)\]}。，；：！？）】》]+$/, "");
    if (url && !cleaned.includes(url)) cleaned.push(url);
  }
  return cleaned;
}

function toast(message, type = "") {
  const box = $("#toasts");
  const el = document.createElement("div");
  el.className = "toast" + (type ? " " + type : "");
  el.textContent = message;
  box.appendChild(el);
  setTimeout(() => el.remove(), 3800);
}

/* ---------------- 博主订阅 ---------------- */
function renderSubscriptions(items = state.subscriptions) {
  const list = $("#subscription-list");
  const toggle = $("#subscription-toggle");
  const count = $("#subscription-count");
  if (!list) return;
  if (count) count.textContent = String(items.length);
  if (!items.length) {
    state.subscriptionsOpen = false;
    list.innerHTML = `<div class="subscription-empty">还没有订阅博主</div>`;
    if (toggle) {
      toggle.disabled = true;
      toggle.setAttribute("aria-expanded", "false");
    }
    list.classList.add("hidden");
    return;
  }
  const visible = state.subscriptionsOpen;
  if (toggle) {
    toggle.disabled = false;
    toggle.setAttribute("aria-expanded", visible ? "true" : "false");
    toggle.querySelector(".toggle-chevron").textContent = visible ? "⌃" : "⌄";
  }
  list.classList.toggle("hidden", !visible);
  list.innerHTML = items.map((item) => {
    const enabled = item.enabled !== false;
    const next = item.next_run_at ? formatTime(item.next_run_at) : "待调度";
    const last = item.last_run_at ? formatTime(item.last_run_at) : "尚未抓取";
    return `<div class="subscription-row" data-subscription-id="${escapeHtml(item.id)}">
      <div class="subscription-main">
        <strong>${escapeHtml(item.nickname || item.sec_uid || "未知博主")}</strong>
        <span class="hint-inline">每 ${Number(item.interval_minutes || 60)} 分钟 · 下次 ${escapeHtml(next)} · 上次 ${escapeHtml(last)}</span>
        ${item.last_error ? `<span class="subscription-error">${escapeHtml(item.last_error)}</span>` : ""}
        ${item.alert ? `<span class="subscription-error">${escapeHtml(item.alert)}</span>` : ""}
      </div>
      <div class="subscription-actions">
         <button class="btn small ghost" data-sub-act="toggle">${enabled ? "暂停" : "启用"}</button>
         <button class="btn small ghost" data-sub-act="edit">间隔</button>
        <button class="btn small ghost" data-sub-act="run">立即抓取</button>
        <button class="btn small danger" data-sub-act="delete">删除</button>
      </div>
    </div>`;
  }).join("");
}

async function refreshSubscriptions() {
  if (state.subscriptionRefreshInFlight) {
    state.subscriptionRefreshPending = true;
    return;
  }
  state.subscriptionRefreshInFlight = true;
  try {
    do {
      state.subscriptionRefreshPending = false;
      try {
        const data = await api("/api/subscriptions");
        state.subscriptions = data.subscriptions || [];
        state.subscriptionRefreshFailures = 0;
        renderSubscriptions();
      } catch (err) {
        state.subscriptionRefreshFailures = Math.min(state.subscriptionRefreshFailures + 1, 3);
        console.error(err);
      }
    } while (state.subscriptionRefreshPending);
  } finally {
    state.subscriptionRefreshInFlight = false;
    scheduleSubscriptionsPoll();
  }
}

function scheduleSubscriptionsPoll() {
  clearTimeout(state.subscriptionPollTimer);
  const normalDelay = document.hidden ? 60000 : 30000;
  const failureDelay = state.subscriptionRefreshFailures
    ? Math.min(30000 * (2 ** (state.subscriptionRefreshFailures - 1)), 120000)
    : 0;
  const delay = Math.max(normalDelay, failureDelay);
  state.subscriptionPollTimer = setTimeout(refreshSubscriptions, delay);
}

async function submitSubscription(event) {
  event.preventDefault();
  const url = $("#subscription-url").value.trim();
  const interval = Number($("#subscription-interval").value || 60);
  if (!url) {
    toast("请填写博主主页或作品链接", "err");
    return;
  }
  const btn = $("#btn-subscribe");
  btn.disabled = true;
  btn.textContent = "解析中…";
  try {
    await api("/api/subscriptions", {
      method: "POST",
      body: JSON.stringify({ url, interval_minutes: interval, enabled: true }),
    });
    $("#subscription-url").value = "";
    toast("订阅已添加，首次抓取已排队", "ok");
    await Promise.all([refreshSubscriptions(), refreshTasks()]);
  } catch (err) {
    toast("添加订阅失败：" + err.message, "err");
  } finally {
    btn.disabled = false;
    btn.textContent = "添加订阅";
  }
}

async function subscriptionAction(event) {
  const btn = event.target.closest("button[data-sub-act]");
  if (!btn) return;
  const row = btn.closest("[data-subscription-id]");
  const id = row?.dataset.subscriptionId;
  const item = state.subscriptions.find((entry) => entry.id === id);
  if (!id || !item) return;
  try {
    if (btn.dataset.subAct === "delete") {
      if (!window.confirm(`确定取消订阅「${item.nickname || item.sec_uid}」吗？`)) return;
      await api(`/api/subscriptions/${encodeURIComponent(id)}`, { method: "DELETE" });
      toast("订阅已删除", "ok");
    } else if (btn.dataset.subAct === "edit") {
      const value = window.prompt("新的抓取间隔（分钟，5–10080）：", String(item.interval_minutes || 60));
      if (value === null) return;
      const interval = Number(value);
      if (!Number.isInteger(interval) || interval < 5 || interval > 10080) {
        toast("间隔必须是 5–10080 的整数分钟", "err");
        return;
      }
      await api(`/api/subscriptions/${encodeURIComponent(id)}`, {
        method: "PATCH", body: JSON.stringify({ interval_minutes: interval }),
      });
      toast("抓取间隔已更新", "ok");
    } else if (btn.dataset.subAct === "run") {
      await api(`/api/subscriptions/${encodeURIComponent(id)}/run`, { method: "POST" });
      toast("已开始抓取更新", "ok");
    } else {
      await api(`/api/subscriptions/${encodeURIComponent(id)}`, {
        method: "PATCH",
        body: JSON.stringify({ enabled: item.enabled === false }),
      });
      toast(item.enabled === false ? "订阅已启用" : "订阅已暂停", "ok");
    }
    await Promise.all([refreshSubscriptions(), refreshTasks()]);
  } catch (err) {
    toast("订阅操作失败：" + err.message, "err");
  }
}

async function api(path, options = {}) {
  const headers = { "Content-Type": "application/json", ...(options.headers || {}) };
  let token = getApiToken();
  if (token) headers.Authorization = `Bearer ${token}`;
  let res = await fetch(path, { ...options, headers });
  if (res.status === 401) {
    sessionStorage.removeItem("webui_api_token");
    token = await requestApiToken();
    if (!token) throw new Error("需要 API Bearer token 才能访问");
    headers.Authorization = `Bearer ${token}`;
    res = await fetch(path, { ...options, headers });
  }
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const body = await res.json();
      detail = body.detail || detail;
    } catch (_) { /* 保留状态文本 */ }
    throw new Error(detail);
  }
  return res.json();
}

async function openTaskFile(link) {
  const preview = link.dataset.filePreview === "1";
  const previewWindow = preview ? window.open("about:blank", "_blank") : null;
  if (previewWindow) previewWindow.opener = null;
  try {
    const headers = {};
    const token = getApiToken();
    if (token) headers.Authorization = `Bearer ${token}`;
    let response = await fetch(link.href, { headers });
    if (response.status === 401) {
      sessionStorage.removeItem("webui_api_token");
      const newToken = await requestApiToken();
      if (!newToken) throw new Error("需要 API Bearer token 才能访问");
      response = await fetch(link.href, { headers: { Authorization: `Bearer ${newToken}` } });
    }
    if (!response.ok) throw new Error(`文件请求失败（${response.status}）`);
    const objectUrl = URL.createObjectURL(await response.blob());
    if (preview && previewWindow) previewWindow.location.href = objectUrl;
    else {
      const anchor = document.createElement("a");
      anchor.href = objectUrl;
      anchor.download = decodeURIComponent(link.href.split("path=")[1]?.split("&")[0] || "download").split("/").pop();
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
    }
    setTimeout(() => URL.revokeObjectURL(objectUrl), 60000);
  } catch (err) {
    if (previewWindow) previewWindow.close();
    toast("文件请求失败：" + err.message, "err");
  }
}

/* ---------------- 顶部状态 ---------------- */
async function refreshHealth() {
  if (state.healthRefreshInFlight) {
    state.healthRefreshPending = true;
    return;
  }
  state.healthRefreshInFlight = true;
  try {
    do {
      state.healthRefreshPending = false;
      try {
        const health = await api("/api/health");
        state.health = health;
        state.healthRefreshFailures = 0;
        for (const warning of health.data_warnings || []) {
          if (!state.seenWarnings.has(warning)) {
            state.seenWarnings.add(warning);
            toast(warning, "err");
          }
        }

        const enginePill = $("#pill-engine");
        enginePill.title = health.insecure ? "未配置 API token，仅限可信内网使用" : "API 认证已启用";
        if (!health.engine && !health.insecure) {
          enginePill.className = "pill";
          enginePill.textContent = "等待认证";
          continue;
        }
        if (health.engine && health.engine.ok) {
          enginePill.className = "pill ok";
          enginePill.textContent = "引擎就绪" + (health.engine.version ? " v" + health.engine.version : "");
        } else {
          enginePill.className = "pill bad";
          enginePill.textContent = "引擎不可用";
          enginePill.title = (health.engine && health.engine.error) || "";
        }

        const cookiePill = $("#pill-cookie");
        const cookie = health.cookie || {};
        if (cookie.valid) {
          cookiePill.className = "pill ok";
          cookiePill.textContent = `Cookie 已登录 (${cookie.count})`;
          $("#cookie-warn").classList.add("hidden");
        } else if (cookie.set) {
          cookiePill.className = "pill warn";
          cookiePill.textContent = "Cookie 不完整";
          $("#cookie-warn").classList.remove("hidden");
        } else {
          cookiePill.className = "pill warn";
          cookiePill.textContent = "Cookie 未设置";
          $("#cookie-warn").classList.remove("hidden");
        }
      } catch (err) {
        state.healthRefreshFailures = Math.min(state.healthRefreshFailures + 1, 3);
        const enginePill = $("#pill-engine");
        enginePill.className = "pill bad";
        enginePill.textContent = "服务未连接";
      }
    } while (state.healthRefreshPending);
  } finally {
    state.healthRefreshInFlight = false;
    scheduleHealthPoll();
  }
}

function scheduleHealthPoll() {
  clearTimeout(state.healthPollTimer);
  const normalDelay = document.hidden ? 60000 : 30000;
  const failureDelay = state.healthRefreshFailures
    ? Math.min(30000 * (2 ** (state.healthRefreshFailures - 1)), 120000)
    : 0;
  const delay = Math.max(normalDelay, failureDelay);
  state.healthPollTimer = setTimeout(refreshHealth, delay);
}

/* ---------------- 任务列表 ---------------- */
function displayCounts(task) {
  const counts = task.counts || {};
  const progress = task.progress || {};
  return {
    total: (counts.total || 0) + (progress.item_done || 0),
    success: (counts.success || 0) + (progress.success || 0),
    failed: (counts.failed || 0) + (progress.failed || 0),
    skipped: (counts.skipped || 0) + (progress.skipped || 0),
  };
}

function renderMeter(task) {
  const progress = task.progress || {};
  const counts = displayCounts(task);
  const total = progress.item_total || 0;
  const done = progress.item_done || 0;
  let percent = 0;
  let indeterminate = false;
  if (total > 0) {
    percent = Math.min(100, Math.round((done / total) * 100));
  } else if (counts.total > 0) {
    percent = Math.min(100, Math.round(((counts.success + counts.failed + counts.skipped) / counts.total) * 100));
  } else if (task.status === "running") {
    indeterminate = true;
  } else if (task.status === "success") {
    percent = 100;
  }
  return `
    <div class="meter${indeterminate ? " indeterminate" : ""}" role="progressbar"
      aria-valuenow="${percent}" aria-valuemin="0" aria-valuemax="100">
      <div class="fill" style="width:${percent}%"></div>
      <div class="ticks"></div>
    </div>
    <div class="counts">
      <span>总计 <b>${counts.total}</b></span>
      <span class="c-ok">成功 <b>${counts.success}</b></span>
      <span class="c-fail">失败 <b>${counts.failed}</b></span>
      <span class="c-skip">跳过 <b>${counts.skipped}</b></span>
      ${total > 0 ? `<span>当前阶段 ${done}/${total}</span>` : ""}
    </div>`;
}

function renderTask(task) {
  const status = task.status || "queued";
  const counts = displayCounts(task);
  const modes = (task.modes || []).map((m) =>
    `<span class="mode-tag ${escapeHtml(m)}">${escapeHtml(MODE_LABEL[m] || m)}</span>`
  ).join(" ");
  const numberText = task.number > 0 ? `每类上限 ${task.number}` : "全部下载";
  const progress = task.progress || {};
  const stepLine = status === "running" || status === "queued"
    ? `<div class="step-line"><b>${escapeHtml(progress.step || "准备中")}</b>${progress.detail ? " · " + escapeHtml(progress.detail) : ""}</div>`
    : "";
  const chips = (task.steps || []).map((s) => `
    <span class="step-chip s-${escapeHtml(s.status || "")}">
      <span class="dot"></span>${escapeHtml(s.name || "")} · ${s.counts ? s.counts.success : 0} 成功
    </span>`).join("");
  const errorBlock = task.error
    ? `<div class="task-error">${escapeHtml(task.error)}${task.incomplete_reason ? "<br>" + escapeHtml(task.incomplete_reason) : ""}</div>`
    : (task.incomplete_reason ? `<div class="task-error">${escapeHtml(task.incomplete_reason)}</div>` : "");

  const logsOpen = state.openLogs.has(task.id);
  const filesOpen = state.openFiles.has(task.id);

  const logView = logsOpen
    ? `<div class="log-view"><pre>${escapeHtml((task.log || []).join("\n") || "暂无日志")}</pre></div>`
    : "";

  const files = state.filesCache.get(task.id);
  let filesView = "";
  if (filesOpen) {
    if (files === undefined) {
      filesView = `<div class="files-view"><div class="files-note">加载中…</div></div>`;
    } else if (!files.length) {
      filesView = `<div class="files-view"><div class="files-note">任务文件夹里还没有文件</div></div>`;
    } else {
      const visibleFiles = files.filter((f) => !/主页截图\.(?:png|jpe?g)$/i.test(String(f.path || "")));
      if (!visibleFiles.length) {
        filesView = `<div class="files-view"><div class="files-note">任务文件夹里暂无可展示的媒体文件</div></div>`;
      } else {
        const rows = visibleFiles.map((f) => `
        <div class="file-row">
          <span class="name" title="${escapeHtml(f.path)}">${escapeHtml(f.path)}</span>
          <span class="size">${formatBytes(f.size)}</span>
          ${f.is_video ? `<a class="btn small ghost" href="/api/tasks/${encodeURIComponent(task.id)}/file?path=${encodeURIComponent(f.path)}" data-file-preview="1">预览</a>` : ""}
          <a class="btn small ghost" href="/api/tasks/${encodeURIComponent(task.id)}/file?path=${encodeURIComponent(f.path)}&download=1" data-file-download="1">下载</a>
        </div>`).join("");
        filesView = `<div class="files-view">${rows}</div>`;
      }
    }
  }

  const canCancel = status === "running" || status === "queued";
  const canRetry = ["failed", "partial", "cancelled", "interrupted"].includes(status);

  return `
    <article class="task-card status-${escapeHtml(status)}" data-id="${escapeHtml(task.id)}">
      <label><input type="checkbox" data-select-task="${escapeHtml(task.id)}" ${state.selected.has(task.id) ? "checked" : ""}> 选择此任务</label>
      <div class="task-top">
        <span class="task-id">${escapeHtml(task.id)}</span>
        <h3>${escapeHtml(task.name || "未命名任务")}</h3>
        <span class="badge st-${escapeHtml(status)}">${STATUS_LABEL[status] || status}</span>
      </div>
      <div class="task-meta">
        <span>${formatTime(task.created_at)}</span>
        <span>${modes || "<span class='mode-tag post'>未知</span>"}</span>
        <span>${numberText}</span>
        ${(task.urls || []).length > 1 ? `<span>${task.urls.length} 个链接</span>` : ""}
      </div>
      <div class="folder-row">
        <code title="${escapeHtml(task.folder)}">${escapeHtml(task.folder)}</code>
        <button class="btn small ghost" data-act="copy-folder">复制路径</button>
      </div>
      ${renderMeter(task)}
      ${stepLine}
      ${chips ? `<div class="step-chips">${chips}</div>` : ""}
      ${errorBlock}
      <div class="task-actions">
        <button class="btn small ghost" data-act="toggle-log">${logsOpen ? "收起日志" : "查看日志"}</button>
        <button class="btn small ghost" data-act="toggle-files">${filesOpen ? "收起文件" : "查看文件"}</button>
        ${canCancel ? `<button class="btn small ghost" data-act="cancel">取消任务</button>` : ""}
        ${canRetry ? `<button class="btn small primary" data-act="retry">重新提交</button>` : ""}
        <button class="btn small ghost" data-act="delete">删除</button>
      </div>
      ${logView}
      ${filesView}
    </article>`;
}

function renderTasks() {
  const tasks = state.tasks;
  const activeTasks = tasks.filter((task) => task.status === "running" || task.status === "queued");
  const completedTasks = tasks.filter((task) => task.status !== "running" && task.status !== "queued");

  const activeList = $("#active-task-list");
  const completedList = $("#completed-task-list");
  activeList.innerHTML = activeTasks.map(renderTask).join("");
  completedList.innerHTML = completedTasks.map(renderTask).join("");

  $("#empty-state").classList.toggle("hidden", tasks.length > 0);
  $("#active-empty").classList.toggle("hidden", activeTasks.length > 0 || tasks.length === 0);

  const completedToggle = $("#completed-toggle");
  const completedVisible = state.completedOpen && completedTasks.length > 0;
  completedList.classList.toggle("hidden", !completedVisible);
  $("#completed-empty").classList.toggle("hidden", !state.completedOpen || completedTasks.length > 0);
  completedToggle.disabled = completedTasks.length === 0;
  completedToggle.setAttribute("aria-expanded", completedVisible ? "true" : "false");
  completedToggle.querySelector(".toggle-chevron").textContent = completedVisible ? "⌃" : "⌄";
  $("#active-tasks-count").textContent = activeTasks.length ? `${activeTasks.length} 个` : "暂无";
  $("#completed-tasks-count").textContent = String(state.historyTotal);
  $("#history-page").textContent = `第 ${state.historyPage} / ${state.historyPages || 1} 页 · 匹配 ${state.historyTotal} 条`;
  $("#history-prev").disabled = state.historyPage <= 1;
  $("#history-next").disabled = state.historyPage >= state.historyPages;
  $("#selected-count").textContent = `已选 ${state.selected.size}`;

  const running = state.summary.running || 0;
  const queued = state.summary.queued || 0;
  const navCount = $("#nav-active-count");
  navCount.textContent = String(running + queued);
  navCount.classList.toggle("hidden", running + queued === 0);
  $("#tasks-summary").innerHTML = `
    <span>全部任务 <b>${state.summary.total || 0}</b></span>
    <span>进行中 <b>${running}</b></span>
    <span>排队 <b>${queued}</b></span>
    <span>历史 <b>${state.summary.history || 0}</b></span>`;
}

function setPage(name, updateHash = true) {
  const page = ["download", "subscriptions", "tasks"].includes(name) ? name : "download";
  state.currentPage = page;
  $$(".page-tab").forEach((tab) => {
    const selected = tab.dataset.page === page;
    tab.classList.toggle("active", selected);
    if (selected) tab.setAttribute("aria-current", "page");
    else tab.removeAttribute("aria-current");
  });
  $$(".page-view").forEach((view) => {
    const selected = view.id === `page-${page}`;
    view.hidden = !selected;
    view.classList.toggle("active", selected);
  });
  if (updateHash && window.location.hash !== `#${page}`) {
    window.history.replaceState(null, "", `#${page}`);
  }
  if (page === "tasks") refreshTasks();
  if (page === "subscriptions") refreshSubscriptions();
}

async function refreshTasks() {
  if (state.taskRefreshInFlight) {
    state.taskRefreshPending = true;
    return;
  }
  state.taskRefreshInFlight = true;
  try {
    do {
      state.taskRefreshPending = false;
      try {
        const params = new URLSearchParams({page: state.historyPage, page_size: 25, status: state.historyStatus, q: state.taskQuery});
        const data = await api(`/api/tasks?${params}`);
        const active = [];
        for (let page = 1; ; page++) {
          const part = await api(`/api/tasks?status=active&page_size=200&page=${page}`);
          active.push(...part.tasks);
          if (!part.has_next) break;
        }
        state.summary = data.summary || {};
        state.historyPages = data.pages;
        state.historyTotal = data.total;
        if (state.historyPage > Math.max(1, data.pages)) {
          state.historyPage = Math.max(1, data.pages);
          state.taskRefreshPending = true;
          continue;
        }
        state.tasks = [...active, ...(data.tasks || [])];
        renderTasks();
        state.taskRefreshFailures = 0;
      } catch (err) {
        state.taskRefreshFailures = Math.min(state.taskRefreshFailures + 1, 5);
        console.error(err);
      }
    } while (state.taskRefreshPending);
  } finally {
    state.taskRefreshInFlight = false;
    schedulePoll();
  }
}

function schedulePoll() {
  clearTimeout(state.pollTimer);
  const active = (state.summary.running || 0) + (state.summary.queued || 0);
  const normalDelay = document.hidden || state.currentPage !== "tasks" ? 30000 : active ? 2500 : 12000;
  const failureDelay = state.taskRefreshFailures ? Math.min(5000 * (2 ** (state.taskRefreshFailures - 1)), 60000) : 0;
  state.pollTimer = setTimeout(refreshTasks, Math.max(normalDelay, failureDelay));
}

/* ---------------- 文件 / 日志 ---------------- */
async function toggleFiles(taskId) {
  if (state.openFiles.has(taskId)) {
    state.openFiles.delete(taskId);
    renderTasks();
    return;
  }
  state.openFiles.add(taskId);
  renderTasks();
  try {
    const data = await api(`/api/tasks/${encodeURIComponent(taskId)}/files`);
    state.filesCache.set(taskId, data.files || []);
    if (data.truncated) {
      const limit = data.truncated_reason === "file_limit" ? "文件数量达到 5,000 项" : "扫描项达到 20,000 项";
      toast(`文件列表已截断：${limit}（已扫描 ${data.scanned || 0} 项）`, "warn");
    }
  } catch (err) {
    state.filesCache.set(taskId, []);
    toast("文件列表加载失败：" + err.message, "err");
  }
  renderTasks();
}

function toggleLog(taskId) {
  if (state.openLogs.has(taskId)) state.openLogs.delete(taskId);
  else state.openLogs.add(taskId);
  renderTasks();
}

/* ---------------- 新建任务 ---------------- */
function updateUrlHint() {
  const urls = extractUrls($("#input-text").value);
  const hint = $("#url-hint");
  if (urls.length) {
    hint.textContent = `已识别 ${urls.length} 个链接`;
    hint.classList.remove("warn");
  } else {
    hint.textContent = "尚未识别到链接";
    hint.classList.remove("warn");
  }
}

async function submitTask(event) {
  event.preventDefault();
  const text = $("#input-text").value.trim();
  const modes = $$('input[name="mode"]:checked').map((el) => el.value);
  const number = Number($("#input-number").value || 0);
  const name = $("#input-name").value.trim();

  if (!modes.length) {
    toast("请至少选择一种下载范围", "err");
    return;
  }
  const hasRegular = modes.some((m) => ["post", "like", "mix", "music"].includes(m));
  if (hasRegular && !extractUrls(text).length) {
    toast("请粘贴要下载的抖音主页链接或收藏夹链接", "err");
    return;
  }

  const btn = $("#btn-submit");
  btn.disabled = true;
  btn.textContent = "提交中…";
  try {
    await api("/api/tasks", {
      method: "POST",
      body: JSON.stringify({ text, modes, number, name }),
    });
    toast("任务已创建，开始下载", "ok");
    $("#input-text").value = "";
    $$('input[name="mode"]').forEach((input) => { input.checked = input.value === "post"; });
    updateUrlHint();
    await refreshTasks();
  } catch (err) {
    toast("提交失败：" + err.message, "err");
  } finally {
    btn.disabled = false;
    btn.textContent = "开始下载";
  }
}

/* ---------------- 任务操作 ---------------- */
async function cancelTask(taskId) {
  try {
    await api(`/api/tasks/${encodeURIComponent(taskId)}/cancel`, { method: "POST" });
    toast("已发送取消请求", "ok");
    await refreshTasks();
  } catch (err) {
    toast("取消失败：" + err.message, "err");
  }
}

function openDeleteDialog(taskId) {
  const task = state.tasks.find((t) => t.id === taskId);
  if (!task) return;
  state.deleteTarget = taskId;
  $("#delete-text").innerHTML =
    `确定删除任务 <strong>${escapeHtml(task.name)}</strong> 吗？<br>` +
    `<span class="hint">仅删除记录保留所有文件；清理仅移除独立任务目录（其中可能包含旧版媒体），不可恢复。共享作者目录和其他任务引用的目录保留。</span>`;
  $("#delete-dialog").showModal();
}

async function deleteTask(deleteFiles) {
  const taskId = state.deleteTarget;
  if (!taskId) return;
  try {
    const result = await api(`/api/tasks/${encodeURIComponent(taskId)}?delete_files=${deleteFiles ? "true" : "false"}`, {
      method: "DELETE",
    });
    toast(deleteFiles
      ? (result.files_deleted ? "任务与独立文件夹已删除；共享作者目录已保留" : "任务记录已删除；共享媒体文件夹已保留")
      : "任务记录已删除，文件已保留", "ok");
    state.filesCache.delete(taskId);
    $("#delete-dialog").close();
    await refreshTasks();
  } catch (err) {
    toast("删除失败：" + err.message, "err");
  } finally {
    state.deleteTarget = null;
  }
}

async function retryTask(taskId) {
  try {
    await api(`/api/tasks/${encodeURIComponent(taskId)}/retry`, {
      method: "POST",
      body: JSON.stringify({ reuse_folder: true }),
    });
    toast("已重新提交任务", "ok");
    await refreshTasks();
  } catch (err) {
    toast("重新提交失败：" + err.message, "err");
  }
}

function copyFolder(taskId) {
  const task = state.tasks.find((t) => t.id === taskId);
  if (!task) return;
  navigator.clipboard?.writeText(task.folder)
    .then(() => toast("文件夹路径已复制", "ok"))
    .catch(() => toast("复制失败，请手动选择路径", "err"));
}

function onTaskListClick(event) {
  const fileLink = event.target.closest("a[data-file-preview], a[data-file-download]");
  if (fileLink) {
    event.preventDefault();
    openTaskFile(fileLink);
    return;
  }
  const completedToggle = event.target.closest("#completed-toggle");
  if (completedToggle && !completedToggle.disabled) {
    state.completedOpen = !state.completedOpen;
    renderTasks();
    return;
  }
  const btn = event.target.closest("button[data-act]");
  if (!btn) return;
  const card = btn.closest(".task-card");
  const taskId = card?.dataset.id;
  if (!taskId) return;
  const act = btn.dataset.act;
  if (act === "toggle-log") toggleLog(taskId);
  else if (act === "toggle-files") toggleFiles(taskId);
  else if (act === "cancel") cancelTask(taskId);
  else if (act === "retry") retryTask(taskId);
  else if (act === "delete") openDeleteDialog(taskId);
  else if (act === "copy-folder") copyFolder(taskId);
}

/* ---------------- 设置 ---------------- */
function fillSettingsForm(settings) {
  $("#set-min_free_gb").value = settings.min_free_gb ?? 1;
  state.settings = settings;
  $("#set-download_root").value = settings.download_root || "";
  $("#resolved-root").textContent = "当前：" + (settings.resolved_download_root || "");
  $("#set-video_quality").value = settings.video_quality || "highest";
  $("#set-concurrent_tasks").value = settings.concurrent_tasks ?? 1;
  $("#set-thread").value = settings.thread ?? 5;
  $("#set-proxy").value = settings.proxy || "";
  $("#set-download_pinned").checked = !!settings.download_pinned;
  $("#set-folderstyle").checked = settings.organize_by_author !== false;
  $("#set-cover").checked = !!settings.cover;
  $("#set-music").checked = !!settings.music;
  $("#set-json").checked = !!settings.json;
}

function renderCookieStatus(cookie) {
  const el = $("#cookie-status");
  if (!cookie) { el.textContent = "检测中…"; return; }
  if (cookie.valid) {
    el.textContent = `已设置，包含 ${cookie.count} 项，校验通过`;
  } else if (cookie.set) {
    el.textContent = `已设置 ${cookie.count} 项，但缺少：${(cookie.missing || []).join("、") || "未知"}`;
  } else {
    el.textContent = "尚未设置 Cookie";
  }
}

async function openSettings() {
  try {
    const [settings, cookie] = await Promise.all([api("/api/settings"), api("/api/cookie")]);
    fillSettingsForm(settings);
    renderCookieStatus(cookie);
    $("#cookie-input").value = "";
  } catch (err) {
    toast("加载设置失败：" + err.message, "err");
  }
  $("#settings-dialog").showModal();
}

async function saveSettings(event) {
  event.preventDefault();
  const patch = {
    min_free_gb: Number($("#set-min_free_gb").value),
    download_root: $("#set-download_root").value.trim(),
    video_quality: $("#set-video_quality").value,
    concurrent_tasks: Number($("#set-concurrent_tasks").value || 1),
    thread: Number($("#set-thread").value || 5),
    proxy: $("#set-proxy").value.trim(),
    download_pinned: $("#set-download_pinned").checked,
    subfolders_by_author: $("#set-folderstyle").checked,
    organize_by_author: $("#set-folderstyle").checked,
    cover: $("#set-cover").checked,
    music: $("#set-music").checked,
    json: $("#set-json").checked,
  };
  try {
    const settings = await api("/api/settings", { method: "PUT", body: JSON.stringify(patch) });
    fillSettingsForm(settings);
    toast("设置已保存", "ok");
    $("#settings-dialog").close();
    await refreshHealth();
  } catch (err) {
    toast("保存失败：" + err.message, "err");
  }
}

async function saveCookie() {
  const value = $("#cookie-input").value.trim();
  if (!value) {
    toast("请先粘贴 Cookie 内容", "err");
    return;
  }
  try {
    const cookie = await api("/api/cookie", { method: "PUT", body: JSON.stringify({ cookie: value }) });
    renderCookieStatus(cookie);
    $("#cookie-input").value = "";
    toast("Cookie 已保存", "ok");
    await refreshHealth();
  } catch (err) {
    toast("Cookie 保存失败：" + err.message, "err");
  }
}

async function clearCookie() {
  try {
    const cookie = await api("/api/cookie", { method: "DELETE" });
    renderCookieStatus(cookie);
    toast("Cookie 已清除", "ok");
    await refreshHealth();
  } catch (err) {
    toast("清除失败：" + err.message, "err");
  }
}

/* ---------------- 初始化 ---------------- */
async function batchTasks(action) {
  const ids = [...state.selected];
  if (!ids.length) return toast("请先选择任务", "err");
  if (ids.length > 100) return toast("每次最多100条", "err");
  if (!window.confirm(`确认对 ${ids.length} 条任务执行${action === "delete" ? "删除记录（保留文件）" : action === "cancel" ? "取消" : "重试"}？`)) return;
  const buttons = $$("[data-batch]");
  buttons.forEach((button) => { button.disabled = true; });
  try {
    const result = await api("/api/tasks/batch", {method: "POST", body: JSON.stringify({ids, action, reuse_folder: true})});
    const errors = new Map(result.errors.map((item) => [item.id, item.error]));
    $("#batch-results").textContent = ids.map((id) => `${id}: ${errors.has(id) ? errors.get(id) : "操作成功"}`).join("\n");
    $("#batch-results").classList.remove("hidden");
    state.selected.clear();
    await refreshTasks();
  } catch (err) { toast(err.message, "err"); }
  finally { buttons.forEach((button) => { button.disabled = false; }); }
}

async function refreshDiagnostics() {
  try {
    const [diagnostics, capabilities] = await Promise.all([api("/api/diagnostics"), api("/api/capabilities")]);
    $("#diagnostics-output").textContent = "本机依赖探测不等于平台可用；最近任务结果请查看任务列表。\n" + JSON.stringify({diagnostics, capabilities}, null, 2);
  } catch (err) { $("#diagnostics-output").textContent = err.message; }
}

function bindEvents() {
  $("#refresh-diagnostics").addEventListener("click", refreshDiagnostics);
  $("#task-filter").addEventListener("submit", (event) => {
    event.preventDefault();
    state.taskQuery = $("#task-query").value.trim();
    state.historyStatus = $("#task-status").value;
    state.historyPage = 1; state.completedOpen = true; state.selected.clear();
    refreshTasks();
  });
  for (const [selector, delta] of [["#history-prev", -1], ["#history-next", 1]]) {
    $(selector).addEventListener("click", () => { state.historyPage += delta; state.completedOpen = true; state.selected.clear(); refreshTasks(); });
  }
  $("#task-list").addEventListener("change", (event) => {
    const input = event.target.closest("[data-select-task]");
    if (!input) return;
    if (input.checked) state.selected.add(input.dataset.selectTask);
    else state.selected.delete(input.dataset.selectTask);
    $("#selected-count").textContent = `已选 ${state.selected.size}`;
  });
  $("#select-visible").addEventListener("click", () => {
    if (state.selected.size) state.selected.clear();
    else state.tasks.filter((task) => state.completedOpen || ["queued", "running"].includes(task.status)).slice(0, 100).forEach((task) => state.selected.add(task.id));
    renderTasks();
  });
  $$("[data-batch]").forEach((button) => button.addEventListener("click", () => batchTasks(button.dataset.batch)));
  $$(".page-tab").forEach((tab) => {
    tab.addEventListener("click", () => setPage(tab.dataset.page));
  });
  window.addEventListener("hashchange", () => setPage(window.location.hash.slice(1), false));
  $("#task-form").addEventListener("submit", submitTask);
  $("#input-text").addEventListener("input", updateUrlHint);
  $("#task-list").addEventListener("click", onTaskListClick);
  $("#subscription-form").addEventListener("submit", submitSubscription);
  $("#subscription-toggle").addEventListener("click", () => {
    if (!state.subscriptions.length) return;
    state.subscriptionsOpen = !state.subscriptionsOpen;
    renderSubscriptions();
  });
  $("#subscription-list").addEventListener("click", subscriptionAction);
  $("#btn-settings").addEventListener("click", openSettings);
  $("#pill-cookie").addEventListener("click", openSettings);
  $("#settings-form").addEventListener("submit", saveSettings);
  $("#btn-cookie-save").addEventListener("click", saveCookie);
  $("#btn-cookie-clear").addEventListener("click", clearCookie);
  $("#btn-delete-record").addEventListener("click", () => deleteTask(false));
  $("#btn-delete-files").addEventListener("click", () => deleteTask(true));
  $$("[data-close]").forEach((el) => {
    el.addEventListener("click", () => el.closest("dialog")?.close());
  });
  document.addEventListener("visibilitychange", () => {
    scheduleSubscriptionsPoll();
    scheduleHealthPoll();
    if (!document.hidden) {
      refreshTasks();
      refreshHealth();
      refreshSubscriptions();
    }
  });
}

async function init() {
  bindEvents();
  $$('input[name="mode"]').forEach((input) => { input.checked = input.value === "post"; });
  setPage(window.location.hash.slice(1) || "download", false);
  updateUrlHint();
  await refreshTasks();
  await Promise.all([refreshHealth(), refreshSubscriptions()]);
}

init();
