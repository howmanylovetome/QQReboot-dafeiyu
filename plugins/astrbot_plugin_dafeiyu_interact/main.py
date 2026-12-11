"""大肥鱼·轻量互动插件（astrbot_plugin_dafeiyu_interact）。

三个纯事件驱动能力（无任何定时任务）：
1. notice.notify.poke：被戳时按主人/群友与连戳状态生成傲娇多态反馈，可小概率回戳。
2. 群聊护短：读取 group_context_flow 的群聊上下文，命中吐槽触发词或概率时主动插话。
3. 视觉看图：主人私聊图片，或群聊 @ 大肥鱼 的图片，调用视觉模型吐槽/夸奖。
"""

from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import json
import os
import random
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import At, Image, Plain, Poke
from astrbot.api.star import Context, Star
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

PLUGIN_NAME = "astrbot_plugin_dafeiyu_interact"
PLUGIN_DIR = Path(__file__).resolve().parent
CONFIG_PATH = PLUGIN_DIR / "interact_config.json"
FLOW_PLUGIN = "astrbot_plugin_group_context_flow"
FLOW_DIR = Path(get_astrbot_data_path()) / "plugin_data" / FLOW_PLUGIN / "logs"
STATE_DIR = Path(get_astrbot_data_path()) / "plugin_data" / PLUGIN_NAME
STATE_PATH = STATE_DIR / "state.json"
TZ = ZoneInfo("Asia/Shanghai")

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": True,
    "owner_ids": [],
    "owner_aliases": ["主人"],
    "adopt_private_as_owner": True,
    "debug": False,
    "poke": {
        "enabled": True,
        "cooldown_seconds": 30,
        "streak_window_seconds": 900,
        "owner_replies": [
            "（被戳得双马尾一炸，捂着脑袋往后跳）呜哇——主、主人！你戳哪儿呢！",
            "（耳朵尖一下子红了，别扭地别过脸）……哼，就、就准你戳一下。",
            "（假装生气地鼓起腮帮，尾巴却摇得飞快）再戳就咬你哦——只、只许再一下。",
            "（悄悄往你手边挪了半步，小声）……有事就说啦，别光戳。",
        ],
        "owner_annoyed": [
            "（炸毛，双手叉腰）都说了别戳了！主人你是鱼吗，记性只有七秒？",
            "（气鼓鼓地拍开你的手）再戳、再戳我就把你的鱼干全没收！",
        ],
        "stranger_replies": [
            "（冷着脸拍开你的手）……谁准你碰我了？",
            "（眼神扫过去，往旁边挪了一步）乱戳什么，没礼貌。",
            "（面无表情地掸了掸袖子）手闲就去搬砖，别来烦我。",
            "（头也不抬）戳坏了你赔得起吗？",
        ],
        "stranger_annoyed": [
            "（眯起眼，语气危险）我数到三。一。",
            "（直接把你的手按回去）再戳一下，我就让管理把你禁言。",
        ],
        "back_chance_owner": 0.35,
        "back_chance_stranger": 0.08,
        "back_cooldown_seconds": 120,
        "back_append_text": "（反手戳了回去）",
    },
    "defend": {
        "enabled": True,
        "daily_limit": 2,
        "cooldown_hours": 3,
        "chance": 0.35,
        "window_messages": 10,
        "join_window_seconds": 600,
        "trigger_keywords": [
            "笑死", "就这", "菜", "摆烂", "摸鱼", "笨蛋", "傻", "呆",
            "肥", "胖", "懒", "迟到", "熬夜", "输了", "下饭", "抽象",
            "离谱", "吐槽", "嫌弃", "阴阳", "又睡", "不靠谱", "拉胯",
        ],
        "replies": [
            "（从角落探出头，抱着手臂）喂，当着本小姐的面说我主人坏话，问过我了吗？",
            "（啪地放下鱼干，挡到主人前面）他怎么样，轮不到你们评价。",
            "（慢悠悠飘过来，挑眉）你们聊得挺开心啊，要不要我也点评一下你们？",
            "（哼了一声）我主人笨是他的事，只有我能说。",
        ],
        "llm_enabled": True,
        "llm_timeout_seconds": 20,
    },
    "vision": {
        "enabled": True,
        "provider_id": "siliconflow_vision",
        "timeout_seconds": 60,
        "max_chars": 160,
        "max_image_mb": 10,
        "failure_reply": "（凑近看了半天，皱眉）……这图本小姐看不清，重发一张。",
    },
}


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


def _today() -> str:
    return datetime.now(TZ).strftime("%Y-%m-%d")


def _clean(text: Any, limit: int = 300) -> str:
    value = " ".join(str(text or "").replace("\r", " ").replace("\n", " ").split())
    return value[:limit]


class DafeiyuInteractPlugin(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self.context = context
        self.config = config or {}
        self._conf: dict[str, Any] = copy.deepcopy(DEFAULT_CONFIG)
        self._conf_mtime = 0.0
        self._state: dict[str, Any] = {}
        self._defend_lock = asyncio.Lock()
        self._vision_seen: dict[str, float] = {}
        self._flow_path_cache: dict[str, tuple[str, float]] = {}
        self._load_config(force=True)
        self._load_state()

    # ---------- 配置 / 状态 ----------

    def _load_config(self, force: bool = False) -> None:
        try:
            mtime = CONFIG_PATH.stat().st_mtime
        except OSError:
            mtime = 0.0
        if not force and mtime == self._conf_mtime:
            return
        if not CONFIG_PATH.is_file():
            try:
                CONFIG_PATH.write_text(
                    json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
                mtime = CONFIG_PATH.stat().st_mtime
            except OSError:
                logger.warning(f"[{PLUGIN_NAME}] 无法写入默认配置: {CONFIG_PATH}")
        try:
            raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("config root must be an object")
            self._conf = _deep_merge(DEFAULT_CONFIG, raw)
            self._conf_mtime = mtime
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            logger.error(f"[{PLUGIN_NAME}] 配置读取失败，使用默认值: {exc!r}")

    def _cfg(self, section: str, key: str, default: Any = None) -> Any:
        sec = self._conf.get(section)
        if isinstance(sec, dict) and key in sec:
            return sec[key]
        return default

    def _load_state(self) -> None:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        try:
            data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            self._state = data if isinstance(data, dict) else {}
        except (OSError, ValueError, json.JSONDecodeError):
            self._state = {}
        self._state.setdefault("owner_id", "")
        self._state.setdefault("owner_name", "")
        self._state.setdefault("poke", {})
        self._state.setdefault("defend", {})

    def _save_state(self) -> None:
        try:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            tmp = STATE_PATH.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(self._state, ensure_ascii=False, indent=2, sort_keys=True),
                encoding="utf-8",
            )
            os.replace(tmp, STATE_PATH)
        except OSError as exc:
            logger.warning(f"[{PLUGIN_NAME}] 状态保存失败: {exc!r}")

    # ---------- 身份 ----------

    def _admin_ids(self) -> set[str]:
        try:
            return {
                str(item)
                for item in (self.context.astrbot_config.get("admins_id") or [])
                if str(item)
            }
        except Exception:
            return set()

    def _owner_ids(self) -> set[str]:
        ids = {str(x) for x in (self._conf.get("owner_ids") or []) if str(x)}
        ids.update(self._admin_ids())
        state_owner = str(self._state.get("owner_id") or "")
        if state_owner:
            ids.add(state_owner)
        return ids

    def _is_owner(self, event: AstrMessageEvent) -> bool:
        sender = str(event.get_sender_id() or "")
        if not sender:
            return False
        if sender in self._owner_ids():
            return True
        if event.is_private_chat() and self._conf.get("adopt_private_as_owner", True):
            if not self._state.get("owner_id"):
                self._state["owner_id"] = sender
                self._state["owner_name"] = _clean(event.get_sender_name(), 40)
                self._save_state()
            return sender == str(self._state.get("owner_id") or "")
        return False

    def _owner_names(self, recent: list[dict] | None = None) -> set[str]:
        names = {str(x) for x in (self._conf.get("owner_aliases") or []) if str(x)}
        state_name = str(self._state.get("owner_name") or "")
        if state_name:
            names.add(state_name)
        owner_id = str(self._state.get("owner_id") or "")
        for record in recent or []:
            if owner_id and str(record.get("sender_id") or "") == owner_id:
                name = _clean(record.get("sender_name"), 40)
                if name:
                    names.add(name)
        return {name for name in names if name}

    # ---------- 平台 ----------

    def _get_bot(self, event: AstrMessageEvent):
        try:
            platform_id = str(event.get_platform_id() or "")
            fallback = None
            for inst in self.context.platform_manager.platform_insts:
                bot = getattr(inst, "bot", None)
                if bot is None:
                    continue
                if fallback is None:
                    fallback = bot
                if str(inst.meta().id) == platform_id:
                    return bot
            return fallback
        except Exception:
            return None

    async def _send_text(self, event: AstrMessageEvent, text: str) -> bool:
        text = _clean(text, 400)
        if not text:
            return False
        try:
            await event.send(MessageChain([Plain(text)]))
            return True
        except Exception:
            logger.warning(f"[{PLUGIN_NAME}] 发送消息失败", exc_info=True)
            return False

    # ---------- 1. 戳一戳 ----------

    @filter.event_message_type(filter.EventMessageType.ALL, priority=1)
    async def on_poke(self, event: AstrMessageEvent):
        self._load_config()
        if not self._conf.get("enabled", True):
            return
        raw = getattr(event.message_obj, "raw_message", None)
        if not isinstance(raw, dict) or raw.get("post_type") != "notice":
            return
        notice_type = str(raw.get("notice_type") or "")
        if notice_type not in {"notify", "poke"}:
            return
        if notice_type == "notify" and str(raw.get("sub_type") or "") != "poke":
            return
        cfg = self._conf.get("poke") or {}
        if not cfg.get("enabled", True):
            return

        target = str(raw.get("target_id") or "")
        poke_comp = next(
            (comp for comp in event.get_messages() if isinstance(comp, Poke)), None
        )
        if not target and poke_comp is not None:
            target = str(poke_comp.target_id() or "")
        self_id = str(getattr(event, "get_self_id", lambda: "")() or "")
        if not self_id:
            self_id = str(getattr(event.message_obj, "self_id", "") or raw.get("self_id") or "")
        if target and self_id and target != self_id:
            return

        sender = str(raw.get("user_id") or event.get_sender_id() or "")
        if not sender or sender == self_id:
            return
        is_owner = self._is_owner(event)
        now = time.time()

        poke_state = self._state.setdefault("poke", {})
        users = poke_state.setdefault("users", {})
        user = users.get(sender) if isinstance(users.get(sender), dict) else {}
        last = _as_float(user.get("last_ts"), 0)
        cooldown = max(1, _as_int(cfg.get("cooldown_seconds"), 30))
        if now - last < cooldown:
            self._debug("poke cooldown skip user=%s remain=%.0fs", sender, cooldown - (now - last))
            event.stop_event()
            return

        streak_ts = _as_float(user.get("streak_ts"), 0)
        streak = _as_int(user.get("streak"), 0)
        if now - streak_ts > max(60, _as_int(cfg.get("streak_window_seconds"), 900)):
            streak = 0
        streak += 1
        users[sender] = {"last_ts": now, "streak": streak, "streak_ts": now}

        group = "owner" if is_owner else "stranger"
        if is_owner:
            pool = cfg.get("owner_annoyed") if streak >= 3 else cfg.get("owner_replies")
        else:
            pool = cfg.get("stranger_annoyed") if streak >= 3 else cfg.get("stranger_replies")
        if not isinstance(pool, list) or not pool:
            pool = cfg.get("owner_replies") if is_owner else cfg.get("stranger_replies")
        reply = random.choice([str(x) for x in (pool or []) if str(x)]) if pool else ""

        back_cfg = self._conf.get("poke") or {}
        chance = _as_float(
            back_cfg.get(f"back_chance_{group}"), 0.35 if is_owner else 0.08
        )
        back_last = _as_float(poke_state.get("back_last", {}).get(sender), 0)
        back_cd = max(10, _as_int(back_cfg.get("back_cooldown_seconds"), 120))
        back_done = False
        if random.random() < max(0.0, min(1.0, chance)) and now - back_last >= back_cd:
            back_done = await self._poke_back(event, sender)
            if back_done:
                poke_state.setdefault("back_last", {})[sender] = now
                append = _clean(back_cfg.get("back_append_text"), 40)
                if append and reply:
                    reply = f"{reply}{append}"

        self._prune_poke_state()
        self._save_state()
        if reply:
            await self._send_text(event, reply)
        logger.info(
            f"[{PLUGIN_NAME}] poke from {sender} ({'owner' if is_owner else 'member'}), "
            f"streak={streak}, back={'yes' if back_done else 'no'}"
        )
        event.set_extra("_interact_poke_handled", True)
        event.stop_event()

    async def _poke_back(self, event: AstrMessageEvent, sender: str) -> bool:
        bot = self._get_bot(event)
        if bot is None:
            return False
        try:
            if event.is_private_chat():
                await bot.call_action("friend_poke", user_id=int(sender))
            else:
                group_id = str(event.get_group_id() or "")
                if not group_id:
                    return False
                await bot.call_action(
                    "group_poke", group_id=int(group_id), user_id=int(sender)
                )
            return True
        except Exception as exc:
            logger.debug(f"[{PLUGIN_NAME}] 回戳失败: {exc!r}")
            return False

    def _prune_poke_state(self) -> None:
        users = self._state.get("poke", {}).get("users", {})
        if not isinstance(users, dict) or len(users) < 200:
            return
        cutoff = time.time() - 7 * 86400
        for uid in list(users):
            if _as_float((users.get(uid) or {}).get("last_ts"), 0) < cutoff:
                users.pop(uid, None)

    # ---------- 2. 群聊护短 ----------

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE, priority=50)
    async def on_group_defend(self, event: AstrMessageEvent):
        self._load_config()
        if not self._conf.get("enabled", True):
            return
        cfg = self._conf.get("defend") or {}
        if not cfg.get("enabled", True):
            return
        if str(event.get_message_str() or "").strip() == "":
            return
        self_id = str(event.get_self_id() or "")
        if self_id and str(event.get_sender_id() or "") == self_id:
            return
        if getattr(event, "is_wake", False) or getattr(event, "is_at_or_wake_command", False):
            return
        if self._at_bot(event):
            return
        if not event.get_group_id():
            return
        owner_id = str(self._state.get("owner_id") or "")
        configured = {str(x) for x in (self._conf.get("owner_ids") or []) if str(x)}
        if not owner_id and configured:
            owner_id = sorted(configured)[0]
        if not owner_id:
            owner_id = next(iter(sorted(x for x in self._admin_ids() if x.isdigit())), "")
        if not owner_id:
            return

        current = _clean(event.get_message_str(), 300)
        if not current:
            return
        recent = self._recent_group_records(event, max(2, _as_int(cfg.get("window_messages"), 10)))
        now = time.time()
        recent = [
            r
            for r in recent
            if now - _as_float(r.get("timestamp"), 0)
            <= max(60, _as_int(cfg.get("join_window_seconds"), 600))
        ]
        combined = current + "\n" + "\n".join(_clean(r.get("text"), 200) for r in recent)
        owner_names = self._owner_names(recent)
        owner_relevant = owner_id in combined or any(
            name and name in combined for name in owner_names
        )
        if not owner_relevant:
            return

        keywords = [str(x) for x in (cfg.get("trigger_keywords") or []) if str(x)]
        tease_hit = any(word in current for word in keywords)
        chance = max(0.0, min(1.0, _as_float(cfg.get("chance"), 0.35)))
        if not tease_hit and random.random() >= chance:
            return

        daily_limit = max(1, _as_int(cfg.get("daily_limit"), 2))
        cooldown = max(1.0, _as_float(cfg.get("cooldown_hours"), 3)) * 3600
        async with self._defend_lock:
            today = _today()
            defend = self._state.setdefault("defend", {})
            if str(defend.get("date") or "") != today:
                defend["date"] = today
                defend["count"] = 0
            if _as_int(defend.get("count"), 0) >= daily_limit:
                return
            if now - _as_float(defend.get("last_ts"), 0) < cooldown:
                return
            defend["count"] = _as_int(defend.get("count"), 0) + 1
            defend["last_ts"] = now
            self._save_state()

            reply = ""
            if cfg.get("llm_enabled", True):
                reply = await self._defend_reply(event, current, recent, owner_names)
            if not reply:
                pool = [str(x) for x in (cfg.get("replies") or []) if str(x)]
                reply = random.choice(pool) if pool else ""
            if not reply:
                return
            await self._send_text(event, reply)
            logger.info(
                f"[{PLUGIN_NAME}] 群聊护短触发 group={event.get_group_id()} "
                f"count={defend['count']}/{daily_limit} tease={tease_hit}"
            )

    def _at_bot(self, event: AstrMessageEvent) -> bool:
        self_id = str(getattr(event, "get_self_id", lambda: "")() or "")
        if not self_id:
            return False
        for comp in event.get_messages():
            if isinstance(comp, At) and str(getattr(comp, "qq", "")) == self_id:
                return True
        return False

    def _flow_log_path(self, event: AstrMessageEvent) -> Path | None:
        group_id = str(event.get_group_id() or "")
        platform_id = str(event.get_platform_id() or "")
        if not group_id or not platform_id:
            return None
        flow_id = f"{platform_id}:group:{group_id}"
        cached = self._flow_path_cache.get(flow_id)
        if cached and time.time() - cached[1] < 600 and Path(cached[0]).is_file():
            return Path(cached[0])
        digest = hashlib.sha256(flow_id.encode("utf-8")).hexdigest()[:32]
        path = FLOW_DIR / f"{digest}.jsonl"
        if path.is_file():
            self._flow_path_cache[flow_id] = (str(path), time.time())
            return path
        if not FLOW_DIR.is_dir():
            return None
        for candidate in sorted(FLOW_DIR.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)[:30]:
            last = self._tail_lines(candidate, 1)
            if last and str(last[0].get("group_id") or "") == group_id:
                self._flow_path_cache[flow_id] = (str(candidate), time.time())
                return candidate
        return None

    def _recent_group_records(self, event: AstrMessageEvent, limit: int) -> list[dict]:
        path = self._flow_log_path(event)
        if path is None:
            return []
        records = self._tail_lines(path, max(1, min(limit + 4, 30)))
        return records[-limit:]

    @staticmethod
    def _tail_lines(path: Path, limit: int) -> list[dict]:
        try:
            size = path.stat().st_size
            with path.open("rb") as file:
                file.seek(max(0, size - 64 * 1024))
                data = file.read()
        except OSError:
            return []
        lines = data.splitlines()
        if size > 64 * 1024 and lines:
            lines = lines[1:]
        records: list[dict] = []
        for line in lines[-limit:]:
            try:
                item = json.loads(line.decode("utf-8", errors="ignore"))
            except (ValueError, json.JSONDecodeError):
                continue
            if isinstance(item, dict):
                records.append(item)
        return records

    async def _defend_reply(
        self,
        event: AstrMessageEvent,
        current: str,
        recent: list[dict],
        owner_names: set[str],
    ) -> str:
        provider = None
        try:
            getter = getattr(self.context, "get_using_provider_async", None)
            provider = (
                await getter(event.unified_msg_origin)
                if getter is not None
                else self.context.get_using_provider(umo=event.unified_msg_origin)
            )
        except Exception:
            provider = None
        if provider is None:
            return ""
        owner = next(iter(owner_names), "我主人")
        lines = [
            f"{_clean(r.get('sender_name'), 20)}：{_clean(r.get('text'), 120)}"
            for r in recent[-8:]
        ]
        lines.append(f"{_clean(event.get_sender_name(), 20)}：{current}")
        prompt = (
            f"下面是群聊最近的消息：\n" + "\n".join(lines) + "\n\n"
            f"有人正在调侃/吐槽你主人「{owner}」。请以「大肥鱼」的身份主动插一句护短的话，"
            "先写一个括号里的动作描写，再说 1 句嘴硬但明显护着主人的话。"
            "只输出这句话本身，不要解释，不要加引号，不超过 60 字。"
        )
        system = (
            "你是「大肥鱼」，蓝白双马尾的傲娇大小姐，嘴硬心软。"
            "你绝不承认自己关心主人，但听到别人说主人坏话会立刻站出来。"
        )
        try:
            resp = await asyncio.wait_for(
                provider.text_chat(
                    prompt=prompt,
                    system_prompt=system,
                    request_max_retries=1,
                ),
                timeout=max(5, _as_int(self._cfg("defend", "llm_timeout_seconds", 20), 20)),
            )
            text = _clean(getattr(resp, "completion_text", ""), 120)
            text = re.sub(r"^(大肥鱼|我)[:：]\s*", "", text)
            return text
        except Exception as exc:
            logger.debug(f"[{PLUGIN_NAME}] 护短 LLM 失败: {exc!r}")
            return ""

    # ---------- 3. 视觉看图 ----------

    @filter.event_message_type(filter.EventMessageType.ALL, priority=10)
    async def on_image_message(self, event: AstrMessageEvent):
        self._load_config()
        if not self._conf.get("enabled", True):
            return
        cfg = self._conf.get("vision") or {}
        if not cfg.get("enabled", True):
            return
        raw = getattr(event.message_obj, "raw_message", None)
        if isinstance(raw, dict) and raw.get("post_type") == "notice":
            return
        images = [comp for comp in event.get_messages() if isinstance(comp, Image)]
        if not images:
            return

        if event.is_private_chat():
            if not self._is_owner(event):
                return
        else:
            if not self._at_bot(event):
                return

        message_id = str(getattr(event.message_obj, "message_id", "") or "")
        now = time.time()
        if message_id:
            self._vision_seen = {
                key: ts for key, ts in self._vision_seen.items() if now - ts < 300
            }
            if message_id in self._vision_seen:
                return
            self._vision_seen[message_id] = now

        image = images[0]
        data_uri = await self._image_data_uri(image, cfg)
        if not data_uri:
            return
        provider = await self._vision_provider(event, cfg)
        if provider is None:
            logger.warning(f"[{PLUGIN_NAME}] 没有可用的视觉模型 Provider")
            return
        caption = self._clean_caption(event.get_message_str())
        prompt = (
            "请仔细看这张图，判断它属于：美食、桌面/硬件、游戏战绩、日常随手拍，或其他。"
            f"发送者是「{_clean(event.get_sender_name(), 30)}」，"
            f"附带文字：{caption or '（无）'}。\n"
            "以「大肥鱼」的口吻，先写一个括号里的动作/神态描写，再对图里最具体的细节"
            "进行精准吐槽或嘴硬式夸奖。只输出 1 到 2 句，不超过 80 字，不要解释。"
        )
        system = (
            "你是「大肥鱼」，蓝白双马尾的傲娇大小姐。你懂吃、懂硬件、也打游戏，"
            "吐槽要具体到图里的东西，不能空泛；夸人的时候要别扭一点。"
        )
        text = ""
        try:
            resp = await asyncio.wait_for(
                provider.text_chat(
                    prompt=prompt,
                    system_prompt=system,
                    image_urls=[data_uri],
                    request_max_retries=1,
                ),
                timeout=max(10, _as_int(cfg.get("timeout_seconds"), 60)),
            )
            text = _clean(
                getattr(resp, "completion_text", ""),
                max(20, _as_int(cfg.get("max_chars"), 160)),
            )
        except Exception as exc:
            logger.warning(f"[{PLUGIN_NAME}] 视觉模型调用失败: {exc!r}")
        if not text:
            text = _clean(cfg.get("failure_reply"), 160)
        if text:
            await self._send_text(event, text)
            logger.info(
                f"[{PLUGIN_NAME}] 看图互动 {'私聊' if event.is_private_chat() else '群聊'} "
                f"sender={event.get_sender_id()}"
            )
        event.stop_event()

    def _clean_caption(self, text: str) -> str:
        value = _clean(text, 120)
        value = re.sub(r"\[At:[^\]]+\]", "", value)
        return value.strip()

    async def _image_data_uri(self, image: Image, cfg: dict) -> str:
        limit = max(1, _as_int(cfg.get("max_image_mb"), 10)) * 1024 * 1024
        try:
            path = await asyncio.wait_for(image.convert_to_file_path(), timeout=25)
            data = Path(path).read_bytes()
        except Exception as exc:
            logger.debug(f"[{PLUGIN_NAME}] 图片读取失败: {exc!r}")
            return ""
        if not data or len(data) > limit:
            logger.warning(f"[{PLUGIN_NAME}] 图片为空或超过大小限制: {len(data)} bytes")
            return ""
        if data.startswith(b"\x89PNG"):
            mime = "image/png"
        elif data.startswith(b"\xff\xd8"):
            mime = "image/jpeg"
        elif data.startswith(b"GIF8"):
            mime = "image/gif"
        elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            mime = "image/webp"
        else:
            mime = "image/jpeg"
        return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"

    async def _vision_provider(self, event: AstrMessageEvent, cfg: dict):
        provider = None
        provider_id = str(cfg.get("provider_id") or "").strip()
        if provider_id:
            try:
                provider = self.context.get_provider_by_id(provider_id)
            except Exception:
                provider = None
            if provider is not None and self._supports_image(provider):
                return provider
        try:
            for candidate in self.context.get_all_providers():
                if self._supports_image(candidate):
                    return candidate
        except Exception:
            pass
        try:
            getter = getattr(self.context, "get_using_provider_async", None)
            if getter is not None:
                provider = await getter(event.unified_msg_origin)
            else:
                provider = self.context.get_using_provider(umo=event.unified_msg_origin)
        except Exception:
            provider = None
        return provider

    @staticmethod
    def _supports_image(provider: Any) -> bool:
        if not hasattr(provider, "text_chat"):
            return False
        values = []
        config = getattr(provider, "provider_config", None)
        if isinstance(config, dict):
            values.extend(config.get("modalities") or [])
        values.extend(getattr(provider, "modalities", None) or [])
        return any(str(item).strip().lower() == "image" for item in values)

    # ---------- 生命周期 ----------

    def _debug(self, message: str, *args: Any) -> None:
        if self._conf.get("debug", False):
            logger.debug(f"[{PLUGIN_NAME}] {message}", *args)

    # ===== DAFEIYU-AUTONOMY-PATCH =====
    # ---------- 省 Token 群聊门禁 ----------

    _GATE_DEFAULT = {
        "enabled": True,
        "min_score": 6,
        "cooldown_minutes": 10,
        "daily_max": 5,
        "reply_chance": 0.55,
        "max_chars": 60,
        "min_len": 6,
        "interest_words": [
            "好不好", "怎么办", "为什么", "有没有", "推荐", "求", "怎么",
            "大肥鱼", "唱歌", "吃什么", "好累", "好烦", "无聊", "失眠",
            "难过", "开心", "上班", "上课", "下班", "熬夜",
        ],
    }

    def _gate_cfg(self) -> dict:
        block = self._conf.get("gate")
        merged = dict(self._GATE_DEFAULT)
        if isinstance(block, dict):
            merged.update(block)
        return merged

    def _gate_score(self, text: str) -> int:
        cfg = self._gate_cfg()
        t = (text or "").strip()
        if len(t) < int(cfg.get("min_len") or 6):
            return 0
        if re.fullmatch(r"https?://\S+", t):
            return 0
        score = 2
        hits = sum(1 for w in (cfg.get("interest_words") or []) if w and w in t)
        score += min(6, hits * 2)
        if any(x in t for x in ("?", "？", "吗", "呢")):
            score += 2
        if any(x in t for x in ("主人", "大肥鱼")):
            score += 2
        if len(t) >= 20:
            score += 1
        return score

    def _gate_allow(self, event: AstrMessageEvent) -> bool:
        cfg = self._gate_cfg()
        if not cfg.get("enabled", True):
            return False
        umo = getattr(event, "unified_msg_origin", "") or ""
        day = _today()
        st = self._state.setdefault("gate", {})
        if st.get("date") != day:
            st.clear()
            st["date"] = day
            st["count"] = 0
            st["last"] = {}
        if int(st.get("count", 0)) >= int(cfg.get("daily_max") or 5):
            return False
        last = float((st.get("last") or {}).get(umo, 0) or 0)
        if time.time() - last < float(cfg.get("cooldown_minutes") or 10) * 60:
            return False
        st["last"] = dict(st.get("last") or {})
        st["last"][umo] = time.time()
        st["count"] = int(st.get("count", 0)) + 1
        self._save_state()
        return True

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE, priority=70)
    async def on_group_gate(self, event: AstrMessageEvent):
        try:
            if self._at_bot(event):
                return
            text = event.message_str or ""
            if self._gate_score(text) < int(self._gate_cfg().get("min_score") or 6):
                return
            import random as _random
            if _random.random() > float(self._gate_cfg().get("reply_chance") or 0.55):
                return
            if not self._gate_allow(event):
                return
            reply = await self._gate_reply(text)
            if reply:
                await self._send_text(event, reply)
        except Exception as exc:
            logger.warning(f"[{PLUGIN_NAME}] 群聊门禁失败: {exc!r}")

    async def _gate_reply(self, text: str) -> str:
        cfg = self._gate_cfg()
        prompt = (
            "你是「大肥鱼」，傲娇大小姐，住在 QQ 群里。"
            f"群友刚说：{text[:120]}\n"
            "用 20~40 字接一句，可以损一句但要有温度。不要复述、不要解释、不要表情符号。"
        )
        try:
            provider = self.context.get_using_provider()
            if provider is None:
                return ""
            resp = await asyncio.wait_for(provider.text_chat(prompt=prompt), timeout=20)
            out = str(getattr(resp, "completion_text", "") or "").strip()
            return out[: int(cfg.get("max_chars") or 60)]
        except Exception:
            return ""

    # ---------- 语义表情包 ----------

    _EMOTIONS = ("happy", "speechless", "eat", "eat_melon", "shy")
    _EMO_RULES = {
        "happy": ("开心", "哈哈", "笑", "好耶", "棒", "喜欢"),
        "speechless": ("无语", "沉默", "服了", "离谱", "算了", "。"),
        "eat": ("吃", "饿", "饭", "夜宵", "奶茶"),
        "eat_melon": ("瓜", "八卦", "听说", "吃瓜", "内幕"),
        "shy": ("害羞", "脸红", "别", "讨厌", "哼"),
    }

    def _meme_root(self) -> Path:
        return Path(__file__).resolve().parent / "data" / "memes"

    def _ensure_meme_dirs(self) -> None:
        for emo in self._EMOTIONS:
            (self._meme_root() / emo).mkdir(parents=True, exist_ok=True)

    def _detect_emotion(self, text: str) -> str:
        t = text or ""
        best, score = "speechless", 0
        for emo, kws in self._EMO_RULES.items():
            s = sum(1 for k in kws if k in t)
            if s > score:
                best, score = emo, s
        return best

    def _pick_meme(self, emotion: str) -> Path | None:
        import random as _random
        self._ensure_meme_dirs()
        pool = [
            p for p in (self._meme_root() / emotion).glob("*")
            if p.suffix.lower() in (".jpg", ".jpeg", ".png", ".gif", ".webp")
        ]
        return _random.choice(pool) if pool else None

    def _save_meme(self, data: bytes, emotion: str, suffix: str = ".jpg") -> Path | None:
        import uuid as _uuid
        self._ensure_meme_dirs()
        if emotion not in self._EMOTIONS:
            emotion = "speechless"
        path = self._meme_root() / emotion / f"m_{_uuid.uuid4().hex[:8]}{suffix}"
        try:
            path.write_bytes(data)
            return path
        except Exception:
            return None

    @filter.command("收表情包")
    async def cmd_save_meme(self, event: AstrMessageEvent):
        try:
            args = ((event.message_str or "").split(maxsplit=1) + [""])[1].strip().lower()
            emotion = args if args in self._EMOTIONS else "speechless"
            images = [c for c in (event.message_obj.message or []) if isinstance(c, Image)]
            if not images:
                yield event.plain_result("先发张图再让我收，空手收什么？")
                return
            saved = 0
            for comp in images:
                try:
                    data = await comp.convert_to_base64()
                    import base64 as _b64
                    raw = _b64.b64decode(data.split(",", 1)[-1])
                    if self._save_meme(raw, emotion):
                        saved += 1
                except Exception:
                    continue
            yield event.plain_result(f"收了 {saved} 张，归到 {emotion}。")
        except Exception as exc:
            logger.warning(f"[{PLUGIN_NAME}] 收表情包失败: {exc!r}")

    async def initialize(self):
        self._load_config(force=True)
        self._load_state()
        logger.info(
            f"[{PLUGIN_NAME}] 已加载：戳一戳 / 群聊护短 / 视觉看图（纯事件驱动，无定时任务）"
        )

    async def terminate(self):
        self._save_state()
        logger.info(f"[{PLUGIN_NAME}] 已卸载")
