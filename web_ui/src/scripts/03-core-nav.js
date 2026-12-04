/* @module 03-core-nav.js */
/* 顶部导航选项卡切换 */

// 导航切换
function switchTab(tabId) {
  document.querySelectorAll(".nav-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === tabId));
  document.querySelectorAll(".tab-pane").forEach((p) => p.classList.toggle("active", p.id === tabId));
  if (tabId === "tab-logs") refreshLogs();
  else clearTimeout(logTimer);
}
document.querySelectorAll(".nav-btn").forEach((btn) => {
  btn.addEventListener("click", () => switchTab(btn.dataset.tab));
});
