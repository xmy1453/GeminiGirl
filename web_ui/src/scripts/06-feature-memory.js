/* @module 06-feature-memory.js */
/* 记忆管理中心（分类浏览、检索、增删、置顶、提取） */

// 记忆管理（含二级菜单与自动读取最近记忆）
let currentMemoryTab = "durable";

function switchMemoryTab(tab) {
  currentMemoryTab = tab || "durable";
  document.querySelectorAll("#mem-subnav [data-mem-tab]").forEach((btn) => {
    btn.classList.toggle("primary", btn.dataset.memTab === currentMemoryTab);
  });
  const clearBtn = document.getElementById("mem-btn-clear-source");
  if (clearBtn) {
    clearBtn.style.display = currentMemoryTab === "proactive" ? "inline-flex" : "none";
  }
  loadMemories();
}

async function loadMemories() {
  const kw = document.getElementById("mem-search-kw").value.trim();
  let res;
  if (currentMemoryTab === "forgotten") {
    res = await callApi("manage_memory", { op: "forgotten", limit: 100 });
  } else if (kw) {
    const searchParams = {
      op: "search", query: kw, keyword: kw,
      exclude_source_kinds: ["bilibili_browse"],
    };
    if (currentMemoryTab === "short") {
      searchParams.retention = "short";
      searchParams.exclude_source_kinds.push("proactive");
    } else if (currentMemoryTab === "proactive") searchParams.source_kind = "proactive";
    else if (currentMemoryTab === "durable") searchParams.exclude_short = true;
    res = await callApi("manage_memory", searchParams);
  } else {
    const params = { op: "list", auto_sync: true, exclude_source_kinds: ["bilibili_browse"] };
    if (currentMemoryTab === "durable") params.exclude_short = true;
    else if (currentMemoryTab === "short") {
      params.retention = "short";
      params.exclude_source_kinds.push("proactive");
    } else if (currentMemoryTab === "proactive") params.source_kind = "proactive";
    res = await callApi("manage_memory", params);
  }
  if (res && res.stats) {
    const st = res.stats;
    const setTxt = (id, val) => { const el = document.getElementById(id); if (el) el.textContent = String(val || 0); };
    setTxt("mem-cnt-durable", st.durable);
    setTxt("mem-cnt-short", st.ordinary_short);
    setTxt("mem-cnt-proactive", st.proactive);
    setTxt("mem-cnt-all", st.total);
  }
  const box = document.getElementById("memory-list");
  const items = res.items || [];
  if (!items.length) {
    box.innerHTML = `<div style="color:var(--text-secondary);">${currentMemoryTab === "forgotten" ? "遗忘档案为空。" : "当前分类下暂无记忆条目。"}</div>`;
    return;
  }
  if (currentMemoryTab === "forgotten") {
    box.innerHTML = items.map((m) => `
      <div class="list-item">
        <div><span class="tag">已遗忘长期记忆</span> <strong>${escapeHtml(m.domain)}</strong>
          <div>${escapeHtml(m.content)}</div>
          <div style="font-size:11.5px;color:var(--text-secondary);">原记忆 #${m.original_memory_id} ｜ 遗忘于 ${escapeHtml(m.forgotten_at)}</div>
        </div>
      </div>
    `).join("");
    return;
  }
  box.innerHTML = items.map((m) => `
    <div class="list-item">
      <div>
        <div>
          <span class="tag ${m.memory_type === 'pinned' ? 'pin' : ''}">${escapeHtml(m.memory_type)}</span>
          <span class="tag">${m.retention === 'short' ? '短期' : '长期'}</span>
          <span class="tag">${escapeHtml(m.domain)}</span>
          <strong>#${m.id}</strong> ${escapeHtml(m.content)}
        </div>
        <div style="font-size:11.5px;color:var(--text-secondary);">来源：${escapeHtml(m.source_kind)} ｜ 置信度：${m.confidence}${m.valid_to ? ` ｜ 到期：${escapeHtml(m.valid_to)}` : ""}</div>
      </div>
      <div class="row">
        <button class="sm" onclick="togglePin(${m.id}, ${m.memory_type !== 'pinned'})">${m.memory_type === 'pinned' ? '取消置顶' : '置顶'}</button>
        <button class="sm danger" onclick="deleteMemory(${m.id})">${m.retention === 'short' ? '遗忘' : '遗忘并归档'}</button>
      </div>
    </div>
  `).join("");
}

async function addMemory() {
  const content = document.getElementById("mem-add-content").value.trim();
  if (!content) return showToast("请输入记忆内容");
  const scope = document.getElementById("mem-add-scope").value;
  let source_kind = "manual";
  let retention = "durable";
  if (scope === "proactive") { source_kind = "proactive"; retention = "short"; }
  else if (scope === "manual_short") { source_kind = "manual"; retention = "short"; }

  await callApi("manage_memory", {
    op: "add",
    memory_type: document.getElementById("mem-add-type").value,
    domain: document.getElementById("mem-add-domain").value,
    source_kind,
    retention,
    content,
  });
  document.getElementById("mem-add-content").value = "";
  showToast("已添加记忆");
  await refreshAll();
}

async function clearCurrentMemorySource() {
  if (currentMemoryTab !== "proactive") return;
  const res = await callApi("manage_memory", { op: "clear_source", source_kind: currentMemoryTab });
  showToast(`已清空 ${res.deleted_count || 0} 条记录`);
  await refreshAll();
}

async function togglePin(id, pinned) {
  await callApi("manage_memory", { op: "pin", id, pinned });
  await loadMemories();
}

async function deleteMemory(id) {
  await callApi("manage_memory", { op: "delete", id });
  showToast("已删除记忆 #" + id);
  await refreshAll();
}

async function extractMemoryNow() {
  showToast("正在读取最近对话、刷 B 站与主动聊天记忆...");
  const res = await callApi("manage_memory", { op: "extract_now" });
  showToast(`同步提取完成，新增 ${res.extracted_count || 0} 条记忆`);
  await refreshAll();
}
