/* @module 04-core-state.js */
/* 全局状态拉取与渲染（状态胶囊、连接诊断、模型下拉回填） */

// 状态刷新
let globalState = null;
let isMutatingVersion = false;

async function refreshAll() {
  try {
    globalState = await callApi("dashboard_state");
    renderState(globalState);
    await Promise.all([loadMemories(), loadPersonaPage(), loadSkills(), loadProactiveLogs()]);
  } catch (e) {
    showToast("加载状态失败：" + e.message);
  }
}

function populateModelSelect(selectId, routeId, selectedModel) {
  const sel = document.getElementById(selectId);
  const catalog = (globalState && globalState.model_catalog) || {};
  const list = catalog[routeId] || catalog["antigravity"] || [];
  let optionsHtml = list.map((m) => `<option value="${escapeAttr(m.id)}">${escapeHtml(m.name || m.id)}${m.vision ? " " : ""}</option>`).join("");
  if (selectedModel && !list.some((m) => m.id === selectedModel)) {
    optionsHtml = `<option value="${escapeAttr(selectedModel)}">${escapeHtml(selectedModel)} (当前)</option>` + optionsHtml;
  }
  if (!optionsHtml) {
    optionsHtml = `<option value="">（暂无可用模型，请先拉取）</option>`;
  }
  sel.innerHTML = optionsHtml;
  if (selectedModel) sel.value = selectedModel;
}

function onRouteChange(targetKind) {
  if (!globalState) return;
  if (targetKind === "chat") {
    const r = document.getElementById("cfg-active-route").value;
    const catalog = globalState.model_catalog || {};
    const first = (catalog[r] && catalog[r][0] && catalog[r][0].id) || "";
    populateModelSelect("cfg-default-model", r, first);
  } else if (targetKind === "vision") {
    const r = document.getElementById("vis-provider").value;
    const catalog = globalState.model_catalog || {};
    const first = (catalog[r] && catalog[r][0] && catalog[r][0].id) || "";
    populateModelSelect("vis-model", r, first);
  }
}

function onVisionModeChange() {
  const mode = document.getElementById("vis-mode").value;
  const disabled = mode !== "dedicated";
  document.getElementById("vis-provider").disabled = disabled;
  document.getElementById("vis-model").disabled = disabled;
}

function renderState(s) {
  document.getElementById("pill-model").textContent = `模型：${s.active_route}:${s.active_model} (${s.thinking_level})`;
  document.getElementById("pill-persona").textContent = `人设：${s.active_persona.name}`;
  document.getElementById("pill-memory").textContent = `记忆：${s.memory_stats.total} 条`;
  document.getElementById("pill-proactive").textContent = `主动：${s.proactive.enabled ? s.proactive.frequency_preset : "已关闭"}`;
  document.getElementById("pill-bind").textContent = "绑定口令：本机配置";

  // 连接诊断横幅与状态标签
  const diag = s.antigravity_status || {};
  const diagTag = document.getElementById("agy-diag-tag");
  const diagBanner = document.getElementById("chat-diag-banner");
  const localOk = !!diag.local_ready;
  const extReady = Number(diag.external_ready_count || 0);
  if (localOk) {
    diagTag.textContent = diag.sidecar_ready ? " Sidecar 本地桥接已就绪" : (diag.sdk_ready ? " 本地 SDK (Key) 已就绪" : " 本地 Connect 已就绪");
    diagTag.className = "tag ok";
    diagBanner.style.display = "none";
  } else if (extReady > 0) {
    diagTag.textContent = ` 已配 ${extReady} 个第三方 API`;
    diagTag.className = "tag ok";
    diagBanner.style.display = "none";
  } else {
    diagTag.textContent = " 本地未连（需重启桌面端拉起 Sidecar 或配 API）";
    diagTag.className = "tag pin";
    diagBanner.style.display = "block";
    diagBanner.innerHTML = `提示：若您刚安装插件，请<strong>重启一次 Antigravity 桌面端</strong>让内置 Sidecar 自动连接本地模型；或前往 <strong>「模型与第三方 API」</strong> 填入 Gemini API Key / 添加第三方备用 API。`;
  }

  // 路由与下拉模型列表填充
  const routeOptions = `<option value="antigravity">Antigravity 本地客户端（原生直连）</option>` +
    (s.external_providers || []).map((p) => `<option value="${escapeAttr(p.id)}">${escapeHtml(p.name)} (${p.protocol})</option>`).join("");
  const routeSel = document.getElementById("cfg-active-route");
  routeSel.innerHTML = routeOptions;
  routeSel.value = (s.fallback && s.fallback.active_route) || "antigravity";

  populateModelSelect("cfg-default-model", routeSel.value, s.active_model || "gemini-4-carbon");
  populateModelSelect("cfg-bg-model", "antigravity", s.antigravity.bg_model || "gemini-3-flash");

  document.getElementById("cfg-thinking-level").value = s.thinking_level || "medium";
  document.getElementById("cfg-conn-mode").value = s.antigravity.connection_mode || "auto";
  document.getElementById("cfg-gemini-key").value = s.antigravity.gemini_api_key || "";
  document.getElementById("cfg-ls-address").value = s.antigravity.ls_address || "";
  document.getElementById("cfg-csrf-token").value = s.antigravity.csrf_token || "";
  document.getElementById("cfg-auto-fallback").checked = !!(s.fallback && s.fallback.auto_fallback_on_quota);
  document.getElementById("cfg-show-thoughts").checked = !!s.antigravity.show_thoughts_summary;
  const muteNotify = s.antigravity.mute_chat_notifications !== false;
  document.getElementById("cfg-mute-notify").checked = muteNotify;
  const quickMuteBtn = document.getElementById("btn-quick-mute");
  if (quickMuteBtn) {
    quickMuteBtn.textContent = muteNotify ? " 聊天通知：已关闭" : " 聊天通知：已开启";
  }

  // 独立视觉模型回填
  const vis = s.vision || {};
  document.getElementById("vis-mode").value = vis.mode || "follow_chat";
  const visProvSel = document.getElementById("vis-provider");
  visProvSel.innerHTML = routeOptions;
  visProvSel.value = vis.provider_id || "antigravity";
  populateModelSelect("vis-model", visProvSel.value, vis.model || "gemini-4-carbon");
  onVisionModeChange();

  // 独立生图配置回填
  const ig = s.image_gen || {};
  document.getElementById("imggen-enabled").value = String(!!ig.enabled);
  document.getElementById("imggen-size").value = ig.default_size || "1024x1024";
  document.getElementById("imggen-prefix").value = ig.style_prefix || "";

  renderExternalProviders(s.external_providers || []);
  renderImageProviders(ig.providers || [], ig.active_provider_id || "");
  renderProactiveForm(s.proactive || {});
  renderChannels(s.channels_status || {}, s.channels_config || {}, s.master || {});
  renderBilibili(s.bilibili_live || {});
  renderBilibiliBrowse(s.bilibili_browse || {});
}
