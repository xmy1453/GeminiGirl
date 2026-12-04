"""B 站账号扫码登录、Cookie 手动校验与凭据持久化管理器。"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import re
import time
from typing import Any
from urllib.parse import parse_qs, urlparse
import uuid

import aiohttp

from gemini_girl.core.config import AppConfigManager
from gemini_girl.plugins.bilibili_browse.qr_svg import render_qr_data_url


logger = logging.getLogger("gemini_girl.bilibili.auth")

PASSPORT_BASE = "https://passport.bilibili.com"
NAV_URL = "https://api.bilibili.com/x/web-interface/nav"
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


@dataclass
class QrSession:
    """单次 B 站扫码登录会话状态。"""

    session_id: str
    qrcode_key: str
    qr_url: str
    qr_image: str
    expires_at: float
    status: str = "waiting"  # waiting / scanned / expired / success / error
    error: str = ""
    account: dict[str, str] | None = None


def parse_cookie_string(raw: str) -> dict[str, str]:
    """从完整 Cookie 字符串或 SESSDATA=xxx; bili_jct=yyy 中提取关键凭据。"""
    text = (raw or "").strip()
    if not text:
        return {}
    result: dict[str, str] = {}
    for part in re.split(r"[;\n]+", text):
        part = part.strip()
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        key = k.strip()
        val = v.strip()
        if not val:
            continue
        low = key.lower()
        if low == "sessdata":
            result["sessdata"] = val
        elif low == "bili_jct":
            result["bili_jct"] = val
        elif low == "buvid3":
            result["buvid3"] = val
    # 若用户直接粘贴了裸 SESSDATA 值（无键名）
    if not result and "=" not in text and len(text) > 16:
        result["sessdata"] = text
    return result


def build_cookie_header(sessdata: str, bili_jct: str = "", buvid3: str = "") -> str:
    """构造请求 B 站 API 所需的 Cookie 请求头。"""
    parts: list[str] = []
    if sessdata:
        parts.append(f"SESSDATA={sessdata}")
    if bili_jct:
        parts.append(f"bili_jct={bili_jct}")
    if buvid3:
        parts.append(f"buvid3={buvid3}")
    return "; ".join(parts)


class BilibiliAuthManager:
    """管理 B 站账号扫码登录、Cookie 验证、状态查询与登出。"""

    def __init__(self, config_mgr: AppConfigManager) -> None:
        self.config_mgr = config_mgr
        self._qr_session: QrSession | None = None

    def get_account_status(self) -> dict[str, Any]:
        """返回当前脱敏后的 B 站账号登录状态。"""
        cfg = self.config_mgr.get_section("bilibili_browse")
        sessdata = str(cfg.get("sessdata") or "").strip()
        bili_jct = str(cfg.get("bili_jct") or "").strip()
        uid = str(cfg.get("account_uid") or "").strip()
        name = str(cfg.get("account_name") or "").strip()
        return {
            "logged_in": bool(sessdata),
            "can_interact": bool(sessdata and bili_jct),
            "account_uid": uid,
            "account_name": name,
        }

    async def start_qr_login(self, session: aiohttp.ClientSession) -> dict[str, Any]:
        """向 B 站 Passport 申请登录二维码。"""
        url = f"{PASSPORT_BASE}/x/passport-login/web/qrcode/generate"
        headers = {"User-Agent": DEFAULT_UA, "Referer": f"{PASSPORT_BASE}/login"}
        async with session.get(url, headers=headers) as resp:
            if resp.status >= 400:
                raise RuntimeError(f"B 站二维码接口返回 HTTP {resp.status}")
            payload = await resp.json(content_type=None)

        if payload.get("code") != 0:
            raise RuntimeError(str(payload.get("message") or "获取 B 站二维码失败"))
        data = payload.get("data") or {}
        qr_url = str(data.get("url") or "").strip()
        qrcode_key = str(data.get("qrcode_key") or "").strip()
        if not qr_url or not qrcode_key:
            raise RuntimeError("B 站二维码响应缺少 url 或 qrcode_key")

        parsed = urlparse(qr_url)
        if parsed.scheme != "https" or parsed.netloc not in ("passport.bilibili.com", "account.bilibili.com"):
            raise RuntimeError("B 站二维码 URL 域名异常，已拒绝")

        qr_image = render_qr_data_url(qr_url)
        sess = QrSession(
            session_id=uuid.uuid4().hex,
            qrcode_key=qrcode_key,
            qr_url=qr_url,
            qr_image=qr_image,
            expires_at=time.monotonic() + 180.0,
        )
        self._qr_session = sess
        return {
            "ok": True,
            "session_id": sess.session_id,
            "status": sess.status,
            "qr_url": sess.qr_url,
            "qr_image": sess.qr_image,
            "message": "请使用 B 站手机客户端扫描二维码并确认登录",
        }

    async def poll_qr_login(
        self,
        session: aiohttp.ClientSession,
        *,
        session_id: str = "",
    ) -> dict[str, Any]:
        """轮询 B 站扫码登录结果，成功后自动校验并持久化凭据。"""
        qr = self._qr_session
        if qr is None or (session_id and qr.session_id != session_id):
            return {"ok": False, "logged_in": False, "status": "expired", "error": "登录会话已失效，请重新生成二维码"}

        if qr.status == "success":
            return {
                "ok": True,
                "logged_in": True,
                "status": "success",
                "account": qr.account or {},
                "message": "B 站账号登录成功",
            }
        if time.monotonic() >= qr.expires_at:
            qr.status = "expired"
            return {"ok": False, "logged_in": False, "status": "expired", "error": "二维码已过期，请重新生成"}

        url = f"{PASSPORT_BASE}/x/passport-login/web/qrcode/poll"
        headers = {"User-Agent": DEFAULT_UA, "Referer": f"{PASSPORT_BASE}/login"}
        async with session.get(url, params={"qrcode_key": qr.qrcode_key}, headers=headers) as resp:
            if resp.status >= 400:
                return {"ok": False, "logged_in": False, "status": "error", "error": f"轮询接口返回 HTTP {resp.status}"}
            payload = await resp.json(content_type=None)
            set_cookies = resp.headers.getall("Set-Cookie", [])

        data = payload.get("data") or {}
        code = int(data.get("code") if data.get("code") is not None else -1)

        if code == 86101:
            qr.status = "waiting"
            return {"ok": True, "logged_in": False, "status": "waiting", "message": "等待手机端扫码..."}
        if code == 86090:
            qr.status = "scanned"
            return {"ok": True, "logged_in": False, "status": "scanned", "message": "已扫码，请在手机上点击确认登录..."}
        if code == 86038:
            qr.status = "expired"
            return {"ok": False, "logged_in": False, "status": "expired", "error": "二维码已过期，请重新生成"}
        if code != 0:
            qr.status = "error"
            msg = str(data.get("message") or f"未知状态码 {code}")
            return {"ok": False, "logged_in": False, "status": "error", "error": msg}

        # 登录成功：优先从 Set-Cookie 提取，其次从 data.url query 提取
        creds: dict[str, str] = {}
        for sc in set_cookies:
            pair = sc.split(";", 1)[0]
            if "=" in pair:
                k, v = pair.split("=", 1)
                low = k.strip().lower()
                if low in ("sessdata", "bili_jct", "buvid3"):
                    creds[low] = v.strip()

        redirect_url = str(data.get("url") or "")
        if redirect_url:
            qs = parse_qs(urlparse(redirect_url).query)
            if not creds.get("sessdata") and qs.get("SESSDATA"):
                creds["sessdata"] = qs["SESSDATA"][0]
            if not creds.get("bili_jct") and qs.get("bili_jct"):
                creds["bili_jct"] = qs["bili_jct"][0]

        if not creds.get("sessdata"):
            qr.status = "error"
            return {"ok": False, "logged_in": False, "status": "error", "error": "未能获取到 SESSDATA，请重试或改用 Cookie 登录"}

        account = await self.verify_and_save_credentials(
            session,
            sessdata=creds["sessdata"],
            bili_jct=creds.get("bili_jct", ""),
            buvid3=creds.get("buvid3", ""),
        )
        qr.status = "success"
        qr.account = account
        return {
            "ok": True,
            "logged_in": True,
            "status": "success",
            "account": account,
            "message": f"登录成功！欢迎 {account['account_name']} (UID: {account['account_uid']})",
        }

    async def login_with_cookie(
        self,
        session: aiohttp.ClientSession,
        raw_cookie: str,
    ) -> dict[str, Any]:
        """校验手动输入的 B 站 Cookie 并保存。"""
        parsed = parse_cookie_string(raw_cookie)
        if not parsed.get("sessdata"):
            return {"ok": False, "error": "未在输入中识别到 SESSDATA，请粘贴完整 Cookie 或 SESSDATA=..."}
        try:
            account = await self.verify_and_save_credentials(
                session,
                sessdata=parsed["sessdata"],
                bili_jct=parsed.get("bili_jct", ""),
                buvid3=parsed.get("buvid3", ""),
            )
            return {
                "ok": True,
                "logged_in": True,
                "account": account,
                "message": f"Cookie 验证成功：{account['account_name']} (UID: {account['account_uid']})",
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    async def verify_and_save_credentials(
        self,
        session: aiohttp.ClientSession,
        *,
        sessdata: str,
        bili_jct: str = "",
        buvid3: str = "",
    ) -> dict[str, str]:
        """调用 B 站 /nav 接口校验 Cookie 有效性并保存到 config.json。"""
        cookie_str = build_cookie_header(sessdata, bili_jct, buvid3)
        headers = {
            "User-Agent": DEFAULT_UA,
            "Referer": "https://www.bilibili.com/",
            "Cookie": cookie_str,
        }
        async with session.get(NAV_URL, headers=headers) as resp:
            if resp.status >= 400:
                raise RuntimeError(f"B 站账号校验失败（HTTP {resp.status}）")
            payload = await resp.json(content_type=None)

        if payload.get("code") != 0:
            raise RuntimeError(str(payload.get("message") or "B 站 Cookie 无效或已过期"))
        data = payload.get("data") or {}
        if not data.get("isLogin"):
            raise RuntimeError("B 站 Cookie 未处于登录状态，请重新扫码或更换有效 Cookie")

        uid = str(data.get("mid") or "").strip()
        uname = str(data.get("uname") or "").strip() or f"UID_{uid}"
        self.config_mgr.update_section(
            "bilibili_browse",
            {
                "sessdata": sessdata,
                "bili_jct": bili_jct,
                "buvid3": buvid3,
                "account_uid": uid,
                "account_name": uname,
            },
        )
        # 同步 SESSDATA 给直播间监听（若直播间未单独填写）
        live_cfg = self.config_mgr.get_section("bilibili_live")
        if not live_cfg.get("sessdata"):
            self.config_mgr.update_section("bilibili_live", {"sessdata": sessdata})

        return {
            "account_uid": uid,
            "account_name": uname,
            "can_interact": "true" if bili_jct else "false",
        }

    def logout(self) -> dict[str, Any]:
        """清除已保存的 B 站账号登录凭据。"""
        self._qr_session = None
        self.config_mgr.update_section(
            "bilibili_browse",
            {
                "sessdata": "",
                "bili_jct": "",
                "buvid3": "",
                "account_uid": "",
                "account_name": "",
            },
        )
        return {"ok": True, "logged_in": False, "message": "已退出 B 站账号登录"}
