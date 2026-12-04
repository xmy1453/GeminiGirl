/* @module 08-feature-proactive.js */
/* 主动聊天频率控制与触发记录 */

// 主动聊天
function renderProactiveForm(p) {
  document.getElementById("pro-enabled").value = String(!!p.enabled);
  document.getElementById("pro-preset").value = p.frequency_preset || "balanced";
  document.getElementById("pro-max-daily").value = p.max_daily_contacts ?? 4;
  document.getElementById("pro-interval").value = p.min_interval_minutes ?? 120;
  document.getElementById("pro-idle").value = p.min_idle_minutes ?? 45;
  document.getElementById("pro-streak").value = p.max_unanswered_streak ?? 2;
  document.getElementById("pro-qstart").value = p.quiet_start || "23:30";
  document.getElementById("pro-qend").value = p.quiet_end || "08:00";
  document.getElementById("pro-quiet").checked = p.quiet_enabled !== false;
}

async function saveProactiveConfig() {
  await callApi("manage_proactive", {
    op: "update",
    config: {
      enabled: document.getElementById("pro-enabled").value === "true",
      frequency_preset: document.getElementById("pro-preset").value,
      max_daily_contacts: Number(document.getElementById("pro-max-daily").value),
      min_interval_minutes: Number(document.getElementById("pro-interval").value),
      min_idle_minutes: Number(document.getElementById("pro-idle").value),
      max_unanswered_streak: Number(document.getElementById("pro-streak").value),
      quiet_start: document.getElementById("pro-qstart").value.trim(),
      quiet_end: document.getElementById("pro-qend").value.trim(),
      quiet_enabled: document.getElementById("pro-quiet").checked,
      pause_until: "",
    },
  });
  showToast("主动聊天配置已保存");
  await refreshAll();
}

async function pauseProactive(minutes) {
  await callApi("manage_proactive", { op: "pause", minutes });
  showToast(`已暂停主动聊天 ${minutes} 分钟`);
  await refreshAll();
}

async function testProactiveNow() {
  showToast("正在生成主动测试消息...");
  const res = await callApi("manage_proactive", { op: "test" });
  if (res.triggered) showToast(" 生成成功：" + (res.message || "").slice(0, 50));
  else showToast(" 未触发：" + res.reason);
  await loadProactiveLogs();
}

async function loadProactiveLogs() {
  const res = await callApi("manage_proactive", { op: "status" });
  const box = document.getElementById("proactive-logs");
  const logs = res.logs || [];
  box.innerHTML = logs.slice(0, 8).map((l) => `
    <div class="list-item">
      <div>
        <span class="tag ${l.delivered ? 'ok' : ''}">${l.decision}</span>
        <span class="tag">${l.trigger_type}</span>
        ${escapeHtml(l.message_preview || l.reason)}
      </div>
      <span style="font-size:11px;color:var(--text-secondary);">${(l.created_at || "").slice(0, 19).replace("T", " ")}</span>
    </div>
  `).join("");
}
