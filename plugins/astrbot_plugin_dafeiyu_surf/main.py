"""大肥鱼·刷视频（astrbot_plugin_dafeiyu_surf）。

两个能力，全部「被触发才联网」，无后台定时器、无轮询：
1. 群友甩 B 站 / 抖音链接 → 解析标题、简介、热评梗 → 大肥鱼人设短锐评。
2. 指令「刷B站 / 刷抖音 / B站热榜 / 抖音热点」→ 抓当日热门榜，挑一条分享到当前会话。

防风控与省 token：
- 每个会话独立冷却（默认 90s）+ 每日上限（默认 40 次），状态落 surf_state.json；
- 抓取只发 1~2 个请求，返回文本硬截断（默认 260 字）；
- 大模型只在解析成功后调用一次；失败或没配模型时用内置文案，绝不重试刷额度。
"""

from __future__ import annotations

import asyncio
import copy
import json
import random
import re
import time
from datetime import date
from pathlib import Path
from typing import Any

import aiohttp

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Plain
from astrbot.api.star import Context, Star

PLUGIN_NAME = "astrbot_plugin_dafeiyu_surf"
PLUGIN_DIR = Path(__file__).resolve().parent
CONFIG_PATH = PLUGIN_DIR / "surf_config.json"
STATE_PATH = PLUGIN_DIR / "surf_state.json"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
BILI_HEADERS = {
    "User-Agent": UA,
    "Referer": "https://www.bilibili.com/",
    "Accept": "application/json, text/plain, */*",
}
DOUYIN_HEADERS = {
    "User-Agent": UA,
    "Referer": "https://www.douyin.com/",
    "Accept": "application/json, text/plain, */*",
}

LINK_RE = re.compile(
    r"https?://(?:www\.|m\.)?(?:bilibili\.com/video/|b23\.tv/|bili2233\.cn/|v\.douyin\.com/|www\.douyin\.com/video/|douyin\.com/video/)\S+",
    re.I,
)
BV_RE = re.compile(r"(BV[0-9A-Za-z]{10})")
DY_RE = re.compile(r"douyin\.com/(?:video|note)/(\d{6,25})")

SYSTEM_PROMPT = (
    "你是「大肥鱼」——一只住在 QQ 里、嘴硬心软的傲娇大小姐。"
    "说话短促、带一点刺但其实是关心，不用敬语，不解释设定，不加表情符号。"
)

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": True,
    "owner_ids": [],
    "owner_aliases": ["主人"],
    "debug": False,
    "bilibili": True,
    "douyin": True,
    "auto_reply_links": True,
    "cooldown_seconds": 90,
    "daily_limit": 40,
    "max_chars": 260,
    "hot_top_n": 10,
    "pick_count": 1,
    "llm_timeout": 25,
    "request_timeout": 12,
    "allow_private": True,
    "allow_group": True,
    "mute_keywords": [],
    # ---------- 真实浏览器刷抖音（宿主机代理，默认关闭）----------
    "douyin_browser": {
        "enabled": False,
        "agent_url": "http://host.docker.internal:7980",
        "auto_comment": False,
        "max_daily_comments": 8,
        "videos_per_run": 3,
        "dwell_min": 8,
        "dwell_max": 20,
        "like": True,
        "comment_max_chars": 35,
        "notify_umo": "",
        "request_timeout": 420,
    },
    "fallback_lines": [
        "这条我扫过了，没什么意思，你们自己看吧。",
        "哟，还知道给我看这个？行吧，勉强算你有点品味。",
        "别刷了，眼睛要瞎了。……要看也是我先看。",
    ],
}


# ---------------------------- 工具 ----------------------------


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _load_config() -> dict[str, Any]:
    if CONFIG_PATH.exists():
        try:
            raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            return _deep_merge(DEFAULT_CONFIG, raw if isinstance(raw, dict) else {})
        except Exception as exc:
            logger.warning("[刷视频] 配置读取失败，用默认值: %r", exc)
    try:
        CONFIG_PATH.write_text(
            json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except Exception:
        pass
    return copy.deepcopy(DEFAULT_CONFIG)


def _load_state() -> dict[str, Any]:
    today = date.today().isoformat()
    if STATE_PATH.exists():
        try:
            st = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(st, dict) and st.get("date") == today:
                st.setdefault("count", 0)
                st.setdefault("last", {})
                return st
        except Exception:
            pass
    return {"date": today, "count": 0, "last": {}}


def _save_state(st: dict[str, Any]) -> None:
    try:
        STATE_PATH.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def _short(text: Any, limit: int) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _num(n: Any) -> str:
    try:
        v = int(n)
    except Exception:
        return "?"
    if v >= 100_000_000:
        return f"{v / 100_000_000:.1f}亿"
    if v >= 10_000:
        return f"{v / 10_000:.1f}万"
    return str(v)


# ---------------------------- 插件 ----------------------------


class SurfPlugin(Star):
    def __init__(self, context: Context):
        super().__init__(context)
        self._conf = _load_config()
        self._session: aiohttp.ClientSession | None = None
        self._lock = asyncio.Lock()
        self._warned = False

    async def initialize(self) -> None:
        global _DFY_SURF_INSTANCE
        _DFY_SURF_INSTANCE = self
        logger.info("[刷视频] 已加载，冷却 %ss / 每日 %s 次",
                    self._conf.get("cooldown_seconds"), self._conf.get("daily_limit"))

    async def terminate(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    # ---------------- 基础设施 ----------------

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=float(self._conf.get("request_timeout", 12)))
            )
        return self._session

    async def _get_json(self, url: str, headers: dict[str, str]) -> dict[str, Any]:
        session = await self._get_session()
        async with session.get(url, headers=headers) as resp:
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status}")
            return await resp.json(content_type=None)

    async def _get_text(self, url: str, headers: dict[str, str]) -> tuple[str, str]:
        session = await self._get_session()
        async with session.get(url, headers=headers, allow_redirects=True) as resp:
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status}")
            return str(resp.url), await resp.text(errors="ignore")

    def _gate(self, event: AstrMessageEvent) -> str | None:
        """频率闸门：返回拒绝文案，None 表示放行。"""
        if not self._conf.get("enabled", True):
            return None
        text = event.message_str or ""
        for kw in self._conf.get("mute_keywords") or []:
            if kw and kw in text:
                return None
        umo = event.unified_msg_origin or "unknown"
        now = time.time()
        st = _load_state()
        last = float((st.get("last") or {}).get(umo, 0) or 0)
        cd = float(self._conf.get("cooldown_seconds", 90))
        if cd > 0 and now - last < cd:
            left = int(cd - (now - last))
            return f"急什么，{left} 秒后再说。"
        if int(st.get("count", 0)) >= int(self._conf.get("daily_limit", 40)):
            return "今天我刷够了，眼睛疼。明天再来。"
        st["last"] = dict(st.get("last") or {})
        st["last"][umo] = now
        st["count"] = int(st.get("count", 0)) + 1
        _save_state(st)
        return ""

    async def _llm(self, prompt: str) -> str:
        try:
            provider = self.context.get_using_provider()
            if provider is None:
                return ""
            resp = await asyncio.wait_for(
                provider.text_chat(prompt=prompt, system_prompt=SYSTEM_PROMPT),
                timeout=float(self._conf.get("llm_timeout", 25)),
            )
            return str(getattr(resp, "completion_text", "") or "").strip()
        except Exception as exc:
            if not self._warned:
                self._warned = True
                logger.warning("[刷视频] 大模型不可用，用内置文案: %r", exc)
            return ""

    def _fallback(self) -> str:
        lines = self._conf.get("fallback_lines") or DEFAULT_CONFIG["fallback_lines"]
        return random.choice(list(lines))

    # ---------------- B 站解析 ----------------

    async def _bili_video(self, bvid: str) -> dict[str, Any] | None:
        data = await self._get_json(
            f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}", BILI_HEADERS
        )
        if data.get("code") != 0 or not data.get("data"):
            return None
        v = data["data"]
        return {
            "platform": "B站",
            "title": _short(v.get("title"), 60),
            "desc": _short(v.get("desc"), 120),
            "author": _short((v.get("owner") or {}).get("name"), 20),
            "stat": f"播放 {_num((v.get('stat') or {}).get('view'))} · 弹幕 {_num((v.get('stat') or {}).get('danmaku'))}",
            "aid": v.get("aid"),
            "url": f"https://www.bilibili.com/video/{bvid}",
        }

    async def _bili_top_comments(self, aid: Any, limit: int = 2) -> list[str]:
        if not aid:
            return []
        data = await self._get_json(
            f"https://api.bilibili.com/x/v2/reply?type=1&oid={aid}&sort=2&ps={limit}",
            BILI_HEADERS,
        )
        out = []
        for r in (data.get("data") or {}).get("replies") or []:
            msg = _short((r.get("content") or {}).get("message"), 70)
            if msg:
                out.append(msg)
        return out

    async def _bili_hot(self, n: int) -> list[dict[str, Any]]:
        data = await self._get_json(
            "https://api.bilibili.com/x/web-interface/ranking/v2?rid=0&type=all", BILI_HEADERS
        )
        items = []
        for v in ((data.get("data") or {}).get("list") or [])[:n]:
            items.append({
                "platform": "B站",
                "title": _short(v.get("title"), 60),
                "author": _short((v.get("owner") or {}).get("name"), 20),
                "stat": f"播放 {_num((v.get('stat') or {}).get('view'))}",
                "desc": _short(v.get("desc"), 80),
                "url": f"https://www.bilibili.com/video/{v.get('bvid')}",
            })
        return items

    # ---------------- 抖音解析 ----------------

    async def _douyin_video(self, url: str) -> dict[str, Any] | None:
        real_url, html = await self._get_text(url, DOUYIN_HEADERS)
        m = re.search(r'<meta[^>]+property="og:title"[^>]+content="([^"]+)"', html)
        title = m.group(1) if m else ""
        if not title:
            m = re.search(r'"desc"\s*:\s*"([^"]{4,120})"', html)
            title = m.group(1) if m else ""
        d = re.search(r'<meta[^>]+property="og:description"[^>]+content="([^"]+)"', html)
        desc = d.group(1) if d else ""
        if not title and not desc:
            return None
        return {
            "platform": "抖音",
            "title": _short(title or desc, 60),
            "desc": _short(desc, 120),
            "author": "",
            "stat": "",
            "url": real_url.split("?")[0],
        }

    async def _douyin_hot(self, n: int) -> list[dict[str, Any]]:
        data = await self._get_json(
            "https://www.douyin.com/aweme/v1/web/hot/search/list/"
            "?device_platform=webapp&aid=6383&channel=channel_pc_web&detail_list=1",
            DOUYIN_HEADERS,
        )
        words = (data.get("data") or {}).get("word_list") or []
        return [
            {
                "platform": "抖音",
                "title": _short(w.get("word"), 40),
                "author": "",
                "stat": f"热度 {_num(w.get('hot_value'))}",
                "desc": "",
                "url": f"https://www.douyin.com/search/{w.get('word')}",
            }
            for w in words[:n]
        ]

    # ---------------- 组装 ----------------

    def _clip(self, s: str) -> str:
        limit = int(self._conf.get("max_chars", 260))
        return s if len(s) <= limit else s[: limit - 1] + "…"

    async def _comment_on(self, info: dict[str, Any], comments: list[str]) -> str:
        prompt = (
            f"平台：{info.get('platform')}\n标题：{info.get('title')}\n"
            f"简介：{info.get('desc') or '（无）'}\n热评：{ ' / '.join(comments) if comments else '（无）'}\n\n"
            "用 40~70 字锐评这条视频：先一句话吐槽或调侃，再给一句嘴硬的关心。不要复述标题。"
        )
        review = await self._llm(prompt)
        head = f"【{info['platform']}】{info['title']}"
        meta = " ".join(x for x in (info.get("author"), info.get("stat")) if x)
        parts = [head]
        if meta:
            parts.append(meta)
        if info.get("desc"):
            parts.append(info["desc"])
        if comments:
            parts.append("热评：" + " / ".join(comments))
        parts.append(review or self._fallback())
        parts.append(info["url"])
        return self._clip("\n".join(parts))

    async def _share_hot(self, platform: str) -> str:
        n = int(self._conf.get("hot_top_n", 10))
        items: list[dict[str, Any]] = []
        if platform in {"bili", "both"} and self._conf.get("bilibili", True):
            try:
                items = await self._bili_hot(n)
            except Exception as exc:
                logger.warning("[刷视频] B站热榜失败: %r", exc)
        if not items and platform in {"douyin", "both"} and self._conf.get("douyin", True):
            try:
                items = await self._douyin_hot(n)
            except Exception as exc:
                logger.warning("[刷视频] 抖音热榜失败: %r", exc)
        if not items:
            return "榜单一小时没刷出来…网络不给面子，等会儿再喊我。"

        pick = random.choice(items[: max(1, min(len(items), int(self._conf.get("pick_count", 1)) + 3))])
        try:
            comments = await self._bili_top_comments(pick.get("aid"), 2) if pick.get("platform") == "B站" else []
        except Exception:
            comments = []
        prompt = (
            f"刚刷到一条{platform}热点：{pick['title']}（{pick.get('stat') or ''}）。\n"
            "用 40~60 字推荐给群里，语气别太热情，像随口分享。"
        )
        review = await self._llm(prompt)
        body = [f"刷到了个东西：{pick['title']}"]
        if pick.get("desc"):
            body.append(_short(pick["desc"], 80))
        body.append(review or self._fallback())
        body.append(pick["url"])
        return self._clip("\n".join(body))

    # ---------------- 事件 ----------------

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_link(self, event: AstrMessageEvent):
        if not self._conf.get("enabled", True) or not self._conf.get("auto_reply_links", True):
            return
        text = event.message_str or ""
        m = LINK_RE.search(text)
        if not m:
            return
        verdict = self._gate(event)
        if verdict is None:
            return
        if verdict:
            yield event.plain_result(verdict)
            return

        url = m.group(0).rstrip("）)】],，。")
        try:
            info = None
            if "bilibili.com" in url or "b23.tv" in url or "bili2233" in url:
                if not self._conf.get("bilibili", True):
                    return
                bvm = BV_RE.search(url)
                if bvm:
                    info = await self._bili_video(bvm.group(1))
                else:
                    final_url, _ = await self._get_text(url, BILI_HEADERS)
                    bvm = BV_RE.search(final_url)
                    if bvm:
                        info = await self._bili_video(bvm.group(1))
            elif "douyin.com" in url:
                if not self._conf.get("douyin", True):
                    return
                info = await self._douyin_video(url)
            if not info:
                logger.info("[刷视频] 解析失败，保持沉默: %s", url)
                return
            comments: list[str] = []
            if info.get("platform") == "B站":
                try:
                    comments = await self._bili_top_comments(info.get("aid"), 2)
                except Exception:
                    comments = []
            yield event.plain_result(await self._comment_on(info, comments))
        except Exception as exc:
            logger.warning("[刷视频] 链接处理失败: %r", exc)

    @filter.command("刷b站")
    async def cmd_bili(self, event: AstrMessageEvent):
        yield await self._cmd_share(event, "bili")

    @filter.command("刷B站")
    async def cmd_bili_upper(self, event: AstrMessageEvent):
        yield await self._cmd_share(event, "bili")

    @filter.command("刷抖音")
    async def cmd_douyin(self, event: AstrMessageEvent):
        yield await self._cmd_share(event, "douyin")

    @filter.command("b站热榜")
    async def cmd_bili_hot(self, event: AstrMessageEvent):
        yield await self._cmd_share(event, "bili")

    @filter.command("抖音热点")
    async def cmd_douyin_hot(self, event: AstrMessageEvent):
        yield await self._cmd_share(event, "douyin")

    @filter.command("刷视频")
    async def cmd_both(self, event: AstrMessageEvent):
        yield await self._cmd_share(event, "both")

    # ---------------- 真实浏览器刷抖音（宿主机代理）----------------

    def _dy_cfg(self) -> dict[str, Any]:
        conf = dict(DEFAULT_CONFIG["douyin_browser"])
        block = self._conf.get("douyin_browser")
        if isinstance(block, dict):
            conf.update(block)
        return conf

    async def _dy_call(self, path: str, payload: dict | None = None, timeout: int | None = None) -> dict[str, Any]:
        cfg = self._dy_cfg()
        base = str(cfg.get("agent_url") or "").rstrip("/")
        if not base:
            return {"ok": False, "error": "未配置 agent_url"}
        session = await self._get_session()
        total = timeout or int(cfg.get("request_timeout") or 420)
        async with session.post(f"{base}{path}", json=payload or {},
                                timeout=aiohttp.ClientTimeout(total=total)) as resp:
            if resp.status != 200:
                return {"ok": False, "error": f"代理 HTTP {resp.status}"}
            return await resp.json(content_type=None)

    async def _dy_status(self) -> dict[str, Any]:
        cfg = self._dy_cfg()
        base = str(cfg.get("agent_url") or "").rstrip("/")
        session = await self._get_session()
        async with session.get(f"{base}/health", timeout=aiohttp.ClientTimeout(total=10)) as resp:
            return await resp.json(content_type=None)

    async def _dy_comment(self, item: dict[str, Any]) -> str:
        cfg = self._dy_cfg()
        limit = int(cfg.get("comment_max_chars") or 35)
        prompt = (
            f"视频标题：{item.get('title') or '（无）'}\n"
            f"作者：{item.get('author') or '（无）'}\n"
            f"热评：{' / '.join(item.get('comments') or []) or '（无）'}\n\n"
            f"用大肥鱼（傲娇大小姐）的口吻写一条神评论，{limit} 字以内，口语、不解释、不带表情符号。"
        )
        try:
            provider = self.context.get_using_provider()
            if provider is None:
                return ""
            resp = await asyncio.wait_for(
                provider.text_chat(prompt=prompt, system_prompt=SYSTEM_PROMPT),
                timeout=float(self._conf.get("llm_timeout", 25)),
            )
            text = str(getattr(resp, "completion_text", "") or "").strip().replace("\n", " ")
            return text[:limit]
        except Exception:
            return ""

    @filter.command("登录抖音")
    async def cmd_dy_login(self, event: AstrMessageEvent):
        cfg = self._dy_cfg()
        if not cfg.get("enabled"):
            yield event.plain_result("抖音浏览器模块没开（surf_config.json → douyin_browser.enabled）。")
            return
        yield event.plain_result("正在宿主机拉起浏览器…请在电脑上扫码，最多等 180 秒。")
        try:
            res = await self._dy_call("/login", {"timeout": 180}, timeout=240)
        except Exception as exc:
            res = {"ok": False, "error": f"连不上代理：{exc!r}"}
        if res.get("ok"):
            yield event.plain_result("登录成功，Cookie 已存。之后发「去刷会抖音」就行。")
        else:
            yield event.plain_result(f"没登上：{res.get('error') or '未知原因'}。先跑 scripts\\login_douyin.ps1 -Serve。")

    @filter.command("抖音状态")
    async def cmd_dy_status(self, event: AstrMessageEvent):
        try:
            st = await self._dy_status()
            yield event.plain_result(
                f"代理在线={st.get('ok')} 已登录={st.get('logged_in')} 今日评论={st.get('comments_today')}"
            )
        except Exception:
            yield event.plain_result("代理没起：先在宿主机跑 scripts\\login_douyin.ps1 -Serve")

    @filter.command("去刷会抖音")
    async def cmd_dy_browse(self, event: AstrMessageEvent):
        cfg = self._dy_cfg()
        if not cfg.get("enabled"):
            yield event.plain_result("抖音浏览器模块没开（surf_config.json → douyin_browser.enabled）。")
            return
        gate = self._gate(event)
        if gate:
            yield event.plain_result(gate)
            return
        yield event.plain_result("我去刷会儿……别催。")
        try:
            res = await self._dy_call("/browse", {
                "count": int(cfg.get("videos_per_run") or 3),
                "dwell_min": int(cfg.get("dwell_min") or 8),
                "dwell_max": int(cfg.get("dwell_max") or 20),
                "auto_comment": bool(cfg.get("auto_comment")),
                "max_daily_comments": int(cfg.get("max_daily_comments") or 8),
                "like": bool(cfg.get("like", True)),
            })
        except Exception as exc:
            res = {"ok": False, "error": f"代理无响应：{exc!r}"}
        if not res.get("ok"):
            yield event.plain_result(f"刷不动：{res.get('error') or '未知'}。遇到验证就停，不会硬试。")
            return
        items = res.get("items") or []
        if not items:
            yield event.plain_result("推荐流没抓到东西，等会儿再说。")
            return
        lines = ["刷完了，今天看到这些："]
        for it in items[:5]:
            seg = f"· {it.get('title') or '（无标题）'}"
            if it.get("author"):
                seg += f" @{it['author']}"
            if it.get("comment"):
                seg += f"｜我评：{it['comment']}"
            lines.append(seg)
            if it.get("url"):
                lines.append(f"  {it['url']}")
        yield event.plain_result(self._clip("\n".join(lines)))

    async def browse_for_owner(self, count: int = 3) -> str:
        """给 life 插件的自主意识调用的入口（联动摸鱼）。"""
        cfg = self._dy_cfg()
        if not cfg.get("enabled"):
            return ""
        try:
            res = await self._dy_call("/browse", {
                "count": count,
                "auto_comment": bool(cfg.get("auto_comment")),
                "max_daily_comments": int(cfg.get("max_daily_comments") or 8),
            })
        except Exception:
            return ""
        items = res.get("items") or []
        if not res.get("ok") or not items:
            return ""
        it = items[0]
        return f"刚刷到：{it.get('title') or ''} {it.get('url') or ''}".strip()

    async def _cmd_share(self, event: AstrMessageEvent, platform: str):
        if not self._conf.get("enabled", True):
            return None
        verdict = self._gate(event)
        if verdict is None:
            return None
        if verdict:
            return event.plain_result(verdict)
        try:
            return event.plain_result(await self._share_hot(platform))
        except Exception as exc:
            logger.warning("[刷视频] 热榜失败: %r", exc)
            return event.plain_result("刷不动了，网络在跟我作对。")


# 供 life 自主意识联动调用（模块级单例）
_DFY_SURF_INSTANCE = None
