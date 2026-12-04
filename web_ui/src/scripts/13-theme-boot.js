/* @module 13-theme-boot.js */
/* 主题切换控件与页面启动引导 */

const THEME_STORAGE_KEY = "geminigirl-theme";
const THEME_LABELS = { system: "跟随系统", light: "浅色面板", dark: "深色面板" };
function setTheme(mode) {
  const safeMode = Object.hasOwn(THEME_LABELS, mode) ? mode : "system";
  document.documentElement.dataset.theme = safeMode;
  const toggle = document.getElementById("theme-toggle");
  if (toggle) {
    toggle.textContent = "外观：" + THEME_LABELS[safeMode];
    toggle.setAttribute("aria-label", "当前外观：" + THEME_LABELS[safeMode] + "。点击切换");
  }
  try { localStorage.setItem(THEME_STORAGE_KEY, safeMode); } catch (_) { /* 隐私模式下仍可在当前会话切换 */ }
}
function cycleTheme() {
  const modes = ["system", "light", "dark"];
  const current = document.documentElement.dataset.theme || "system";
  setTheme(modes[(modes.indexOf(current) + 1) % modes.length]);
}

(async function boot() {
  setTheme(document.documentElement.dataset.theme || "system");
  document.getElementById("theme-toggle")?.addEventListener("click", cycleTheme);
  await initBridge();
  await refreshAll();
})();
