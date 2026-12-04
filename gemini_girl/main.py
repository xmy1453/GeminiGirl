"""GeminiGirl 独立常驻守护进程与本地 WebUI/Webhook 服务器入口。

同时承载：
1. 五大主流 IM 聊天平台适配器（QQ / 微信 / Telegram / Discord / 飞书）长连接与 Webhook 回调；
2. 主动聊天后台调度循环与 B 站直播间监听；
3. 本地 HTTP 可视化控制台（默认 http://127.0.0.1:8765）与 /api/rpc 统一接口。
"""

from __future__ import annotations

import argparse
import asyncio
from hmac import compare_digest
import logging

from aiohttp import web

from gemini_girl.app import GeminiGirlRuntime


logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s][%(name)s][%(levelname)s] %(message)s",
)
logger = logging.getLogger("gemini_girl.main")


def create_web_app(runtime: GeminiGirlRuntime) -> web.Application:
    """构建独立的管理应用；平台回调由各适配器接收。"""
    admin_token = runtime.config_mgr.ensure_web_admin_token().encode("ascii")
    app = web.Application(client_max_size=16 * 1024 * 1024)

    async def index_handler(_request: web.Request) -> web.Response:
        html_path = runtime.project_root / "web_ui" / "studio.html"
        if not html_path.exists():
            return web.Response(
                text="<!doctype html><html><head><meta charset='utf-8'><title>GeminiGirl</title></head><body><h3>GeminiGirl Service Running</h3><p>WebUI 已移除。</p></body></html>",
                content_type="text/html",
                charset="utf-8",
            )
        return web.Response(text=html_path.read_text(encoding="utf-8"), content_type="text/html", charset="utf-8")

    async def health_handler(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "service": "gemini-girl"})

    async def rpc_handler(request: web.Request) -> web.Response:
        scheme, _, supplied = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not compare_digest(supplied.encode(), admin_token):
            return web.json_response({"ok": False, "error": "需要 WebUI 管理令牌"}, status=401)
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        try:
            body = await request.json()
            action = str(body.get("action") or "")
            params = body.get("params") or {}
            result = await runtime.dispatch_action(action, params)
            return web.json_response({"ok": True, "data": result})
        except Exception as exc:
            logger.exception("WebUI RPC 异常")
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    app.router.add_get("/", index_handler)
    app.router.add_get("/healthz", health_handler)
    app.router.add_post("/api/rpc", rpc_handler)
    return app


async def run_daemon(*, data_dir: str | None = None, host: str | None = None, port: int | None = None) -> None:
    """启动 GeminiGirl 完整守护进程直到收到退出信号。"""
    runtime = GeminiGirlRuntime(data_dir=data_dir)
    web_cfg = runtime.config_mgr.get_section("web_ui")
    listen_host = host or str(web_cfg.get("host") or "127.0.0.1")
    listen_port = int(port or web_cfg.get("port") or 8765)

    runner = None
    try:
        if listen_host not in ("127.0.0.1", "::1", "localhost"):
            raise ValueError("管理面板只允许监听本机回环地址；请通过平台专用端口接收回调。")
        runner = web.AppRunner(create_web_app(runtime))
        await runner.setup()
        await web.TCPSite(runner, listen_host, listen_port).start()
        runtime.start_background_services()
        display_host = f"[{listen_host}]" if ":" in listen_host else listen_host
        logger.info("GeminiGirl 已启动：http://%s:%s", display_host, listen_port)
        logger.info("请在本机 %s 中查看 web_ui.admin_token 和 master.bind_code", runtime.config_mgr.config_path)
        while True:
            await asyncio.sleep(3600)
    except (asyncio.CancelledError, KeyboardInterrupt):
        pass
    finally:
        logger.info("正在优雅关闭 GeminiGirl 服务...")
        if runner is not None:
            await runner.cleanup()
        await runtime.stop_all()


def main() -> None:
    """命令行启动入口。"""
    parser = argparse.ArgumentParser(description="GeminiGirl 多平台陪伴机器人守护进程")
    parser.add_argument("--data-dir", default=None, help="数据目录路径")
    parser.add_argument("--host", default=None, help="WebUI 监听地址")
    parser.add_argument("--port", type=int, default=None, help="WebUI 监听端口")
    args = parser.parse_args()
    try:
        asyncio.run(run_daemon(data_dir=args.data_dir, host=args.host, port=args.port))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
