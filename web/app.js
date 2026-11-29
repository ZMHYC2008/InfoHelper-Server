/* InfoHelper 控制台前端：原生 JS，无构建。 */

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

let loginTimer = null;
let syncTimer = null;
let logTimer = null;   // 日志页「自动刷新」的定时器
let logLines = [];     // 最近一次拉到的原始行；级别/关键字过滤在前端做
let logBusy = false;
let currentAccounts = [];

function esc(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  let data = null;
  try {
    data = await response.json();
  } catch (err) {
    data = { ok: false, error: `非 JSON 响应（HTTP ${response.status}）` };
  }
  if (!response.ok || data.ok === false) {
    throw new Error(data.error || data.detail || `HTTP ${response.status}`);
  }
  return data;
}

function setMessage(sel, text, isError = false) {
  const el = $(sel);
  if (!el) return;
  el.textContent = text || "";
  el.classList.toggle("error", isError);
}

/* 统一的时间显示。
 *
 * 为什么不用 toLocaleString()：
 * 它跟随浏览器 locale，中文环境输出 `2026/11/24 00:00:00` —— 满屏斜杠+秒，
 * 而且官网文章只有日期（时间恒为 00:00:00），看起来特别吵。
 *
 * 这里固定成 `YYYY-MM-DD HH:MM`；时间正好是 00:00 时只显示日期。
 * 不依赖 locale，跨浏览器一致。
 */
function fmtDate(value) {
  if (!value) return "—";
  const date = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);

  const pad = (n) => String(n).padStart(2, "0");
  const ymd = `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
  const hm = `${pad(date.getHours())}:${pad(date.getMinutes())}`;

  // 只有日期没有时间（官网文章就是这样）→ 不显示 00:00
  return hm === "00:00" ? ymd : `${ymd} ${hm}`;
}

/* ---------------------------------------------------------------- 导航 */

const renderers = {
  status: refreshStatus,
  accounts: loadAccounts,
  posts: loadPosts,
  sync: () => {
    refreshLogin();
    loadSyncState();
  },
  settings: loadSettings,
  requests: loadRequests,
  logs: loadLogs,
  test: loadTestArticles,
  config: loadConfig,
};

function showView(name) {
  // 日志页的自动刷新只在日志页跑：切走就停，免得后台一直请求。
  if (name !== "logs") stopLogAuto();
  $$("nav button").forEach((b) =>
    b.classList.toggle("active", b.dataset.view === name)
  );
  $$("section").forEach((s) =>
    s.classList.toggle("active", s.id === `view-${name}`)
  );
  const render = renderers[name];
  if (render) render();
}

$$("nav button").forEach((btn) => {
  btn.addEventListener("click", () => showView(btn.dataset.view));
});

$$("[data-go]").forEach((btn) => {
  btn.addEventListener("click", () => showView(btn.dataset.go));
});

/* ---------------------------------------------------------------- 自检红条 */

/* supervisor 每 5 分钟跑一次同样的检查；这里打开/刷新页面时现算。
 * 目的是让「渠道静默停摆」不用翻日志就能看见：
 * 2026-11-24 的微信风控门闩就是这样悄悄停了 5 天。 */
async function refreshHealth() {
  const bar = $("#health-banner");
  if (!bar) return;
  try {
    const data = await api("/api/health");
    const issues = data.issues || [];
    if (!issues.length) {
      bar.hidden = true;
      bar.innerHTML = "";
      return;
    }
    bar.hidden = false;
    bar.innerHTML = `<strong>运行自检发现 ${issues.length} 个问题</strong><ul>${issues
      .map((item) => `<li class="${esc(item.severity)}">${esc(item.message)}</li>`)
      .join("")}</ul>`;
  } catch (err) {
    /* 控制台自己都连不上时没必要再喊；页面别处会报错 */
  }
}

/* ---------------------------------------------------------------- 渠道健康 */

/* /api/health 的 issues 按渠道分组：顶部红条只回答「有没有问题」，
 * 这张卡片回答「哪个渠道、具体什么毛病」。 */
const CHANNEL_NAMES = { wechat: "微信", site: "官网", erke: "二课" };

function channelHealthRow(channel, issues) {
  const mine = issues.filter((item) => item.channel === channel);
  const hasError = mine.some((item) => item.severity !== "warning");
  const state = !mine.length
    ? `<span class="health-state ok">正常</span>`
    : `<span class="health-state ${hasError ? "error" : "warning"}">${
        hasError ? "异常" : "警告"
      }</span>`;
  const details = mine.length
    ? `<ul class="health-issues">${mine
        .map(
          (item) =>
            `<li class="${esc(item.severity)}">${esc(item.message)}<span class="small">（${esc(item.code)}）</span></li>`
        )
        .join("")}</ul>`
    : "";
  return `<div class="health-row"><div class="health-name"><span>${esc(
    CHANNEL_NAMES[channel] || channel
  )}</span>${state}</div>${details}</div>`;
}

async function loadChannelHealth() {
  const box = $("#channel-health");
  if (!box) return;
  try {
    const data = await api("/api/health");
    const issues = data.issues || [];
    // 已知三个渠道固定列出（没有 issue 也要显示「正常」），未知渠道追加在后面。
    const channels = ["wechat", "site", "erke"];
    issues.forEach((item) => {
      if (item.channel && !channels.includes(item.channel)) channels.push(item.channel);
    });
    box.innerHTML = channels
      .map((channel) => channelHealthRow(channel, issues))
      .join("");
  } catch (err) {
    box.innerHTML = `<p class="message error">读取失败：${esc(err.message)}</p>`;
  }
}

/* ---------------------------------------------------------------- 风控暂停 */

async function resumePause(button) {
  if (!confirm("确认上游已恢复？解除后会立刻允许再次同步。")) return;
  button.disabled = true;
  try {
    await api("/api/resume", { method: "POST" });
    await refreshStatus();
    await loadSettings();
  } catch (err) {
    alert(err.message);
  } finally {
    button.disabled = false;
  }
}

function bindResumeButtons() {
  $$("[data-resume]").forEach((btn) => {
    if (btn.dataset.bound) return;
    btn.dataset.bound = "1";
    btn.addEventListener("click", () => resumePause(btn));
  });
}

function setResumeVisible(paused) {
  $$("[data-resume]").forEach((btn) => (btn.hidden = !paused));
}

/* ---------------------------------------------------------------- 总览 */

async function refreshStatus() {
  const cards = $("#status-cards");
  loadChannelHealth(); // 单独取，/api/status 失败也不影响这张卡片
  try {
    const data = await api("/api/status");
    cards.innerHTML = [
      ["文章", data.counts.articles],
      ["来源", data.counts.accounts],
      ["事件", data.counts.feeds],
      ["请求限速", `${data.limiter}s`],
    ]
      .map(
        ([label, value]) =>
          `<div class="card"><div class="label">${esc(label)}</div><div class="value">${esc(value)}</div></div>`
      )
      .join("");

    $("#status-interval").textContent = `${data.sync_defaults.default_interval_minutes} 分钟`;
    $("#status-quiet").textContent =
      data.sync_defaults.quiet_hours || "不限制";
    const paused = data.paused_until && data.paused_until !== 0;
    $("#status-risk").textContent = paused
      ? `暂停中（预计 ${fmtDate(new Date(data.paused_until * 1000))}）`
      : "未暂停";
    setResumeVisible(Boolean(paused));

    const cred = data.credentials || {};
    $("#status-cred").textContent = cred.configured
      ? `已登录：${cred.name || cred.vid}（${cred.source}${cred.refreshable ? "，可续期" : ""}）`
      : "未登录：去「抓取与登录」扫码";
    $("#status-issue").textContent = data.account_issue || "正常";
    $("#status-message").textContent = "";

    loadTunnel();
  } catch (err) {
    setMessage("#status-message", `错误：${err.message}`, true);
  }
}

async function loadTunnel() {
  const el = $("#tunnel-info");
  try {
    const data = await api("/api/tunnel");
    el.textContent = `${data.api_base ? `公网地址：${data.api_base}` : "尚无发布地址"}${
      data.last_status ? `\n最近状态：${data.last_status}` : ""
    }`;
  } catch (err) {
    el.textContent = `错误：${err.message}`;
  }
}

/* ---------------------------------------------------------------- 账号 */

function accountRow(item, defaults, siteSeconds) {
  const isWechat = item.channel === "wechat";
  const nextValue = item.next_sync_at
    ? item.next_sync_at.slice(0, 16)
    : "";
  // 官网没有单号周期，显示实际生效的全局周期（分钟）
  const siteMinutes = Math.round((siteSeconds || 1800) / 60);
  return `
    <tr>
      <td>${item.avatar_url ? `<img class="avatar" src="${esc(item.avatar_url)}" alt="">` : "—"}</td>
      <td>${esc(item.channel)}<div class="small">${esc(item.kind || "—")}</div></td>
      <td class="mono">${esc(item.account_key)}</td>
      <td>${esc(item.display_name)}</td>
      <td>
        ${
          isWechat
            ? `<input type="number" min="0" max="10080" value="${esc(item.sync_interval_minutes)}"
                     data-field="interval" style="width:80px">
               <div class="small">${item.sync_interval_minutes > 0 ? "自定义" : `继承 ${esc(defaults.default_interval_minutes)}`}</div>`
            : `<span class="small">跟随全局：${siteMinutes} 分钟</span>
               <div class="small"><a href="#" data-go="settings">去设置改 ↗</a></div>`
        }
      </td>
      <td>
        ${
          isWechat
            ? `<input data-field="quiet" value="${esc(item.quiet_hours || "")}"
                     placeholder="继承：${esc(defaults.quiet_hours || "不限制")}" style="width:110px">
               <div class="small">${item.quiet_hours ? "自定义" : "继承全局"}</div>`
            : `<span class="small">不适用</span>`
        }
      </td>
      <td>
        ${
          isWechat
            ? `<input type="datetime-local" data-field="next" value="${esc(nextValue)}" style="width:170px">
               <label class="small checkbox"><input type="checkbox" data-field="pause"> 暂停</label>
               <div class="small">留空 = 保持当前排期</div>`
            : `<span class="small">跟随全局周期</span>`
        }
      </td>
      <td class="small">${esc(item.last_status || "—")}<div class="small">${fmtDate(item.last_synced_at)}</div></td>
      <td>${esc(item.articles)}</td>
      <td>
        <div class="small">${fmtDate(item.created_at)}</div>
        ${isWechat ? `<button class="ghost" data-save="${esc(item.account_key)}">保存</button>` : ""}
      </td>
    </tr>`;
}

async function loadAccounts() {
  const rows = $("#account-rows");
  try {
    const data = await api("/api/accounts");
    currentAccounts = data.items;
    const defaults = data.sync_defaults || {
      default_interval_minutes: 360,
      quiet_hours: "",
    };
    const siteSeconds = data.site_interval_seconds || 1800;
    $("#accounts-defaults").textContent =
      `微信全局默认：每 ${defaults.default_interval_minutes} 分钟，禁止时段 ${
        defaults.quiet_hours || "不限制"
      }（账号留空即继承）；官网：每 ${Math.round(siteSeconds / 60)} 分钟一轮。`;
    rows.innerHTML = currentAccounts
      .map((item) => accountRow(item, defaults, siteSeconds))
      .join("");
    $$("[data-save]", rows).forEach((btn) => {
      btn.addEventListener("click", () => saveAccount(btn));
    });
    $$("[data-go]", rows).forEach((link) => {
      link.addEventListener("click", (event) => {
        event.preventDefault();
        showView(link.dataset.go);
      });
    });
  } catch (err) {
    setMessage("#account-add-message", `错误：${err.message}`, true);
  }
}

async function saveAccount(btn) {
  const tr = btn.closest("tr");
  const key = btn.dataset.save;
  const interval = Number($("[data-field=interval]", tr).value) || 0;
  const quiet = $("[data-field=quiet]", tr).value.trim();
  const nextInput = $("[data-field=next]", tr);
  const pauseBox = $("[data-field=pause]", tr);

  // 关键：只有用户**明确勾了「暂停」**才发 clear_next。
  // 以前 next 输入框为空就发 null，后端会把 null 当成"清空排期"，
  // 于是"只想改周期"也会把这个号变成永不抓取。
  const payload = {
    interval_minutes: interval,
    quiet_hours: quiet,
  };
  if (pauseBox && pauseBox.checked) {
    payload.clear_next = true;
  } else if (nextInput && nextInput.value.trim()) {
    payload.next_sync_at = nextInput.value.trim();
  }

  btn.disabled = true;
  btn.textContent = "保存中…";
  try {
    await api(`/api/accounts/${encodeURIComponent(key)}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    });
    btn.textContent = "已保存";
    await loadAccounts();
  } catch (err) {
    alert(`保存失败：${err.message}`);
    btn.textContent = "保存";
  } finally {
    btn.disabled = false;
  }
}

$("#account-add")?.addEventListener("submit", async (event) => {
  event.preventDefault();
  const payload = {
    link: $("#acc-link").value.trim(),
    book_id: $("#acc-book").value.trim(),
    name: $("#acc-name").value.trim(),
  };
  if (!payload.link && !payload.book_id) {
    setMessage("#account-add-message", "需要文章链接或公众号 ID", true);
    return;
  }
  try {
    const data = await api("/api/accounts", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    setMessage(
      "#account-add-message",
      `已添加（${data.status}）：${data.display_name || data.account_key}`
    );
    $("#acc-link").value = "";
    $("#acc-book").value = "";
    $("#acc-name").value = "";
    await loadAccounts();
  } catch (err) {
    setMessage("#account-add-message", `添加失败：${err.message}`, true);
  }
});

$("#account-refresh")?.addEventListener("click", loadAccounts);

/* ---------------------------------------------------------------- 文章 */

function badge(status) {
  const cls =
    status === "ready"
      ? "ok"
      : status === "failed"
      ? "failed"
      : status === "empty"
      ? "empty"
      : "pending";
  return `<span class="badge ${cls}">${esc(status || "?")}</span>`;
}

async function loadPosts() {
  const rows = $("#post-rows");
  const params = new URLSearchParams();
  const channel = $("#post-channel").value;
  const account = $("#post-account").value.trim();
  const search = $("#post-search").value.trim();
  const summary = $("#post-summary").value;
  const urlStatus = $("#post-url").value;
  if (channel) params.set("channel", channel);
  if (account) params.set("account", account);
  if (search) params.set("search", search);
  if (summary) params.set("summary_status", summary);
  if (urlStatus) params.set("url_status", urlStatus);
  params.set("limit", "100");

  rows.innerHTML = `<tr><td colspan="7" class="small">加载中…</td></tr>`;
  setMessage("#post-message", "");
  try {
    const data = await api(`/api/posts?${params}`);
    $("#post-count").textContent = `共 ${data.count} 条（最多显示 100）`;
    rows.innerHTML = data.items
      .map((item) => {
        const pending =
          item.summary_status === "pending" || item.url_status === "pending";
        return `
      <tr>
        <td><a href="${esc(item.url || "#")}" target="_blank" rel="noreferrer" title="${esc(item.title || "(无标题)")}">${esc(item.title || "(无标题)")}</a>
          <div class="small mono">${esc(item.article_key)}</div></td>
        <td>${esc(item.account_name)}<div class="small">${esc(item.channel)}</div></td>
        <td class="small">发布：${fmtDate(item.published_at)}<div class="small">入库：${fmtDate(item.first_seen_at)}</div></td>
        <td class="small">${esc(item.summary || "")}</td>
        <td class="small">${item.url ? `<a href="${esc(item.url)}" target="_blank" rel="noreferrer">打开</a> <button type="button" class="ghost copy-url" data-copy-url="${esc(item.url)}">复制</button>` : "无链接"}
          ${item.cover_url ? `<div class="small">有封面</div>` : ""}</td>
        <td>${badge(item.summary_status)}<br>${badge(item.url_status)}</td>
        <td><button class="ghost" data-enrich="${esc(item.article_key)}" data-pending="${pending ? 1 : 0}">补全</button></td>
      </tr>`;
      })
      .join("");
    $$("[data-enrich]", rows).forEach((btn) =>
      btn.addEventListener("click", () => enrich(btn))
    );
    $$("[data-copy-url]", rows).forEach((btn) =>
      btn.addEventListener("click", () => copyUrl(btn))
    );
  } catch (err) {
    setMessage("#post-message", `错误：${err.message}`, true);
  }
}

async function enrich(btn) {
  const key = btn.dataset.enrich;
  btn.disabled = true;
  btn.textContent = "补全中…";
  try {
    const data = await api(
      `/api/posts/${encodeURIComponent(key)}/enrich`,
      { method: "POST" }
    );
    btn.textContent = data.changed ? "已补全" : "无需补全";
    setTimeout(() => {
      btn.disabled = false;
      btn.textContent = "补全";
    }, 1200);
  } catch (err) {
    btn.textContent = "失败";
    btn.title = err.message;
    setTimeout(() => {
      btn.disabled = false;
      btn.textContent = "补全";
    }, 2000);
  }
}

/* 「原文链接」旁的复制：控制台是 http://127.0.0.1，属安全上下文，
 * 现代浏览器都能写剪贴板；写不了（旧浏览器/权限被拒）就让人手动复制。 */
async function copyUrl(button) {
  const url = button.dataset.copyUrl || "";
  try {
    await navigator.clipboard.writeText(url);
    button.textContent = "已复制";
    setTimeout(() => {
      button.textContent = "复制";
    }, 1200);
  } catch (err) {
    alert(`复制失败，请手动复制：\n${url}`);
  }
}

async function batchEnrich() {
  const keys = $$('#post-rows [data-pending="1"]')
    .slice(0, 20)
    .map((btn) => btn.dataset.enrich);
  if (!keys.length) {
    setMessage("#post-message", "当前列表没有待补全的文章");
    return;
  }
  if (!confirm(`将补全 ${keys.length} 条（最多 20 条，微信每条约 2 秒）？`)) return;
  setMessage("#post-message", `补全中… 0/${keys.length}`);
  try {
    const data = await api("/api/posts/enrich-batch", {
      method: "POST",
      body: JSON.stringify({ keys }),
    });
    const changed = data.items.filter((i) => i.changed).length;
    const failed = data.items.filter((i) => i.error).length;
    setMessage(
      "#post-message",
      `补全完成：${changed} 条有更新，${failed} 条失败`
    );
    loadPosts();
  } catch (err) {
    setMessage("#post-message", `批量补全失败：${err.message}`, true);
  }
}

$("#post-query")?.addEventListener("submit", (event) => {
  event.preventDefault();
  loadPosts();
});
$("#post-batch")?.addEventListener("click", batchEnrich);

/* ---------------------------------------------------------------- 登录 */

function setLoginButtons(state) {
  const active = ["requesting", "waiting", "scanned", "exchanging", "initializing"].includes(
    state.status
  );
  $("#login-start").disabled = active;
  $("#login-cancel").disabled = !active;
  $("#login-cancel-hint").textContent = active
    ? "登录进行中；点「取消登录」会丢弃这次扫码结果。"
    : "当前没有进行中的登录。";
}

async function refreshLogin() {
  try {
    const data = await api("/api/login/status");
    const state = data.state || {};
    $("#login-state").textContent = `[${state.status || "idle"}] ${state.message || ""}`;
    const qr = $("#login-qr");
    if (state.qr) {
      qr.src = state.qr;
      qr.hidden = false;
    } else {
      qr.hidden = true;
    }
    setLoginButtons(state);
    if (!["requesting", "waiting", "scanned", "exchanging", "initializing"].includes(state.status)) {
      if (loginTimer) clearInterval(loginTimer);
      loginTimer = null;
    } else if (!loginTimer) {
      loginTimer = setInterval(refreshLogin, 2000);
    }
  } catch (err) {
    setMessage("#login-message", `错误：${err.message}`, true);
  }
}

$("#login-start")?.addEventListener("click", async () => {
  try {
    await api("/api/login/start", { method: "POST" });
    setMessage("#login-message", "已发起扫码登录");
    refreshLogin();
  } catch (err) {
    setMessage("#login-message", `登录失败：${err.message}`, true);
  }
});

$("#login-cancel")?.addEventListener("click", async () => {
  try {
    await api("/api/login/cancel", { method: "POST" });
    setMessage("#login-message", "已取消本次登录");
    refreshLogin();
  } catch (err) {
    setMessage("#login-message", `取消失败：${err.message}`, true);
  }
});

/* 立即续期：不扫码，只刷新会话。
 * 上游 -2041 既可能是限流也可能只是会话要处理，本地分不清，
 * 所以保留这个人工动作（原版 wechrss 的「立即续期」）。 */
$("#cred-refresh")?.addEventListener("click", async (event) => {
  const button = event.currentTarget;
  button.disabled = true;
  setMessage("#login-message", "续期中…");
  try {
    const data = await api("/api/credentials/refresh", { method: "POST" });
    const who = data.name || data.vid || "";
    setMessage(
      "#login-message",
      data.token_changed
        ? `续期成功：拿到新 token（${who}）`
        : `续期成功：上游确认会话仍然有效，token 未变化（${who}）`
    );
    refreshLogin();
  } catch (err) {
    setMessage("#login-message", `续期失败：${err.message}`, true);
  } finally {
    button.disabled = false;
  }
});

/* ---------------------------------------------------------------- 同步 */

function setSyncScope() {
  const single = $("#sync-scope").value === "one";
  $("#sync-account-field").hidden = !single;
}

async function loadSyncState() {
  try {
    const data = await api("/api/sync/status");
    const task = data.task || { status: "idle" };
    const total = task.total || 0;
    const done = task.done || 0;
    const progress = $("#sync-progress");
    progress.max = Math.max(total, 1);
    progress.value = done;
    $("#sync-state").textContent =
      task.status === "running" || task.status === "starting"
        ? `进行中 ${done}/${total || "?"}`
        : `空闲（上次：${task.status || "idle"}）`;
    $("#sync-start").disabled = ["running", "starting"].includes(task.status);

    if (task.stopped) {
      setMessage("#sync-message", `批次提前结束：${task.stopped}`, true);
    } else if (task.error) {
      setMessage("#sync-message", `错误：${task.error}`, true);
    }
    if (task.results && task.results.length) {
      $("#sync-results").hidden = false;
      $("#sync-rows").innerHTML = task.results
        .map(
          (r) => `<tr><td class="mono">${esc(r.book_id)}</td><td>${esc(r.status)}</td><td>${esc(r.received)}</td><td>${esc(r.new)}</td><td class="small">${esc(r.message || "")}</td></tr>`
        )
        .join("");
    }
    if (["running", "starting"].includes(task.status) && !syncTimer) {
      syncTimer = setInterval(loadSyncState, 2000);
    }
    if (!["running", "starting"].includes(task.status) && syncTimer) {
      clearInterval(syncTimer);
      syncTimer = null;
      refreshStatus();
    }
  } catch (err) {
    setMessage("#sync-message", `错误：${err.message}`, true);
  }
}

async function fillSyncAccounts() {
  try {
    const data = await api("/api/accounts?channel=wechat");
    $("#sync-book").innerHTML =
      `<option value="">请选择</option>` +
      data.items
        .map(
          (item) =>
            `<option value="${esc(item.account_key)}">${esc(item.display_name)} (${esc(item.account_key)})</option>`
        )
        .join("");
  } catch (err) {
    setMessage("#sync-message", `读取账号失败：${err.message}`, true);
  }
}

$("#sync-scope")?.addEventListener("change", () => {
  setSyncScope();
  fillSyncAccounts();
});

$("#sync-form")?.addEventListener("submit", async (event) => {
  event.preventDefault();
  const scope = $("#sync-scope").value;
  const book = scope === "one" ? $("#sync-book").value : "";
  if (scope === "one" && !book) {
    setMessage("#sync-message", "请选择要同步的账号", true);
    return;
  }
  $("#sync-start").disabled = true;
  $("#sync-results").hidden = true;
  setMessage("#sync-message", "已提交，等待后台同步…");
  try {
    const query = book ? `?book=${encodeURIComponent(book)}` : "";
    await api(`/api/sync${query}`, { method: "POST" });
    loadSyncState();
  } catch (err) {
    setMessage("#sync-message", `同步失败：${err.message}`, true);
    $("#sync-start").disabled = false;
  }
});

/* ---------------------------------------------------------------- 设置 */

async function loadSettings() {
  try {
    const data = await api("/api/settings");
    $("#settings-interval").value = data.default_interval_minutes;
    $("#settings-quiet").value = data.quiet_hours || "";
    $("#settings-unrestricted").checked = !data.quiet_hours;
    $("#settings-quiet").disabled = !data.quiet_hours;
    $("#settings-site-interval").value = Math.round(
      (data.hdusite_interval_seconds || 1800) / 60
    );
    $("#settings-erke-interval").value = Math.round(
      (data.erke_interval_seconds || 1200) / 60
    );
    $("#settings-defaults").textContent = `配置文件默认：微信每 ${
      data.config_defaults.default_interval_minutes
    } 分钟，禁止时段 ${data.config_defaults.quiet_hours || "不限制"}；官网每 ${Math.round(
      (data.config_defaults.hdusite_interval_seconds || 1800) / 60
    )} 分钟；二课每 ${Math.round(
      (data.config_defaults.erke_interval_seconds || 1200) / 60
    )} 分钟`;
    $("#settings-save").disabled = false;
    $("#settings-reset").disabled = false;
    const paused = data.paused_until && data.paused_until !== 0;
    $("#settings-risk").textContent = paused
      ? `暂停中（预计 ${fmtDate(new Date(data.paused_until * 1000))}）。到点也不会自动探测。`
      : "未暂停";
    setResumeVisible(Boolean(paused));
    $$("[data-resume]").forEach((btn) => (btn.hidden = !paused));
    loadErke();
  } catch (err) {
    setMessage("#settings-message", `错误：${err.message}`, true);
  }
}

$("#settings-unrestricted")?.addEventListener("change", (event) => {
  $("#settings-quiet").disabled = event.target.checked;
  if (event.target.checked) $("#settings-quiet").value = "";
});

$("#settings-form")?.addEventListener("submit", async (event) => {
  event.preventDefault();
  const quiet = $("#settings-unrestricted").checked
    ? ""
    : $("#settings-quiet").value.trim();
  const interval = Number($("#settings-interval").value);
  const siteMinutes = Number($("#settings-site-interval").value);
  if (!Number.isFinite(siteMinutes) || siteMinutes < 1 || siteMinutes > 1440) {
    setMessage("#settings-message", "官网抓取周期要在 1~1440 分钟之间", true);
    return;
  }
  const erkeMinutes = Number($("#settings-erke-interval").value);
  if (!Number.isFinite(erkeMinutes) || erkeMinutes < 5 || erkeMinutes > 1440) {
    setMessage("#settings-message", "二课抓取周期要在 5~1440 分钟之间", true);
    return;
  }
  try {
    await api("/api/settings", {
      method: "PATCH",
      body: JSON.stringify({
        default_interval_minutes: interval,
        quiet_hours: quiet,
        // 后端单位是秒；1 分钟下限由后端校验（INTERVAL_MIN=60）
        hdusite_interval_seconds: Math.round(siteMinutes * 60),
        // 二课下限 300 秒（5 分钟），后端同样校验
        erke_interval_seconds: Math.round(erkeMinutes * 60),
      }),
    });
    setMessage(
      "#settings-message",
      "已保存。官网/二课周期会在下一轮生效（最长约 1 分钟）。"
    );
    loadSettings();
    refreshStatus();
  } catch (err) {
    setMessage("#settings-message", `保存失败：${err.message}`, true);
  }
});

$("#settings-reset")?.addEventListener("click", async () => {
  if (!confirm("恢复为配置文件里的默认值？")) return;
  try {
    await api("/api/settings", {
      method: "PATCH",
      body: JSON.stringify({ reset: true }),
    });
    setMessage("#settings-message", "已恢复默认");
    loadSettings();
    refreshStatus();
  } catch (err) {
    setMessage("#settings-message", `恢复失败：${err.message}`, true);
  }
});

/* ---------------------------------------------------------------- 二课 */

const ERKE_STATUS_LABELS = {
  ok: "正常",
  no_token: "未配置 token",
  auth: "令牌失效",
  error: "抓取失败",
  empty: "上游返回 0 条（本轮未改库）",
};

function erkeStatusText(data) {
  const bits = [];
  bits.push(data.token_set ? "token 已配置" : "token 未配置");
  if (data.status) {
    const label = ERKE_STATUS_LABELS[data.status] || data.status;
    const when = data.last_run_at
      ? `，${fmtDate(new Date(data.last_run_at))}`
      : "";
    bits.push(`上次同步：${label}${when}`);
  } else {
    bits.push("还没同步过");
  }
  bits.push(`库里 ${data.count || 0} 条`);
  bits.push(`每 ${Math.round((data.interval_seconds || 1200) / 60)} 分钟`);
  if (data.message) bits.push(data.message);
  return bits.join("；");
}

async function loadErke() {
  try {
    const data = await api("/api/erke/status");
    $("#erke-status").textContent = erkeStatusText(data);
    $("#erke-token-save").disabled = false;
  } catch (err) {
    $("#erke-status").textContent = `读取失败：${err.message}`;
  }
}

$("#erke-token-form")?.addEventListener("submit", async (event) => {
  event.preventDefault();
  const token = $("#erke-token").value.trim();
  if (!token) {
    setMessage("#erke-message", "先粘贴 token", true);
    return;
  }
  try {
    await api("/api/erke/token", {
      method: "POST",
      body: JSON.stringify({ token }),
    });
    $("#erke-token").value = "";
    setMessage("#erke-message", "已保存。点「立即同步一次」验证 token 是否可用。");
    loadErke();
  } catch (err) {
    setMessage("#erke-message", `保存失败：${err.message}`, true);
  }
});

$("#erke-token-clear")?.addEventListener("click", async () => {
  if (!confirm("清除二课 token？清除后不再同步，已入库的活动会保留。")) return;
  try {
    await api("/api/erke/token", { method: "DELETE" });
    setMessage("#erke-message", "已清除 token");
    loadErke();
  } catch (err) {
    setMessage("#erke-message", `清除失败：${err.message}`, true);
  }
});

$("#erke-sync")?.addEventListener("click", async () => {
  try {
    await api("/api/erke/sync", { method: "POST" });
    setMessage("#erke-message", "已开始同步，几秒后状态会自动刷新");
    setTimeout(loadErke, 4000);
    setTimeout(loadErke, 12000);
  } catch (err) {
    setMessage("#erke-message", `同步失败：${err.message}`, true);
  }
});

/* ---------------------------------------------------------------- 请求治理 */

/* 按小时请求量：纯 div + 高度百分比，不引图表库。
 * 数据固定是最近 24 小时（后端已补齐没有请求的小时）。 */
function renderHourChart(rows) {
  const box = $("#hour-chart");
  if (!box) return;
  if (!rows || !rows.length) {
    box.innerHTML = `<p class="small">没有数据：后端还没返回 by_hour（该字段要等控制台进程重启后才生效）。</p>`;
    return;
  }
  const counts = rows.map((row) => row.count);
  const peak = Math.max(...counts);
  const total = counts.reduce((sum, n) => sum + n, 0);
  const peakIndex = counts.indexOf(peak);
  const fmtHour = (value) => String(value || "").slice(0, 16).replace("T", " ");
  const bars = rows
    .map((row, index) => {
      const height = peak > 0 ? Math.round((row.count / peak) * 100) : 0;
      const isPeak = index === peakIndex && peak > 0;
      // 每 3 小时标一次，末尾补一个，避免 24 个标签挤在一起
      const label =
        index % 3 === 0 || index === rows.length - 1
          ? String(row.hour || "").slice(11, 13)
          : "";
      return `<div class="hour-col${isPeak ? " peak" : ""}" title="${esc(
        fmtHour(row.hour)
      )} · ${esc(row.count)} 次">
        <div class="hour-track"><div class="hour-bar" style="height:${height}%">${
        isPeak ? `<span class="hour-value">${esc(row.count)}</span>` : ""
      }</div></div>
        <span class="hour-label">${esc(label)}</span>
      </div>`;
    })
    .join("");
  box.innerHTML = `<p class="small hour-summary">24 小时合计 ${esc(total)} 次；峰值 ${esc(
    peak
  )} 次/小时（${esc(fmtHour(rows[peakIndex].hour))}）。悬停柱子看具体数值。</p>
    <div class="hour-bars">${bars}</div>`;
}

async function loadRequests() {
  const hours = Number($("#req-hours").value) || 24;
  try {
    const data = await api(`/api/requests?hours=${hours}`);
    $("#request-cards").innerHTML = [
      ["请求总数", data.total],
      ["状态码种类", data.by_status.length],
      ["来源 IP 数", data.top_ips.length],
    ]
      .map(
        ([label, value]) =>
          `<div class="card"><div class="label">${esc(label)}</div><div class="value">${esc(value)}</div></div>`
      )
      .join("");
    renderHourChart(data.by_hour || []);

    const bans = await api("/api/bans");
    $("#ban-rows").innerHTML = bans.items.length
      ? bans.items
          .map(
            (b) => `
        <tr><td class="mono">${esc(b.ip)}</td><td>${esc(b.reason)}</td>
        <td class="small">${fmtDate(new Date(b.until_epoch * 1000))}</td>
        <td><button class="ghost" data-unban="${esc(b.ip)}">解封</button></td></tr>`
          )
          .join("")
      : `<tr><td colspan="4" class="small">没有封禁记录</td></tr>`;
    $$("[data-unban]").forEach((btn) =>
      btn.addEventListener("click", async () => {
        await api(`/api/bans/${encodeURIComponent(btn.dataset.unban)}`, {
          method: "DELETE",
        });
        loadRequests();
      })
    );
  } catch (err) {
    setMessage("#request-message", `错误：${err.message}`, true);
  }
}

$("#request-query")?.addEventListener("submit", (event) => {
  event.preventDefault();
  loadRequests();
});

$("#ban-form")?.addEventListener("submit", async (event) => {
  event.preventDefault();
  const ip = $("#ban-ip").value.trim();
  const seconds = Number($("#ban-seconds").value) || 3600;
  if (!ip) return;
  try {
    await api("/api/bans", {
      method: "POST",
      body: JSON.stringify({ ip, seconds, reason: "admin-ui" }),
    });
    $("#ban-ip").value = "";
    loadRequests();
  } catch (err) {
    setMessage("#request-message", `封禁失败：${err.message}`, true);
  }
});

/* ---------------------------------------------------------------- 日志 / 配置 */

/* 后端只认进程名和行数，过滤全在前端做：
 * 自动刷新一次只发一个请求，改过滤器不必再打后端。 */
function renderLogs() {
  const level = $("#log-level").value;
  const keyword = $("#log-filter").value.trim().toLowerCase();
  const out = $("#log-output");
  const shown = logLines.filter((line) => {
    if (level && !line.includes(`[${level}]`)) return false;
    if (keyword && !String(line).toLowerCase().includes(keyword)) return false;
    return true;
  });
  $("#log-count").textContent = `显示 ${shown.length} / 共 ${logLines.length} 行`;
  if (shown.length) {
    out.textContent = shown.join("\n");
  } else {
    out.textContent = logLines.length ? "（没有匹配的行）" : "（日志为空）";
  }
}

function stopLogAuto() {
  if (logTimer) clearInterval(logTimer);
  logTimer = null;
  const box = $("#log-auto");
  if (box) box.checked = false;
}

async function loadLogs() {
  const name = $("#log-name").value;
  const lines = Number($("#log-lines").value) || 200;
  const out = $("#log-output");
  if (logBusy) return; // 自动刷新时上一轮还没回来就跳过这一轮
  logBusy = true;
  out.textContent = "加载中…";
  try {
    const data = await api(`/api/logs?name=${encodeURIComponent(name)}&lines=${lines}`);
    logLines = data.lines || [];
    renderLogs();
  } catch (err) {
    logLines = [];
    $("#log-count").textContent = "";
    out.textContent = `错误：${err.message}`;
  } finally {
    logBusy = false;
  }
}

$("#log-query")?.addEventListener("submit", (event) => {
  event.preventDefault();
  loadLogs();
});

$("#log-auto")?.addEventListener("change", (event) => {
  if (!event.target.checked) {
    stopLogAuto();
    return;
  }
  if (logTimer) clearInterval(logTimer); // 防御：重复勾选不要起两个定时器
  logTimer = setInterval(loadLogs, 5000);
  loadLogs(); // 勾上先刷一次，不用干等 5 秒
});

// 改过滤器立刻重排，不等下一次自动刷新
$("#log-level")?.addEventListener("change", renderLogs);
$("#log-filter")?.addEventListener("input", renderLogs);

async function loadConfig() {
  const out = $("#config-output");
  try {
    const data = await api("/api/config");
    out.textContent = JSON.stringify(data, null, 2);
  } catch (err) {
    out.textContent = `错误：${err.message}`;
  }
}

$("#config-refresh")?.addEventListener("click", loadConfig);
$("#status-refresh")?.addEventListener("click", refreshStatus);

/* ---------------------------------------------------------------- 测试渠道 */

/* 联调用的文章：发布即生效，不进账号列表、不进 /v1/posts 的统计。
 * 删除是「重置」——录制失败后删掉、客户端重装、再发一次同一场。 */

async function loadTestArticles() {
  const tbody = $("#test-rows");
  if (!tbody) return;
  try {
    const data = await api("/api/test/articles");
    const items = data.items || [];
    $("#test-count").textContent = `（${items.length} 条）`;
    tbody.innerHTML = items.length
      ? items
          .map(
            (item) => `<tr>
              <td class="small">${esc(item.id)}</td>
              <td>${esc(item.title)}</td>
              <td class="small">${esc(item.summary)}</td>
              <td class="small">${fmtDate(item.published_at)}</td>
              <td><button type="button" data-test-view="${esc(item.id)}">查看</button>
                  <button type="button" class="danger" data-test-del="${esc(item.id)}">删除</button></td>
            </tr>`
          )
          .join("")
      : `<tr><td colspan="5" class="small">还没有发布任何测试文章。</td></tr>`;
  } catch (err) {
    setMessage("#test-list-message", `加载失败：${err.message}`, true);
  }
}

$("#test-form")?.addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = $("#test-publish");
  button.disabled = true;
  setMessage("#test-message", "发布中…");
  try {
    const data = await api("/api/test/articles", {
      method: "POST",
      body: JSON.stringify({
        title: $("#test-title").value,
        body_md: $("#test-body-md").value,
        summary: $("#test-summary").value || null,
        published_at: $("#test-published").value || null,
      }),
    });
    setMessage("#test-message", `已发布 ${data.item.id}（接口立刻可读）`);
    $("#test-title").value = "";
    $("#test-summary").value = "";
    $("#test-body-md").value = "";
    await loadTestArticles();
  } catch (err) {
    setMessage("#test-message", `发布失败：${err.message}`, true);
  } finally {
    button.disabled = false;
  }
});

$("#test-rows")?.addEventListener("click", async (event) => {
  const view = event.target.closest("[data-test-view]");
  const del = event.target.closest("[data-test-del]");
  const preview = $("#test-preview");

  if (view) {
    try {
      const data = await api(`/api/test/articles/${encodeURIComponent(view.dataset.testView)}`);
      preview.hidden = false;
      preview.textContent =
        `${data.item.title}\n${data.item.published_at}\n${"-".repeat(40)}\n${data.item.body_md}`;
    } catch (err) {
      setMessage("#test-list-message", `读取失败：${err.message}`, true);
    }
    return;
  }

  if (del) {
    if (!confirm(`删除 ${del.dataset.testDel}？客户端需要重装才能重放这一场。`)) return;
    try {
      await api(`/api/test/articles/${encodeURIComponent(del.dataset.testDel)}`, {
        method: "DELETE",
      });
      preview.hidden = true;
      setMessage("#test-list-message", `已删除 ${del.dataset.testDel}`);
      await loadTestArticles();
    } catch (err) {
      setMessage("#test-list-message", `删除失败：${err.message}`, true);
    }
  }
});

$("#test-clear")?.addEventListener("click", async () => {
  if (!confirm("清空全部测试文章？这个操作不能撤销。")) return;
  try {
    const data = await api("/api/test/articles", { method: "DELETE" });
    $("#test-preview").hidden = true;
    setMessage("#test-list-message", `已清空 ${data.removed} 条`);
    await loadTestArticles();
  } catch (err) {
    setMessage("#test-list-message", `清空失败：${err.message}`, true);
  }
});

$("#test-refresh")?.addEventListener("click", loadTestArticles);

/* ---------------------------------------------------------------- 初始 */

bindResumeButtons();
refreshStatus();
refreshHealth();
setInterval(refreshHealth, 60000);
