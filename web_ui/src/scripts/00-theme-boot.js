/* @module 00-theme-boot.js */
/* 首屏主题引导：在 body 渲染前恢复用户已保存的主题，避免闪烁 */
try {
  const savedTheme = localStorage.getItem("geminigirl-theme");
  document.documentElement.dataset.theme = ["system", "light", "dark"].includes(savedTheme) ? savedTheme : "system";
} catch (_) { document.documentElement.dataset.theme = "system"; }
