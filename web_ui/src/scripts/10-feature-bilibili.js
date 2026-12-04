/* @module 10-feature-bilibili.js */
/* B 站账号登录、自主刷视频与直播间监听 */

// B 站自主刷视频与账号登录
let biliQrTimer = null;
let biliQrSessionId = "";

function renderBilibiliBrowse(bb) {
  const acc = bb.account || {};
  const badge = document.getElementById("bili-acc-badge");
  const info = document.getElementById("bili-acc-info");
  if (acc.logged_in) {
    badge.textContent = acc.can_interact ? " 已登录（可点赞评论）" : " 已登录（缺 bili_jct）";
    badge.className = "tag ok";
    info.textContent = `当前 B 站账号：${acc.account_name || ""}（UID: ${acc.account_uid || ""}）`;
  } else {
    badge.textContent = "未登录";
    badge.className = "tag";
    info.textContent = "尚未登录 B 站账号（未登录时仅可浏览全站热门，无法点赞/评论/发 B 站私信）。";
  }

  const cfg = bb.config || {};
  const enabled = !!bb.enabled;
  const bBadge = document.getElementById("bili-browse-badge");
  bBadge.textContent = enabled ? ` 运行中（今日 ${bb.today_rounds || 0} 轮）` : "已关闭";
  bBadge.className = enabled ? "tag ok" : "tag";

  document.getElementById("bili-browse-enabled").value = String(enabled);
  document.getElementById("bili-browse-interval").value = cfg.browse_interval_minutes || 90;
  document.getElementById("bili-browse-rounds").value = cfg.max_daily_rounds || 4;
  document.getElementById("bili-browse-max-comments").value = cfg.max_daily_comments ?? 2;
  document.getElementById("bili-like-kws").value = (cfg.like_keywords || []).join(", ");
  document.getElementById("bili-block-kws").value = (cfg.block_keywords || []).join(", ");
  document.getElementById("bili-master-uid").value = cfg.master_uid || "";
  document.getElementById("bili-master-name").value = cfg.master_name || "";
  document.getElementById("bili-auto-like").checked = cfg.auto_like !== false;
  document.getElementById("bili-auto-comment").checked = !!cfg.auto_comment;
  document.getElementById("bili-share-master").checked = cfg.share_to_master !== false;
  document.getElementById("bili-share-dm").checked = !!cfg.share_via_bili_dm;
  document.getElementById("bili-save-mem").checked = cfg.save_memory !== false;

  const logsEl = document.getElementById("bili-browse-logs");
  const logs = bb.recent_logs || [];
  logsEl.innerHTML = logs.length
    ? logs.map((l) => {
        const tags = [
          l.liked ? "已赞" : "",
          l.commented ? "已评" : "",
          l.shared_to_master ? `已分享(${l.shared_channel || "主人"})` : "",
        ].filter(Boolean).join(" ");
        return `<div class="list-item" style="flex-direction:column;align-items:flex-start;gap:4px;">
          <div><strong>${escapeHtml(l.title)}</strong> <span style="font-size:12px;color:var(--text-secondary);">(${escapeHtml(l.bvid)} · ${escapeHtml(l.author)})</span> ${tags ? `<span class="tag ok">${escapeHtml(tags)}</span>` : ""}</div>
          <div style="font-size:12px;color:var(--text-secondary);"> ${escapeHtml(l.thought)}</div>
        </div>`;
      }).join("")
    : `<div style="color:var(--text-secondary);">暂无自主刷 B 站记录。</div>`;
}

async function startBiliQrLogin() {
  if (biliQrTimer) { clearInterval(biliQrTimer); biliQrTimer = null; }
  const box = document.getElementById("bili-qr-box");
  const img = document.getElementById("bili-qr-img");
  const msg = document.getElementById("bili-qr-msg");
  box.style.display = "block";
  img.style.display = "none";
  msg.textContent = "正在向 B 站申请登录二维码...";
  try {
    const res = await callApi("manage_bilibili_browse", { op: "qr_start" });
    if (!res || !res.ok) {
      msg.textContent = ` ${(res && res.error) || "获取二维码失败（若刚更新插件请重启 Antigravity 生效）"}`;
      return;
    }
    biliQrSessionId = res.session_id || "";
    if (res.qr_image) {
      img.src = res.qr_image;
      img.style.display = "block";
    }
    msg.textContent = res.message || "请用 B 站手机客户端扫码并确认登录";
    biliQrTimer = setInterval(pollBiliQrLogin, 2200);
  } catch (err) {
    msg.textContent = ` 获取二维码异常：${err.message || err}`;
  }
}

async function pollBiliQrLogin() {
  if (!biliQrSessionId) return;
  const msg = document.getElementById("bili-qr-msg");
  const res = await callApi("manage_bilibili_browse", { op: "qr_poll", session_id: biliQrSessionId });
  if (res.logged_in) {
    if (biliQrTimer) { clearInterval(biliQrTimer); biliQrTimer = null; }
    document.getElementById("bili-qr-box").style.display = "none";
    showToast(res.message || "B 站账号登录成功！");
    await refreshAll();
    return;
  }
  if (!res.ok) {
    if (biliQrTimer) { clearInterval(biliQrTimer); biliQrTimer = null; }
    msg.textContent = ` ${res.error || "扫码已失效"}`;
    return;
  }
  msg.textContent = res.message || "等待扫码...";
}

async function loginBiliWithCookie() {
  const cookie = document.getElementById("bili-cookie-input").value.trim();
  if (!cookie) { showToast("请先粘贴 B 站 Cookie"); return; }
  const res = await callApi("manage_bilibili_browse", { op: "cookie_login", cookie });
  if (res.ok) {
    document.getElementById("bili-cookie-input").value = "";
    showToast(res.message || "Cookie 登录成功");
    await refreshAll();
  } else {
    showToast(`登录失败：${res.error || "未知错误"}`);
  }
}

async function biliLogout() {
  if (biliQrTimer) { clearInterval(biliQrTimer); biliQrTimer = null; }
  await callApi("manage_bilibili_browse", { op: "logout" });
  showToast("已退出 B 站账号");
  await refreshAll();
}

async function saveBiliBrowseConfig() {
  const splitList = (id) => document.getElementById(id).value.split(/[,，\n]+/).map((x) => x.trim()).filter(Boolean);
  await callApi("manage_bilibili_browse", {
    op: "update",
    config: {
      enabled: document.getElementById("bili-browse-enabled").value === "true",
      browse_interval_minutes: Number(document.getElementById("bili-browse-interval").value || 90),
      max_daily_rounds: Number(document.getElementById("bili-browse-rounds").value || 4),
      max_daily_comments: Number(document.getElementById("bili-browse-max-comments").value || 2),
      like_keywords: splitList("bili-like-kws"),
      block_keywords: splitList("bili-block-kws"),
      master_uid: document.getElementById("bili-master-uid").value.trim(),
      master_name: document.getElementById("bili-master-name").value.trim(),
      auto_like: document.getElementById("bili-auto-like").checked,
      auto_comment: document.getElementById("bili-auto-comment").checked,
      share_to_master: document.getElementById("bili-share-master").checked,
      share_via_bili_dm: document.getElementById("bili-share-dm").checked,
      save_memory: document.getElementById("bili-save-mem").checked,
    },
  });
  showToast("自主刷 B 站配置已保存");
  await refreshAll();
}

async function runBiliBrowseNow() {
  showToast("正在自主刷 B 站挑选视频并生成感想...");
  const res = await callApi("manage_bilibili_browse", { op: "browse_now" });
  if (res.skipped) {
    showToast(res.reason || "本轮跳过");
  } else if (res.ok) {
    showToast(`已刷到《${res.title}》`);
  } else {
    showToast(`执行失败：${res.error || "未知错误"}`);
  }
  await refreshAll();
}

// B 站直播间
function renderBilibili(b) {
  document.getElementById("bili-enabled").value = String(!!b.enabled);
  document.getElementById("bili-rooms").value = (b.room_ids || []).join(", ");
  const evBox = document.getElementById("bili-events");
  const evts = b.recent_events || [];
  evBox.innerHTML = evts.length
    ? evts.map((e) => `<div class="list-item"><span>[${e.event_type}] ${escapeHtml(e.username)}: ${escapeHtml(e.content)}</span></div>`).join("")
    : `<div style="color:var(--text-secondary);">暂无最近直播弹幕记录。</div>`;
}

async function saveBiliConfig() {
  const rooms = document.getElementById("bili-rooms").value.split(/[,，\s]+/).map((x) => x.trim()).filter(Boolean);
  await callApi("manage_channels", {
    op: "update_bilibili",
    config: {
      enabled: document.getElementById("bili-enabled").value === "true",
      room_ids: rooms,
      notify_on_live_start: document.getElementById("bili-notify").checked,
      save_session_memory: document.getElementById("bili-mem").checked,
    },
  });
  showToast("B 站直播间配置已保存");
  await refreshAll();
}
