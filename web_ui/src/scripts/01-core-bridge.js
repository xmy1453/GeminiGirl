/* @module 01-core-bridge.js */
/* 双模 RPC 通信桥：MCP iframe 走 postMessage，本地模式走 /api/rpc */
/**
 * 双模 RPC 通信桥：
 * 1. 若运行在 Antigravity MCP App iframe 中，通过 postMessage 完成 ui/initialize 握手并调用 tools/call；
 * 2. 若在浏览器独立访问 http://127.0.0.1:8765，则通过 fetch('/api/rpc') 调用同构后端。
 */
const inIframe = window.parent && window.parent !== window;
let mcpReady = false;
let rpcSeq = 1;
const pendingRpc = new Map();

function showToast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.style.display = "block";
  setTimeout(() => { el.style.display = "none"; }, 2800);
}

function applyThemeTokens(ctx) {
  if (!ctx) return;
  if (ctx.styles && ctx.styles.variables) {
    const root = document.documentElement.style;
    for (const [k, v] of Object.entries(ctx.styles.variables)) {
      root.setProperty(k, v);
    }
  }
}

window.addEventListener("message", (ev) => {
  const msg = ev.data;
  if (!msg || msg.jsonrpc !== "2.0") return;
  if (msg.id && pendingRpc.has(msg.id)) {
    const { resolve, reject } = pendingRpc.get(msg.id);
    pendingRpc.delete(msg.id);
    if (msg.error) reject(new Error(msg.error.message || "MCP 调用失败"));
    else resolve(msg.result);
  } else if (msg.method === "ui/notifications/host-context-changed") {
    applyThemeTokens(msg.params);
  }
});

function postMcpRequest(method, params, timeoutMs = 30000) {
  return new Promise((resolve, reject) => {
    const id = rpcSeq++;
    pendingRpc.set(id, { resolve, reject });
    window.parent.postMessage({ jsonrpc: "2.0", id, method, params: params || {} }, "*");
    setTimeout(() => {
      if (pendingRpc.has(id)) {
        pendingRpc.delete(id);
        reject(new Error("MCP 请求超时"));
      }
    }, timeoutMs);
  });
}

async function initBridge() {
  const badge = document.getElementById("bridge-mode");
  if (inIframe) {
    try {
      const res = await postMcpRequest("ui/initialize", {
        appInfo: { name: "GeminiGirl", version: "0.1.5.6" },
        appCapabilities: {},
        protocolVersion: "2026-01-26"
      });
      applyThemeTokens(res && res.hostContext);
      window.parent.postMessage({ jsonrpc: "2.0", method: "ui/notifications/initialized", params: {} }, "*");
      mcpReady = true;
      badge.textContent = "Antigravity MCP App";
      return;
    } catch (e) {
      console.warn("MCP 初始化回退至本地 HTTP：", e);
    }
  }
  badge.textContent = "本地 WebUI 服务";
}

// 工具映射表：将统一 action 映射到对应的 MCP tool 名称
const ACTION_TO_TOOL = {
  dashboard_state: "companion_dashboard_state",
  runtime_logs: "companion_runtime_logs",
  set_model: "companion_set_model",
  manage_api: "companion_manage_api",
  manage_memory: "companion_manage_memory",
  manage_persona: "companion_manage_persona",
  manage_skills: "companion_manage_skills",
  manage_proactive: "companion_manage_proactive",
  manage_channels: "companion_manage_channels",
  manage_bilibili_browse: "companion_manage_bilibili",
  simulate_chat: "companion_manage_channels",
};

let localAdminToken = "";
async function callApi(action, params = {}) {
  if (mcpReady) {
    const toolName = ACTION_TO_TOOL[action] || "companion_dashboard_state";
    const args = action === "simulate_chat" ? { op: "simulate_chat", ...params } : params;
    const modelRequest = action === "simulate_chat" || (action === "manage_api" && params.op === "test_image");
    const result = await postMcpRequest("tools/call", { name: toolName, arguments: args }, modelRequest ? 300000 : 30000);
    if (result && result.structuredContent) return result.structuredContent;
    if (result && result.content && result.content[0]) return JSON.parse(result.content[0].text);
    return result;
  }
  if (inIframe) throw new Error("未连接 Antigravity 控制面板");
  const request = () => fetch("/api/rpc", {
    method: "POST",
    headers: { "Content-Type": "application/json", "Authorization": `Bearer ${localAdminToken}` },
    body: JSON.stringify({ action, params }),
    redirect: "error",
  });
  let resp = await request();
  if (resp.status === 401) {
    localAdminToken = (window.prompt("请输入本机 config.json 中的 web_ui.admin_token") || "").trim();
    if (!localAdminToken) throw new Error("未输入管理令牌");
    resp = await request();
    if (resp.status === 401) localAdminToken = "";
  }
  const json = await resp.json();
  if (!json.ok) throw new Error(json.error || "请求失败");
  return json.data;
}
