/* @module 07-feature-persona.js */
/* 人设档案与 Skill 工坊（导入、编辑、启停、AI 生成） */

// 人设与 Skill 工坊
let cachedSkills = [];

async function loadPersonaPage() {
  const res = await callApi("manage_persona", { op: "list" });
  const rel = res.relationship || {};
  const active = res.active || {};
  document.getElementById("rel-bot-name").value = rel.bot_self_name || active.name || "星璃";
  document.getElementById("rel-master-nick").value = rel.master_nickname || "主人";
  document.getElementById("rel-type").value = rel.relationship_type || "贴心陪伴伙伴";
  document.getElementById("rel-birthday").value = rel.birthday || "";
  document.getElementById("rel-notes").value = rel.interaction_notes || "";
}

async function saveRelationship() {
  try {
    await callApi("manage_persona", {
      op: "update_relationship",
      relationship: {
        bot_self_name: document.getElementById("rel-bot-name").value.trim() || "星璃",
        master_nickname: document.getElementById("rel-master-nick").value.trim() || "主人",
        relationship_type: document.getElementById("rel-type").value.trim() || "贴心陪伴伙伴",
        birthday: document.getElementById("rel-birthday").value.trim(),
        interaction_notes: document.getElementById("rel-notes").value.trim(),
      },
    });
    showToast("角色基础身份与关系档案已保存");
    await refreshAll();
  } catch (e) {
    showToast("保存失败：" + e.message);
  }
}

async function loadSkills() {
  const res = await callApi("manage_skills", { op: "list" });
  cachedSkills = res.skills || [];
  renderLocalSkillDirs(res.local_skill_dirs || []);
  const box = document.getElementById("skill-list");
  if (!cachedSkills.length) {
    box.innerHTML = `<div style="color:var(--text-secondary);">暂无 Skill 技能包。</div>`;
    return;
  }
  box.innerHTML = cachedSkills.map((s) => {
    const typeTag = s.always_on
      ? `<span class="tag ok">常驻注入</span>`
      : `<span class="tag">按需触发</span>`;
    let srcTag = `<span class="tag">自定义</span>`;
    if (s.source_kind === "local_dir") {
      srcTag = `<span class="tag ok">本地目录</span>`;
    } else if (s.is_builtin) {
      srcTag = s.is_overridden ? `<span class="tag pin">预置 · 已自定义</span>` : `<span class="tag">预置</span>`;
    }
    const defaultTag = s.name === "default-persona" ? `<span class="tag pin">默认人设</span>` : "";
    const trigText = (s.triggers && s.triggers.length)
      ? `<div style="font-size:11.5px;color:var(--text-secondary);margin-top:3px;">触发词：${escapeHtml(s.triggers.join("、"))}</div>`
      : "";
    const pathText = s.source_kind === "local_dir" && s.source_path
      ? `<div style="font-size:11px;color:var(--text-secondary);margin-top:2px;word-break:break-all;">来源：${escapeHtml(s.source_path)}</div>`
      : "";
    const canDelete = !s.is_builtin && s.source_kind !== "local_dir";
    return `
      <div class="list-item">
        <div style="min-width:0;flex:1;">
          <div><strong>${escapeHtml(s.name)}</strong> ${defaultTag} ${typeTag} ${srcTag}</div>
          <div style="font-size:12px;color:var(--text-secondary);margin-top:2px;">${escapeHtml(s.description)}</div>
          ${trigText}
          ${pathText}
        </div>
        <div class="row" style="flex-shrink:0;">
          <button class="sm" onclick="editSkill('${escapeAttr(s.name)}')"> 编辑</button>
          <button class="sm ${s.enabled ? 'primary' : ''}" onclick="toggleSkill('${escapeAttr(s.name)}', ${!s.enabled})">${s.enabled ? "已挂载" : "已停用"}</button>
          ${(s.is_builtin && s.is_overridden) ? `<button class="sm" onclick="resetSkill('${escapeAttr(s.name)}')"> 恢复默认</button>` : ""}
          ${canDelete ? `<button class="sm danger" onclick="deleteSkill('${escapeAttr(s.name)}')">删除</button>` : ""}
        </div>
      </div>
    `;
  }).join("");
}

function renderLocalSkillDirs(dirs) {
  const box = document.getElementById("local-skill-dirs-list");
  if (!box) return;
  if (!dirs.length) {
    box.innerHTML = `<div style="font-size:12px;color:var(--text-secondary);">尚未挂载外部本地目录（可直接点击上方按钮导入文件/文件夹，或粘贴本地路径挂载实时目录）。</div>`;
    return;
  }
  box.innerHTML = dirs.map((d) => `
    <div class="list-item" style="padding:6px 10px;">
      <span style="font-size:12px;word-break:break-all;"> ${escapeHtml(d)}</span>
      <button class="sm danger" onclick="removeLocalSkillDir('${escapeAttr(d)}')">移除挂载</button>
    </div>
  `).join("");
}

async function _readChosenSkillFiles(fileList, onlySkillMd) {
  const items = [];
  for (const file of Array.from(fileList || [])) {
    const fname = file.name || "";
    if (!fname.toLowerCase().endsWith(".md") && !fname.toLowerCase().endsWith(".markdown")) continue;
    if (onlySkillMd && fname.toLowerCase() !== "skill.md") continue;
    const content = await file.text();
    items.push({
      filename: fname,
      relative_path: file.webkitRelativePath || fname,
      content,
    });
  }
  if (!items.length && onlySkillMd) {
    for (const file of Array.from(fileList || [])) {
      const fname = file.name || "";
      if (!fname.toLowerCase().endsWith(".md")) continue;
      if (["readme.md", "agents.md"].includes(fname.toLowerCase())) continue;
      items.push({
        filename: fname,
        relative_path: file.webkitRelativePath || fname,
        content: await file.text(),
      });
    }
  }
  return items;
}

async function onLocalSkillFilesChosen(input) {
  try {
    const items = await _readChosenSkillFiles(input.files, false);
    if (!items.length) return showToast("未选择有效的 .md / SKILL.md 文件");
    const res = await callApi("manage_skills", { op: "import_files", files: items });
    if (!res.ok) return showToast("导入失败：" + (res.error || "未知错误"));
    showToast(` 成功导入 ${res.count} 个本地 Skill`);
    await loadSkills();
    if (res.count === 1 && res.imported && res.imported[0]) {
      editSkill(res.imported[0].name);
    }
  } catch (e) {
    showToast("导入失败：" + e.message);
  } finally {
    input.value = "";
  }
}

async function onLocalSkillDirChosen(input) {
  try {
    const items = await _readChosenSkillFiles(input.files, true);
    if (!items.length) return showToast("所选文件夹内未找到 SKILL.md 或 .md 技能文件");
    const res = await callApi("manage_skills", { op: "import_files", files: items });
    if (!res.ok) return showToast("批量导入失败：" + (res.error || "未知错误"));
    showToast(` 已从文件夹批量导入 ${res.count} 个本地 Skill`);
    await loadSkills();
  } catch (e) {
    showToast("批量导入失败：" + e.message);
  } finally {
    input.value = "";
  }
}

async function importLocalSkillPath() {
  const path = document.getElementById("sk-local-path").value.trim();
  if (!path) return showToast("请先输入本地文件路径或目录路径");
  try {
    const res = await callApi("manage_skills", { op: "import_local_path", path });
    if (!res.ok) return showToast("导入失败：" + (res.error || "未知错误"));
    showToast(` 成功从路径导入 ${res.count} 个本地 Skill`);
    await loadSkills();
    if (res.count === 1 && res.imported && res.imported[0]) {
      editSkill(res.imported[0].name);
    }
  } catch (e) {
    showToast("导入失败：" + e.message);
  }
}

async function addLocalSkillDir() {
  const path = document.getElementById("sk-local-path").value.trim();
  if (!path) return showToast("请先输入要挂载的本地 Skills 目录路径");
  try {
    const res = await callApi("manage_skills", { op: "add_local_dir", path });
    if (!res.ok) return showToast("挂载失败：" + (res.error || "目录不存在"));
    document.getElementById("sk-local-path").value = "";
    showToast(" 已挂载本地 Skills 目录，后续修改将实时生效");
    await loadSkills();
  } catch (e) {
    showToast("挂载失败：" + e.message);
  }
}

async function removeLocalSkillDir(path) {
  await callApi("manage_skills", { op: "remove_local_dir", path });
  showToast("已移除本地目录挂载");
  await loadSkills();
}

function editSkill(name) {
  const s = cachedSkills.find((item) => item.name === name);
  if (!s) return showToast("未找到 Skill：" + name);
  document.getElementById("sk-editor-title").textContent = `正在编辑 Skill：${s.name} (SKILL.md)`;
  document.getElementById("sk-name").value = s.name || "";
  document.getElementById("sk-desc").value = s.description || "";
  document.getElementById("sk-triggers").value = (s.triggers || []).join(", ");
  document.getElementById("sk-always-on").checked = !!s.always_on;
  document.getElementById("sk-body").value = s.body || "";
  document.getElementById("sk-body").focus();
  showToast(`已载入「${s.name}」到编辑器，修改后点击保存即可生效`);
}

function resetSkillEditor() {
  document.getElementById("sk-editor-title").textContent = "新建自定义 Skill (SKILL.md)";
  document.getElementById("sk-name").value = "";
  document.getElementById("sk-desc").value = "";
  document.getElementById("sk-triggers").value = "";
  document.getElementById("sk-always-on").checked = false;
  document.getElementById("sk-body").value = "";
}

async function toggleSkill(name, enabled) {
  await callApi("manage_skills", { op: "toggle", name, enabled });
  await loadSkills();
}

async function upsertSkill() {
  const name = document.getElementById("sk-name").value.trim();
  const description = document.getElementById("sk-desc").value.trim();
  const body = document.getElementById("sk-body").value.trim();
  const always_on = document.getElementById("sk-always-on").checked;
  const triggers = document.getElementById("sk-triggers").value.split(/[,，]/).map((x) => x.trim()).filter(Boolean);
  if (!name || !body) return showToast("请填写 Skill 标识和 SKILL.md 正文");
  try {
    await callApi("manage_skills", { op: "upsert", name, description, body, triggers, always_on });
    showToast(` Skill「${name}」已保存并立即生效`);
    await loadSkills();
  } catch (e) {
    showToast("保存失败：" + e.message);
  }
}

async function resetSkill(name) {
  await callApi("manage_skills", { op: "reset", name });
  showToast(`已将「${name}」恢复为预置默认`);
  await loadSkills();
  if (document.getElementById("sk-name").value.trim() === name) {
    editSkill(name);
  }
}

async function deleteSkill(name) {
  await callApi("manage_skills", { op: "delete", name });
  showToast(`已删除自定义 Skill「${name}」`);
  await loadSkills();
}

async function generateSkillForeground() {
  const prompt = document.getElementById("sk-gen-prompt").value.trim();
  if (!prompt) return showToast("请先输入想要生成的 Skill 或人设提示词");
  const alwaysOn = document.getElementById("sk-gen-always").checked;
  if (mcpReady) {
    try {
      const modeHint = alwaysOn
        ? "这是一个常驻人设/核心规则 Skill，请将 always_on 设为 true，triggers 设为 []。"
        : "请根据需求判断 always_on（核心人设设为 true，特定场景按需技能设为 false 并填写 triggers 中文关键词数组）。";
      const instruction =
        `请根据以下用户提示词，为 GeminiGirl 生成一个高质量的 SKILL.md 技能并立即调用工具 \`companion_manage_skills\`（参数 \`op="upsert"\`，包含 \`name\`、\`description\`、\`triggers\`、\`always_on\`、\`body\`）保存挂载；若用户要求修改默认人设，请使用 \`name="default-persona"\`。\n` +
        `${modeHint}\n\n用户提示词：${prompt}`;
      await postMcpRequest("ui/message", {
        role: "user",
        content: [{ type: "text", text: instruction }],
      });
      const stBox = document.getElementById("sk-gen-status");
      document.getElementById("sk-gen-status-text").textContent = " 已发送到 Antigravity 前台对话生成并自动挂载，完成后点击右侧「刷新 Skill 列表」查看。";
      stBox.style.display = "flex";
      showToast("已发送生成请求到 Antigravity 前台对话窗口");
      return;
    } catch (e) {
      showToast("前台消息发送失败，自动回退至面板内生成：" + e.message);
    }
  }
  await generateSkillInPanel(true);
}

async function generateSkillInPanel(autoSave = false) {
  const prompt = document.getElementById("sk-gen-prompt").value.trim();
  if (!prompt) return showToast("请先输入想要生成的 Skill 或人设提示词");
  const alwaysChecked = document.getElementById("sk-gen-always").checked;
  showToast("正在调用当前主模型生成 Skill 草稿...");
  try {
    const res = await callApi("manage_skills", {
      op: "generate",
      prompt,
      always_on: alwaysChecked ? true : undefined,
      save: autoSave,
    });
    if (!res || !res.ok) {
      return showToast(" 生成失败：" + ((res && res.error) || "未知错误"));
    }
    const d = res.draft || res.skill || {};
    document.getElementById("sk-editor-title").textContent = `AI 生成草稿：${d.name || ""}`;
    document.getElementById("sk-name").value = d.name || "";
    document.getElementById("sk-desc").value = d.description || "";
    document.getElementById("sk-triggers").value = (d.triggers || []).join(", ");
    document.getElementById("sk-always-on").checked = !!d.always_on;
    document.getElementById("sk-body").value = d.body || "";
    if (res.saved) {
      showToast(` 已生成并自动保存 Skill「${d.name}」`);
      await loadSkills();
    } else {
      showToast(" 草稿已填入下方编辑器，可自由修改后点击保存");
    }
  } catch (e) {
    showToast("生成异常：" + e.message);
  }
}
