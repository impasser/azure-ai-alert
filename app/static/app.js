(() => {
  const state = {
    rules: [],
    logs: [],
    logsOffset: 0,
    logsLimit: 30,
    logsTotal: 0,
    subscriptions: [],
    tgRecipients: [],
  };

  const $ = (id) => document.getElementById(id);

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function formatTokens(n) {
    const num = Number(n || 0);
    if (num >= 100_000_000) {
      return `${num.toLocaleString()} (${(num / 100_000_000).toFixed(2)} 億)`;
    }
    if (num >= 10_000) {
      return `${num.toLocaleString()} (${(num / 10_000).toFixed(1)} 萬)`;
    }
    return num.toLocaleString();
  }

  function formatTime(isoStr) {
    if (!isoStr) return "-";
    const d = new Date(isoStr);
    if (isNaN(d.getTime())) return isoStr;
    return d.toLocaleString("zh-TW", { hour12: false });
  }

  function computeWindowPreview(val, unit) {
    const v = Math.max(1, parseInt(val, 10) || 1);
    if (unit === "days") return `P${v}D（過去 ${v} 天）`;
    if (unit === "hours") {
      if (v === 24) return `P1D（過去 24 小時）`;
      if (v % 24 === 0) return `P${v / 24}D（過去 ${v} 小時）`;
      return `PT${v}H（過去 ${v} 小時）`;
    }
    if (v === 60) return `PT1H（過去 60 分鐘）`;
    if (v === 1440) return `P1D（過去 1440 分鐘）`;
    return `PT${v}M（過去 ${v} 分鐘）`;
  }

  function showToast(msg, type = "info") {
    const container = $("toastContainer");
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.textContent = msg;
    container.appendChild(el);
    setTimeout(() => el.remove(), 4200);
  }

  async function apiFetch(url, options = {}) {
    const opts = {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    };
    const resp = await fetch(url, opts);
    if (resp.status === 401 && !url.includes("/api/auth/login")) {
      showLoginView();
      throw new Error("請先登入管理員帳號");
    }
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.detail || `請求失敗 (${resp.status})`);
    }
    return data;
  }

  // ---------- Auth & View Switching ----------
  function showLoginView() {
    $("appView").classList.add("hidden");
    $("loginView").classList.remove("hidden");
  }

  function showAppView(username) {
    $("loginView").classList.add("hidden");
    $("appView").classList.remove("hidden");
    $("welcomeUser").textContent = `管理員：${username}`;
  }

  async function checkSession() {
    try {
      const me = await apiFetch("/api/auth/me");
      showAppView(me.username);
      await loadAllData();
    } catch {
      showLoginView();
    }
  }

  $("loginForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    $("loginError").textContent = "";
    const btn = $("loginSubmitBtn");
    btn.disabled = true;
    try {
      const res = await apiFetch("/api/auth/login", {
        method: "POST",
        body: JSON.stringify({
          username: $("loginUsername").value,
          password: $("loginPassword").value,
        }),
      });
      $("loginPassword").value = "";
      showAppView(res.username);
      showToast("登入成功", "success");
      await loadAllData();
    } catch (err) {
      $("loginError").textContent = err.message;
    } finally {
      btn.disabled = false;
    }
  });

  $("logoutBtn").addEventListener("click", async () => {
    await apiFetch("/api/auth/logout", { method: "POST" }).catch(() => {});
    showLoginView();
  });

  // ---------- Tabs ----------
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.add("hidden"));
      btn.classList.add("active");
      $(btn.dataset.tab).classList.remove("hidden");
    });
  });

  async function loadAllData() {
    await Promise.all([loadOverview(), loadRules(), loadSettings()]);
    await loadLogs();
  }

  // ---------- Overview & Suppressions & Runs ----------
  async function loadOverview() {
    const data = await apiFetch("/api/overview");
    $("statAzureAccounts").textContent = `${data.subscriptions_count} 訂閱 / ${data.accounts_count} 帳號`;
    $("statAzureStatus").textContent = data.configured_azure ? "已設定 Azure 應用程式憑證" : "尚未完成 Azure 憑證設定";
    $("statRulesCount").textContent = `${data.rules_enabled} / ${data.rules_total}`;
    $("statTelegramStatus").textContent = data.telegram_enabled ? "已啟用" : "未啟用";
    $("statTelegramStatus").style.color = data.telegram_enabled ? "var(--success)" : "var(--text-muted)";
    $("statSuppressionsCount").textContent = String(data.active_suppressions.length);

    const sched = data.scheduler;
    if (sched.enabled) {
      const nextStr = sched.next_run_time ? `｜下次：${formatTime(sched.next_run_time)}` : "";
      $("schedulerStatusText").textContent = `自動檢查：每 ${sched.interval_minutes} 分鐘${nextStr}`;
    } else {
      $("schedulerStatusText").textContent = "自動檢查：已暫停";
    }

    renderSuppressions(data.active_suppressions || []);
    renderRuns(data.recent_runs || []);
  }

  function renderSuppressions(items) {
    const card = $("suppressionsCard");
    const tbody = $("suppressionsTableBody");
    if (!items.length) {
      card.classList.add("hidden");
      tbody.innerHTML = "";
      return;
    }
    card.classList.remove("hidden");
    tbody.innerHTML = items
      .map(
        (s) => `
      <tr>
        <td><strong>${escapeHtml(s.rule_name)}</strong></td>
        <td><code>${escapeHtml(s.target_label)}</code></td>
        <td>${escapeHtml(formatTokens(s.last_tokens))}</td>
        <td>${escapeHtml(formatTime(s.last_notified_at))}</td>
        <td>${escapeHtml(formatTime(s.cooldown_until))}</td>
        <td>
          <button class="btn btn-secondary btn-sm" data-release-key="${escapeHtml(s.suppression_key)}">解除抑制</button>
        </td>
      </tr>
    `
      )
      .join("");

    tbody.querySelectorAll("[data-release-key]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const key = btn.getAttribute("data-release-key");
        await apiFetch(`/api/suppressions?key=${encodeURIComponent(key)}`, { method: "DELETE" });
        showToast("已解除該項目的抑制狀態", "success");
        await loadOverview();
      });
    });
  }

  $("clearAllSuppressionsBtn").addEventListener("click", async () => {
    await apiFetch("/api/suppressions", { method: "DELETE" });
    showToast("已解除所有抑制冷卻狀態", "success");
    await loadOverview();
  });

  function renderRuns(runs) {
    const tbody = $("runsTableBody");
    if (!runs.length) {
      tbody.innerHTML = `<tr><td colspan="5" style="text-align:center;color:var(--text-muted);">尚無執行記錄，設定完成後可點選右上角「立即執行檢查」</td></tr>`;
      return;
    }
    const statusBadge = (st) => {
      if (st === "success") return `<span class="badge badge-ok">完成</span>`;
      if (st === "partial_error") return `<span class="badge badge-suppressed">部分警告</span>`;
      if (st === "running") return `<span class="badge badge-muted">執行中</span>`;
      return `<span class="badge badge-alert">設定或連線錯誤</span>`;
    };
    tbody.innerHTML = runs
      .map(
        (r) => `
      <tr>
        <td>#${r.id}</td>
        <td>${r.trigger_type === "manual" ? "手動觸發" : "定時排程"}</td>
        <td>${escapeHtml(formatTime(r.started_at))}</td>
        <td>${statusBadge(r.status)}</td>
        <td>${escapeHtml(r.summary_message)}</td>
      </tr>
    `
      )
      .join("");
  }

  // ---------- Trigger Manual Check ----------
  $("runCheckNowBtn").addEventListener("click", async () => {
    const btn = $("runCheckNowBtn");
    btn.disabled = true;
    const origText = btn.textContent;
    btn.textContent = "檢查執行中...";
    try {
      const res = await apiFetch("/api/check/run", { method: "POST" });
      if (res.status === "error") {
        showToast(res.message, "error");
      } else {
        showToast(`檢查完成：${res.message}`, "success");
      }
      state.logsOffset = 0;
      await Promise.all([loadOverview(), loadLogs()]);
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = origText;
    }
  });

  // ---------- Check Logs & Detail Breakdown ----------
  async function loadLogs() {
    const statusFilter = $("logStatusFilter").value;
    const ruleId = $("logRuleFilter").value;
    const params = new URLSearchParams({
      limit: String(state.logsLimit),
      offset: String(state.logsOffset),
      status_filter: statusFilter,
    });
    if (ruleId) params.set("rule_id", ruleId);

    const data = await apiFetch(`/api/logs?${params.toString()}`);
    state.logs = data.items || [];
    state.logsTotal = data.total || 0;
    renderLogs();
  }

  function renderLogStatusBadge(st) {
    switch (st) {
      case "ok":
        return `<span class="badge badge-ok">未超標</span>`;
      case "alert_sent":
        return `<span class="badge badge-alert">已觸發告警</span>`;
      case "suppressed":
        return `<span class="badge badge-suppressed">超標 (抑制中)</span>`;
      case "notify_failed":
        return `<span class="badge badge-alert">推播失敗</span>`;
      default:
        return `<span class="badge badge-muted">${escapeHtml(st)}</span>`;
    }
  }

  function renderLogs() {
    const tbody = $("logsTableBody");
    $("logsTotalText").textContent = `共 ${state.logsTotal} 筆檢查記錄`;
    const curPage = Math.floor(state.logsOffset / state.logsLimit) + 1;
    const maxPage = Math.max(1, Math.ceil(state.logsTotal / state.logsLimit));
    $("logsPageInfo").textContent = `第 ${curPage} / ${maxPage} 頁`;
    $("logsPrevBtn").disabled = state.logsOffset <= 0;
    $("logsNextBtn").disabled = state.logsOffset + state.logsLimit >= state.logsTotal;

    if (!state.logs.length) {
      tbody.innerHTML = `<tr><td colspan="7" style="text-align:center; color:var(--text-muted);">目前沒有符合條件的檢查日誌</td></tr>`;
      return;
    }

    tbody.innerHTML = state.logs
      .map(
        (item, idx) => `
      <tr>
        <td>${escapeHtml(formatTime(item.checked_at))}</td>
        <td>
          <div><strong>${escapeHtml(item.rule_name)}</strong></div>
          <div class="form-hint" style="margin:2px 0 0;">${escapeHtml(item.window_label)} (<code>${escapeHtml(item.window_iso)}</code>)</div>
        </td>
        <td>
          <div>${escapeHtml(item.target_label)}</div>
          ${item.message ? `<div class="form-hint" style="margin:2px 0 0;">${escapeHtml(item.message)}</div>` : ""}
        </td>
        <td>
          <div><strong>${escapeHtml(formatTokens(item.evaluated_tokens))}</strong></div>
          <div class="form-hint" style="margin:2px 0 0;">門檻：${escapeHtml(formatTokens(item.threshold_tokens))}</div>
        </td>
        <td>
          <div>P: ${Number(item.prompt_tokens || 0).toLocaleString()}</div>
          <div class="form-hint" style="margin:2px 0 0;">G: ${Number(item.generated_tokens || 0).toLocaleString()}</div>
        </td>
        <td>${renderLogStatusBadge(item.status)}</td>
        <td>
          <button class="btn btn-secondary btn-sm" data-log-idx="${idx}">模型明細</button>
        </td>
      </tr>
    `
      )
      .join("");

    tbody.querySelectorAll("[data-log-idx]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const idx = Number(btn.getAttribute("data-log-idx"));
        openLogDetailModal(state.logs[idx]);
      });
    });
  }

  function openLogDetailModal(item) {
    if (!item) return;
    $("detailModalTitle").textContent = `${item.rule_name} — 檢查明細`;
    const breakdown = (item.details && item.details.breakdown) || [];

    let html = `
      <div style="margin-bottom:14px; font-size:13.5px; line-height:1.7;">
        <div><strong>檢查時間：</strong>${escapeHtml(formatTime(item.checked_at))}</div>
        <div><strong>統計區間：</strong>${escapeHtml(item.window_label)} (<code>${escapeHtml(item.window_iso)}</code>)</div>
        <div><strong>評估目標：</strong>${escapeHtml(item.target_label)}</div>
        <div><strong>實際用量：</strong><strong>${escapeHtml(formatTokens(item.evaluated_tokens))}</strong>（門檻：${escapeHtml(formatTokens(item.threshold_tokens))}）</div>
        <div><strong>狀態說明：</strong>${escapeHtml(item.message)}</div>
      </div>
      <h4 style="margin: 14px 0 10px; font-size:14px;">各訂閱 / AI 帳號 / 模型 Token 用量明細：</h4>
    `;

    if (!breakdown.length) {
      html += `<div class="form-hint">此記錄無帳號或模型明細資料。</div>`;
    } else {
      html += breakdown
        .map((acc) => {
          const subTitle = acc.subscription_alias
            ? `${acc.subscription_alias} (${acc.subscription_id})`
            : acc.subscription_id;
          const models = acc.models || [];
          const modelRows = models.length
            ? models
                .map(
                  (m) => `
              <tr>
                <td><code>${escapeHtml(m.model_name)}</code></td>
                <td>${Number(m.prompt_tokens || 0).toLocaleString()}</td>
                <td>${Number(m.generated_tokens || 0).toLocaleString()}</td>
                <td><strong>${escapeHtml(formatTokens(m.total_tokens))}</strong></td>
              </tr>
            `
                )
                .join("")
            : `<tr><td colspan="4" style="color:var(--text-muted); text-align:center;">此時間區間內無模型 Token 消耗</td></tr>`;

          return `
            <div class="breakdown-acc">
              <div class="breakdown-acc-title">
                <span>AI 帳號：<code>${escapeHtml(acc.account_name)}</code> (RG: <code>${escapeHtml(acc.resource_group)}</code>)</span>
                <span>小計：<strong>${escapeHtml(formatTokens(acc.total_tokens))}</strong></span>
              </div>
              <div class="form-hint" style="margin:0 0 8px;">訂閱 ID：<code>${escapeHtml(subTitle)}</code></div>
              <div class="table-wrap">
                <table>
                  <thead>
                    <tr>
                      <th>模型部署名稱 (ModelDeploymentName)</th>
                      <th>ProcessedPromptTokens</th>
                      <th>GeneratedTokens</th>
                      <th>合計 Tokens</th>
                    </tr>
                  </thead>
                  <tbody>${modelRows}</tbody>
                </table>
              </div>
            </div>
          `;
        })
        .join("");
    }

    $("detailModalBody").innerHTML = html;
    $("detailModal").classList.remove("hidden");
  }

  $("closeDetailModalBtn").addEventListener("click", () => $("detailModal").classList.add("hidden"));
  $("okDetailModalBtn").addEventListener("click", () => $("detailModal").classList.add("hidden"));

  $("refreshLogsBtn").addEventListener("click", () => {
    state.logsOffset = 0;
    loadOverview();
    loadLogs();
  });
  $("logStatusFilter").addEventListener("change", () => {
    state.logsOffset = 0;
    loadLogs();
  });
  $("logRuleFilter").addEventListener("change", () => {
    state.logsOffset = 0;
    loadLogs();
  });
  $("logsPrevBtn").addEventListener("click", () => {
    state.logsOffset = Math.max(0, state.logsOffset - state.logsLimit);
    loadLogs();
  });
  $("logsNextBtn").addEventListener("click", () => {
    state.logsOffset += state.logsLimit;
    loadLogs();
  });

  // ---------- Alert Rules CRUD ----------
  async function loadRules() {
    const data = await apiFetch("/api/rules");
    state.rules = data.items || [];
    renderRulesTable();
    populateLogRuleFilter();
  }

  function populateLogRuleFilter() {
    const sel = $("logRuleFilter");
    const current = sel.value;
    sel.innerHTML =
      `<option value="">所有告警規則</option>` +
      state.rules.map((r) => `<option value="${r.id}">${escapeHtml(r.name)}</option>`).join("");
    sel.value = current;
  }

  function scopeText(rule) {
    const map = {
      subscription: "整個訂閱總和",
      account: "單一 AI 帳號",
      model: "單一模型部署",
    };
    let s = map[rule.scope_level] || rule.scope_level;
    const filters = [];
    if (rule.subscription_filter && rule.subscription_filter !== "*") {
      filters.push(`訂閱: ${rule.subscription_filter}`);
    }
    if (rule.account_filter && rule.account_filter !== "*") {
      filters.push(`帳號: ${rule.account_filter}`);
    }
    if (filters.length) s += ` (${filters.join(", ")})`;
    return s;
  }

  function renderRulesTable() {
    const tbody = $("rulesTableBody");
    if (!state.rules.length) {
      tbody.innerHTML = `<tr><td colspan="7" style="text-align:center;color:var(--text-muted);">尚未建立任何告警規則，請點選右上角「+ 新增告警條件」</td></tr>`;
      return;
    }

    tbody.innerHTML = state.rules
      .map(
        (r) => `
      <tr>
        <td>
          <input type="checkbox" data-toggle-rule="${r.id}" ${r.enabled ? "checked" : ""} style="width:17px;height:17px;cursor:pointer;" />
        </td>
        <td><strong>${escapeHtml(r.name)}</strong></td>
        <td><code>${escapeHtml(computeWindowPreview(r.window_value, r.window_unit))}</code></td>
        <td>${escapeHtml(scopeText(r))}</td>
        <td><strong>${escapeHtml(formatTokens(r.threshold_tokens))}</strong></td>
        <td>${r.cooldown_minutes > 0 ? `${r.cooldown_minutes} 分鐘內只通知一次` : "不抑制"}</td>
        <td>
          <div style="display:flex; gap:6px;">
            <button class="btn btn-secondary btn-sm" data-edit-rule="${r.id}">編輯</button>
            <button class="btn btn-danger btn-sm" data-del-rule="${r.id}">刪除</button>
          </div>
        </td>
      </tr>
    `
      )
      .join("");

    tbody.querySelectorAll("[data-toggle-rule]").forEach((chk) => {
      chk.addEventListener("change", async () => {
        const id = Number(chk.getAttribute("data-toggle-rule"));
        const rule = state.rules.find((x) => x.id === id);
        if (!rule) return;
        try {
          await apiFetch(`/api/rules/${id}`, {
            method: "PUT",
            body: JSON.stringify({ ...rule, enabled: chk.checked }),
          });
          showToast(`已${chk.checked ? "啟用" : "停用"}規則：${rule.name}`, "success");
          await Promise.all([loadRules(), loadOverview()]);
        } catch (err) {
          chk.checked = !chk.checked;
          showToast(err.message, "error");
        }
      });
    });

    tbody.querySelectorAll("[data-edit-rule]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const id = Number(btn.getAttribute("data-edit-rule"));
        const rule = state.rules.find((x) => x.id === id);
        if (rule) openRuleModal(rule);
      });
    });

    tbody.querySelectorAll("[data-del-rule]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const id = Number(btn.getAttribute("data-del-rule"));
        const rule = state.rules.find((x) => x.id === id);
        if (!rule) return;
        if (!confirm(`確定要刪除規則「${rule.name}」嗎？`)) return;
        await apiFetch(`/api/rules/${id}`, { method: "DELETE" });
        showToast("已刪除告警規則", "success");
        await Promise.all([loadRules(), loadOverview()]);
      });
    });
  }

  function updateRuleModalPreviews() {
    $("ruleWindowPreview").textContent =
      "對應 API timespan: " +
      computeWindowPreview($("ruleWindowValue").value, $("ruleWindowUnit").value);
    $("ruleThresholdPreview").textContent =
      "門檻換算：" + formatTokens($("ruleThresholdInput").value) + " Tokens";
  }

  $("ruleWindowValue").addEventListener("input", updateRuleModalPreviews);
  $("ruleWindowUnit").addEventListener("change", updateRuleModalPreviews);
  $("ruleThresholdInput").addEventListener("input", updateRuleModalPreviews);

  function openRuleModal(rule = null) {
    $("ruleModalTitle").textContent = rule ? "編輯告警條件" : "新增告警條件";
    $("ruleIdInput").value = rule ? String(rule.id) : "";
    $("ruleNameInput").value = rule ? rule.name : "";
    $("ruleWindowValue").value = rule ? rule.window_value : 1;
    $("ruleWindowUnit").value = rule ? rule.window_unit : "hours";
    $("ruleThresholdInput").value = rule ? rule.threshold_tokens : 1000000;
    $("ruleScopeLevel").value = rule ? rule.scope_level : "subscription";
    $("ruleMetricType").value = rule ? rule.metric_type : "total";
    $("ruleSubFilter").value = rule ? rule.subscription_filter : "*";
    $("ruleAccFilter").value = rule ? rule.account_filter : "*";
    $("ruleCooldownInput").value = rule ? rule.cooldown_minutes : 60;
    $("ruleEnabledInput").checked = rule ? Boolean(rule.enabled) : true;
    updateRuleModalPreviews();
    $("ruleModal").classList.remove("hidden");
  }

  $("addRuleBtn").addEventListener("click", () => openRuleModal(null));
  $("closeRuleModalBtn").addEventListener("click", () => $("ruleModal").classList.add("hidden"));
  $("cancelRuleModalBtn").addEventListener("click", () => $("ruleModal").classList.add("hidden"));

  $("ruleForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const id = $("ruleIdInput").value;
    const payload = {
      name: $("ruleNameInput").value.trim(),
      enabled: $("ruleEnabledInput").checked,
      window_value: Number($("ruleWindowValue").value),
      window_unit: $("ruleWindowUnit").value,
      threshold_tokens: Number($("ruleThresholdInput").value),
      scope_level: $("ruleScopeLevel").value,
      metric_type: $("ruleMetricType").value,
      subscription_filter: $("ruleSubFilter").value.trim() || "*",
      account_filter: $("ruleAccFilter").value.trim() || "*",
      cooldown_minutes: Number($("ruleCooldownInput").value),
    };
    try {
      if (id) {
        await apiFetch(`/api/rules/${id}`, { method: "PUT", body: JSON.stringify(payload) });
        showToast("已更新告警規則", "success");
      } else {
        await apiFetch("/api/rules", { method: "POST", body: JSON.stringify(payload) });
        showToast("已新增告警規則", "success");
      }
      $("ruleModal").classList.add("hidden");
      await Promise.all([loadRules(), loadOverview()]);
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  // ---------- Settings (Azure & Telegram) ----------
  function renderSubscriptionsRows() {
    const container = $("subscriptionsListContainer");
    if (!state.subscriptions.length) {
      state.subscriptions.push({ id: "", alias: "", enabled: true });
    }
    container.innerHTML = state.subscriptions
      .map(
        (s, i) => `
      <div class="list-row">
        <input type="checkbox" data-sub-enabled="${i}" ${s.enabled !== false ? "checked" : ""} title="啟用監控" style="width:17px;height:17px;" />
        <input type="text" class="grow" data-sub-id="${i}" value="${escapeHtml(s.id)}" placeholder="訂閱 ID (例如：e11e1d7f-32cb-4d16-a474-13a0b661cc4c)" />
        <input type="text" style="width:200px;" data-sub-alias="${i}" value="${escapeHtml(s.alias || "")}" placeholder="備註別名 (選填)" />
        <button type="button" class="btn btn-danger btn-sm" data-sub-remove="${i}">移除</button>
      </div>
    `
      )
      .join("");

    container.querySelectorAll("[data-sub-enabled]").forEach((el) => {
      el.addEventListener("change", () => {
        state.subscriptions[Number(el.dataset.subEnabled)].enabled = el.checked;
      });
    });
    container.querySelectorAll("[data-sub-id]").forEach((el) => {
      el.addEventListener("input", () => {
        state.subscriptions[Number(el.dataset.subId)].id = el.value.trim();
      });
    });
    container.querySelectorAll("[data-sub-alias]").forEach((el) => {
      el.addEventListener("input", () => {
        state.subscriptions[Number(el.dataset.subAlias)].alias = el.value.trim();
      });
    });
    container.querySelectorAll("[data-sub-remove]").forEach((el) => {
      el.addEventListener("click", () => {
        state.subscriptions.splice(Number(el.dataset.subRemove), 1);
        renderSubscriptionsRows();
      });
    });
  }

  $("addSubscriptionRowBtn").addEventListener("click", () => {
    state.subscriptions.push({ id: "", alias: "", enabled: true });
    renderSubscriptionsRows();
  });

  function renderTgRecipientsRows() {
    const container = $("tgRecipientsContainer");
    if (!state.tgRecipients.length) {
      state.tgRecipients.push({ chat_id: "", label: "", enabled: true });
    }
    container.innerHTML = state.tgRecipients
      .map(
        (r, i) => `
      <div class="list-row">
        <input type="checkbox" data-tg-enabled="${i}" ${r.enabled !== false ? "checked" : ""} title="啟用" style="width:17px;height:17px;" />
        <input type="text" class="grow" data-tg-chat="${i}" value="${escapeHtml(r.chat_id)}" placeholder="頻道 ID (如 -1001234567890 或 @channel) 或個人 Chat ID" />
        <input type="text" style="width:200px;" data-tg-label="${i}" value="${escapeHtml(r.label || "")}" placeholder="接收者備註 (選填)" />
        <button type="button" class="btn btn-danger btn-sm" data-tg-remove="${i}">移除</button>
      </div>
    `
      )
      .join("");

    container.querySelectorAll("[data-tg-enabled]").forEach((el) => {
      el.addEventListener("change", () => {
        state.tgRecipients[Number(el.dataset.tgEnabled)].enabled = el.checked;
      });
    });
    container.querySelectorAll("[data-tg-chat]").forEach((el) => {
      el.addEventListener("input", () => {
        state.tgRecipients[Number(el.dataset.tgChat)].chat_id = el.value.trim();
      });
    });
    container.querySelectorAll("[data-tg-label]").forEach((el) => {
      el.addEventListener("input", () => {
        state.tgRecipients[Number(el.dataset.tgLabel)].label = el.value.trim();
      });
    });
    container.querySelectorAll("[data-tg-remove]").forEach((el) => {
      el.addEventListener("click", () => {
        state.tgRecipients.splice(Number(el.dataset.tgRemove), 1);
        renderTgRecipientsRows();
      });
    });
  }

  $("addTgRecipientBtn").addEventListener("click", () => {
    state.tgRecipients.push({ chat_id: "", label: "", enabled: true });
    renderTgRecipientsRows();
  });

  function syncTelegramSectionVisibility() {
    if ($("telegramEnabled").checked) {
      $("telegramConfigSection").classList.remove("hidden");
    } else {
      $("telegramConfigSection").classList.add("hidden");
    }
  }
  $("telegramEnabled").addEventListener("change", syncTelegramSectionVisibility);

  async function loadSettings() {
    const s = await apiFetch("/api/settings");
    $("azureTenantId").value = s.azure_tenant_id || "";
    $("azureClientId").value = s.azure_client_id || "";
    $("azureClientSecret").value = s.azure_client_secret || "";
    $("checkIntervalMinutes").value = s.check_interval_minutes || 5;
    $("schedulerEnabled").checked = s.scheduler_enabled !== false;

    state.subscriptions = (s.subscriptions || []).length
      ? s.subscriptions
      : [{ id: "", alias: "", enabled: true }];
    renderSubscriptionsRows();

    $("telegramEnabled").checked = Boolean(s.telegram_enabled);
    $("telegramBotToken").value = s.telegram_bot_token || "";
    state.tgRecipients = (s.telegram_recipients || []).length
      ? s.telegram_recipients
      : [{ chat_id: "", label: "", enabled: true }];
    renderTgRecipientsRows();
    syncTelegramSectionVisibility();
  }

  function collectSettingsPayload() {
    return {
      azure_tenant_id: $("azureTenantId").value.trim(),
      azure_client_id: $("azureClientId").value.trim(),
      azure_client_secret: $("azureClientSecret").value,
      subscriptions: state.subscriptions.filter((s) => s.id && s.id.trim()),
      check_interval_minutes: Math.max(1, Number($("checkIntervalMinutes").value) || 5),
      scheduler_enabled: $("schedulerEnabled").checked,
      telegram_enabled: $("telegramEnabled").checked,
      telegram_bot_token: $("telegramBotToken").value,
      telegram_recipients: state.tgRecipients.filter((r) => r.chat_id && r.chat_id.trim()),
      email_enabled: false,
    };
  }

  $("settingsForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = $("saveSettingsBtn");
    btn.disabled = true;
    try {
      const payload = collectSettingsPayload();
      await apiFetch("/api/settings", { method: "PUT", body: JSON.stringify(payload) });
      showToast("所有設定已成功儲存！", "success");
      await Promise.all([loadSettings(), loadOverview()]);
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      btn.disabled = false;
    }
  });

  // Discover Azure subscriptions & accounts
  $("discoverAzureBtn").addEventListener("click", async () => {
    const btn = $("discoverAzureBtn");
    btn.disabled = true;
    const orig = btn.textContent;
    btn.textContent = "連線探索中...";
    try {
      const payload = collectSettingsPayload();
      const res = await apiFetch("/api/azure/discover", {
        method: "POST",
        body: JSON.stringify({
          azure_tenant_id: payload.azure_tenant_id,
          azure_client_id: payload.azure_client_id,
          azure_client_secret: payload.azure_client_secret,
          subscriptions: payload.subscriptions,
        }),
      });

      // Auto-populate accessible subscriptions if user hasn't typed any yet
      const existingIds = new Set(state.subscriptions.map((s) => s.id).filter(Boolean));
      let addedCount = 0;
      for (const sub of res.accessible_subscriptions || []) {
        if (sub.subscription_id && !existingIds.has(sub.subscription_id)) {
          // Remove blank placeholder row first
          state.subscriptions = state.subscriptions.filter((s) => s.id && s.id.trim());
          state.subscriptions.push({
            id: sub.subscription_id,
            alias: sub.display_name || "",
            enabled: true,
          });
          existingIds.add(sub.subscription_id);
          addedCount++;
        }
      }
      if (addedCount > 0) {
        renderSubscriptionsRows();
      }

      const box = $("discoveredBox");
      const content = $("discoveredContent");
      box.classList.remove("hidden");

      const subsHtml = (res.accessible_subscriptions || []).length
        ? `<div>✅ OAuth 驗證成功！此應用程式可存取 <strong>${res.accessible_subscriptions.length}</strong> 個訂閱${addedCount ? `（已自動帶入 ${addedCount} 個訂閱 ID，請記得按下方儲存）` : ""}。</div>`
        : `<div>✅ OAuth 驗證成功！（未列出全域訂閱，請直接於上方填入指定的訂閱 ID）</div>`;

      const accs = res.discovered_accounts || [];
      const accsHtml = accs.length
        ? `<div style="margin-top:8px;">🔍 已探索到 <strong>${accs.length}</strong> 個 AI 帳號：</div>
           <ul style="margin:6px 0 0; padding-left:20px;">
             ${accs
               .map(
                 (a) =>
                   `<li><code>${escapeHtml(a.account_name)}</code> (類型: ${escapeHtml(a.kind || "AI")}, RG: <code>${escapeHtml(a.resource_group)}</code>, 區域: ${escapeHtml(a.location)})</li>`
               )
               .join("")}
           </ul>`
        : `<div style="margin-top:6px; color:var(--text-muted);">（請先填入或儲存訂閱 ID 後再次點擊即可預覽該訂閱下的所有 AI 帳號）</div>`;

      const errHtml = (res.scan_errors || []).length
        ? `<div style="margin-top:8px; color:var(--danger);">⚠️ 部分錯誤：${escapeHtml(res.scan_errors.join("；"))}</div>`
        : "";

      content.innerHTML = subsHtml + accsHtml + errHtml;
      showToast("Azure 連線測試成功！", "success");
      await loadOverview();
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = orig;
    }
  });

  // Test Telegram Notification
  $("testTelegramBtn").addEventListener("click", async () => {
    const btn = $("testTelegramBtn");
    btn.disabled = true;
    try {
      const payload = collectSettingsPayload();
      const res = await apiFetch("/api/telegram/test", {
        method: "POST",
        body: JSON.stringify({
          telegram_bot_token: payload.telegram_bot_token,
          telegram_recipients: payload.telegram_recipients,
        }),
      });
      showToast(`Telegram 測試訊息已發送（成功 ${res.sent} 個，失敗 ${res.failed} 個）`, "success");
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      btn.disabled = false;
    }
  });

  // Boot
  checkSession();
})();
