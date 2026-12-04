"""B 站 Web API 异步客户端（支持推荐/热门/搜索/详情/热评/点赞/评论/私信）。"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import logging
import re
import time
from typing import Any
from urllib.parse import urlencode
import uuid

import aiohttp

from gemini_girl.plugins.bilibili_browse.auth import DEFAULT_UA, build_cookie_header


logger = logging.getLogger("gemini_girl.bilibili.client")

# B 站 WBI 签名固定重排表
_MIXIN_KEY_ENC_TAB = (
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
)


def _strip_html_tags(text: str) -> str:
    return re.sub(r"<[^>]+>", "", text or "").strip()


@dataclass
class BiliVideoItem:
    """标准化 B 站视频条目。"""

    bvid: str
    aid: int
    title: str
    author: str
    author_uid: str = ""
    desc: str = ""
    duration_sec: int = 0
    view_count: int = 0
    like_count: int = 0
    tags: list[str] = field(default_factory=list)
    hot_comments: list[str] = field(default_factory=list)

    @property
    def url(self) -> str:
        return f"https://www.bilibili.com/video/{self.bvid}"


class BilibiliClient:
    """封装 B 站内容读取与互动接口的异步 HTTP 客户端。"""

    def __init__(self) -> None:
        self._wbi_keys: tuple[str, str] | None = None
        self._wbi_fetched_at: float = 0.0

    @staticmethod
    def _headers(sessdata: str = "", bili_jct: str = "", buvid3: str = "") -> dict[str, str]:
        headers = {
            "User-Agent": DEFAULT_UA,
            "Referer": "https://www.bilibili.com/",
            "Origin": "https://www.bilibili.com",
        }
        cookie = build_cookie_header(sessdata, bili_jct, buvid3)
        if cookie:
            headers["Cookie"] = cookie
        return headers

    async def _get_wbi_mixin_key(
        self,
        session: aiohttp.ClientSession,
        *,
        sessdata: str = "",
        bili_jct: str = "",
        buvid3: str = "",
    ) -> str | None:
        now = time.monotonic()
        if self._wbi_keys and now - self._wbi_fetched_at < 1800:
            img_key, sub_key = self._wbi_keys
        else:
            try:
                async with session.get(
                    "https://api.bilibili.com/x/web-interface/nav",
                    headers=self._headers(sessdata, bili_jct, buvid3),
                ) as resp:
                    data = await resp.json(content_type=None)
                wbi = (data.get("data") or {}).get("wbi_img") or {}
                img_url = str(wbi.get("img_url") or "")
                sub_url = str(wbi.get("sub_url") or "")
                img_key = img_url.rsplit("/", 1)[-1].split(".")[0]
                sub_key = sub_url.rsplit("/", 1)[-1].split(".")[0]
                if not img_key or not sub_key:
                    return None
                self._wbi_keys = (img_key, sub_key)
                self._wbi_fetched_at = now
            except Exception:
                return None

        raw = img_key + sub_key
        return "".join(raw[i] for i in _MIXIN_KEY_ENC_TAB if i < len(raw))[:32]

    @staticmethod
    def sign_wbi(params: dict[str, Any], mixin_key: str) -> dict[str, str]:
        """按 B 站 WBI 规范对查询参数排序并附加 wts 与 w_rid。"""
        signed = {k: re.sub(r"[!'()*]", "", str(v)) for k, v in params.items()}
        signed["wts"] = str(int(time.time()))
        query = urlencode(sorted(signed.items()))
        w_rid = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()
        signed["w_rid"] = w_rid
        return signed

    async def fetch_feed_videos(
        self,
        session: aiohttp.ClientSession,
        *,
        sessdata: str = "",
        bili_jct: str = "",
        buvid3: str = "",
        limit: int = 12,
    ) -> list[BiliVideoItem]:
        """优先拉取个性化推荐流，未登录或失败时自动回退 B 站全站热门。"""
        headers = self._headers(sessdata, bili_jct, buvid3)
        items: list[BiliVideoItem] = []

        if sessdata:
            mixin = await self._get_wbi_mixin_key(session, sessdata=sessdata, bili_jct=bili_jct, buvid3=buvid3)
            if mixin:
                try:
                    params = self.sign_wbi({"ps": min(20, max(5, limit)), "fresh_type": 3}, mixin)
                    async with session.get(
                        "https://api.bilibili.com/x/web-interface/wbi/index/top/feed/rcmd",
                        params=params,
                        headers=headers,
                    ) as resp:
                        payload = await resp.json(content_type=None)
                    if payload.get("code") == 0:
                        for row in (payload.get("data") or {}).get("item") or []:
                            bvid = str(row.get("bvid") or "").strip()
                            if not bvid:
                                continue
                            owner = row.get("owner") or {}
                            stat = row.get("stat") or {}
                            items.append(
                                BiliVideoItem(
                                    bvid=bvid,
                                    aid=int(row.get("id") or 0),
                                    title=str(row.get("title") or "").strip(),
                                    author=str(owner.get("name") or "").strip(),
                                    author_uid=str(owner.get("mid") or ""),
                                    duration_sec=int(row.get("duration") or 0),
                                    view_count=int(stat.get("view") or 0),
                                    like_count=int(stat.get("like") or 0),
                                )
                            )
                except Exception as exc:
                    logger.debug("拉取 B 站推荐流失败，准备回退热门流：%s", exc)

        if not items:
            try:
                async with session.get(
                    "https://api.bilibili.com/x/web-interface/popular",
                    params={"pn": 1, "ps": min(20, max(5, limit))},
                    headers=headers,
                ) as resp:
                    payload = await resp.json(content_type=None)
                if payload.get("code") == 0:
                    for row in (payload.get("data") or {}).get("list") or []:
                        bvid = str(row.get("bvid") or "").strip()
                        if not bvid:
                            continue
                        owner = row.get("owner") or {}
                        stat = row.get("stat") or {}
                        items.append(
                            BiliVideoItem(
                                bvid=bvid,
                                aid=int(row.get("aid") or 0),
                                title=str(row.get("title") or "").strip(),
                                author=str(owner.get("name") or "").strip(),
                                author_uid=str(owner.get("mid") or ""),
                                desc=str(row.get("desc") or "").strip()[:300],
                                duration_sec=int(row.get("duration") or 0),
                                view_count=int(stat.get("view") or 0),
                                like_count=int(stat.get("like") or 0),
                            )
                        )
            except Exception as exc:
                logger.warning("拉取 B 站热门视频失败：%s", exc)

        return items[:limit]

    async def search_videos(
        self,
        session: aiohttp.ClientSession,
        keyword: str,
        *,
        sessdata: str = "",
        bili_jct: str = "",
        buvid3: str = "",
        limit: int = 8,
    ) -> list[BiliVideoItem]:
        """按口味关键词搜索 B 站视频。"""
        kw = (keyword or "").strip()
        if not kw:
            return []
        headers = self._headers(sessdata, bili_jct, buvid3)
        try:
            async with session.get(
                "https://api.bilibili.com/x/web-interface/search/type",
                params={"search_type": "video", "keyword": kw, "page": 1, "page_size": min(15, limit)},
                headers=headers,
            ) as resp:
                payload = await resp.json(content_type=None)
            if payload.get("code") != 0:
                return []
            results: list[BiliVideoItem] = []
            for row in (payload.get("data") or {}).get("result") or []:
                bvid = str(row.get("bvid") or "").strip()
                if not bvid:
                    continue
                results.append(
                    BiliVideoItem(
                        bvid=bvid,
                        aid=int(row.get("aid") or 0),
                        title=_strip_html_tags(str(row.get("title") or "")),
                        author=str(row.get("author") or "").strip(),
                        author_uid=str(row.get("mid") or ""),
                        desc=_strip_html_tags(str(row.get("description") or ""))[:300],
                        view_count=int(row.get("play") or 0),
                    )
                )
            return results[:limit]
        except Exception as exc:
            logger.debug("搜索 B 站关键词 [%s] 失败：%s", kw, exc)
            return []

    async def fetch_video_detail(
        self,
        session: aiohttp.ClientSession,
        bvid: str,
        *,
        sessdata: str = "",
        bili_jct: str = "",
        buvid3: str = "",
    ) -> BiliVideoItem | None:
        """拉取视频详情与高赞热评。"""
        headers = self._headers(sessdata, bili_jct, buvid3)
        try:
            async with session.get(
                "https://api.bilibili.com/x/web-interface/view",
                params={"bvid": bvid},
                headers=headers,
            ) as resp:
                payload = await resp.json(content_type=None)
            if payload.get("code") != 0:
                return None
            data = payload.get("data") or {}
            owner = data.get("owner") or {}
            stat = data.get("stat") or {}
            aid = int(data.get("aid") or 0)
            item = BiliVideoItem(
                bvid=str(data.get("bvid") or bvid),
                aid=aid,
                title=str(data.get("title") or "").strip(),
                author=str(owner.get("name") or "").strip(),
                author_uid=str(owner.get("mid") or ""),
                desc=str(data.get("desc") or "").strip()[:400],
                duration_sec=int(data.get("duration") or 0),
                view_count=int(stat.get("view") or 0),
                like_count=int(stat.get("like") or 0),
            )
            if aid > 0:
                item.hot_comments = await self.fetch_hot_comments(
                    session, aid, sessdata=sessdata, bili_jct=bili_jct, buvid3=buvid3
                )
            return item
        except Exception as exc:
            logger.debug("获取视频 %s 详情失败：%s", bvid, exc)
            return None

    async def fetch_hot_comments(
        self,
        session: aiohttp.ClientSession,
        aid: int,
        *,
        sessdata: str = "",
        bili_jct: str = "",
        buvid3: str = "",
        limit: int = 5,
    ) -> list[str]:
        """获取视频高赞热评摘要（仅作公开参考文本）。"""
        headers = self._headers(sessdata, bili_jct, buvid3)
        try:
            async with session.get(
                "https://api.bilibili.com/x/v2/reply",
                params={"type": 1, "oid": aid, "sort": 2, "ps": min(10, limit), "pn": 1},
                headers=headers,
            ) as resp:
                payload = await resp.json(content_type=None)
            if payload.get("code") != 0:
                return []
            comments: list[str] = []
            for r in (payload.get("data") or {}).get("replies") or []:
                msg = str((r.get("content") or {}).get("message") or "").strip()
                if msg:
                    comments.append(msg[:120])
                if len(comments) >= limit:
                    break
            return comments
        except Exception:
            return []

    async def like_video(
        self,
        session: aiohttp.ClientSession,
        aid: int,
        *,
        sessdata: str,
        bili_jct: str,
        buvid3: str = "",
    ) -> tuple[bool, str]:
        """为指定视频点赞（需要登录态与 bili_jct）。"""
        if not sessdata or not bili_jct or aid <= 0:
            return False, "缺少有效登录态或 aid"
        headers = self._headers(sessdata, bili_jct, buvid3)
        try:
            async with session.post(
                "https://api.bilibili.com/x/web-interface/archive/like",
                data={"aid": str(aid), "like": "1", "csrf": bili_jct},
                headers=headers,
            ) as resp:
                payload = await resp.json(content_type=None)
            code = int(payload.get("code") if payload.get("code") is not None else -1)
            # 65006 表示已经点过赞
            if code in (0, 65006):
                return True, "ok"
            return False, str(payload.get("message") or f"code={code}")
        except Exception as exc:
            return False, str(exc)

    async def post_comment(
        self,
        session: aiohttp.ClientSession,
        aid: int,
        message: str,
        *,
        sessdata: str,
        bili_jct: str,
        buvid3: str = "",
    ) -> tuple[bool, str]:
        """在指定视频下发表评论（需要登录态与 bili_jct）。"""
        text = (message or "").strip()
        if not sessdata or not bili_jct or aid <= 0 or not text:
            return False, "缺少有效登录态、aid 或评论正文"
        headers = self._headers(sessdata, bili_jct, buvid3)
        try:
            async with session.post(
                "https://api.bilibili.com/x/v2/reply/add",
                data={
                    "type": "1",
                    "oid": str(aid),
                    "message": text[:500],
                    "plat": "1",
                    "csrf": bili_jct,
                },
                headers=headers,
            ) as resp:
                payload = await resp.json(content_type=None)
            code = int(payload.get("code") if payload.get("code") is not None else -1)
            if code == 0:
                return True, "ok"
            return False, str(payload.get("message") or f"code={code}")
        except Exception as exc:
            return False, str(exc)

    async def send_private_message(
        self,
        session: aiohttp.ClientSession,
        *,
        sender_uid: str,
        receiver_uid: str,
        text: str,
        sessdata: str,
        bili_jct: str,
        buvid3: str = "",
    ) -> tuple[bool, str]:
        """通过 B 站私信向主人发送消息（需要互关或允许私信）。"""
        if not sender_uid or not receiver_uid or not sessdata or not bili_jct or not text.strip():
            return False, "缺少私信必要参数"
        headers = self._headers(sessdata, bili_jct, buvid3)
        headers["Referer"] = "https://message.bilibili.com/"
        headers["Origin"] = "https://message.bilibili.com"
        payload = {
            "msg[sender_uid]": str(sender_uid),
            "msg[receiver_id]": str(receiver_uid),
            "msg[receiver_type]": "1",
            "msg[msg_type]": "1",
            "msg[msg_status]": "0",
            "msg[timestamp]": str(int(time.time())),
            "msg[dev_id]": str(uuid.uuid4()).upper(),
            "msg[content]": json.dumps({"content": text.strip()[:500]}, ensure_ascii=False),
            "csrf": bili_jct,
            "csrf_token": bili_jct,
        }
        try:
            async with session.post(
                "https://api.vc.bilibili.com/web_im/v1/web_im/send_msg",
                data=payload,
                headers=headers,
            ) as resp:
                res = await resp.json(content_type=None)
            code = int(res.get("code") if res.get("code") is not None else -1)
            if code == 0:
                return True, "ok"
            return False, str(res.get("message") or f"code={code}")
        except Exception as exc:
            return False, str(exc)
