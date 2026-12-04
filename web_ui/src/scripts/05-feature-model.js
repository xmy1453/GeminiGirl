/* @module 05-feature-model.js */
/* 模型路由与第三方 API / 生图供应商管理 */

function renderExternalProviders(list) {
  const box = document.getElementById("ext-provider-list");
  if (!list.length) {
    box.innerHTML = `<div style="color:var(--text-secondary);font-size:12.5px;">暂无第三方 API 供应商，添加后可自动拉取模型列表并在 Gemini 额度不足时自动切换。</div>`;
    return;
  }
  box.innerHTML = list.map((p) => `
    <div class="list-item">
      <div>
        <div>
          <strong>${escapeHtml(p.name)}</strong>
          <span class="tag">${p.protocol}</span>
          <span class="tag ok">${escapeHtml(p.default_model || "未选模型")}</span>
          <span class="tag">已识别 ${(p.models || []).length} 个模型</span>
        </div>
        <div style="font-size:12px;color:var(--text-secondary);">ID: ${escapeHtml(p.id)} ｜ ${escapeHtml(p.base_url)} ｜ Key: ${p.api_key ? "已配置" : "未填"}</div>
      </div>
      <div class="row">
        <button class="sm" onclick="editExtProvider('${escapeAttr(p.id)}')"> 编辑</button>
        <button class="sm" onclick="refreshProviderModels('${escapeAttr(p.id)}')"> 拉取模型</button>
        <button class="sm" onclick="testProvider('${escapeAttr(p.id)}')"> 测试</button>
        <button class="sm primary" onclick="useRoute('${escapeAttr(p.id)}')">设为当前</button>
        <button class="sm danger" onclick="deleteProvider('${escapeAttr(p.id)}')">删除</button>
      </div>
    </div>
  `).join("");
}

function resetExtForm() {
  document.getElementById("ext-form-title").textContent = "第三方 API 供应商管理（新建模式）";
  document.getElementById("ext-id").value = "";
  document.getElementById("ext-name").value = "";
  document.getElementById("ext-protocol").value = "openai";
  document.getElementById("ext-url").value = "";
  document.getElementById("ext-key").value = "";
  document.getElementById("ext-model").value = "";
  document.getElementById("ext-models-raw").value = "";
  document.getElementById("ext-model-select").innerHTML = `<option value="">（可先拉取模型列表或下方手填）</option>`;
  document.getElementById("ext-vision").checked = false;
}

function editExtProvider(id) {
  const list = (globalState && globalState.external_providers) || [];
  const p = list.find((item) => item.id === id);
  if (!p) return;
  document.getElementById("ext-form-title").textContent = `正在编辑供应商：${p.name}`;
  document.getElementById("ext-id").value = p.id || "";
  document.getElementById("ext-name").value = p.name || "";
  document.getElementById("ext-protocol").value = p.protocol || "openai";
  document.getElementById("ext-url").value = p.base_url || "";
  document.getElementById("ext-key").value = p.api_key || "";
  document.getElementById("ext-model").value = p.default_model || "";
  document.getElementById("ext-models-raw").value = (p.models || []).join(", ");
  document.getElementById("ext-vision").checked = !!p.supports_vision;
  const sel = document.getElementById("ext-model-select");
  sel.innerHTML = (p.models || []).map((m) => `<option value="${escapeAttr(m)}">${escapeHtml(m)}</option>`).join("") || `<option value="">（暂无）</option>`;
  if (p.default_model) sel.value = p.default_model;
  showToast("已载入供应商信息，可直接修改并保存");
}

async function fetchExtModelsBeforeSave() {
  const protocol = document.getElementById("ext-protocol").value;
  const base_url = document.getElementById("ext-url").value.trim();
  const api_key = document.getElementById("ext-key").value.trim();
  const id = document.getElementById("ext-id").value.trim();
  showToast("正在请求接口自动识别模型列表...");
  try {
    const res = await callApi("manage_api", {
      op: "fetch_models",
      id: api_key && !api_key.includes("****") ? "" : id,
      protocol,
      base_url,
      api_key: api_key.includes("****") ? "" : api_key,
    });
    if (!res.ok) return showToast("拉取失败：" + res.error);
    const models = res.models || [];
    if (!models.length) return showToast("接口未返回可用模型");
    const sel = document.getElementById("ext-model-select");
    sel.innerHTML = models.map((m) => `<option value="${escapeAttr(m)}">${escapeHtml(m)}</option>`).join("");
    document.getElementById("ext-models-raw").value = models.join(", ");
    if (!document.getElementById("ext-model").value.trim()) {
      document.getElementById("ext-model").value = models[0];
      sel.value = models[0];
    }
    showToast(` 成功识别 ${models.length} 个模型，已填充到下拉列表`);
  } catch (e) {
    showToast("拉取异常：" + e.message);
  }
}

async function refreshProviderModels(id) {
  showToast("正在拉取 " + id + " 的最新模型列表...");
  const res = await callApi("manage_api", { op: "fetch_models", id });
  if (!res.ok) return showToast("拉取失败：" + res.error);
  showToast(` 已同步 ${(res.models || []).length} 个模型`);
  await refreshAll();
}

async function refreshRouteModels() {
  const route = document.getElementById("cfg-active-route").value;
  await refreshProviderModels(route);
}

async function saveModelConfig() {
  try {
    const route = document.getElementById("cfg-active-route").value;
    const modelRaw = document.getElementById("cfg-default-model").value.trim();
    const modelArg = route === "antigravity" ? `antigravity:${modelRaw}` : `${route}:${modelRaw}`;
    const saved = await callApi("set_model", {
      model: modelArg,
      thinking_level: document.getElementById("cfg-thinking-level").value,
      bg_model: document.getElementById("cfg-bg-model").value.trim(),
      connection_mode: document.getElementById("cfg-conn-mode").value,
      gemini_api_key: document.getElementById("cfg-gemini-key").value.trim(),
      ls_address: document.getElementById("cfg-ls-address").value.trim(),
      csrf_token: document.getElementById("cfg-csrf-token").value.trim(),
      auto_fallback_on_quota: document.getElementById("cfg-auto-fallback").checked,
      show_thoughts_summary: document.getElementById("cfg-show-thoughts").checked,
      mute_chat_notifications: document.getElementById("cfg-mute-notify").checked,
      vision: {
        mode: document.getElementById("vis-mode").value,
        provider_id: document.getElementById("vis-provider").value,
        model: document.getElementById("vis-model").value,
      },
    });
    if (saved.ok === false) throw new Error(saved.error);
    showToast("已保存模型、视觉与思考等级配置");
    await refreshAll();
  } catch (e) { showToast("保存失败：" + e.message); }
}

async function toggleQuickMuteNotify() {
  const cur = globalState && globalState.antigravity ? (globalState.antigravity.mute_chat_notifications !== false) : true;
  const nextVal = !cur;
  try {
    await callApi("set_model", { mute_chat_notifications: nextVal });
    showToast(nextVal
      ? " 已关闭机器人聊天时 Antigravity 右下角通知（仅限本插件会话）"
      : " 已开启机器人聊天时 Antigravity 右下角通知");
    await refreshAll();
  } catch (e) {
    showToast("设置失败：" + e.message);
  }
}

async function upsertExternalApi() {
  try {
    const rawModels = document.getElementById("ext-models-raw").value;
    const defModel = document.getElementById("ext-model").value.trim();
    const models = rawModels ? rawModels.split(/[,，\s]+/).map((x) => x.trim()).filter(Boolean) : [];
    if (defModel && !models.includes(defModel)) models.unshift(defModel);
    await callApi("manage_api", {
      op: "upsert",
      provider: {
        id: document.getElementById("ext-id").value.trim(),
        name: document.getElementById("ext-name").value.trim(),
        protocol: document.getElementById("ext-protocol").value,
        base_url: document.getElementById("ext-url").value.trim(),
        api_key: document.getElementById("ext-key").value.trim(),
        default_model: defModel,
        models,
        supports_vision: document.getElementById("ext-vision").checked,
        enabled: true,
      },
    });
    showToast("第三方 API 供应商已保存");
    resetExtForm();
    await refreshAll();
  } catch (e) { showToast("保存失败：" + e.message); }
}

// 独立生图供应商管理
function renderImageProviders(list, activeId) {
  const box = document.getElementById("img-provider-list");
  if (!list.length) {
    box.innerHTML = `<div style="color:var(--text-secondary);font-size:12.5px;">暂无生图模型供应商，添加后可在聊天中发送 /draw 进行画图。</div>`;
    return;
  }
  box.innerHTML = list.map((p) => `
    <div class="list-item">
      <div>
        <div>
          <strong>${escapeHtml(p.name)}</strong>
          <span class="tag">${p.protocol}</span>
          <span class="tag">${escapeHtml(p.default_model || "默认")}</span>
          ${p.id === activeId ? '<span class="tag ok">当前默认</span>' : ''}
        </div>
        <div style="font-size:12px;color:var(--text-secondary);">${escapeHtml(p.base_url)}</div>
      </div>
      <div class="row">
        <button class="sm" onclick="testImageProvider('${escapeAttr(p.id)}')"> 测试生图</button>
        <button class="sm primary" onclick="useImageProvider('${escapeAttr(p.id)}')">设为默认</button>
        <button class="sm danger" onclick="deleteImageProvider('${escapeAttr(p.id)}')">删除</button>
      </div>
    </div>
  `).join("");
}

function resetImgForm() {
  document.getElementById("imgp-id").value = "";
  document.getElementById("imgp-name").value = "";
  document.getElementById("imgp-url").value = "";
  document.getElementById("imgp-key").value = "";
  document.getElementById("imgp-model").value = "";
}

async function upsertImageApi() {
  try {
    const url = document.getElementById("imgp-url").value.trim();
    if (url) {
      const provider = await callApi("manage_api", {
        op: "upsert_image",
        provider: {
          id: document.getElementById("imgp-id").value.trim(),
          name: document.getElementById("imgp-name").value.trim(),
          protocol: document.getElementById("imgp-protocol").value,
          base_url: url,
          api_key: document.getElementById("imgp-key").value.trim(),
          default_model: document.getElementById("imgp-model").value.trim(),
          enabled: true,
        },
      });
      if (provider.ok === false) throw new Error(provider.error);
    }
    const settings = await callApi("manage_api", {
      op: "update_image_cfg",
      config: {
        enabled: document.getElementById("imggen-enabled").value === "true",
        default_size: document.getElementById("imggen-size").value,
        style_prefix: document.getElementById("imggen-prefix").value.trim(),
      },
    });
    if (settings.ok === false) throw new Error(settings.error);
    if (url) resetImgForm();
    showToast("生图模型设置已保存");
    await refreshAll();
  } catch (e) { showToast("保存生图配置失败：" + e.message); }
}

async function useImageProvider(id) {
  await callApi("manage_api", { op: "use_image", id });
  showToast("已切换默认生图模型：" + id);
  await refreshAll();
}

async function deleteImageProvider(id) {
  await callApi("manage_api", { op: "delete_image", id });
  showToast("已删除生图供应商：" + id);
  await refreshAll();
}

async function testImageProvider(id) {
  showToast("正在调用生图模型测试出图，请稍候...");
  const preview = document.getElementById("img-test-preview");
  let res;
  try { res = await callApi("manage_api", { op: "test_image", id }); }
  catch (e) { res = { ok: false, error: e.message }; }
  if (!res.ok) {
    preview.style.display = "none";
    return showToast(" 生图测试失败：" + res.error);
  }
  preview.style.display = "block";
  preview.innerHTML = `<div style="font-size:12px;color:var(--success);margin-bottom:6px;"> 生图成功 (${res.latency_ms}ms, ${res.width}x${res.height})</div><img src="${res.image_base64}" style="max-width:260px;border-radius:8px;border:1px solid var(--border-color);" />`;
}

async function testProvider(id) {
  showToast("正在测试连接 " + id + " ...");
  try {
    const res = await callApi("manage_api", { op: "test", id });
    if (res.ok) showToast(` ${id} 连接成功 (${res.latency_ms}ms)`);
    else showToast(` ${id} 失败：${res.error}`);
  } catch (e) { showToast("测试异常：" + e.message); }
}

async function useRoute(id) {
  await callApi("manage_api", { op: "use", id });
  showToast("已切换主路由到 " + id);
  await refreshAll();
}

async function deleteProvider(id) {
  await callApi("manage_api", { op: "delete", id });
  showToast("已删除供应商 " + id);
  await refreshAll();
}
