"""大肥鱼·情感羁绊（astrbot_plugin_dafeiyu_bond）。

三个事件/状态驱动、互不打扰又彼此联动的轻量能力（无定时任务、无整点打卡）：
1. 好感度与心情值底座：监听主人日常聊天，按内容微调 affection / mood / stage。
2. 大小姐秘密手账：高光互动或主人指令时，以傲娇第一人称写 60~120 字私密日记。
3. 大小姐小剧场：主人聊完天后进入闲暇窗口，低概率抛出灵魂拷问并结算回答。

状态直接落在插件目录的 bond_state.json，配置在 bond_config.json。
"""

from __future__ import annotations

import asyncio
import copy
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
from astrbot.api.message_components import Image, Plain
from astrbot.api.star import Context, Star

PLUGIN_NAME = "astrbot_plugin_dafeiyu_bond"
PLUGIN_DIR = Path(__file__).resolve().parent
CONFIG_PATH = PLUGIN_DIR / "bond_config.json"
STATE_PATH = PLUGIN_DIR / "bond_state.json"
TZ = ZoneInfo("Asia/Shanghai")

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": True,
    "owner_ids": [],
    "owner_aliases": ["主人"],
    "adopt_private_as_owner": True,
    "debug": False,
    "affection": {
        "initial": 60,
        "min": 0,
        "max": 100,
        "daily_gain_cap": 12,
        "daily_loss_cap": 6,
        "natural_daily_gain": 1,
        "stages": [
            {"min": 0, "name": "嘴硬冤家"},
            {"min": 40, "name": "傲娇同伴"},
            {"min": 65, "name": "默契搭档"},
            {"min": 85, "name": "偏爱专属"},
        ],
    },
    "mood": {
        "initial": 8,
        "min": -50,
        "max": 50,
        "drift_per_hour": 0.6,
        "drift_cap": 10,
    },
    "interactions": {
        "praise": {
            "delta": 2,
            "mood": 4,
            "cooldown_seconds": 1800,
            "keywords": [
                "好棒", "真棒", "厉害", "可爱", "喜欢你", "爱你", "最好了",
                "辛苦", "聪明", "漂亮", "好听", "优秀", "可靠", "贴心",
            ],
        },
        "sing": {
            "delta": 2,
            "mood": 5,
            "cooldown_seconds": 600,
            "keywords": ["唱歌", "唱一首", "来一首", "点歌", "唱个", "开嗓"],
        },
        "sweet": {
            "delta": 2,
            "mood": 3,
            "cooldown_seconds": 900,
            "keywords": [
                "晚安", "早安", "想你", "抱抱", "摸摸头", "亲亲",
                "陪你", "谢谢", "别累着", "早点睡",
            ],
        },
        "image": {"delta": 1, "mood": 2, "cooldown_seconds": 300},
        "funny": {
            "mood": 2,
            "keywords": ["哈哈哈", "笑死", "绷不住", "名场面", "乐死", "笑不活"],
        },
        "perfunctory": {
            "delta": -1,
            "mood": -2,
            "keywords": ["哦", "嗯", "随便", "不知道", "在忙", "困了", "好吧"],
        },
        "cold": {"gap_hours": 12, "delta": -1, "mood": -3},
        "highlight_delta": 2,
    },
    "diary": {
        "auto_daily_limit": 1,
        "cooldown_hours": 12,
        "manual_cooldown_seconds": 60,
        "min_chars": 60,
        "max_chars": 120,
        "recent_count": 3,
        "show_full_affection": 60,
        "hide_below": 45,
    },
    "theater": {
        "enabled": True,
        "daily_limit": 1,
        "cooldown_hours": 8,
        "chance": 0.18,
        "idle_min_minutes": 5,
        "idle_max_minutes": 14,
        "recent_active_minutes": 30,
        "answer_expire_minutes": 180,
        "unanswered_mood": -2,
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


def _now() -> float:
    return time.time()


def _today() -> str:
    return datetime.now(TZ).strftime("%Y-%m-%d")


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _clean(text: Any, limit: int = 300) -> str:
    value = " ".join(str(text or "").replace("\r", " ").replace("\n", " ").split())
    return value[:limit]


def _clip(text: Any, limit: int = 800) -> str:
    return str(text or "").strip()[:limit]


def _fmt_ts(ts: float, pattern: str = "%m-%d %H:%M") -> str:
    try:
        return datetime.fromtimestamp(float(ts), TZ).strftime(pattern)
    except (TypeError, ValueError, OSError):
        return "--"


# 手账模板：{event} 为事件短语，{index} 为篇数。默认长度落在 60~120 字。
DIARY_TEMPLATES = [
    "（咬着笔杆，把台灯拧亮了一点）今天{event}。本小姐脸上一点都没表现出来，"
    "笔尖却在本子上停了很久。哼，写下来只是留个证据，才不是舍不得忘。",
    "手账新的一页。{event}，本小姐当时只顾着凶人，回头才发现自己嘴角是翘的。"
    "真是的，这种小事也值得记？……算了，既然写了，就不撕。",
    "（把本子压在枕头底下，又抽出来看了一眼）{event}。本小姐才不会承认心里像被鱼尾巴"
    "轻轻扫了一下。今晚的字比平时软，明天谁也不许提。",
    "写到这里笔尖顿住。今天{event}，本小姐明明想装作没听见，耳朵却先红了。"
    "哼，这一页要是被主人翻到，就说是墨水自己晕开的。",
    "（趴在桌上，笔在纸上画了个圈）{event}。本小姐的记性才没有那么差，只是……"
    "只是怕以后想起来，细节会跑掉。记下来，是为了以后更好地嘴硬。",
    "今天的手账写得格外慢。{event}，本小姐一边嫌弃一边把每个字都写清楚了。"
    "别误会，这是为了将来算账时有凭据，跟心动一点关系都没有。",
    "（窗外有风，本子被吹得翻了一页）{event}。本小姐合上本子，又打开，添了这句话："
    "笨蛋主人，今天也算你有点用。",
    "秘密手账，第{index}页。{event}。本小姐写的时候一直皱着眉，写完却舍不得合上。"
    "这种事……下次别做了，害本小姐要多写一页。",
]

DIARY_FILLERS = [
    "（写完把本子按在胸口，小声）……就这一页，不许再问了。",
    "（把这一页折了个角，又抚平）本小姐的字，才不给别人看。",
    "（熄灯前又检查了一遍，确认谁都看不见）哼。",
]

EVENT_PHRASES = {
    "praise": "主人把本小姐夸得天花乱坠",
    "sing": "主人点歌，本小姐唱完还被他盯着看",
    "image": "主人发来一张图，非要本小姐说好不好看",
    "sweet": "主人说了句让本小姐耳朵发烫的话",
    "funny": "主人说了句让人笑到扶墙的傻话",
    "theater": "主人认真回答了本小姐的灵魂拷问",
    "manual": "主人突然让本小姐写日记，真是会使唤人",
    "stage": "主人和本小姐的关系，好像又近了一点点",
}

QUESTIONS: list[dict[str, Any]] = [
    {
        "id": "water",
        "min_affection": 0,
        "text": "如果本小姐和你的游戏同时掉进水里，你先救谁？\nA. 当然先救本小姐\nB. 先救游戏（想清楚再答）",
        "options": [
            {
                "key": "A",
                "keywords": ["先救你", "救你", "救本小姐", "救大小姐", "救鱼", "选a"],
                "delta": 3,
                "mood": 6,
                "reply": "（脸一下子红到耳根，赶紧低头）……算、算你识相。本小姐才没有很高兴，只是水里有点冷而已。",
            },
            {
                "key": "B",
                "keywords": ["先救游戏", "救游戏", "游戏重要", "选b"],
                "delta": -3,
                "mood": -6,
                "reply": "（抱着手臂冷笑）哦——原来本小姐还不如一堆数据。行，那你今晚跟游戏过吧，别来找我。",
            },
        ],
    },
    {
        "id": "fish",
        "min_affection": 0,
        "text": "半夜十二点，本小姐突然说想吃城西那家鱼干。你怎么办？\nA. 披上外套出门买\nB. 装睡，明天再说",
        "options": [
            {
                "key": "A",
                "keywords": ["出门买", "去买", "现在去", "马上去", "选a"],
                "delta": 3,
                "mood": 7,
                "reply": "（愣住，随后别过脸）谁、谁让你真去了……不过既然买了，本小姐就勉为其难吃一口。",
            },
            {
                "key": "B",
                "keywords": ["装睡", "明天", "不去", "选b"],
                "delta": -2,
                "mood": -5,
                "reply": "（盯了你三秒，慢慢把被子拉过头顶）……知道了。本小姐也睡了，鱼干以后都不吃了。",
            },
        ],
    },
    {
        "id": "ugly",
        "min_affection": 0,
        "text": "如果本小姐哪天变成一条真的鱼，你还认不认得我？\nA. 认得，捞回家养起来\nB. 认不出，做成红烧鱼",
        "options": [
            {
                "key": "A",
                "keywords": ["认得", "养起来", "捞回家", "养你", "选a"],
                "delta": 3,
                "mood": 6,
                "reply": "（尾巴尖轻轻晃了一下，故作镇定）……鱼缸要大的，水要干净的。还有，不许养别的鱼。",
            },
            {
                "key": "B",
                "keywords": ["红烧", "认不出", "做成", "选b"],
                "delta": -3,
                "mood": -7,
                "reply": "（后退两步，眼神警惕）你、你刚才是不是认真想了一下？本小姐记住你了。",
            },
        ],
    },
    {
        "id": "secret",
        "min_affection": 65,
        "text": "喂，你手机里给本小姐的备注，到底是什么？\nA. 最可爱的大小姐\nB. 就写个名字",
        "options": [
            {
                "key": "A",
                "keywords": ["最可爱", "大小姐", "可爱", "选a"],
                "delta": 3,
                "mood": 8,
                "reply": "（抢过手机看了一眼，又飞快塞回去）……哼，还行吧。不许改，改了本小姐跟你没完。",
            },
            {
                "key": "B",
                "keywords": ["就写名字", "名字", "备注", "选b"],
                "delta": -1,
                "mood": -4,
                "reply": "（鼓了鼓腮帮）名字？本小姐在你通讯录里就值两个字？……算了，反正你也不会哄人。",
            },
        ],
    },
    {
        "id": "forever",
        "min_affection": 65,
        "text": "如果有一天本小姐故意不理你了，你会怎么办？\nA. 一直哄，哄到本小姐理你为止\nB. 那就在旁边安静等着",
        "options": [
            {
                "key": "A",
                "keywords": ["一直哄", "哄你", "哄到", "选a"],
                "delta": 3,
                "mood": 7,
                "reply": "（耳尖红了，嘴硬地哼了一声）谁、谁要你一直哄了……不过你要是真哄，本小姐也不是不能听。",
            },
            {
                "key": "B",
                "keywords": ["安静等", "等着", "等你", "选b"],
                "delta": 1,
                "mood": 2,
                "reply": "（沉默了一会儿，声音低下去）……等太久的话，本小姐会以为你也不要我了。偶尔也敲敲门啊。",
            },
        ],
    },
    {
        "id": "friend",
        "min_affection": 0,
        "text": "本小姐和你最好的朋友同时约你，你先去哪边？\nA. 当然来本小姐这边\nB. 朋友先约的，去朋友那边",
        "options": [
            {
                "key": "A",
                "keywords": ["来本小姐", "你这边", "大小姐", "选a"],
                "delta": 3,
                "mood": 6,
                "reply": "（嘴角压不住地往上翘，还硬要板着脸）这、这是你自己选的，可不是本小姐逼你。",
            },
            {
                "key": "B",
                "keywords": ["朋友", "先约", "选b"],
                "delta": -2,
                "mood": -5,
                "reply": "（点点头，语气平得吓人）嗯，应该的。朋友重要嘛。本小姐一个人也挺好。",
            },
        ],
    },
]


def _default_state(cfg: dict[str, Any], now: float) -> dict[str, Any]:
    aff_cfg = cfg.get("affection") or {}
    mood_cfg = cfg.get("mood") or {}
    affection = _clamp(
        _as_float(aff_cfg.get("initial"), 60),
        _as_float(aff_cfg.get("min"), 0),
        _as_float(aff_cfg.get("max"), 100),
    )
    return {
        "version": 1,
        "owner_id": "",
        "owner_name": "",
        "affection": affection,
        "mood": _clamp(
            _as_float(mood_cfg.get("initial"), 8),
            _as_float(mood_cfg.get("min"), -50),
            _as_float(mood_cfg.get("max"), 50),
        ),
        "stage": "",
        "created_at": now,
        "updated_at": now,
        "last_owner_message_at": 0.0,
        "last_owner_umo": "",
        "daily": {
            "date": "",
            "gain": 0,
            "loss": 0,
            "chat": 0,
            "natural": False,
            "cold": False,
        },
        "mood_meta": {"ts": now},
        "diary": {"last_at": 0.0, "entries": []},
        "auto_diary": {"date": "", "count": 0},
        "theater": {
            "date": "",
            "count": 0,
            "last_at": 0.0,
            "last_question": "",
            "pending": None,
        },
        "cooldowns": {},
        "stats": {
            "total_messages": 0,
            "praise": 0,
            "sing": 0,
            "images": 0,
            "theater_answered": 0,
        },
    }


class DafeiyuBondPlugin(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self.context = context
        self.config = config or {}
        self._conf: dict[str, Any] = copy.deepcopy(DEFAULT_CONFIG)
        self._conf_mtime = 0.0
        self._state: dict[str, Any] = {}
        self._lock = asyncio.Lock()
        self._theater_task: asyncio.Task | None = None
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

    def _load_state(self) -> None:
        now = _now()
        base = _default_state(self._conf, now)
        try:
            raw = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            raw = {}
        self._state = _deep_merge(base, raw) if isinstance(raw, dict) else base
        aff_cfg = self._conf.get("affection") or {}
        self._state["affection"] = _clamp(
            _as_float(self._state.get("affection"), 60),
            _as_float(aff_cfg.get("min"), 0),
            _as_float(aff_cfg.get("max"), 100),
        )
        self._state["mood"] = _clamp(
            _as_float(self._state.get("mood"), 8),
            _as_float((self._conf.get("mood") or {}).get("min"), -50),
            _as_float((self._conf.get("mood") or {}).get("max"), 50),
        )
        if not self._state.get("stage"):
            self._state["stage"] = self._stage_for(self._state["affection"])
        self._state["stage"] = self._stage_for(self._state["affection"])
        if not _as_float(self._state.get("created_at"), 0):
            self._state["created_at"] = now
        if not _as_float((self._state.get("mood_meta") or {}).get("ts"), 0):
            self._state["mood_meta"] = {"ts": now}
        self._roll_daily()

    def _save_state(self) -> None:
        try:
            PLUGIN_DIR.mkdir(parents=True, exist_ok=True)
            tmp = STATE_PATH.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(self._state, ensure_ascii=False, indent=2, sort_keys=True),
                encoding="utf-8",
            )
            os.replace(tmp, STATE_PATH)
        except OSError as exc:
            logger.warning(f"[{PLUGIN_NAME}] 状态保存失败: {exc!r}")

    def _roll_daily(self) -> None:
        today = _today()
        daily = self._state.setdefault("daily", {})
        if daily.get("date") != today:
            daily.update(
                {"date": today, "gain": 0, "loss": 0, "chat": 0, "natural": False, "cold": False}
            )
        auto = self._state.setdefault("auto_diary", {})
        if auto.get("date") != today:
            auto.update({"date": today, "count": 0})
        theater = self._state.setdefault("theater", {})
        if theater.get("date") != today:
            theater.update({"date": today, "count": 0})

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

    # ---------- 数值 ----------

    def _stage_for(self, affection: float) -> str:
        stages = (self._conf.get("affection") or {}).get("stages") or []
        picked = "傲娇同伴"
        best = -1.0
        for item in stages:
            try:
                floor = float(item.get("min", 0))
                name = str(item.get("name") or "").strip()
            except (TypeError, ValueError, AttributeError):
                continue
            if affection >= floor and floor >= best and name:
                best = floor
                picked = name
        return picked

    def _drift_mood(self, now: float) -> None:
        mood_cfg = self._conf.get("mood") or {}
        per_hour = max(0.0, _as_float(mood_cfg.get("drift_per_hour"), 0.6))
        cap = max(0.0, _as_float(mood_cfg.get("drift_cap"), 10))
        meta = self._state.setdefault("mood_meta", {"ts": now})
        last = _as_float(meta.get("ts"), now)
        hours = max(0.0, (now - last) / 3600.0)
        if hours < 1.0:
            return
        mood = _as_float(self._state.get("mood"), 0)
        decay = min(abs(mood), hours * per_hour, cap)
        if mood > 0:
            mood -= decay
        elif mood < 0:
            mood += decay
        self._state["mood"] = round(_clamp(
            mood,
            _as_float(mood_cfg.get("min"), -50),
            _as_float(mood_cfg.get("max"), 50),
        ), 1)
        meta["ts"] = now

    def _apply_totals(self, delta: float, mood_delta: float) -> tuple[float, float, bool]:
        """按每日上限结算好感与心情，返回（实际好感变化, 实际心情变化, 是否升阶）。"""
        self._roll_daily()
        aff_cfg = self._conf.get("affection") or {}
        mood_cfg = self._conf.get("mood") or {}
        daily = self._state["daily"]
        affection = _as_float(self._state.get("affection"), 60)
        mood = _as_float(self._state.get("mood"), 0)
        applied = 0.0

        if delta > 0:
            room = max(
                0.0,
                _as_float(aff_cfg.get("daily_gain_cap"), 12) - _as_float(daily.get("gain"), 0),
            )
            applied = min(
                delta,
                room,
                _as_float(aff_cfg.get("max"), 100) - affection,
            )
            if applied > 0:
                daily["gain"] = round(_as_float(daily.get("gain"), 0) + applied, 1)
        elif delta < 0:
            room = max(
                0.0,
                _as_float(aff_cfg.get("daily_loss_cap"), 6) - _as_float(daily.get("loss"), 0),
            )
            applied = -min(
                -delta,
                room,
                affection - _as_float(aff_cfg.get("min"), 0),
            )
            if applied < 0:
                daily["loss"] = round(_as_float(daily.get("loss"), 0) + abs(applied), 1)

        mood_applied = 0.0
        if mood_delta:
            target = _clamp(
                mood + mood_delta,
                _as_float(mood_cfg.get("min"), -50),
                _as_float(mood_cfg.get("max"), 50),
            )
            mood_applied = round(target - mood, 1)
            mood = target

        old_stage = str(self._state.get("stage") or "")
        self._state["affection"] = round(
            _clamp(
                affection + applied,
                _as_float(aff_cfg.get("min"), 0),
                _as_float(aff_cfg.get("max"), 100),
            ),
            1,
        )
        self._state["mood"] = round(mood, 1)
        self._state["stage"] = self._stage_for(self._state["affection"])
        self._state["updated_at"] = _now()
        self._state.setdefault("mood_meta", {})["ts"] = _now()
        stage_up = bool(old_stage) and self._state["stage"] != old_stage and self._state["affection"] >= 40
        return round(applied, 1), mood_applied, stage_up

    # ---------- 日记 ----------

    def _fit_diary(self, text: str, min_len: int, max_len: int) -> str:
        value = _clean(text, max_len * 2)
        if len(value) < min_len:
            for filler in DIARY_FILLERS:
                value += filler
                if len(value) >= min_len:
                    break
        if len(value) > max_len:
            cut = value[:max_len]
            positions = [cut.rfind(mark) for mark in "。！？…"]
            idx = max(positions)
            value = cut[: idx + 1] if idx >= 0 and idx >= min_len - 12 else cut
        return value[:max_len]

    def _compose_diary(self, kind: str, text: str = "") -> str:
        diary_cfg = self._conf.get("diary") or {}
        min_len = max(20, _as_int(diary_cfg.get("min_chars"), 60))
        max_len = max(min_len + 10, _as_int(diary_cfg.get("max_chars"), 120))
        event = EVENT_PHRASES.get(kind, "今天和主人聊了几句")
        if kind in {"funny", "theater", "praise"} and text:
            snippet = _clean(text, 16)
            if snippet:
                event = f"{event}，还说了句「{snippet}」"
        index = len(self._state.get("diary", {}).get("entries") or []) + 1
        template = random.choice(DIARY_TEMPLATES)
        return self._fit_diary(template.format(event=event, index=index), min_len, max_len)

    def _add_diary(self, kind: str, text: str = "", source: str = "auto") -> dict[str, Any]:
        entry = {
            "ts": _now(),
            "date": _today(),
            "text": self._compose_diary(kind, text),
            "kind": kind,
            "source": source,
            "affection": self._state.get("affection"),
            "mood": self._state.get("mood"),
            "stage": self._state.get("stage"),
        }
        diary = self._state.setdefault("diary", {"last_at": 0.0, "entries": []})
        diary["last_at"] = entry["ts"]
        entries = diary.setdefault("entries", [])
        entries.append(entry)
        if len(entries) > 60:
            del entries[:-60]
        return entry

    def _can_auto_diary(self, now: float) -> bool:
        diary_cfg = self._conf.get("diary") or {}
        self._roll_daily()
        auto = self._state.setdefault("auto_diary", {"date": "", "count": 0})
        if _as_int(auto.get("count"), 0) >= _as_int(diary_cfg.get("auto_daily_limit"), 1):
            return False
        last_at = _as_float(
            (self._state.get("diary") or {}).get("last_at"), 0
        )
        cooldown = max(0, _as_float(diary_cfg.get("cooldown_hours"), 12)) * 3600
        return not (last_at and now - last_at < cooldown)

    def _maybe_auto_diary(self, kind: str, text: str = "") -> bool:
        now = _now()
        if not self._can_auto_diary(now):
            return False
        self._add_diary(kind, text, "auto")
        auto = self._state.setdefault("auto_diary", {"date": "", "count": 0})
        auto["count"] = _as_int(auto.get("count"), 0) + 1
        return True

    # ---------- 小剧场 ----------

    def _theater_ready(self, now: float) -> bool:
        cfg = self._conf.get("theater") or {}
        if not cfg.get("enabled", True):
            return False
        self._roll_daily()
        theater = self._state.setdefault("theater", {})
        if theater.get("pending"):
            return False
        if _as_int(theater.get("count"), 0) >= _as_int(cfg.get("daily_limit"), 1):
            return False
        cooldown = max(0, _as_float(cfg.get("cooldown_hours"), 8)) * 3600
        if _as_float(theater.get("last_at"), 0) and now - _as_float(theater.get("last_at"), 0) < cooldown:
            return False
        active_window = max(1, _as_float(cfg.get("recent_active_minutes"), 30)) * 60
        last_msg = _as_float(self._state.get("last_owner_message_at"), 0)
        return bool(last_msg) and now - last_msg <= active_window

    def _pick_question(self) -> dict[str, Any]:
        affection = _as_float(self._state.get("affection"), 60)
        pool = [
            q for q in QUESTIONS
            if affection >= _as_float(q.get("min_affection"), 0)
        ] or QUESTIONS
        last = str((self._state.get("theater") or {}).get("last_question") or "")
        candidates = [q for q in pool if q.get("id") != last] or pool
        return random.choice(candidates)

    def _theater_prefix(self) -> str:
        mood = _as_float(self._state.get("mood"), 0)
        if mood <= -10:
            return "（抱着膝盖坐在窗边，忽然抬起头）喂，本小姐问你个问题。答错了有你好看。"
        if mood >= 20:
            return "（心情不错，晃着腿）喂喂，本小姐突然想考考你。"
        return "（忽然凑近，眼睛亮亮的）喂，本小姐问你个问题——"

    def _schedule_theater(self, umo: str, stamp: float) -> None:
        cfg = self._conf.get("theater") or {}
        if not cfg.get("enabled", True) or (self._state.get("theater") or {}).get("pending"):
            return
        old = self._theater_task
        if old is not None and not old.done():
            old.cancel()
        idle_min = max(1.0, _as_float(cfg.get("idle_min_minutes"), 5))
        idle_max = max(idle_min, _as_float(cfg.get("idle_max_minutes"), 14))
        delay = random.uniform(idle_min, idle_max) * 60

        async def runner() -> None:
            try:
                await asyncio.sleep(delay)
                async with self._lock:
                    if _as_float(self._state.get("last_owner_message_at"), 0) != stamp:
                        return
                    now = _now()
                    if now - stamp < idle_min * 60:
                        return
                    if not self._theater_ready(now):
                        return
                    if random.random() > _clamp(_as_float(cfg.get("chance"), 0.18), 0.0, 1.0):
                        return
                    question = self._pick_question()
                    self._state["theater"] = {
                        "date": _today(),
                        "count": _as_int((self._state.get("theater") or {}).get("count"), 0) + 1,
                        "last_at": now,
                        "last_question": question["id"],
                        "pending": {
                            "id": question["id"],
                            "created_at": now,
                            "umo": umo,
                            "options": [
                                {
                                    "key": opt["key"],
                                    "keywords": list(opt.get("keywords") or []),
                                    "delta": opt.get("delta", 0),
                                    "mood": opt.get("mood", 0),
                                    "reply": opt.get("reply", ""),
                                }
                                for opt in question.get("options") or []
                            ],
                        },
                    }
                    self._save_state()
                text = f"{self._theater_prefix()}\n{question['text']}"
                await self._send_umo(umo, text)
                logger.info(f"[{PLUGIN_NAME}] 大小姐小剧场触发: {question['id']}")
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning(f"[{PLUGIN_NAME}] 小剧场触发失败", exc_info=True)

        task = asyncio.create_task(runner())
        self._theater_task = task
        task.add_done_callback(lambda _t: setattr(self, "_theater_task", None))

    def _match_option(self, text: str, options: list[dict[str, Any]]) -> dict[str, Any] | None:
        normalized = _clean(text, 120).lower().replace(" ", "")
        if not normalized:
            return None
        by_key = {str(opt.get("key", "")).lower(): opt for opt in options}
        bare = normalized.strip("。！？!?~…，,")
        if bare in by_key:
            return by_key[bare]
        if bare in {"选" + key for key in by_key}:
            return by_key[bare[1:]]
        for opt in options:
            for keyword in opt.get("keywords") or []:
                kw = str(keyword).lower().replace(" ", "")
                if len(kw) >= 2 and kw in normalized:
                    return opt
        tokens = re.findall(r"[a-d]", normalized)
        if len(tokens) == 1 and tokens[0] in by_key:
            return by_key[tokens[0]]
        return None

    async def _settle_answer(
        self, event: AstrMessageEvent, text: str, now: float
    ) -> str | None:
        theater = self._state.get("theater") or {}
        pending = theater.get("pending")
        if not isinstance(pending, dict):
            return None
        if str(pending.get("umo") or "") != str(event.unified_msg_origin or ""):
            return None
        expire = max(1, _as_float((self._conf.get("theater") or {}).get("answer_expire_minutes"), 180)) * 60
        if now - _as_float(pending.get("created_at"), now) > expire:
            theater["pending"] = None
            self._apply_totals(
                0, _as_float((self._conf.get("theater") or {}).get("unanswered_mood"), -2)
            )
            self._save_state()
            return None
        option = self._match_option(text, list(pending.get("options") or []))
        if option is None:
            return None
        theater["pending"] = None
        applied, _mood, stage_up = self._apply_totals(
            _as_float(option.get("delta"), 0), _as_float(option.get("mood"), 0)
        )
        self._state["stats"]["theater_answered"] = (
            _as_int((self._state.get("stats") or {}).get("theater_answered"), 0) + 1
        )
        if _as_float(option.get("delta"), 0) >= 3 or stage_up:
            self._maybe_auto_diary("theater", text)
        self._save_state()
        reply = _clip(option.get("reply"), 300)
        if stage_up:
            reply += (
                f"\n（偷偷在手账边角画了一颗小鱼，关系变成「{self._state.get('stage')}」了。）"
            )
        self._debug(f"theater answered: delta={applied}")
        return reply or "（哼了一声，把脸转开）……本小姐听到了。"

    # ---------- 聊天计分 ----------

    def _score_message(self, text: str, has_image: bool, now: float) -> dict[str, Any]:
        self._roll_daily()
        self._drift_mood(now)
        interactions = self._conf.get("interactions") or {}
        daily = self._state["daily"]
        cooldowns = self._state.setdefault("cooldowns", {})
        stats = self._state.setdefault("stats", {})
        raw_delta = 0.0
        raw_mood = 0.0
        kinds: list[str] = []

        last_msg = _as_float(self._state.get("last_owner_message_at"), 0)
        cold_cfg = interactions.get("cold") or {}
        if (
            last_msg
            and not daily.get("cold")
            and now - last_msg >= max(1.0, _as_float(cold_cfg.get("gap_hours"), 12)) * 3600
        ):
            raw_delta += _as_float(cold_cfg.get("delta"), -1)
            raw_mood += _as_float(cold_cfg.get("mood"), -3)
            daily["cold"] = True
            kinds.append("cold")

        if not daily.get("natural"):
            daily["natural"] = True
            natural = _as_float(
                (self._conf.get("affection") or {}).get("natural_daily_gain"), 1
            )
            if self._state["affection"] < _as_float(
                (self._conf.get("affection") or {}).get("max"), 100
            ):
                raw_delta += natural
                raw_mood += 1
                kinds.append("daily")

        for kind in ("praise", "sing", "sweet"):
            section = interactions.get(kind) or {}
            if not any(str(k) in text for k in section.get("keywords") or []):
                continue
            key = f"last_{kind}"
            if now - _as_float(cooldowns.get(key), 0) < _as_float(
                section.get("cooldown_seconds"), 600
            ):
                continue
            cooldowns[key] = now
            raw_delta += _as_float(section.get("delta"), 0)
            raw_mood += _as_float(section.get("mood"), 0)
            kinds.append(kind)
            if kind == "praise":
                stats["praise"] = _as_int(stats.get("praise"), 0) + 1
            elif kind == "sing":
                stats["sing"] = _as_int(stats.get("sing"), 0) + 1

        if has_image:
            section = interactions.get("image") or {}
            if now - _as_float(cooldowns.get("last_image"), 0) >= _as_float(
                section.get("cooldown_seconds"), 300
            ):
                cooldowns["last_image"] = now
                raw_delta += _as_float(section.get("delta"), 1)
                raw_mood += _as_float(section.get("mood"), 2)
                kinds.append("image")
                stats["images"] = _as_int(stats.get("images"), 0) + 1

        funny = False
        funny_cfg = interactions.get("funny") or {}
        if any(str(k) in text for k in funny_cfg.get("keywords") or []):
            raw_mood += _as_float(funny_cfg.get("mood"), 2)
            funny = True
            kinds.append("funny")

        positive = {"praise", "sing", "sweet", "image"}
        if not positive.intersection(kinds):
            perf = interactions.get("perfunctory") or {}
            short = re.sub(r"[\s。！？!?~…，,.]", "", text)
            if short and len(short) <= 4 and short in {
                str(k) for k in perf.get("keywords") or []
            }:
                raw_delta += _as_float(perf.get("delta"), -1)
                raw_mood += _as_float(perf.get("mood"), -2)
                kinds.append("perfunctory")

        applied, mood_applied, stage_up = self._apply_totals(raw_delta, raw_mood)
        if stage_up:
            kinds.append("stage")
        return {
            "raw_delta": raw_delta,
            "raw_mood": raw_mood,
            "applied": applied,
            "mood_applied": mood_applied,
            "kinds": kinds,
            "funny": funny,
            "stage_up": stage_up,
        }

    # ---------- 事件入口 ----------

    @filter.event_message_type(filter.EventMessageType.ALL, priority=55)
    async def on_bond_command(self, event: AstrMessageEvent):
        self._load_config()
        if not self._conf.get("enabled", True):
            return
        raw = getattr(event.message_obj, "raw_message", None)
        if isinstance(raw, dict) and raw.get("post_type") == "notice":
            return
        if not self._is_owner(event):
            return
        text = self._event_text(event)
        if not text or len(text) > 40:
            return
        kind = self._command_kind(text)
        if not kind:
            return

        async with self._lock:
            self._roll_daily()
            self._drift_mood(_now())
            if kind == "status":
                reply = self._status_text()
            elif kind == "write":
                reply = self._write_diary_reply()
            else:
                reply = self._view_diary_reply()
            self._save_state()
        await self._send_text(event, reply)
        event.stop_event()

    @filter.event_message_type(filter.EventMessageType.ALL, priority=80)
    async def on_owner_chat(self, event: AstrMessageEvent):
        self._load_config()
        if not self._conf.get("enabled", True):
            return
        raw = getattr(event.message_obj, "raw_message", None)
        if isinstance(raw, dict) and raw.get("post_type") == "notice":
            return
        if not self._is_owner(event):
            return
        text = self._event_text(event)
        has_image = any(isinstance(comp, Image) for comp in event.get_messages())
        if not text and not has_image:
            return
        umo = str(event.unified_msg_origin or "")
        now = _now()

        async with self._lock:
            answer_reply = await self._settle_answer(event, text, now)
            if answer_reply:
                self._save_state()
                await self._send_text(event, answer_reply)
                event.stop_event()
                return

            self._roll_daily()
            result = self._score_message(text, has_image, now)
            self._state["last_owner_message_at"] = now
            self._state["last_owner_umo"] = umo
            self._state["daily"]["chat"] = _as_int(self._state["daily"].get("chat"), 0) + 1
            self._state["stats"]["total_messages"] = (
                _as_int(self._state.get("stats", {}).get("total_messages"), 0) + 1
            )
            highlight = _as_float(
                (self._conf.get("interactions") or {}).get("highlight_delta"), 3
            )
            if result["raw_delta"] >= highlight or result["funny"] or result["stage_up"]:
                kind = stage_up_kind(result)
                self._maybe_auto_diary(kind, text)
            self._save_state()
            if not result["kinds"]:
                self._debug(f"bond idle: text={_clean(text, 20)!r}")
        self._schedule_theater(umo, now)

    def _event_text(self, event: AstrMessageEvent) -> str:
        try:
            value = event.message_str
        except Exception:
            value = ""
        if not value:
            parts = [
                str(getattr(comp, "text", "") or "")
                for comp in event.get_messages()
                if isinstance(comp, Plain)
            ]
            value = "".join(parts)
        return _clean(value, 300)

    @staticmethod
    def _command_kind(text: str) -> str | None:
        lowered = text.strip()
        if any(k in lowered for k in ("偷看日记", "翻看手账", "看手账", "看日记", "最近日记")):
            return "view"
        if any(k in lowered for k in ("写篇秘密日记", "写日记", "写手账", "记一笔")):
            return "write"
        if any(k in lowered for k in ("查看好感度", "好感度", "秘密档案", "关系档案")):
            return "status"
        return None

    def _status_text(self) -> str:
        affection = _as_float(self._state.get("affection"), 60)
        mood = _as_float(self._state.get("mood"), 0)
        stage = str(self._state.get("stage") or self._stage_for(affection))
        daily = self._state.get("daily") or {}
        entries = (self._state.get("diary") or {}).get("entries") or []
        theater = self._state.get("theater") or {}
        filled = int(_clamp(round(affection / 10), 0, 10))
        bar = "█" * filled + "░" * (10 - filled)
        mood_label = (
            "尾巴都要翘起来了" if mood >= 25
            else "心情不错" if mood >= 8
            else "还算平静" if mood > -8
            else "有点低落" if mood > -25
            else "别惹我"
        )
        name = _clean(self._state.get("owner_name"), 20) or "还没记住名字的主人"
        recent = f" · 最近 {_fmt_ts(entries[-1].get('ts'), '%m-%d')}" if entries else ""
        theater_cfg = self._conf.get("theater") or {}
        cooldown = max(0.0, _as_float(theater_cfg.get("cooldown_hours"), 8)) * 3600
        remain = cooldown - (_now() - _as_float(theater.get("last_at"), 0))
        if remain <= 0:
            next_text = "随时可能冒出来"
        else:
            next_text = f"冷却剩 {remain / 3600:.1f}h"
        lines = [
            "【大肥鱼·秘密档案】",
            f"主人：{name}",
            f"好感度：{affection:.0f}/100  {bar}  {stage}",
            f"心情值：{mood:+.0f}  （{mood_label}）",
            f"今日互动：{_as_int(daily.get('chat'), 0)} 次 · 好感 +{_as_float(daily.get('gain'), 0):.0f}/-{_as_float(daily.get('loss'), 0):.0f}",
            f"秘密手账：{len(entries)} 篇{recent}",
            f"大小姐小剧场：今日 {_as_int(theater.get('count'), 0)}/{_as_int(theater_cfg.get('daily_limit'), 1)} 场 · {next_text}",
            random.choice(
                [
                    "（把档案夹抱在怀里，别过脸）看、看什么看，这只是例行记录！",
                    "（飞快合上本子）数字而已，别多想。本小姐才没有天天记你。",
                    "（耳尖微红）哼，知道就好。别得寸进尺。",
                ]
            ),
        ]
        return "\n".join(lines)

    def _write_diary_reply(self) -> str:
        diary_cfg = self._conf.get("diary") or {}
        now = _now()
        last_at = _as_float((self._state.get("diary") or {}).get("last_at"), 0)
        wait = max(0, _as_int(diary_cfg.get("manual_cooldown_seconds"), 60))
        if last_at and now - last_at < wait:
            return "（啪地合上本子）刚写完没多久，本小姐手腕还酸着呢，晚点再说。"
        entry = self._add_diary("manual", "", "manual")
        self._save_state()
        return f"（把本子往怀里一藏，又慢慢推过来）喏……只准看这一页。\n\n{entry['text']}"

    def _view_diary_reply(self) -> str:
        diary_cfg = self._conf.get("diary") or {}
        entries = list((self._state.get("diary") or {}).get("entries") or [])
        if not entries:
            return "（把空本子往怀里一抱）……还没、还没开始写呢。等本小姐心情好了再说。"
        limit = max(1, _as_int(diary_cfg.get("recent_count"), 3))
        recent = list(reversed(entries[-limit:]))
        affection = _as_float(self._state.get("affection"), 60)
        hide_below = _as_float(diary_cfg.get("hide_below"), 45)
        lines = [f"【大小姐手账 · 最近 {len(recent)} 篇】"]
        for entry in recent:
            body = str(entry.get("text") or "")
            if affection < hide_below:
                half = max(16, len(body) // 2)
                body = body[:half].rstrip("，。… ") + "……（后面半页被墨迹糊住了，休想。）"
            lines.append(f"· {_fmt_ts(entry.get('ts'))}（心情 {_as_float(entry.get('mood'), 0):+.0f}）\n{body}")
        lines.append(
            "（把本子抢回去，耳朵红红的）就、就这些。看完赶紧忘掉，听见没有。"
        )
        return "\n".join(lines)

    # ---------- 发送 / 工具 ----------

    async def _send_text(self, event: AstrMessageEvent, text: str) -> bool:
        value = _clip(text, 1200)
        if not value:
            return False
        try:
            await event.send(MessageChain([Plain(value)]))
            return True
        except Exception:
            logger.warning(f"[{PLUGIN_NAME}] 发送消息失败", exc_info=True)
            return False

    async def _send_umo(self, umo: str, text: str) -> bool:
        value = _clip(text, 1200)
        if not umo or not value:
            return False
        try:
            await self.context.send_message(umo, MessageChain([Plain(value)]))
            return True
        except Exception:
            logger.warning(f"[{PLUGIN_NAME}] 主动消息发送失败: {umo}", exc_info=True)
            return False

    def _debug(self, message: str) -> None:
        if self._conf.get("debug", False):
            logger.debug(f"[{PLUGIN_NAME}] {message}")

    async def initialize(self):
        self._load_config(force=True)
        self._load_state()
        self._save_state()
        logger.info(
            f"[{PLUGIN_NAME}] 已加载：好感度/心情值 · 秘密手账 · 大小姐小剧场"
            "（事件与状态驱动，无定时任务）"
        )

    async def terminate(self):
        task = self._theater_task
        if task is not None and not task.done():
            task.cancel()
        autonomy_task = getattr(self, "_autonomy_task", None)
        if autonomy_task is not None and not autonomy_task.done():
            autonomy_task.cancel()
            try:
                await autonomy_task
            except asyncio.CancelledError:
                pass
        self._save_state()
        logger.info(f"[{PLUGIN_NAME}] 已卸载")


def stage_up_kind(result: dict[str, Any]) -> str:
    kinds = result.get("kinds") or []
    if "stage" in kinds:
        return "stage"
    for kind in ("praise", "sing", "sweet", "image", "funny"):
        if kind in kinds:
            return kind
    return "manual"


# ===== DAFEIYU-AUTONOMY-PATCH =====
# ---------- 外部节律 + 概率掷骰（bond 侧：只做心情微调与决策留痕，不抢话）----------

def _dfy_bond_paths():
    import pathlib
    root = pathlib.Path(__file__).resolve().parent
    return root / "data" / "autonomy_log.json", root / "bond_state.json"


def _dfy_bond_patch(cls):
    import asyncio
    import json
    import random
    import time as _time
    from datetime import datetime as _dt

    orig_init = getattr(cls, "initialize", None)

    async def _loop(self):
        await asyncio.sleep(180)
        while True:
            try:
                now = _dt.now()
                hm = now.strftime("%H:%M")
                weight = 1.0
                if "11:30" <= hm <= "13:00":
                    weight = 1.35
                elif hm >= "22:30" or hm <= "01:00":
                    weight = 1.5
                if now.weekday() >= 5:
                    weight *= 1.2
                chance = min(0.6, 0.22 * weight)
                roll = random.random()
                act = roll < chance
                log_path, state_path = _dfy_bond_paths()
                if act:
                    try:
                        st = json.loads(state_path.read_text(encoding="utf-8")) if state_path.is_file() else {}
                    except Exception:
                        st = {}
                    mood = float(st.get("mood") or 0) + random.choice([0.5, 1.0])
                    st["mood"] = max(-50.0, min(50.0, mood))
                    try:
                        state_path.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
                    except Exception:
                        pass
                log_path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    rows = json.loads(log_path.read_text(encoding="utf-8")) if log_path.is_file() else []
                except Exception:
                    rows = []
                if not isinstance(rows, list):
                    rows = []
                rows.append({
                    "ts": now.strftime("%Y-%m-%d %H:%M:%S"),
                    "date": now.strftime("%Y-%m-%d"),
                    "scope": "bond",
                    "rhythm_weight": round(weight, 2),
                    "chance": round(chance, 2),
                    "roll": round(roll, 2),
                    "action": "mood_nudge" if act else "silent",
                    "reason": f"节律={weight:.2f}，掷出 {roll:.2f}" + ("，心情+1" if act else "，保持安静"),
                })
                log_path.write_text(json.dumps(rows[-200:], ensure_ascii=False, indent=1), encoding="utf-8")
            except Exception:
                pass
            await asyncio.sleep(random.randint(30 * 60, 55 * 60))

    async def initialize(self):
        if orig_init is not None:
            await orig_init(self)
        try:
            self._autonomy_task = asyncio.create_task(_loop(self))
        except Exception:
            pass

    cls.initialize = initialize
    return cls


try:
    for _obj in list(globals().values()):
        if isinstance(_obj, type) and _obj.__name__.endswith("Plugin"):
            _dfy_bond_patch(_obj)
            break
except Exception:
    pass
