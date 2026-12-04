/* @module 02-feature-logs.js */
/* 运行日志面板：分级过滤、实时刷新、复制与导出 */

const logLevels = { DEBUG: 10, INFO: 20, WARNING: 30, ERROR: 40, CRITICAL: 50 };
const logLevel = document.getElementById("log-level");
const logLive = document.getElementById("log-live");
const logOutput = document.getElementById("log-output");
const logStatus = document.getElementById("log-status");
const logClear = document.getElementById("log-clear");
const logCopy = document.getElementById("log-copy");
const logExport = document.getElementById("log-export");
const logExportPath = document.getElementById("log-export-path");
let logEntries = [], logStream = "", logCursor = 0, logTimer = null;
let logLoading = false, logExporting = false;

const selectedLogs = () => logEntries.filter((entry) => logLevels[entry.level] >= logLevels[logLevel.value]);
const logLine = (entry) => `[${entry.timestamp}] [${entry.level}] [${entry.source}] ${entry.message}`;

function renderLogs(forceFollow = false) {
  const recent = selectedLogs();
  const follow = forceFollow || logOutput.scrollHeight - logOutput.clientHeight - logOutput.scrollTop < 24;
  const previousTop = logOutput.scrollTop;
  const fragment = document.createDocumentFragment();
  for (const entry of recent) {
    const row = document.createElement("div");
    row.className = `log-line ${entry.level}`;
    row.textContent = logLine(entry);
    fragment.appendChild(row);
  }
  logOutput.replaceChildren(fragment);
  if (!recent.length) logOutput.textContent = logEntries.length ? "没有符合条件的日志" : "暂无日志";
  logOutput.scrollTop = follow ? logOutput.scrollHeight : previousTop;
  logClear.disabled = !logEntries.length;
  logCopy.disabled = !recent.length;
  logExport.disabled = !recent.length || logExporting;
}

function scheduleLogRefresh() {
  clearTimeout(logTimer);
  if (logLive.checked && !document.hidden && document.getElementById("tab-logs").classList.contains("active")) {
    logTimer = setTimeout(refreshLogs, 2000);
  }
}

async function refreshLogs() {
  if (logLoading) return;
  logLoading = true;
  clearTimeout(logTimer);
  try {
    const batch = await callApi("runtime_logs", { op: "list", stream_id: logStream, after: logCursor });
    if (!batch?.ok || !Array.isArray(batch.entries)) throw new Error(batch?.error || "日志服务未返回有效数据");
    logStream = batch.stream_id;
    logCursor = batch.cursor;
    if (batch.reset || batch.entries.length || logEntries[0]?.id < batch.oldest) {
      logEntries = (batch.reset ? batch.entries : logEntries.concat(batch.entries)).filter((entry) => entry.id >= batch.oldest);
      renderLogs(batch.reset);
    }
    logStatus.classList.remove("error");
    logStatus.textContent = `${selectedLogs().length} / ${logEntries.length} 条`;
  } catch (e) {
    logStatus.textContent = "读取失败：" + e.message;
    logStatus.classList.add("error");
  } finally {
    logLoading = false;
    scheduleLogRefresh();
  }
}

document.getElementById("log-refresh").addEventListener("click", refreshLogs);
logClear.addEventListener("click", () => {
  if (!logEntries.length) return;
  logEntries = [];
  logExportPath.hidden = true;
  renderLogs(true);
  logStatus.classList.remove("error");
  logStatus.textContent = "0 / 0 条（已清屏）";
  showToast("已清空当前日志输出（未删除后台日志）");
});
logLevel.addEventListener("change", () => {
  renderLogs(true);
  if (!logStatus.classList.contains("error")) logStatus.textContent = `${selectedLogs().length} / ${logEntries.length} 条`;
});
logLive.addEventListener("change", () => logLive.checked ? refreshLogs() : scheduleLogRefresh());
document.addEventListener("visibilitychange", scheduleLogRefresh);
logCopy.addEventListener("click", async () => {
  const text = selectedLogs().map(logLine).join("\n");
  if (!text) return;
  try {
    await navigator.clipboard.writeText(text);
    showToast("日志已复制");
  } catch (_) {
    const selection = window.getSelection();
    if (!selection) { showToast("剪贴板不可用"); return; }
    const range = document.createRange();
    range.selectNodeContents(logOutput);
    selection.removeAllRanges();
    selection.addRange(range);
    try {
      if (document.execCommand("copy")) {
        selection.removeAllRanges();
        showToast("日志已复制");
        return;
      }
    } catch (_) { }
    // Freeze the selected text so a refresh cannot clear the selection.
    logLive.checked = false;
    scheduleLogRefresh();
    showToast("剪贴板不可用，日志已选中，可按 Ctrl+C 复制");
  }
});
logExport.addEventListener("click", async () => {
  const text = selectedLogs().map(logLine).join("\n");
  if (!text || logExporting) return;
  logExportPath.hidden = true;
  logExporting = true;
  logExport.disabled = true;
  try {
    const result = await callApi("runtime_logs", {
      op: "export", level: logLevel.value, stream_id: logStream,
      first: logEntries[0].id, last: logCursor,
    });
    if (!result?.ok) throw new Error(result?.error || "日志保存失败");
    logExportPath.textContent = "已保存：" + result.path;
    showToast("日志已保存到插件 log 文件夹");
  } catch (e) {
    logExportPath.textContent = "保存失败：" + e.message;
  } finally {
    logExportPath.hidden = false;
    logExporting = false;
    logExport.disabled = !selectedLogs().length;
  }
});
