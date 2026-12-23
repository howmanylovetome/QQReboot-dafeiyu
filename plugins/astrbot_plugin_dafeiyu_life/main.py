"""大肥鱼·赛博活人生活系统（astrbot_plugin_dafeiyu_life）

子功能：
- 自主搜图/审美筛选/换 QQ 头像（Baidu 图片 + Pillow + 可选 Vision 打分）
- QQ 空间说说（get_cookies + emotion_cgi_publish_v6，失败回退 NapCat 扩展）
- QQ 个性签名（set_self_longnick）
- 节日祝福 / 生日纪念日 / B 站热榜摸鱼分享
- 纯即兴触发：只在聊天出现好梗、斗嘴、聊到歌、情绪波动时按概率顺手做，
  没有任何整点/定时任务；手动指令随时可强制触发。

防风控上限（写死逻辑，配置只可收紧不可放宽）：
- 自动发空间：每天 <= 2 条，冷却 >= 4 小时
- 自动改签名：每天 <= 2 次，冷却 >= 6 小时
- 自动换头像：冷却 >= 72 小时
- 随缘刷抖音：每天 0~1 次
"""

from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import io
import json
import random
import re
import time
from datetime import datetime, timedelta
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp
from PIL import Image as PILImage
from PIL import ImageOps

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Image, Plain
from astrbot.api.star import Context, Star
from astrbot.core.utils.astrbot_path import (
    get_astrbot_config_path,
    get_astrbot_data_path,
    get_astrbot_plugin_data_path,
    get_astrbot_temp_path,
)

PLUGIN_NAME = "astrbot_plugin_dafeiyu_life"
CONFIG_FILENAME = "life_config.json"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36"
)

QZONE_EMOTION_URL = (
    "https://user.qzone.qq.com/proxy/domain/taotao.qzone.qq.com/"
    "cgi-bin/emotion_cgi_publish_v6"
)

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": True,
    "timezone": "Asia/Shanghai",
    "owner_ids": [],
    "owner_umo": "",
    "avatar": {
        "enabled": True,
        "auto_enabled": True,
        "cooldown_hours": 72,
        "manual_bypass_cooldown": True,
        "search_engine": "baidu",
        "fallback_engine": "bing",
        "candidates": 8,
        "min_side": 300,
        "min_ratio": 0.55,
        "max_ratio": 1.8,
        "vision_select": True,
        "target_size": 640,
        "notify": True,
        "fallback_keywords": [
            "蓝发少女 动漫 头像",
            "鲸鱼娘 可爱 插画",
        ],
    },
    "qzone": {
        "enabled": True,
        "daily_limit": 2,
        "cooldown_hours": 4,
        "manual_bypass_cooldown": True,
        "notify": True,
        "max_chars": 80,
    },
    "signature": {
        "enabled": True,
        "daily_limit": 2,
        "cooldown_hours": 6,
        "manual_bypass_cooldown": True,
        "notify": True,
    },
    "festival": {
        "enabled": True,
        "notify": True,
        "festivals": [
            {"date": "01-01", "name": "元旦"},
            {"date": "02-14", "name": "情人节"},
            {"date": "05-01", "name": "劳动节"},
            {"date": "10-01", "name": "国庆节"},
            {"date": "12-25", "name": "圣诞节"},
            {"date": "2027-02-06", "name": "春节"},
        ],
        "owner_birthday": "",
        "anniversary": "",
    },
    "douyin": {
        "enabled": True,
        "daily_limit": 1,
        "notify": True,
        "fallback_topics": [
            "最近有什么好玩的梗",
            "今天大家在看什么",
        ],
    },
    "improv": {
        "enabled": True,
        "chance": 0.35,
        "cooldown_minutes": 25,
        "mood_threshold": 2,
    },
    "llm": {
        "enabled": True,
        "timeout": 60,
    },
    "temp_keep_days": 7,
}

# 即兴触发信号词
FUN_RE = re.compile(r"哈哈|笑死|绷不住|太搞笑|好玩|好活|什么梗|有梗|乐死|抽象|绝了|离谱|草")
QUARREL_RE = re.compile(r"斗嘴|嘴硬|你赢了|服了|认输|说不过|吵不过|辩不过|甘拜下风")
SONG_RE = re.compile(r"唱歌|唱一首|点歌|学会|好听|再来一首|开嗓|哼两句")
MOOD_UP_RE = re.compile(r"开心|高兴|喜欢你|好耶|太棒|激动|爽|幸福|满足了")
MOOD_DOWN_RE = re.compile(r"难过|烦死|好累|委屈|生气|郁闷|emo|想哭|不开心|孤独|失落")


def _deep_merge(base: dict, override: dict) -> dict:
    merged = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _safe_text(value: Any, limit: int = 200) -> str:
    text = " ".join(str(value or "").replace("\r", " ").replace("\n", " ").split())
    return text[:limit]


class DafeiyuLifePlugin(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self._config_path = Path(get_astrbot_config_path()) / CONFIG_FILENAME
        self._conf: dict = copy.deepcopy(DEFAULT_CONFIG)
        self._conf_mtime: int | None = None
        self._session: aiohttp.ClientSession | None = None
        self._running: set[str] = set()
        self._state_path = (
            Path(get_astrbot_plugin_data_path()) / PLUGIN_NAME / "state.json"
        )
        self._state: dict = {}
        self._avatars_dir = Path(get_astrbot_data_path()) / "avatars"
        self._tmp_dir = self._avatars_dir / "tmp"
        self._history_dir = self._avatars_dir / "history"
        self._ensure_config()
        self._reload_config(force=True)
        self._load_state()

    # ===== DAFEIYU-AUTONOMY-PATCH =====
    # ---------- 外部节律 + 概率掷骰自主意识 ----------

    _AUTONOMY_DEFAULT = {
        "enabled": True,
        "min_interval_min": 25,
        "max_interval_min": 60,
        "base_chance": 0.35,
        "daily_max": 6,
        "quiet_start": "01:30",
        "quiet_end": "07:30",
        "weekend_bonus": 1.2,
        "surf_on_autonomy": False,
        "rhythm": {
            "lunch": {"start": "11:30", "end": "13:00", "weight": 1.35},
            "night": {"start": "22:30", "end": "01:00", "weight": 1.5},
            "work":  {"start": "09:00", "end": "18:00", "weight": 0.7},
        },
        "lines": [
            "喂，主人在干嘛？……我才不是想你了，就是随便问问。",
            "有点无聊。你那边有什么好玩的没有？",
            "刚发了会儿呆。……你要是也在摸鱼，就当我没说。",
            "水喝了吗？别老是盯着屏幕。",
            "哼，一天不理人。算了，我先开口就我先开口。",
        ],
    }

    def _autonomy_cfg(self) -> dict:
        block = self._conf.get("autonomy")
        if not isinstance(block, dict):
            return dict(self._AUTONOMY_DEFAULT)
        merged = dict(self._AUTONOMY_DEFAULT)
        merged.update(block)
        return merged

    @staticmethod
    def _autonomy_in_window(now_hm: str, start: str, end: str) -> bool:
        if start <= end:
            return start <= now_hm <= end
        return now_hm >= start or now_hm <= end

    def _autonomy_weight(self, cfg: dict) -> float:
        now = self._now()
        hm = now.strftime("%H:%M")
        weight = 1.0
        for name, win in (cfg.get("rhythm") or {}).items():
            if not isinstance(win, dict):
                continue
            if self._autonomy_in_window(hm, str(win.get("start")), str(win.get("end"))):
                weight = max(weight, float(win.get("weight") or 1.0))
        if now.weekday() >= 5:
            weight *= float(cfg.get("weekend_bonus") or 1.0)
        return weight

    def _autonomy_log(self, entry: dict) -> None:
        import json as _json
        path = Path(__file__).resolve().parent / "data" / "autonomy_log.json"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            data = []
            if path.is_file():
                try:
                    data = _json.loads(path.read_text(encoding="utf-8"))
                except Exception:
                    data = []
            if not isinstance(data, list):
                data = []
            data.append(entry)
            path.write_text(
                _json.dumps(data[-200:], ensure_ascii=False, indent=1), encoding="utf-8"
            )
        except Exception:
            pass

    async def _autonomy_tick(self) -> None:
        import json as _json
        import random as _random
        from datetime import datetime as _dt

        cfg = self._autonomy_cfg()
        if not cfg.get("enabled", True):
            return
        now = self._now()
        hm = now.strftime("%H:%M")
        day = self._today()
        log_path = Path(__file__).resolve().parent / "data" / "autonomy_log.json"
        today_count = 0
        if log_path.is_file():
            try:
                rows = _json.loads(log_path.read_text(encoding="utf-8"))
                today_count = sum(1 for r in rows if r.get("date") == day and r.get("action") == "speak")
            except Exception:
                today_count = 0

        if today_count >= int(cfg.get("daily_max") or 6):
            return
        if self._autonomy_in_window(hm, str(cfg.get("quiet_start")), str(cfg.get("quiet_end"))):
            return
        weight = self._autonomy_weight(cfg)
        chance = max(0.0, min(0.95, float(cfg.get("base_chance") or 0.35) * weight))
        roll = _random.random()
        speak = roll < chance
        line = _random.choice(cfg.get("lines") or self._AUTONOMY_DEFAULT["lines"])
        entry = {
            "ts": now.strftime("%Y-%m-%d %H:%M:%S"),
            "date": day,
            "rhythm_weight": round(weight, 2),
            "chance": round(chance, 2),
            "roll": round(roll, 2),
            "action": "speak" if speak else "silent",
            "reason": (
                f"节律权重{weight:.2f} × 基础{cfg.get('base_chance')} = {chance:.2f}，掷出 {roll:.2f}"
                + ("，达标开口" if speak else "，忍住没说")
            ),
            "text": line if speak else "",
        }
        if not speak:
            self._autonomy_log(entry)
            return
        umo = ""
        try:
            umo = self._owner_umo()
        except Exception:
            umo = ""
        if not umo:
            entry["action"] = "silent"
            entry["reason"] += "（还没有主人会话，改为沉默）"
            self._autonomy_log(entry)
            return
        try:
            await self._notify_owner(line)
            self._autonomy_log(entry)
            logger.info("[生活] 自主意识开口: %s", line)
            await self._maybe_surf_douyin()
        except Exception as exc:
            entry["action"] = "silent"
            entry["reason"] += f"（发送失败: {exc!r}）"
            self._autonomy_log(entry)

    async def _autonomy_loop(self) -> None:
        import random as _random
        await asyncio.sleep(90)
        while True:
            try:
                await self._autonomy_tick()
            except Exception as exc:
                logger.warning("[生活] 自主意识 tick 失败: %r", exc)
            cfg = self._autonomy_cfg()
            lo = max(5, int(cfg.get("min_interval_min") or 25))
            hi = max(lo + 5, int(cfg.get("max_interval_min") or 60))
            await asyncio.sleep(_random.randint(lo * 60, hi * 60))

    async def _maybe_surf_douyin(self) -> None:
        """自主意识开口后，按开关联动 surf 插件去刷会儿抖音（失败静默）。"""
        import sys as _sys

        if not self._autonomy_cfg().get("surf_on_autonomy"):
            return
        try:
            mod = _sys.modules.get("astrbot_plugin_dafeiyu_surf.main")
            inst = getattr(mod, "_DFY_SURF_INSTANCE", None) if mod else None
            if inst is None:
                return
            text = await inst.browse_for_owner(3)
            if text:
                await self._notify_owner(text)
        except Exception as exc:
            logger.warning("[生活] 联动刷抖音失败: %r", exc)

    def _start_autonomy(self) -> None:
        if getattr(self, "_autonomy_task", None):
            return
        if not self._autonomy_cfg().get("enabled", True):
            return
        try:
            self._autonomy_task = asyncio.create_task(self._autonomy_loop())
        except Exception as exc:
            logger.warning("[生活] 自主意识启动失败: %r", exc)

    async def initialize(self) -> None:
        self._ensure_dirs()
        self._cleanup_tmp()
        self._start_autonomy()
        logger.info(
            "[生活] 即兴模式就绪（无定时任务）| 头像=%s | 空间=%s | 签名=%s | 节日=%s | 摸鱼=%s",
            "开" if self._cfg("avatar", "enabled", True) else "关",
            "开" if self._cfg("qzone", "enabled", True) else "关",
            "开" if self._cfg("signature", "enabled", True) else "关",
            "开" if self._cfg("festival", "enabled", True) else "关",
            "开" if self._cfg("douyin", "enabled", True) else "关",
        )

    async def terminate(self) -> None:
        task = getattr(self, "_autonomy_task", None)
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        if self._session and not self._session.closed:
            await self._session.close()

    # ---------- 配置 / 状态 ----------

    def _cfg(self, section: str, key: str, default: Any = None) -> Any:
        block = self._conf.get(section)
        if isinstance(block, dict) and key in block:
            return block[key]
        return default

    def _ensure_config(self) -> None:
        try:
            self._config_path.parent.mkdir(parents=True, exist_ok=True)
            if not self._config_path.exists():
                self._config_path.write_text(
                    json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
        except OSError as exc:
            logger.warning("[生活] 创建配置失败: %s", exc)

    def _reload_config(self, force: bool = False) -> None:
        try:
            mtime = self._config_path.stat().st_mtime_ns
        except OSError:
            self._ensure_config()
            try:
                mtime = self._config_path.stat().st_mtime_ns
            except OSError:
                return
        if not force and mtime == self._conf_mtime:
            return
        try:
            raw = json.loads(self._config_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("[生活] 配置读取失败: %s", exc)
            return
        if isinstance(raw, dict):
            self._conf = _deep_merge(DEFAULT_CONFIG, raw)
            self._conf_mtime = mtime

    def _load_state(self) -> None:
        default = {
            "owner_id": "",
            "owner_umo": "",
            "avatar_last_ts": 0.0,
            "avatar_hash": "",
            "signature_last_ts": 0.0,
            "qzone_last_ts": 0.0,
            "douyin_last_ts": 0.0,
            "last_improv_ts": 0.0,
            "mood": 0,
            "mood_ts": 0.0,
            "daily": {},
        }
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                default.update(raw)
        except (OSError, json.JSONDecodeError):
            pass
        self._state = default

    def _save_state(self) -> None:
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(self._state, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            tmp.replace(self._state_path)
        except OSError as exc:
            logger.warning("[生活] 保存状态失败: %s", exc)

    def _tz(self) -> ZoneInfo:
        try:
            return ZoneInfo(str(self._conf.get("timezone") or "Asia/Shanghai"))
        except Exception:
            return ZoneInfo("Asia/Shanghai")

    def _now(self) -> datetime:
        return datetime.now(self._tz())

    def _today(self) -> str:
        return self._now().date().isoformat()

    def _daily(self) -> dict:
        today = self._today()
        daily = self._state.setdefault("daily", {})
        if not isinstance(daily, dict):
            daily = {}
            self._state["daily"] = daily
        for key in list(daily.keys()):
            if key < (self._now().date() - timedelta(days=14)).isoformat():
                daily.pop(key, None)
        return daily.setdefault(
            today, {"qzone": 0, "signature": 0, "douyin": 0, "festival": 0}
        )

    def _ensure_dirs(self) -> None:
        for path in (self._avatars_dir, self._tmp_dir, self._history_dir):
            try:
                path.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                logger.warning("[生活] 创建目录失败 %s: %s", path, exc)

    def _cleanup_tmp(self) -> None:
        keep_days = _as_int(self._conf.get("temp_keep_days"), 7)
        deadline = time.time() - max(1, keep_days) * 86400
        for path in self._tmp_dir.glob("*"):
            try:
                if path.is_file() and path.stat().st_mtime < deadline:
                    path.unlink()
            except OSError:
                continue

    # ---------- 主人 / 发送 ----------

    def _admin_ids(self) -> set[str]:
        try:
            return {
                str(item)
                for item in (self.context.astrbot_config.get("admins_id") or [])
                if str(item)
            }
        except Exception:
            return set()

    def _owner_ok(self, event: AstrMessageEvent) -> bool:
        sender = str(event.get_sender_id() or "")
        configured = {
            str(item)
            for item in (self._conf.get("owner_ids") or [])
            if str(item)
        }
        if sender and sender in configured:
            return True
        if sender and sender in self._admin_ids():
            return True
        owner_id = str(self._state.get("owner_id") or "")
        if owner_id and sender == owner_id:
            return True
        if not owner_id and sender and event.is_private_chat():
            return True
        return False

    def _remember_owner(self, event: AstrMessageEvent) -> None:
        sender = str(event.get_sender_id() or "")
        if not sender:
            return
        if not self._state.get("owner_id"):
            self._state["owner_id"] = sender
        if not self._state.get("owner_umo"):
            if event.is_private_chat():
                self._state["owner_umo"] = event.unified_msg_origin
            else:
                self._state["owner_umo"] = (
                    f"{event.get_platform_id()}:FriendMessage:{sender}"
                )
        self._save_state()

    def _owner_umo(self) -> str:
        configured = str(self._conf.get("owner_umo") or "").strip()
        if configured:
            return configured
        return str(self._state.get("owner_umo") or "").strip()

    async def _reply(
        self,
        event: AstrMessageEvent | None,
        text: str,
        image_path: Path | None = None,
    ) -> None:
        chain = [Plain(str(text))]
        if image_path and image_path.is_file():
            try:
                chain.append(Image.fromFileSystem(str(image_path)))
            except Exception:
                logger.warning("[生活] 构造图片失败: %s", image_path, exc_info=True)
        try:
            if event is not None:
                await event.send(MessageChain(chain=chain))
            else:
                umo = self._owner_umo()
                if umo:
                    await self.context.send_message(umo, MessageChain(chain=chain))
        except Exception:
            logger.warning("[生活] 发送消息失败", exc_info=True)

    async def _notify_owner(self, text: str, image_path: Path | None = None) -> None:
        await self._reply(None, text, image_path)

    # ---------- 平台 / 网络 ----------

    def _get_bot(self):
        try:
            for inst in self.context.platform_manager.platform_insts:
                bot = getattr(inst, "bot", None)
                if bot is not None and str(inst.meta().id) == "qq_main":
                    return bot
            for inst in self.context.platform_manager.platform_insts:
                bot = getattr(inst, "bot", None)
                if bot is not None:
                    return bot
        except Exception:
            pass
        return None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=30)
            )
        return self._session

    async def _llm(
        self,
        prompt: str,
        *,
        system_prompt: str | None = None,
        image_urls: list[str] | None = None,
        umo: str | None = None,
        max_chars: int = 200,
    ) -> str:
        if not self._conf.get("llm", {}).get("enabled", True):
            return ""
        provider = None
        try:
            getter = getattr(self.context, "get_using_provider_async", None)
            if getter is not None:
                provider = await getter(umo)
            else:
                provider = self.context.get_using_provider(umo=umo)
        except Exception:
            provider = None
        if provider is None:
            return ""
        system = system_prompt or (
            "你是「大肥鱼」，蓝白双马尾的傲娇大小姐，口吻口语化、短句、带一点嘴硬。"
            "不要自称AI，不要解释设定，不要输出JSON以外的多余内容。"
        )
        timeout = _as_float(self._conf.get("llm", {}).get("timeout"), 60)
        try:
            resp = await asyncio.wait_for(
                provider.text_chat(
                    prompt=prompt,
                    system_prompt=system,
                    image_urls=image_urls,
                    request_max_retries=1,
                ),
                timeout=timeout,
            )
            text = str(getattr(resp, "completion_text", "") or "").strip()
            return text[:max_chars]
        except Exception as exc:
            logger.debug("[生活] LLM 调用失败: %r", exc)
            return ""

    # ---------- 即兴触发（无任何定时任务） ----------

    def _detect_signal(self, text: str) -> str | None:
        if SONG_RE.search(text):
            return "song"
        if QUARREL_RE.search(text):
            return "quarrel"
        if FUN_RE.search(text):
            return "fun"
        if MOOD_UP_RE.search(text):
            return "mood_up"
        if MOOD_DOWN_RE.search(text):
            return "mood_down"
        return None

    def _bump_mood(self, signal: str) -> None:
        now = time.time()
        mood = _as_int(self._state.get("mood"), 0)
        mood_ts = _as_float(self._state.get("mood_ts"), 0)
        if mood_ts and now - mood_ts > 3 * 3600:
            mood = int(mood / 2)
        delta = {
            "fun": 2,
            "song": 2,
            "quarrel": 1,
            "mood_up": 2,
            "mood_down": -2,
        }.get(signal, 0)
        self._state["mood"] = max(-6, min(6, mood + delta))
        self._state["mood_ts"] = now
        self._save_state()

    def _ready_in(self, last_ts: float, hours: int) -> bool:
        if not last_ts:
            return True
        return time.time() - last_ts >= max(1, hours) * 3600

    def _improv_candidates(self, signal: str) -> list[str]:
        actions: list[str] = []
        daily = self._daily()
        now = time.time()

        qzone_cfg = self._conf.get("qzone", {})
        if qzone_cfg.get("enabled", True) and _as_int(
            daily.get("qzone"), 0
        ) < _as_int(qzone_cfg.get("daily_limit"), 2):
            if self._ready_in(
                _as_float(self._state.get("qzone_last_ts"), 0),
                _as_int(qzone_cfg.get("cooldown_hours"), 4),
            ):
                if signal in {"fun", "song", "mood_up", "mood_down"}:
                    actions += ["qzone", "qzone"]
                elif signal == "quarrel":
                    actions.append("qzone")

        sig_cfg = self._conf.get("signature", {})
        if sig_cfg.get("enabled", True) and _as_int(
            daily.get("signature"), 0
        ) < _as_int(sig_cfg.get("daily_limit"), 2):
            if self._ready_in(
                _as_float(self._state.get("signature_last_ts"), 0),
                _as_int(sig_cfg.get("cooldown_hours"), 6),
            ):
                if signal in {"quarrel", "mood_up", "mood_down"}:
                    actions += ["signature", "signature"]
                else:
                    actions.append("signature")

        avatar_cfg = self._conf.get("avatar", {})
        mood_threshold = _as_int(self._cfg("improv", "mood_threshold", 2), 2)
        if (
            avatar_cfg.get("enabled", True)
            and avatar_cfg.get("auto_enabled", True)
            and abs(_as_int(self._state.get("mood"), 0)) >= mood_threshold
            and signal in {"fun", "mood_up", "mood_down"}
            and self._ready_in(
                _as_float(self._state.get("avatar_last_ts"), 0),
                _as_int(avatar_cfg.get("cooldown_hours"), 72),
            )
        ):
            actions.append("avatar")

        dy_cfg = self._conf.get("douyin", {})
        if (
            dy_cfg.get("enabled", True)
            and _as_int(daily.get("douyin"), 0)
            < max(1, _as_int(dy_cfg.get("daily_limit"), 1))
            and signal in {"fun", "mood_up", "mood_down"}
        ):
            actions.append("douyin")

        festival_cfg = self._conf.get("festival", {})
        if (
            festival_cfg.get("enabled", True)
            and self._festival_today()
            and _as_int(daily.get("festival"), 0) < 1
        ):
            actions += ["festival", "festival"]

        _ = now
        return actions

    @filter.event_message_type(filter.EventMessageType.ALL, priority=120)
    async def on_chat_improv(self, event: AstrMessageEvent):
        if not self._conf.get("enabled", True):
            return
        if not bool(self._cfg("improv", "enabled", True)):
            return
        text = str(event.message_str or "").strip()
        if not text or text.startswith(("/", "／")):
            return
        if not (self._owner_ok(event) or event.is_private_chat()):
            return
        signal = self._detect_signal(text[:200])
        if signal is None:
            return
        self._bump_mood(signal)
        self._reload_config()
        improv = self._conf.get("improv", {})
        now = time.time()
        gap = max(5, _as_int(improv.get("cooldown_minutes"), 25)) * 60
        if now - _as_float(self._state.get("last_improv_ts"), 0) < gap:
            return
        actions = self._improv_candidates(signal)
        if not actions:
            return
        if random.random() > _as_float(improv.get("chance"), 0.35):
            return
        action = random.choice(actions)
        self._state["last_improv_ts"] = now
        self._save_state()
        logger.info("[生活] 即兴触发: %s（信号=%s）", action, signal)
        asyncio.create_task(self._run_improv(action, event))

    async def _run_improv(self, action: str, event: AstrMessageEvent) -> None:
        key = f"improv:{action}"
        if key in self._running:
            return
        self._running.add(key)
        try:
            if action == "qzone":
                await self._publish_qzone(manual=False, event=event)
            elif action == "signature":
                await self._change_signature(manual=False, event=event)
            elif action == "avatar":
                await self._change_avatar(manual=False, event=event)
            elif action == "douyin":
                await self._share_douyin(event=event)
            elif action == "festival":
                await self._send_festival(event=event)
        except Exception:
            logger.exception("[生活] 即兴任务失败: %s", action)
        finally:
            self._running.discard(key)

    # ---------- 头像 ----------

    async def _change_avatar(
        self, *, manual: bool, event: AstrMessageEvent | None
    ) -> bool:
        cfg = self._conf.get("avatar", {})
        if not cfg.get("enabled", True):
            await self._reply(event, "本小姐今天不想换头像。")
            return False
        last = _as_float(self._state.get("avatar_last_ts"), 0)
        cooldown = max(72, _as_int(cfg.get("cooldown_hours"), 72)) * 3600
        if last and time.time() - last < cooldown:
            bypass = bool(cfg.get("manual_bypass_cooldown", True)) and manual
            if not bypass:
                if manual:
                    await self._reply(event, "才换过没多久，别折腾本小姐的头像。")
                return False

        try:
            keywords = await self._gen_keywords()
            candidates = await self._collect_candidates(keywords)
            if not candidates:
                await self._reply(event, "网上没找到能看的图，本小姐先不换。")
                return False
            selected = await self._select_avatar(candidates)
            if selected is None:
                await self._reply(event, "这些图都配不上本小姐。")
                return False
            avatar_path = await self._crop_avatar(selected["path"])
            await self._set_qq_avatar(avatar_path)
            hash_hex = selected["md5"]
            archive = self._history_dir / f"{hash_hex}.jpg"
            try:
                archive.write_bytes(avatar_path.read_bytes())
            except OSError:
                pass
            self._state["avatar_last_ts"] = time.time()
            self._state["avatar_hash"] = hash_hex
            self._save_state()
            logger.info(
                "[生活] 头像已更换 hash=%s src=%s", hash_hex[:10], selected["url"][:80]
            )
            if bool(cfg.get("notify", True)):
                await self._reply(
                    event,
                    "哼，本小姐自己上网挑的，勉强配得上这张脸。",
                    avatar_path,
                )
            return True
        except Exception:
            logger.exception("[生活] 换头像失败")
            await self._reply(event, "头像没换成，QQ 那边又闹脾气了。")
            return False

    async def _gen_keywords(self) -> list[str]:
        now = self._now()
        season = (
            "春天"
            if now.month in (3, 4, 5)
            else "夏天"
            if now.month in (6, 7, 8)
            else "秋天"
            if now.month in (9, 10, 11)
            else "冬天"
        )
        festival = self._festival_today()
        hint = f"当前{season}"
        if festival:
            hint += f"，临近{festival}"
        text = await self._llm(
            f"{hint}。给大肥鱼想 2 个中文图片搜索关键词，用于搜“动漫/萌系/蓝发少女/"
            "鲸鱼娘”风格的头像。只输出 JSON 数组，例如 [\"蓝发少女 动漫 头像\",\"鲸鱼娘 插画\"]。",
            max_chars=200,
        )
        keywords: list[str] = []
        try:
            match = re.search(r"\[[\s\S]*\]", text)
            data = json.loads(match.group(0)) if match else []
            if isinstance(data, list):
                keywords = [str(item).strip() for item in data if str(item).strip()]
        except Exception:
            keywords = []
        keywords = [item for item in keywords if 2 <= len(item) <= 40][:2]
        if not keywords:
            keywords = list(self._cfg("avatar", "fallback_keywords", []) or [])
            if festival:
                keywords.insert(0, f"{festival} 动漫 头像")
        return keywords[:2] or ["蓝发少女 动漫 头像"]

    async def _collect_candidates(self, keywords: list[str]) -> list[dict]:
        cfg = self._conf.get("avatar", {})
        limit = max(3, _as_int(cfg.get("candidates"), 8))
        urls: list[str] = []
        for keyword in keywords:
            urls.extend(await self._baidu_images(keyword))
        if len(urls) < 3 and str(cfg.get("fallback_engine") or "") == "bing":
            for keyword in keywords:
                urls.extend(await self._bing_images(keyword))
        seen: set[str] = set()
        candidates: list[dict] = []
        history = {path.stem for path in self._history_dir.glob("*.jpg")}
        for url in urls:
            if url in seen:
                continue
            seen.add(url)
            data = await self._download_image(url)
            if not data:
                continue
            md5_hex = hashlib.md5(data).hexdigest()
            if md5_hex in history or any(c["md5"] == md5_hex for c in candidates):
                continue
            try:
                with PILImage.open(io.BytesIO(data)) as img:
                    img.load()
                    width, height = img.size
                    img_format = (img.format or "").upper()
            except Exception:
                continue
            if width < _as_int(cfg.get("min_side"), 300) or height < _as_int(
                cfg.get("min_side"), 300
            ):
                continue
            ratio = width / max(1, height)
            if not (
                _as_float(cfg.get("min_ratio"), 0.55)
                <= ratio
                <= _as_float(cfg.get("max_ratio"), 1.8)
            ):
                continue
            if img_format not in {"JPEG", "PNG", "WEBP"}:
                continue
            suffix = ".png" if img_format == "PNG" else ".jpg"
            path = self._tmp_dir / f"{md5_hex[:16]}{suffix}"
            try:
                path.write_bytes(data)
            except OSError:
                continue
            candidates.append(
                {
                    "path": path,
                    "url": url,
                    "md5": md5_hex,
                    "width": width,
                    "height": height,
                    "score": (1 - abs(width - height) / max(width, height))
                    + min(width, height) / 4000,
                }
            )
            if len(candidates) >= limit:
                break
        candidates.sort(key=lambda item: item["score"], reverse=True)
        return candidates

    async def _baidu_images(self, keyword: str) -> list[str]:
        url = "https://image.baidu.com/search/acjson"
        params = {
            "tn": "resultjson_com",
            "ipn": "rj",
            "word": keyword,
            "pn": 0,
            "rn": 30,
        }
        headers = {"User-Agent": UA, "Referer": "https://image.baidu.com/"}
        try:
            session = await self._get_session()
            async with session.get(
                url, params=params, headers=headers, timeout=15
            ) as resp:
                if resp.status != 200:
                    return []
                payload = await resp.json(content_type=None)
        except Exception as exc:
            logger.debug("[生活] 百度搜图失败 %s: %r", keyword, exc)
            return []
        items = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            return []
        urls: list[str] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            candidate = item.get("middleURL") or item.get("thumbURL")
            if isinstance(candidate, str) and candidate.startswith("http"):
                urls.append(candidate)
        return urls

    async def _bing_images(self, keyword: str) -> list[str]:
        url = "https://www.bing.com/images/search"
        params = {"q": keyword, "form": "HDRSC2", "first": 1}
        headers = {"User-Agent": UA}
        try:
            session = await self._get_session()
            async with session.get(
                url, params=params, headers=headers, timeout=15
            ) as resp:
                if resp.status != 200:
                    return []
                text = await resp.text()
        except Exception as exc:
            logger.debug("[生活] Bing 搜图失败 %s: %r", keyword, exc)
            return []
        return [
            match.replace("&amp;", "&")
            for match in re.findall(r'murl&quot;:&quot;(.*?)&quot;', text)
        ]

    async def _download_image(self, url: str) -> bytes | None:
        try:
            session = await self._get_session()
            async with session.get(
                url,
                headers={"User-Agent": UA, "Referer": "https://image.baidu.com/"},
                timeout=15,
            ) as resp:
                if resp.status != 200:
                    return None
                content_type = (resp.headers.get("Content-Type") or "").lower()
                if content_type and not content_type.startswith("image"):
                    return None
                data = await resp.read()
                if not (5_000 <= len(data) <= 12 * 1024 * 1024):
                    return None
                return data
        except Exception:
            return None

    async def _select_avatar(self, candidates: list[dict]) -> dict | None:
        if not candidates:
            return None
        cfg = self._conf.get("avatar", {})
        if not bool(cfg.get("vision_select", True)):
            return candidates[0]
        top = candidates[:3]
        scores: list[tuple[int, dict]] = []
        for candidate in top:
            try:
                data = candidate["path"].read_bytes()
            except OSError:
                continue
            b64 = base64.b64encode(data).decode("ascii")
            text = await self._llm(
                "给这张头像候选打分：是否符合“蓝发/萌系/二次元少女、干净、适合做头像”，"
                "只输出 0-10 的整数，不要解释。",
                image_urls=[f"data:image/jpeg;base64,{b64}"],
                max_chars=20,
            )
            match = re.search(r"\b(10|\d)\b", text)
            if match:
                scores.append((int(match.group(1)), candidate))
        if scores:
            scores.sort(key=lambda item: item[0], reverse=True)
            logger.info(
                "[生活] Vision 选图分数: %s",
                [(score, item["md5"][:8]) for score, item in scores],
            )
            return scores[0][1]
        return candidates[0]

    async def _crop_avatar(self, source: Path) -> Path:
        size = max(256, _as_int(self._cfg("avatar", "target_size", 640), 640))
        with PILImage.open(source) as img:
            img = img.convert("RGBA")
            background = PILImage.new("RGB", img.size, (255, 255, 255))
            background.paste(img, mask=img.split()[-1])
            square = ImageOps.fit(
                background,
                (size, size),
                method=PILImage.Resampling.LANCZOS,
                centering=(0.5, 0.5),
            )
        out = self._avatars_dir / "current.jpg"
        square.save(out, "JPEG", quality=92, optimize=True)
        return out

    async def _set_qq_avatar(self, path: Path) -> None:
        bot = self._get_bot()
        if bot is None:
            raise RuntimeError("拿不到 aiocqhttp 客户端")
        errors: list[str] = []
        b64 = base64.b64encode(path.read_bytes()).decode("ascii")
        for payload in ({"file": str(path)}, {"file": f"base64://{b64}"}):
            try:
                await bot.call_action("set_qq_avatar", **payload)
                logger.info("[生活] set_qq_avatar 成功，参数=%s", list(payload)[0])
                return
            except Exception as exc:
                errors.append(f"{list(payload)[0]}: {exc!r}")
        raise RuntimeError("set_qq_avatar 全部失败: " + " | ".join(errors))

    # ---------- 签名 ----------

    async def _change_signature(
        self, *, manual: bool, event: AstrMessageEvent | None
    ) -> bool:
        cfg = self._conf.get("signature", {})
        if not cfg.get("enabled", True):
            if manual:
                await self._reply(event, "本小姐不想改签名。")
            return False
        daily = self._daily()
        if _as_int(daily.get("signature"), 0) >= _as_int(
            cfg.get("daily_limit"), 2
        ):
            if manual:
                await self._reply(event, "今天签名改得够多了，QQ 会嫌本小姐烦。")
            return False
        last = _as_float(self._state.get("signature_last_ts"), 0)
        cooldown = max(6, _as_int(cfg.get("cooldown_hours"), 6)) * 3600
        if last and time.time() - last < cooldown:
            bypass = bool(cfg.get("manual_bypass_cooldown", True)) and manual
            if not bypass:
                if manual:
                    await self._reply(event, "刚换过签名，等会儿再说。")
                return False
        text = await self._llm(
            "写一句 15-30 字的 QQ 个性签名，大肥鱼口吻，傲娇、口语化、有一点小情绪。"
            "只输出签名本身，不要引号。",
            max_chars=60,
        )
        if not text:
            text = random.choice(
                ["今天也在勉强营业", "本小姐的心情，自己猜", "别吵，在发呆"]
            )
        text = re.sub(r"^[\"'“”‘’]+|[\"'“”‘’]+$", "", text).strip()
        text = text[:30]
        try:
            bot = self._get_bot()
            if bot is None:
                raise RuntimeError("no bot")
            await bot.call_action("set_self_longnick", longNick=text)
            daily["signature"] = _as_int(daily.get("signature"), 0) + 1
            self._state["signature_last_ts"] = time.time()
            self._save_state()
            logger.info("[生活] 签名已更新: %s", text)
            if bool(cfg.get("notify", True)):
                await self._reply(event, f"签名换了：{text}")
            return True
        except Exception:
            logger.exception("[生活] 改签名失败")
            await self._reply(event, "签名没改成，QQ 那边不听话。")
            return False

    # ---------- QQ 空间 ----------

    async def _publish_qzone(
        self, *, manual: bool, event: AstrMessageEvent | None
    ) -> bool:
        cfg = self._conf.get("qzone", {})
        if not cfg.get("enabled", True):
            if manual:
                await self._reply(event, "本小姐今天不想发空间。")
            return False
        daily = self._daily()
        if _as_int(daily.get("qzone"), 0) >= _as_int(cfg.get("daily_limit"), 2):
            if manual:
                await self._reply(event, "今天空间发得够多了，再发就刷屏了。")
            return False
        last = _as_float(self._state.get("qzone_last_ts"), 0)
        cooldown = max(4, _as_int(cfg.get("cooldown_hours"), 4)) * 3600
        if last and time.time() - last < cooldown:
            bypass = bool(cfg.get("manual_bypass_cooldown", True)) and manual
            if not bypass:
                if manual:
                    await self._reply(event, "刚发过空间，缓一缓再发。")
                return False
        text = await self._gen_qzone_text(_as_int(cfg.get("max_chars"), 80))
        if not text:
            if manual:
                await self._reply(event, "今天没什么想说的。")
            return False
        try:
            tid = await self._qzone_publish(text)
            daily["qzone"] = _as_int(daily.get("qzone"), 0) + 1
            self._state["qzone_last_ts"] = time.time()
            self._save_state()
            logger.info("[生活] 空间已发布 tid=%s text=%s", tid, text)
            if bool(cfg.get("notify", True)):
                await self._reply(event, f"空间发好了：{text}")
            return True
        except Exception:
            logger.exception("[生活] 发空间失败")
            if manual:
                await self._reply(event, "空间没发出去，QQ 又抽风了。")
            return False

    async def _gen_qzone_text(self, max_chars: int = 80) -> str:
        snippets = await self._recent_chat_snippets()
        prompt = (
            "写一条 30-80 字的 QQ 空间说说，大肥鱼口吻，口语化、傲娇、有生活感。"
            "不要提 AI、不要提提示词、不要写真实姓名/QQ号。"
        )
        if snippets:
            prompt += f"\n最近的聊天片段（只作素材，不要照抄）：\n{snippets}"
        text = await self._llm(prompt, max_chars=max_chars + 20)
        text = re.sub(r"\s+", " ", text).strip().strip("「」")
        if len(text) < 15:
            text = random.choice(
                [
                    "今天也在勉强营业，谁让本小姐这么好看。",
                    "窗外风有点大，适合发呆，也适合想人。",
                    "被夸了，但本小姐才不会承认开心。",
                ]
            )
        return text[:max_chars]

    async def _recent_chat_snippets(self) -> str:
        umo = self._owner_umo()
        if not umo:
            return ""
        try:
            cid = await self.context.conversation_manager.get_curr_conversation_id(
                umo
            )
            if not cid:
                return ""
            conv = await self.context.conversation_manager.get_conversation(umo, cid)
            content = getattr(conv, "content", None) if conv else None
            if not isinstance(content, list):
                return ""
            lines: list[str] = []
            for item in content[-8:]:
                if not isinstance(item, dict):
                    continue
                role = str(item.get("role") or "")
                value = item.get("content")
                if isinstance(value, list):
                    value = " ".join(
                        str(part.get("text") or "")
                        for part in value
                        if isinstance(part, dict) and part.get("type") == "text"
                    )
                text = _safe_text(value, 80)
                if text and role in {"user", "assistant"}:
                    lines.append(f"{role}: {text}")
            return "\n".join(lines)
        except Exception:
            return ""

    async def _qzone_publish(self, text: str) -> str:
        bot = self._get_bot()
        if bot is None:
            raise RuntimeError("no bot")
        cookies_payload = await bot.call_action(
            "get_cookies", domain="user.qzone.qq.com"
        )
        cookies_str = ""
        if isinstance(cookies_payload, dict):
            cookies_str = str(cookies_payload.get("cookies") or "").strip()
        if not cookies_str:
            raise RuntimeError("get_cookies 未返回 Cookie")
        cookie = {k: v.value for k, v in SimpleCookie(cookies_str).items()}
        uin_text = cookie.get("uin", "0")
        uin_raw = uin_text[1:] if uin_text[:1].lower() == "o" else uin_text
        uin = int(uin_raw) if uin_raw.isdigit() else 0
        skey = cookie.get("skey", "")
        p_skey = cookie.get("p_skey", "") or skey
        if not uin or not skey:
            raise RuntimeError("Cookie 缺少 uin/skey")
        gtk_hash = 5381
        for char in p_skey:
            gtk_hash += (gtk_hash << 5) + ord(char)
        gtk = str(gtk_hash & 0x7FFFFFFF)
        data = {
            "syn_tweet_verson": "1",
            "paramstr": "1",
            "who": "1",
            "con": text,
            "feedversion": "1",
            "ver": "1",
            "ugc_right": "1",
            "to_sign": "0",
            "hostuin": uin,
            "code_version": "1",
            "format": "json",
            "qzreferrer": f"https://user.qzone.qq.com/{uin}",
        }
        headers = {
            "User-Agent": UA,
            "referer": f"https://user.qzone.qq.com/{uin}",
            "origin": "https://user.qzone.qq.com",
        }
        session = await self._get_session()
        try:
            async with session.post(
                QZONE_EMOTION_URL,
                params={"g_tk": gtk, "uin": uin},
                data=data,
                cookies={
                    "uin": f"o{uin}",
                    "skey": skey,
                    "p_skey": p_skey,
                },
                headers=headers,
                timeout=20,
            ) as resp:
                body = await resp.text()
                if resp.status != 200:
                    raise RuntimeError(f"HTTP {resp.status}: {body[:160]}")
                payload = json.loads(body)
                if isinstance(payload, dict) and payload.get("code") in (0, None):
                    return str(payload.get("tid") or payload.get("data") or "")
                raise RuntimeError(f"Qzone code={payload.get('code')}")
        except Exception as exc:
            logger.warning("[生活] 网页空间发布失败，尝试 NapCat 扩展: %r", exc)
        try:
            result = await bot.call_action("send_qzone_msg", content=text)
            if isinstance(result, dict):
                return str(result.get("tid") or result.get("data") or "")
        except Exception as exc:
            raise RuntimeError(f"空间发布失败: {exc}") from exc
        return ""

    # ---------- 节日 ----------

    def _festival_today(self) -> str:
        cfg = self._conf.get("festival", {})
        now = self._now()
        today_md = now.strftime("%m-%d")
        today_ymd = now.strftime("%Y-%m-%d")
        for item in cfg.get("festivals") or []:
            if not isinstance(item, dict):
                continue
            value = str(item.get("date") or "").strip()
            if value in {today_md, today_ymd}:
                return str(item.get("name") or "节日")
        for key, label in (
            ("owner_birthday", "生日"),
            ("anniversary", "纪念日"),
        ):
            value = str(cfg.get(key) or "").strip()
            if value and value == today_md:
                return label
        return ""

    async def _send_festival(self, event: AstrMessageEvent | None) -> bool:
        name = self._festival_today()
        if not name:
            if event is not None:
                await self._reply(event, "今天不是什么特别的日子。")
            return False
        daily = self._daily()
        if _as_int(daily.get("festival"), 0) >= 1:
            return False
        cfg = self._conf.get("festival", {})
        text = await self._llm(
            f"今天是{name}。写一条 30-80 字的 QQ 空间祝福，大肥鱼口吻，傲娇但真诚，"
            "不要提 AI、不要写真实姓名。",
            max_chars=100,
        )
        if not text:
            text = f"{name}快乐。本小姐勉强祝你一下，别得意。"
        try:
            await self._qzone_publish(text)
            self._state["qzone_last_ts"] = time.time()
        except Exception:
            logger.exception("[生活] 节日空间失败")
        daily["festival"] = _as_int(daily.get("festival"), 0) + 1
        self._save_state()
        if bool(cfg.get("notify", True)):
            await self._reply(event, f"{name}快乐。{text}")
        return True

    # ---------- 热榜 / 摸鱼 ----------

    async def _fetch_hot_topics(self) -> list[str]:
        url = "https://api.bilibili.com/x/web-interface/search/square"
        try:
            session = await self._get_session()
            async with session.get(
                url,
                params={"limit": 20},
                headers={"User-Agent": UA},
                timeout=15,
            ) as resp:
                if resp.status != 200:
                    return []
                payload = await resp.json(content_type=None)
        except Exception as exc:
            logger.debug("[生活] 热榜失败: %r", exc)
            return []
        rows = (
            payload.get("data", {}).get("trending", {}).get("list", [])
            if isinstance(payload, dict)
            else []
        )
        negative = re.compile(
            r"去世|死亡|事故|地震|疫情|战争|自杀|火灾|坠机|暴力|犯罪|患病|失踪|"
            r"遇难|身亡|塌方|爆炸|袭击|诈骗|被捕|判决",
        )
        topics = [
            str(item.get("keyword") or "").strip()
            for item in rows
            if isinstance(item, dict)
            and item.get("keyword")
            and not negative.search(str(item.get("keyword")))
        ]
        random.shuffle(topics)
        return topics[:5]

    async def _share_douyin(self, event: AstrMessageEvent | None) -> bool:
        if not self._conf.get("douyin", {}).get("enabled", True):
            if event is not None:
                await self._reply(event, "今天不想刷手机。")
            return False
        daily = self._daily()
        cfg = self._conf.get("douyin", {})
        if event is None and _as_int(daily.get("douyin"), 0) >= max(
            1, _as_int(cfg.get("daily_limit"), 1)
        ):
            return False
        topics = await self._fetch_hot_topics()
        if not topics:
            topics = [
                str(item)
                for item in (self._conf.get("douyin", {}).get("fallback_topics") or [])
                if str(item)
            ]
        if not topics:
            if event is not None:
                await self._reply(event, "热榜今天没什么好看的。")
            return False
        text = await self._llm(
            "你今天刷 B 站/抖音看到这些热榜："
            + "、".join(topics[:5])
            + "。用大肥鱼口吻挑一个最有意思的，写 30-60 字吐槽/分享，"
            "不要提 AI，不要负能量。",
            max_chars=100,
        )
        if not text:
            text = f"刚刷到「{topics[0]}」，本小姐勉强觉得有点意思。"
        daily["douyin"] = _as_int(daily.get("douyin"), 0) + 1
        self._state["douyin_last_ts"] = time.time()
        self._save_state()
        await self._reply(event, text)
        return True

    # ---------- 指令 ----------

    @filter.event_message_type(filter.EventMessageType.ALL, priority=95)
    async def on_life_command(self, event: AstrMessageEvent):
        text = str(event.message_str or "").strip()
        text = re.sub(r"^[\s/!！]+", "", text)
        if not text:
            return
        command = None
        if text in {"换个头像", "换头像", "自己上网找个新头像", "自己找个新头像"}:
            command = "avatar"
        elif text in {"发条空间", "发个说说", "发说说", "发条说说"}:
            command = "qzone"
        elif text in {"换个签名", "改个签名", "换签名"}:
            command = "signature"
        elif text in {"刷抖音", "刷个抖音", "摸鱼分享", "刷会儿抖音"}:
            command = "douyin"
        elif text in {"生活系统状态", "生活状态", "life状态"}:
            command = "status"
        elif text in {"节日祝福", "节日快乐"}:
            command = "festival"
        if command is None:
            return
        if not self._owner_ok(event):
            return
        self._remember_owner(event)
        event.stop_event()
        try:
            if command == "avatar":
                await self._change_avatar(manual=True, event=event)
            elif command == "qzone":
                await self._publish_qzone(manual=True, event=event)
            elif command == "signature":
                await self._change_signature(manual=True, event=event)
            elif command == "douyin":
                await self._share_douyin(event=event)
            elif command == "festival":
                await self._send_festival(event=event)
            elif command == "status":
                await self._reply(event, self._status_text())
        except Exception:
            logger.exception("[生活] 手动指令失败: %s", command)
            await self._reply(event, "本小姐刚才走神了，没做成。")

    def _status_text(self) -> str:
        state = self._state
        last_avatar = _as_float(state.get("avatar_last_ts"), 0)
        avatar_age = (
            f"{int((time.time() - last_avatar) / 3600)} 小时前"
            if last_avatar
            else "还没换过"
        )
        daily = self._daily()
        qzone_limit = _as_int(self._cfg("qzone", "daily_limit", 2), 2)
        sig_limit = _as_int(self._cfg("signature", "daily_limit", 2), 2)
        improv = self._conf.get("improv", {})
        return (
            "生活系统（纯即兴模式，无定时）：\n"
            f"头像：{avatar_age}（冷却 >=72h）\n"
            f"今天空间：{daily.get('qzone', 0)}/{qzone_limit}（冷却 >=4h）\n"
            f"今天签名：{daily.get('signature', 0)}/{sig_limit}（冷却 >=6h）\n"
            f"今天抖音：{daily.get('douyin', 0)} 次（0~1）\n"
            f"心情值：{state.get('mood', 0)}\n"
            f"即兴开关：{'开' if improv.get('enabled', True) else '关'}"
            f"（间隔 {_as_int(improv.get('cooldown_minutes'), 25)} 分钟，"
            f"{int(_as_float(improv.get('chance'), 0.35) * 100)}% 概率）\n"
            f"节日：{self._festival_today() or '今天没有'}\n"
            f"主人 UMO：{self._owner_umo() or '未记录'}"
        )
