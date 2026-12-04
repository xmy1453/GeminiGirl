/* @module 11-feature-chat.js */
/* 即时试聊：发送消息、渲染回复、错误卡片与转发 */

// 试聊发送
async function sendSimChat() {
  const input = document.getElementById("chat-input");
  const fileInput = document.getElementById("chat-image");
  const text = input.value.trim();
  const images_base64 = [];

  if (fileInput.files && fileInput.files[0]) {
    const b64 = await new Promise((resolve) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result || ""));
      reader.readAsDataURL(fileInput.files[0]);
    });
    images_base64.push(b64);
  }
  if (!text && !images_base64.length) return;

  appendChatMsg("user", text || "[图片]", "", "", images_base64);
  input.value = "";
  fileInput.value = "";

  try {
    const res = await callApi("simulate_chat", { text, images_base64 });
    if (res && res.ok === false) {
      appendChatErrorCard(res, text);
      return;
    }
    const meta = `${res.provider_used || "cmd"}:${res.model_used || ""} · ${res.thinking_level || ""} · ${res.latency_ms || 0}ms${res.fallback_from ? " (降级自 " + res.fallback_from + ")" : ""}`;
    appendChatMsg("bot", res.reply_text || (res.bubbles || []).join("\n"), meta, res.thoughts, res.images || []);
  } catch (e) {
    appendChatMsg("bot", " 发送失败：" + e.message);
  }
}

function appendChatErrorCard(res, originalText) {
  const box = document.getElementById("chat-box");
  const div = document.createElement("div");
  div.className = "msg bot";
  const hintsHtml = (res.hints || []).map((h) => `<li>${escapeHtml(h)}</li>`).join("");
  const agyBtn = mcpReady && originalText
    ? `<button class="sm" onclick="forwardToAntigravityChat('${escapeAttr(originalText)}')"> 发送到当前 Antigravity 对话回复</button>`
    : "";
  div.innerHTML = `
    <div style="color:var(--warning);font-weight:600;margin-bottom:4px;"> 暂时无法连接本地模型通道</div>
    <div style="font-size:12.5px;margin-bottom:6px;">${escapeHtml(res.error || "")}</div>
    ${hintsHtml ? `<ul style="padding-left:18px;font-size:12px;color:var(--text-secondary);margin-bottom:8px;">${hintsHtml}</ul>` : ""}
    <div class="row">
      <button class="sm primary" onclick="switchTab('tab-model')"> 前往添加第三方 API</button>
      ${agyBtn}
    </div>
  `;
  box.appendChild(div);
  box.scrollTop = box.scrollHeight;
}

async function forwardToAntigravityChat(text) {
  try {
    const persona = (globalState && globalState.active_persona && globalState.active_persona.name) || "星璃";
    await postMcpRequest("ui/message", {
      role: "user",
      content: [{ type: "text", text: `请用 GeminiGirl 当前人设「${persona}」的口吻自然回复主人这句话：${text}` }],
    });
    showToast("已发送到当前 Antigravity 对话窗口");
  } catch (e) {
    showToast("发送失败：" + e.message);
  }
}

function appendChatMsg(role, text, meta = "", thoughts = "", images = []) {
  const box = document.getElementById("chat-box");
  const div = document.createElement("div");
  div.className = "msg " + role;
  let html = "";
  if (thoughts) {
    html += `<details class="thought-box"><summary> 模型内部思考过程</summary><div>${escapeHtml(thoughts)}</div></details>`;
  }
  if (text) html += `<div>${escapeHtml(text)}</div>`;
  if (images && images.length) {
    html += images.map((src) => `<div style="margin-top:6px;"><img src="${src}" style="max-width:240px;border-radius:8px;border:1px solid var(--border-color);" /></div>`).join("");
  }
  if (meta) html += `<div class="msg-meta">${escapeHtml(meta)}</div>`;
  div.innerHTML = html;
  box.appendChild(div);
  box.scrollTop = box.scrollHeight;
}
