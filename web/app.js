/* InfoHelper 控制台前端：原生 JS，无构建。 */

const $ = (sel) => document.querySelector(sel);

let syncDefaults = { default_interval_minutes: 360, quiet_hours: "" };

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
    const message = data.error || data.detail || `HTTP ${response.status}`;
    throw new Error(message);
  }
  return data;
}

function showError(target, err) {
  if (target) target.textContent = `错误：${err.message}`;
  else console.error(err);
}

/* ---------------------------------------------------------------- 导航 */

document.querySelectorAll("nav button").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("nav button").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll("section").forEach((s) => s.classList.remove("active"));
    btn.classList.add("active");
    const view = btn.dataset.view;
    $(`#view-${view}`).classList.add("active");
    if (view === "status") refreshStatus();
    if (view === "posts") loadPosts();
    if (view === "accounts") loadAccounts();
    if (view === "sync") pollLogin();
    if (view === "requests") loadRequests();
    if (view === "config") loadConfig();
  });
});

/* ---------------------------------------------------------------- 总览 */

async function refreshStatus() {
  const cards = $("#status-cards");
  try {
    const data = await api("/api/status");
    cards.innerHTML = [
      ["文章", data.counts.articles],
      ["来源", data.counts.accounts],
      ["事件", data.counts.feeds],
      ["限速", `${data.limiter}s`],
    ]
      .map(
        ([label, value]) =>
          `<div class="card"><div class="label">${esc(label)}</div><div class="value">${esc(value)}</div></div>`
      )
      .join("");

    const issue = data.account_issue || "正常";
    const issueEl = $("#status-issue");
    issueEl.textContent = issue;
    issueEl.className = "value";
    issueEl.style.color =
      issue === "正常" ? "var(--ok)" : issue === "risk_control" ? "var(--warn)" : "var(--danger)";

    const cred = data.credentials || {};
    $("#status-cred").textContent = cred.configured
      ? `已登录：${cred.name || cred.vid}（${cred.source}${cred.refreshable ? "，可续期" : ""}）`
      : "未登录：请到「抓取 / 登录」扫码";

    syncDefaults = data.sync_defaults || syncDefaults;
    const paused = data.paused_until && data.paused_until > Math.floor(Date.now() / 1000);
    const pausedEl = $("#status-paused");
    const resumeBtn = $("#resume-btn");
    if (paused) {
      pausedEl.textContent = `⛔ 风控暂停到 ${new Date(data.paused_until * 1000).toLocaleString()}`;
      pausedEl.className = "small error";
      resumeBtn.style.display = "inline-block";
    } else {
      pausedEl.textContent = "";
      pausedEl.className = "small";
      resumeBtn.style.display = "none";
    }
    loadTunnel();
  } catch (err) {
    showError(cards, err);
  }
}

async function loadTunnel() {
  const el = $("#tunnel-info");
  el.style.whiteSpace = "pre-line";
  try {
    const data = await api("/api/tunnel");
    el.textContent = `${
      data.api_base ? `公网地址：${data.api_base}` : "尚无发布地址"
    }${data.last_status ? `\n最近状态：${data.last_status}` : ""}`;
  } catch (err) {
    el.textContent = `错误：${err.message}`;
  }
}

async function resumePaused() {
  if (!confirm("确认上游已恢复？解除后会立刻允许再次同步。")) return;
  try {
    await api("/api/resume", { method: "POST" });
    refreshStatus();
  } catch (err) {
    alert(err.message);
  }
}

/* ---------------------------------------------------------------- 文章 */

function badge(status) {
  const cls =
    status === "ready" ? "ok" : status === "failed" ? "failed" : status === "empty" ? "empty" : "pending";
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
  rows.innerHTML = `<tr><td colspan="6" class="small">加载中…</td></tr>`;
  try {
    const data = await api(`/api/posts?${params}`);
    $("#post-count").textContent = `共 ${data.count} 条（最多显示 100）`;
    rows.innerHTML = data.items
      .map((item) => {
        const pending =
          item.summary_status === "pending" || item.url_status === "pending"
            ? "1"
            : "0";
        return `
      <tr>
        <td><a href="${esc(item.url || "#")}" target="_blank" rel="noreferrer">${esc(item.title || "(无标题)")}</a>
            <div class="small">${esc(item.article_key)}</div></td>
        <td>${esc(item.account_name)}<div class="small">${esc(item.channel)}</div></td>
        <td class="small">${esc(item.published_at)}</td>
        <td class="small">${esc(item.summary || "")}</td>
        <td>${badge(item.summary_status)}<br>${badge(item.url_status)}</td>
        <td><button class="ghost" data-enrich="${esc(item.article_key)}" data-pending="${pending}">补全</button></td>
      </tr>`;
      })
      .join("");
    rows.querySelectorAll("[data-enrich]").forEach((btn) => {
      btn.addEventListener("click", () => enrich(btn));
    });
  } catch (err) {
    showError(rows, err);
  }
}

async function enrich(btn) {
  const key = btn.dataset.enrich;
  btn.disabled = true;
  btn.textContent = "补全中…";
  try {
    const data = await api(`/api/posts/${encodeURIComponent(key)}/enrich`, { method: "POST" });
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

async function batchEnrich() {
  const keys = [];
  document.querySelectorAll('#post-rows [data-pending="1"]').forEach((btn) => {
    if (keys.length < 20) keys.push(btn.dataset.enrich);
  });
  if (!keys.length) return alert("当前列表没有 pending 的文章");
  if (!confirm(`将补全 ${keys.length} 条（最多 20 条，微信每条约 2 秒）？`)) return;
  const out = $("#post-count");
  out.textContent = `补全中… 0/${keys.length}`;
  try {
    const data = await api("/api/posts/enrich-batch", {
      method: "POST",
      body: JSON.stringify({ keys }),
    });
    const changed = data.items.filter((i) => i.changed).length;
    const failed = data.items.filter((i) => i.error).length;
    out.textContent = `补全完成：${changed} 条有更新，${failed} 条失败`;
    loadPosts();
  } catch (err) {
    out.textContent = `批量补全失败：${err.message}`;
  }
}

/* ---------------------------------------------------------------- 账号 */

async function loadAccounts() {
  const rows = $("#account-rows");
  try {
    const data = await api("/api/accounts");
    rows.innerHTML = data.items
      .map((item) => {
        const custom = item.sync_interval_minutes > 0;
        return `
      <tr>
        <td>${item.avatar_url ? `<img src="${esc(item.avatar_url)}" alt="" style="width:28px;height:28px;border-radius:50%;object-fit:cover">` : "—"}</td>
        <td>${esc(item.channel)}</td>
        <td>${esc(item.account_key)}</td>
        <td>${esc(item.display_name)}</td>
        <td>
          <input type="number" min="0" max="10080" value="${esc(item.sync_interval_minutes)}" data-interval style="width:80px" placeholder="0=继承">
          <div class="small">${custom ? "自定义" : `继承 ${esc(syncDefaults.default_interval_minutes)}`}</div>
        </td>
        <td>
          <input data-quiet value="${esc(item.quiet_hours || "")}" placeholder="继承：${esc(syncDefaults.quiet_hours || "不限制")}" style="width:110px">
          <div class="small">${item.quiet_hours ? "自定义" : "继承全局"}</div>
        </td>
        <td class="small">${esc(item.next_sync_at || "暂停")}</td>
        <td>${esc(item.last_status || "—")}</td>
        <td>${esc(item.articles)}</td>
        <td><button class="ghost" data-save="${esc(item.account_key)}">保存</button></td>
      </tr>`;
      })
      .join("");
    rows.querySelectorAll("[data-save]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const tr = btn.parentElement.parentElement;
        const interval = Number(tr.querySelector("[data-interval]").value) || 0;
        const quiet = tr.querySelector("[data-quiet]").value.trim();
        saveAccount(btn.dataset.save, interval, quiet);
      });
    });
  } catch (err) {
    showError(rows, err);
  }
}

async function saveAccount(key, interval, quiet) {
  try {
    await api(`/api/accounts/${encodeURIComponent(key)}`, {
      method: "PATCH",
      body: JSON.stringify({ interval_minutes: interval, quiet_hours: quiet }),
    });
    loadAccounts();
  } catch (err) {
    alert(err.message);
  }
}

async function addAccount() {
  const link = $("#acc-link").value.trim();
  const book_id = $("#acc-book").value.trim();
  const name = $("#acc-name").value.trim();
  if (!link && !book_id) return alert("需要链接或 book_id");
  try {
    const data = await api("/api/accounts", {
      method: "POST",
      body: JSON.stringify({ link, book_id, name }),
    });
    alert(`已添加（${data.status}）：${data.display_name}`);
    $("#acc-link").value = "";
    $("#acc-book").value = "";
    $("#acc-name").value = "";
    loadAccounts();
  } catch (err) {
    alert(`添加失败：${err.message}`);
  }
}

/* ---------------------------------------------------------------- 同步 / 登录 */

let loginTimer = null;

async function triggerSync() {
  const book = $("#sync-book").value.trim();
  const out = $("#sync-result");
  out.style.display = "block";
  out.textContent = "已提交，等待后台同步…";
  try {
    await api(
      `/api/sync${book ? `?book=${encodeURIComponent(book)}` : ""}`,
      { method: "POST" }
    );
    pollSyncStatus();
  } catch (err) {
    out.textContent = `同步失败：${err.message}`;
  }
}

async function pollSyncStatus() {
  const out = $("#sync-result");
  try {
    const data = await api("/api/sync/status");
    const t = data.task;
    let text = `[${t.status}] ${t.done}/${t.total || "?"}`;
    if (t.stopped) text += `\n⚠ 批次提前结束：${t.stopped}`;
    if (t.error) text += `\n错误：${t.error}`;
    if (t.results && t.results.length) {
      text +=
        "\n\n" +
        t.results
          .map(
            (r) =>
              `${r.book_id}\n  status=${r.status} received=${r.received} new=${r.new}${
                r.message ? `\n  ${r.message}` : ""
              }`
          )
          .join("\n\n");
    }
    out.textContent = text;
    if (t.status === "running" || t.status === "starting") {
      setTimeout(pollSyncStatus, 1500);
    } else {
      refreshStatus();
      loadAccounts();
    }
  } catch (err) {
    out.textContent = `查询进度失败：${err.message}`;
  }
}

async function pollLogin() {
  if (loginTimer) clearInterval(loginTimer);
  await refreshLogin();
  loginTimer = setInterval(refreshLogin, 1500);
}

async function refreshLogin() {
  try {
    const data = await api("/api/login/status");
    const state = data.state || {};
    $("#login-state").textContent = `[${state.status || "idle"}] ${state.message || ""}`;
    const qr = $("#login-qr");
    if (state.qr) {
      qr.src = state.qr;
      qr.style.display = "block";
    } else {
      qr.style.display = "none";
    }
    if (["success", "expired", "declined", "cancelled", "error"].includes(state.status)) {
      if (loginTimer) clearInterval(loginTimer);
      loginTimer = null;
      if (state.status === "success") refreshStatus();
    }
  } catch (err) {
    $("#login-state").textContent = `错误：${err.message}`;
  }
}

async function startLogin() {
  try {
    const data = await api("/api/login/start", { method: "POST" });
    $("#login-state").textContent = `[${data.state.status}] ${data.state.message || ""}`;
    pollLogin();
  } catch (err) {
    alert(`登录失败：${err.message}`);
  }
}

async function cancelLogin() {
  try {
    await api("/api/login/cancel", { method: "POST" });
    refreshLogin();
  } catch (err) {
    alert(err.message);
  }
}

/* ---------------------------------------------------------------- 请求治理 */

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

    const bans = await api("/api/bans");
    $("#ban-rows").innerHTML = bans.items.length
      ? bans.items
          .map(
            (b) => `
        <tr>
          <td>${esc(b.ip)}</td>
          <td>${esc(b.reason)}</td>
          <td class="small">${new Date(b.until_epoch * 1000).toLocaleString()}</td>
          <td><button class="ghost" data-unban="${esc(b.ip)}">解封</button></td>
        </tr>`
          )
          .join("")
      : `<tr><td colspan="4" class="small">没有封禁记录</td></tr>`;
    document.querySelectorAll("[data-unban]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await api(`/api/bans/${encodeURIComponent(btn.dataset.unban)}`, { method: "DELETE" });
        loadRequests();
      });
    });
  } catch (err) {
    showError($("#request-cards"), err);
  }
}

async function addBan() {
  const ip = $("#ban-ip").value.trim();
  const seconds = Number($("#ban-seconds").value) || 3600;
  if (!ip) return alert("请输入 IP");
  try {
    await api("/api/bans", {
      method: "POST",
      body: JSON.stringify({ ip, seconds, reason: "admin-ui" }),
    });
    $("#ban-ip").value = "";
    loadRequests();
  } catch (err) {
    alert(err.message);
  }
}

/* ---------------------------------------------------------------- 日志 / 配置 */

async function loadLogs() {
  const name = $("#log-name").value;
  const lines = Number($("#log-lines").value) || 200;
  const out = $("#log-output");
  out.textContent = "加载中…";
  try {
    const data = await api(`/api/logs?name=${encodeURIComponent(name)}&lines=${lines}`);
    out.textContent = data.lines.length ? data.lines.join("\n") : "（日志为空）";
  } catch (err) {
    out.textContent = `错误：${err.message}`;
  }
}

async function loadConfig() {
  const out = $("#config-output");
  try {
    const data = await api("/api/config");
    out.textContent = JSON.stringify(data, null, 2);
  } catch (err) {
    out.textContent = `错误：${err.message}`;
  }
}

/* ---------------------------------------------------------------- 初始 */

refreshStatus();
