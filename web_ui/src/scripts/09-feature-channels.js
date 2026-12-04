/* @module 09-feature-channels.js */
/* 聊天机器人连接（QQ 官方 / QQ 个人号 / 微信等渠道配置与扫码登录） */

// 聊天机器人连接配置（支持腾讯官方 QQ 机器人 / QQ 扫码账密登录）
const CHANNEL_FIELDS = {
  qq_official: {
    label: " 腾讯官方 QQ 机器人 (API v2)",
    docNote: "官方开放平台 bot.q.qq.com ｜ 支持单聊、群 @、频道及 WebSocket / Webhook(Ed25519)",
    fields: [
      { key: "mode", label: "接入模式", type: "select", options: [["websocket", "WebSocket 长连接 (推荐)"], ["webhook", "HTTP Webhook 回调 (Ed25519)"]] },
      { key: "app_id", label: "机器人 AppID", placeholder: "在 QQ 开放平台获取" },
      { key: "client_secret", label: "机器人 ClientSecret", secret: true, placeholder: "AppSecret" },
      { key: "sandbox", label: "沙箱测试环境", type: "checkbox" },
      { key: "webhook_port", label: "Webhook 本地端口（仅 Webhook 模式）", type: "number", defaultVal: 8768 },
      { key: "allow_groups", label: "群 OpenID 白名单（逗号分隔，留空不限）", type: "csv" },
    ],
  },
  qq: {
    label: " QQ 个人号 (扫码 / 账密 / OneBot v11)",
    docNote: "支持本机 NapCatQQ / Lagrange WebUI 一键扫码或账密登录 + OneBot v11 收发消息",
    hasLoginPanel: "qq",
    fields: [
      { key: "mode", label: "WS 模式", type: "select", options: [["forward_ws", "正向 WS (连协议端)"], ["reverse_ws", "反向 WS (等协议端连入)"]] },
      { key: "ws_url", label: "OneBot 正向 WS 地址", placeholder: "ws://127.0.0.1:3001" },
      { key: "reverse_port", label: "反向 WS 监听端口", type: "number", defaultVal: 8766 },
      { key: "access_token", label: "OneBot Access Token", secret: true },
      { key: "webui_url", label: "协议端 WebUI 登录地址", placeholder: "http://127.0.0.1:6099" },
      { key: "webui_token", label: "WebUI Token", secret: true },
    ],
  },
  wechat: {
    hidden: true,
    label: " 微信 (扫码登录 Gewechat / 企业微信)",
    docNote: "内置本地回调服务，支持 Gewechat / WeChatPad 手机微信扫码登录与企业微信直连",
    hasLoginPanel: "wechat",
    fields: [
      { key: "mode", label: "微信模式", type: "select", options: [["gewechat", "个人微信扫码 (Gewechat / WeChatPad)"], ["wecom", "企业微信自建应用 (WeCom)"]] },
      { key: "gewechat_base_url", label: "Gewechat API 地址", placeholder: "http://127.0.0.1:2531/v2/api" },
      { key: "gewechat_token", label: "Gewechat Token", secret: true },
      { key: "gewechat_app_id", label: "Gewechat AppID（扫码自动分配）" },
      { key: "webhook_port", label: "本地回调监听端口", type: "number", defaultVal: 8769 },
      { key: "wecom_corp_id", label: "企微 CorpID" },
      { key: "wecom_agent_id", label: "企微 AgentID" },
      { key: "wecom_secret", label: "企微 Secret", secret: true },
      { key: "wecom_token", label: "企微回调 Token", secret: true },
      { key: "wecom_encoding_aes_key", label: "企微 EncodingAESKey", secret: true },
    ],
  },
  telegram: {
    hidden: true,
    label: " Telegram Bot",
    fields: [
      { key: "bot_token", label: "Bot Token", secret: true },
      { key: "proxy", label: "HTTP 代理 (可选)" },
    ],
  },
  discord: {
    hidden: true,
    label: " Discord Bot",
    fields: [
      { key: "bot_token", label: "Bot Token", secret: true },
      { key: "proxy", label: "HTTP 代理 (可选)" },
    ],
  },
  feishu: {
    hidden: true,
    label: " 飞书 Feishu (WS 长连接)",
    fields: [
      { key: "mode", label: "模式", type: "select", options: [["websocket", "官方长连接 (推荐)"], ["webhook", "Webhook 回调"]] },
      { key: "app_id", label: "App ID" },
      { key: "app_secret", label: "App Secret", secret: true },
    ],
  },
};

const channelLoginUi = {};
const channelPollTimers = {};

function _renderLoginArea(ch, cfg, st) {
  const state = channelLoginUi[ch] || {};
  const qrImgSrc = state.qr_base64
    ? `data:image/png;base64,${state.qr_base64}`
    : "";
  const qrBox = (qrImgSrc || state.qr_url || state.statusText) ? `
    <div style="margin-top:8px;padding:10px;border:1px dashed var(--border);border-radius:8px;background:var(--bg-soft, rgba(255,255,255,0.03));">
      ${qrImgSrc ? `<div style="text-align:center;margin-bottom:6px;"><img src="${qrImgSrc}" alt="登录二维码" style="width:168px;height:168px;border-radius:6px;background:#fff;padding:4px;" /></div>` : ""}
      ${(!qrImgSrc && state.qr_url) ? `<div style="font-size:12px;word-break:break-all;margin-bottom:6px;">扫码链接：<a href="${escapeAttr(state.qr_url)}" target="_blank">${escapeHtml(state.qr_url)}</a></div>` : ""}
      <div style="font-size:12px;color:var(--text-secondary);" id="login-msg-${ch}">${escapeHtml(state.statusText || "")}</div>
      ${ch === "wechat" && state.needCaptcha ? `
        <div class="row" style="margin-top:6px;">
          <input type="text" id="wx-captcha" placeholder="输入异地登录验证码" style="max-width:160px;" />
          <button class="sm primary" onclick="pollChannelLogin('wechat', true)">提交验证码</button>
        </div>
      ` : ""}
    </div>
  ` : "";

  if (ch === "qq") {
    const loggedInfo = st.bot_qq ? `当前账号：${st.bot_nickname || ""} (${st.bot_qq})` : (cfg.login_qq ? `上次登录 QQ：${cfg.login_qq}` : "尚未登录");
    return `
      <div style="border-top:1px solid var(--border);padding-top:8px;margin-top:4px;">
        <div style="font-size:12px;color:var(--text-secondary);margin-bottom:6px;">${escapeHtml(loggedInfo)}</div>
        <div class="row" style="flex-wrap:wrap;gap:6px;">
          <button class="sm primary" onclick="startChannelQrLogin('qq')"> 扫码登录 QQ</button>
          <button class="sm" onclick="pollChannelLogin('qq')"> 刷新登录态</button>
          <button class="sm danger" onclick="logoutChannel('qq')"> 退出登录</button>
        </div>
        <div class="grid-2" style="margin-top:8px;">
          <input type="text" id="qq-login-uin" placeholder="QQ 号（用于账密/快速登录）" value="${escapeAttr(cfg.login_qq || '')}" />
          <input type="password" id="qq-login-pwd" placeholder="QQ 密码（留空则尝试快速登录）" />
        </div>
        <div class="row" style="margin-top:6px;">
          <button class="sm" onclick="loginQqWithPassword()"> 账号密码 / 快速登录 QQ</button>
        </div>
        ${qrBox}
      </div>
    `;
  }

  if (ch === "wechat") {
    const loggedInfo = st.wxid ? `当前微信：${st.nickname || ""} (${st.wxid})` : (cfg.gewechat_app_id ? `已分配 AppID：${cfg.gewechat_app_id}` : "尚未扫码登录");
    return `
      <div style="border-top:1px solid var(--border);padding-top:8px;margin-top:4px;">
        <div style="font-size:12px;color:var(--text-secondary);margin-bottom:6px;">${escapeHtml(loggedInfo)}</div>
        <div class="row" style="flex-wrap:wrap;gap:6px;">
          <button class="sm primary" onclick="startChannelQrLogin('wechat')"> 扫码登录微信</button>
          <button class="sm" onclick="pollChannelLogin('wechat')"> 检查扫码状态</button>
          <button class="sm danger" onclick="logoutChannel('wechat')"> 退出微信登录</button>
        </div>
        ${qrBox}
      </div>
    `;
  }
  return "";
}

function renderChannels(statuses, configs, master) {
  document.getElementById("m-pro-ch").value = master.default_proactive_channel || "";
  document.getElementById("m-pro-chat").value = master.default_proactive_chat_id || "";
  const grid = document.getElementById("channels-grid");
  grid.innerHTML = Object.entries(CHANNEL_FIELDS).filter(([, meta]) => !meta.hidden).map(([ch, meta]) => {
    const st = statuses[ch] || {};
    const cfg = configs[ch] || {};
    const inputs = meta.fields.map((f) => {
      const fk = f.key;
      const val = cfg[fk] ?? f.defaultVal ?? "";
      if (f.type === "select") {
        const opts = f.options.map(([ov, ol]) => `<option value="${escapeAttr(ov)}" ${String(val) === ov ? "selected" : ""}>${escapeHtml(ol)}</option>`).join("");
        return `<label>${f.label}<select id="ch-${ch}-${fk}">${opts}</select></label>`;
      }
      if (f.type === "checkbox") {
        return `<label style="flex-direction:row;align-items:center;gap:8px;flex:none;"><input type="checkbox" id="ch-${ch}-${fk}" ${val ? "checked" : ""} /> ${f.label}</label>`;
      }
      const displayVal = f.type === "csv" && Array.isArray(val) ? val.join(", ") : val;
      const inputType = f.secret ? "password" : (f.type === "number" ? "number" : "text");
      return `<label>${f.label}<input type="${inputType}" id="ch-${ch}-${fk}" value="${escapeAttr(displayVal)}" placeholder="${escapeAttr(f.placeholder || '')}" /></label>`;
    }).join("");

    const botBadge = (ch === "qq_official" && st.bot_info && st.bot_info.username)
      ? `<span class="tag ok">${escapeHtml(st.bot_info.username)}</span>`
      : "";
    const errBanner = st.last_error
      ? `<div style="font-size:12px;color:#f87171;background:rgba(248,113,113,0.1);padding:6px 8px;border-radius:6px;word-break:break-all;"> ${escapeHtml(st.last_error)}</div>`
      : "";

    return `
      <div class="card">
        <div class="card-title">
          <span>${meta.label}</span>
          <span style="display:flex;gap:6px;align-items:center;">
            ${botBadge}
            <span class="tag ${st.connected ? 'ok' : (st.last_error ? 'pin' : '')}">${st.connected ? "已连接" : (st.enabled ? "连接/重连中" : "未启用")}</span>
          </span>
        </div>
        ${meta.docNote ? `<div style="font-size:12px;color:var(--text-secondary);">${escapeHtml(meta.docNote)}</div>` : ""}
        <label style="flex-direction:row;align-items:center;gap:8px;flex:none;">
          <input type="checkbox" id="ch-${ch}-enabled" ${cfg.enabled ? "checked" : ""} /> 启用该平台接入
        </label>
        ${inputs}
        ${errBanner}
        <div class="row" style="flex-wrap:wrap;gap:6px;">
          <button class="primary sm" onclick="saveChannel('${ch}')"> 保存并连接</button>
          ${ch === "qq_official" ? `<button class="sm" onclick="testQqOfficial()"> 测试官方凭证</button>` : ""}
        </div>
        ${meta.hasLoginPanel ? _renderLoginArea(ch, cfg, st) : ""}
      </div>
    `;
  }).join("");
}

function _collectChannelForm(ch) {
  const cfg = { enabled: document.getElementById(`ch-${ch}-enabled`).checked };
  for (const f of CHANNEL_FIELDS[ch].fields) {
    const el = document.getElementById(`ch-${ch}-${f.key}`);
    if (!el) continue;
    if (f.type === "checkbox") cfg[f.key] = !!el.checked;
    else if (f.type === "number") cfg[f.key] = Number(el.value || f.defaultVal || 0);
    else if (f.type === "csv") cfg[f.key] = el.value.split(/[,，\s]+/).map((x) => x.trim()).filter(Boolean);
    else cfg[f.key] = el.value.trim();
  }
  return cfg;
}

async function saveChannel(ch, silent = false) {
  const cfg = _collectChannelForm(ch);
  const res = await callApi("manage_channels", { op: "update_channel", channel: ch, config: cfg });
  if (!silent) {
    showToast(`${ch.toUpperCase()} 配置已保存并重载`);
    await refreshAll();
  }
  return res;
}

async function testQqOfficial() {
  await saveChannel("qq_official", true);
  showToast("正在校验 QQ 官方机器人 AppID / ClientSecret...");
  const res = await callApi("manage_channels", { op: "channel_test", channel: "qq_official" });
  if (res.ok) {
    showToast(` 官方凭证有效 (${res.latency_ms}ms)｜网关：${res.gateway_url || "已就绪"}`);
  } else {
    showToast(` 校验失败：${res.error || "未知错误"}`);
  }
  await refreshAll();
}

async function startChannelQrLogin(ch) {
  await saveChannel(ch, true);
  if (channelPollTimers[ch]) {
    clearInterval(channelPollTimers[ch]);
    delete channelPollTimers[ch];
  }
  channelLoginUi[ch] = { statusText: "正在向协议网关请求登录二维码..." };
  await refreshAll();
  const res = await callApi("manage_channels", { op: "channel_login_start", channel: ch });
  if (!res.ok) {
    channelLoginUi[ch] = { statusText: ` ${res.error || "获取二维码失败"}` };
    showToast(res.error || "获取二维码失败");
    await refreshAll();
    return;
  }
  if (res.logged_in) {
    channelLoginUi[ch] = { statusText: ` 已登录：${res.nickname || res.account || ""}` };
    showToast("已登录，无需重复扫码");
    await refreshAll();
    return;
  }
  channelLoginUi[ch] = {
    qr_base64: res.qr_base64 || "",
    qr_url: res.qr_url || "",
    uuid: res.uuid || "",
    statusText: res.message || "请用手机扫码并确认登录...",
  };
  await refreshAll();
  channelPollTimers[ch] = setInterval(() => { pollChannelLogin(ch); }, 2500);
}

async function pollChannelLogin(ch, withCaptcha = false) {
  const state = channelLoginUi[ch] || {};
  const captchaEl = document.getElementById("wx-captcha");
  const captcha = withCaptcha && captchaEl ? captchaEl.value.trim() : "";
  const res = await callApi("manage_channels", {
    op: "channel_login_poll",
    channel: ch,
    uuid: state.uuid || "",
    captcha,
  });
  if (res.logged_in) {
    if (channelPollTimers[ch]) {
      clearInterval(channelPollTimers[ch]);
      delete channelPollTimers[ch];
    }
    channelLoginUi[ch] = { statusText: ` 登录成功！当前账号：${res.nickname || ""} (${res.account || ""})` };
    showToast(` ${ch.toUpperCase()} 登录成功并已自动启用连接！`);
    await refreshAll();
    return;
  }
  if (!res.ok) {
    if (channelPollTimers[ch]) {
      clearInterval(channelPollTimers[ch]);
      delete channelPollTimers[ch];
    }
    channelLoginUi[ch] = { ...state, statusText: ` ${res.error || "检查状态失败"}` };
    await refreshAll();
    return;
  }
  channelLoginUi[ch] = {
    ...state,
    needCaptcha: res.status === "need_captcha",
    statusText: res.message || "等待手机端确认...",
  };
  const msgEl = document.getElementById(`login-msg-${ch}`);
  if (msgEl) msgEl.textContent = channelLoginUi[ch].statusText;
  if (res.status === "need_captcha") await refreshAll();
}

async function loginQqWithPassword() {
  await saveChannel("qq", true);
  const account = (document.getElementById("qq-login-uin").value || "").trim();
  const password = document.getElementById("qq-login-pwd").value || "";
  if (!account) return showToast("请输入 QQ 账号");
  channelLoginUi.qq = { statusText: "正在提交 QQ 登录请求..." };
  await refreshAll();
  const res = await callApi("manage_channels", { op: "channel_login_password", channel: "qq", account, password });
  if (res.ok) {
    channelLoginUi.qq = { statusText: ` ${res.message || "登录成功"}` };
    showToast(" QQ 登录成功");
  } else {
    channelLoginUi.qq = { statusText: ` ${res.error || "登录失败"}` };
    showToast(res.error || "登录失败");
  }
  await refreshAll();
}

async function logoutChannel(ch) {
  if (channelPollTimers[ch]) {
    clearInterval(channelPollTimers[ch]);
    delete channelPollTimers[ch];
  }
  await callApi("manage_channels", { op: "channel_logout", channel: ch });
  delete channelLoginUi[ch];
  showToast(`已退出 ${ch.toUpperCase()} 登录`);
  await refreshAll();
}

async function saveMasterTarget() {
  await callApi("manage_channels", {
    op: "update_master",
    master: {
      default_proactive_channel: document.getElementById("m-pro-ch").value,
      default_proactive_chat_id: document.getElementById("m-pro-chat").value.trim(),
    },
  });
  showToast("默认主动投递目标已保存");
}
