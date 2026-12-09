"""大肥鱼·陪伴电台（astrbot_plugin_dafeiyu_radio）。

四个纯事件驱动的轻量能力，没有定时任务：
1. 每日首次互动：wttr.in 实时天气 + 傲娇跨次元问候；
2. 深夜 23:30~04:00 互动：大小姐查岗催睡（隔 2 小时、每晚最多 2 次）；
3. 睡前故事指令：大模型写 150~250 字微小说，洛琪希 TTS 在线则静默发 Record；
4. B站冲浪雷达：指令抓取动画区/番剧榜，白天低概率随机安利（每天最多 1 次）。
"""

from __future__ import annotations

import asyncio
import copy
import json
import random
import re
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import aiohttp

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Plain, Record
from astrbot.api.star import Context, Star
from astrbot.core.utils.astrbot_path import (
    get_astrbot_data_path,
    get_astrbot_temp_path,
)

PLUGIN_NAME = "astrbot_plugin_dafeiyu_radio"
PLUGIN_DIR = Path(__file__).resolve().parent
CONFIG_PATH = PLUGIN_DIR / "radio_config.json"
STATE_DIR = Path(get_astrbot_data_path()) / "plugin_data" / PLUGIN_NAME
STATE_PATH = STATE_DIR / "state.json"
TZ = ZoneInfo("Asia/Shanghai")

STORY_RE = re.compile(
    r"(睡前故事|睡前小故事|小故事|微小说|小电台|深夜电台|讲个故事|讲段故事|"
    r"来段故事|来段电台|讲个微小说|来段小电台|讲个睡前)"
)
RADAR_RE = re.compile(
    r"(最近.{0,6}新番|新番.{0,6}(推荐|看|追)|b站.{0,8}(热榜|排行|热门|冲浪)|"
    r"二次元.{0,8}(热榜|动态|新闻|冲浪)|冲浪雷达)",
    re.IGNORECASE,
)

WEATHER_ACTIONS = [
    "把围巾往你脖子上一绕",
    "把伞塞进你手里",
    "踮脚碰了碰你的额头",
    "把外套往你肩上一披",
]
NIGHT_LINES = [
    "（抱着抱枕坐到你旁边，声音闷闷的）都这个点了还不睡……本小姐可不是担心你，明天顶着黑眼圈别来找我。快去睡。",
    "（打了个哈欠，又强撑着睁眼）喂，鱼脑袋，手机有什么好看的？被窝都替你暖好了，再不睡我要生气了。",
    "（伸手把你手机按灭，别过脸）晚睡会变笨的，本来就够笨了……关灯，睡觉。",
    "（小声嘟囔）都几点了……本小姐只提醒这一次，明天起不来可别怪我。",
]
RADAR_OPENERS = [
    "（把手机往你面前一递，头发还滴着水）本小姐刚刷完B站，这几条再不看就真落伍了——",
    "（盘腿坐在沙发上，把屏幕转向你）喏，本小姐今天冲浪的战利品，勉强分你一点。",
    "（晃了晃手机，语气故作随意）最近B站就这几条还能看，别说本小姐没带你。",
]
RADAR_CLOSERS = [
    "……挑一个，本小姐勉强陪你追。",
    "先存着，晚上一起看，别自己偷偷补。",
    "就这些，看完记得来跟本小姐汇报。",
]

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": True,
    "city": "北京",
    "owner_ids": [],
    "adopt_private_as_owner": True,
    "debug": False,
    "weather": {
        "enabled": True,
        "timeout": 15,
        "url_template": "https://wttr.in/{city}?format=j1&lang=zh",
        "temp_drop_celsius": 5,
    },
    "night": {
        "enabled": True,
        "start": "23:30",
        "end": "04:00",
        "min_gap_hours": 2,
        "max_per_night": 2,
    },
    "story": {
        "enabled": True,
        "min_chars": 150,
        "max_chars": 250,
        "llm_timeout": 60,
        "tts": {
            "enabled": True,
            "api_url": "http://127.0.0.1:9880",
            "refer_wav_path": "voice_models/roxy/roxy_ref.wav",
            "prompt_text": "はいそうですねルディ身長大きくなりましたね",
            "prompt_lang": "ja",
            "text_lang": "zh",
            "speed_factor": 1.0,
            "timeout": 90,
            "api_key": "",
        },
    },
    "radar": {
        "enabled": True,
        "timeout": 8,
        "cache_minutes": 30,
        "daytime_chance": 0.015,
        "day_start": 9,
        "day_end": 21,
        "max_items": 3,
        "ranking_url": (
            "https://api.bilibili.com/x/web-interface/ranking/v2?rid=1&type=all"
        ),
        "pgc_url": (
            "https://api.bilibili.com/pgc/web/rank/list?day=3&season_type=1"
        ),
        "popular_url": (
            "https://api.bilibili.com/x/web-interface/popular?ps=20&pn=1"
        ),
    },
}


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


def _deep_merge(base: dict, override: dict) -> dict:
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def _hhmm(value: Any, default: int) -> int:
    try:
        hour, minute = str(value).strip().split(":", 1)
        return max(0, min(24 * 60 - 1, int(hour) * 60 + int(minute)))
    except (TypeError, ValueError):
        return default


def _clean_line(text: Any, limit: int = 120) -> str:
    value = re.sub(r"\s+", " ", str(text or "")).strip()
    return value[:limit]


def _format_view(count: int) -> str:
    if count >= 100_000_000:
        return f"{count / 100_000_000:.1f}亿"
    if count >= 10_000:
        return f"{count / 10_000:.1f}万"
    return str(count)


class DafeiyuRadioPlugin(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self._config_path = CONFIG_PATH
        self._conf: dict = copy.deepcopy(DEFAULT_CONFIG)
        self._conf_mtime: int | None = None
        self._state: dict = {}
        self._session: aiohttp.ClientSession | None = None
        self._lock = asyncio.Lock()
        self._weather_cache: dict | None = None
        self._weather_cache_key: str = ""
        self._weather_fail_ts: float = 0.0
        self._radar_items: list[dict] = []
        self._radar_ts: float = 0.0
        self._tts_warned = False
        self._warm_task: asyncio.Task | None = None

        self._ensure_config()
        self._reload_config(force=True)
        self._load_state()

    async def initialize(self) -> None:
        try:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.warning("[电台] 创建状态目录失败: %s", exc)
        logger.info(
            "[电台] 就绪 | 城市=%s | 深夜查岗=%s | 洛琪希TTS=%s",
            self._conf.get("city") or "北京",
            "开" if (self._conf.get("night") or {}).get("enabled", True) else "关",
            "开" if self._tts_enabled() else "关",
        )
        if (self._conf.get("weather") or {}).get("enabled", True):
            self._warm_task = asyncio.create_task(self._prefetch_weather())

    async def terminate(self) -> None:
        if self._warm_task and not self._warm_task.done():
            self._warm_task.cancel()
        if self._session and not self._session.closed:
            await self._session.close()

    # ---------- 配置与状态 ----------

    def _ensure_config(self) -> None:
        try:
            if not self._config_path.exists():
                self._config_path.write_text(
                    json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
        except OSError as exc:
            logger.warning("[电台] 创建配置失败: %s", exc)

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
            logger.warning("[电台] 配置读取失败，继续用上一版: %s", exc)
            return
        if isinstance(raw, dict):
            self._conf = _deep_merge(DEFAULT_CONFIG, raw)
            self._conf_mtime = mtime

    def _load_state(self) -> None:
        self._state = {
            "weather_date": "",
            "night_key": "",
            "night_count": 0,
            "night_last_ts": 0.0,
            "radar_random_date": "",
        }
        try:
            if STATE_PATH.exists():
                raw = json.loads(STATE_PATH.read_text(encoding="utf-8-sig"))
                if isinstance(raw, dict):
                    self._state.update(raw)
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("[电台] 状态读取失败，使用新状态: %s", exc)

    def _save_state(self) -> None:
        try:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            tmp = STATE_PATH.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(self._state, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            tmp.replace(STATE_PATH)
        except OSError as exc:
            logger.warning("[电台] 状态保存失败: %s", exc)

    def _now(self) -> datetime:
        return datetime.now(TZ)

    def _is_private(self, event: AstrMessageEvent) -> bool:
        return "FriendMessage" in str(event.unified_msg_origin or "")

    def _is_owner(self, event: AstrMessageEvent) -> bool:
        owners = {
            str(item).strip()
            for item in (self._conf.get("owner_ids") or [])
            if str(item).strip()
        }
        sender = str(event.get_sender_id() or "")
        if sender and sender in owners:
            return True
        return bool(
            self._conf.get("adopt_private_as_owner", True)
            and self._is_private(event)
        )

    def _cfg(self, section: str, key: str, default: Any) -> Any:
        value = self._conf.get(section)
        return value.get(key, default) if isinstance(value, dict) else default

    # ---------- HTTP ----------

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=30)
            )
        return self._session

    async def _get_json(
        self, url: str, timeout: float, headers: dict | None = None
    ) -> Any:
        session = await self._get_session()
        async with session.get(
            url,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as resp:
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status}")
            return await resp.json(content_type=None)

    # ---------- 1. 天气 ----------

    async def _prefetch_weather(self) -> None:
        try:
            await asyncio.sleep(3)
            async with self._lock:
                await self._weather_data()
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def _weather_data(self) -> dict | None:
        cfg = self._conf.get("weather") or {}
        city = str(self._conf.get("city") or "北京").strip() or "北京"
        today = self._now().date().isoformat()
        cache_key = f"{today}|{city}"
        if self._weather_cache and self._weather_cache_key == cache_key:
            return self._weather_cache
        if time.time() < self._weather_fail_ts:
            return None
        template = str(cfg.get("url_template") or DEFAULT_CONFIG["weather"]["url_template"])
        url = template.format(city=quote(city))
        timeout = max(2.0, _as_float(cfg.get("timeout"), 8))
        try:
            data = await self._get_json(
                url, timeout, {"User-Agent": "curl/8.5.0", "Accept": "application/json"}
            )
            current = (data.get("current_condition") or [{}])[0]
            days = data.get("weather") or []
            day0 = days[0] if days else {}
            day1 = days[1] if len(days) > 1 else {}
            hourly = day0.get("hourly") or []
            chance_rain = 0
            for hour in hourly:
                chance_rain = max(
                    chance_rain, _as_int(hour.get("chanceofrain"), 0)
                )
            desc = ""
            lang = current.get("lang_zh") or []
            if lang and isinstance(lang[0], dict):
                desc = str(lang[0].get("value") or "")
            if not desc:
                descs = current.get("weatherDesc") or []
                if descs and isinstance(descs[0], dict):
                    desc = str(descs[0].get("value") or "")
            desc = self._localize_weather(desc)
            temp = _as_int(current.get("temp_C"), 0)
            today_max = _as_int(day0.get("maxtempC"), temp)
            tomorrow_max = _as_int(day1.get("maxtempC"), today_max)
            drop = max(0, today_max - tomorrow_max)
            snow = "雪" in desc or "snow" in desc.lower()
            rain = snow or any(
                word in desc for word in ("雨", "雷", "阵雨", "冻雨")
            ) or any(
                word in desc.lower()
                for word in ("rain", "drizzle", "sleet", "thunder", "storm", "shower")
            )
            rain = rain or chance_rain >= 60
            self._weather_cache = {
                "city": city,
                "temp": temp,
                "desc": desc or "天气不明",
                "rain": rain,
                "snow": snow,
                "drop": drop,
                "chance_rain": chance_rain,
            }
            self._weather_cache_key = cache_key
            logger.info(
                "[电台] 天气就绪: %s %s°C %s", city, temp, self._weather_cache["desc"]
            )
            return self._weather_cache
        except Exception as exc:
            self._weather_fail_ts = time.time() + 180
            logger.info("[电台] 天气获取失败，稍后重试: %r", exc)
            return None

    @staticmethod
    def _localize_weather(desc: str) -> str:
        text = str(desc or "").strip()
        low = text.lower()
        mapping = [
            ("light rain", "小雨"),
            ("moderate rain", "中雨"),
            ("heavy rain", "大雨"),
            ("patchy rain", "零星小雨"),
            ("light snow", "小雪"),
            ("moderate snow", "中雪"),
            ("heavy snow", "大雪"),
            ("thunder", "雷阵雨"),
            ("drizzle", "毛毛雨"),
            ("sleet", "雨夹雪"),
            ("rain", "雨"),
            ("snow", "雪"),
            ("smoky haze", "烟霾"),
            ("haze", "霾"),
            ("mist", "薄雾"),
            ("fog", "雾"),
            ("overcast", "阴"),
            ("partly cloudy", "晴间多云"),
            ("cloudy", "多云"),
            ("sunny", "晴"),
            ("clear", "晴"),
        ]
        for key, value in mapping:
            if key in low:
                return value
        return text or "天气不明"

    def _weather_line(self, weather: dict) -> str:
        city = weather.get("city") or "北京"
        temp = _as_int(weather.get("temp"), 0)
        desc = str(weather.get("desc") or "天气不明")
        drop = _as_int(weather.get("drop"), 0)
        action = random.choice(WEATHER_ACTIONS)
        if weather.get("snow"):
            tip = "外面在下雪，路滑，围巾戴好，别摔成鱼饼。"
        elif weather.get("rain"):
            tip = "要下雨了，伞给你塞包里了——不是特意准备的，顺手而已。"
        elif drop >= _as_int(
            self._cfg("weather", "temp_drop_celsius", 5), 5
        ):
            tip = f"明天要比今天冷 {drop} 度，记得加衣服，别冻感冒。"
        elif temp <= 8:
            tip = "这么冷还穿这么少，笨蛋，加件外套。"
        elif temp >= 32:
            tip = "热成这样，别在外面晒，记得喝水。"
        else:
            tip = "天气还行，别玩太晚。"
        return f"（{action}）今天{city} {temp}°C，{desc}。{tip}"

    # ---------- 2. 深夜查岗 ----------

    def _night_window(self, now: datetime) -> bool:
        start = _hhmm(self._cfg("night", "start", "23:30"), 23 * 60 + 30)
        end = _hhmm(self._cfg("night", "end", "04:00"), 4 * 60)
        minutes = now.hour * 60 + now.minute
        if start == end:
            return False
        if start > end:
            return minutes >= start or minutes < end
        return start <= minutes < end

    def _night_key(self, now: datetime) -> str:
        start = _hhmm(self._cfg("night", "start", "23:30"), 23 * 60 + 30)
        end = _hhmm(self._cfg("night", "end", "04:00"), 4 * 60)
        minutes = now.hour * 60 + now.minute
        day = now.date()
        if start > end and minutes < end:
            day -= timedelta(days=1)
        return day.isoformat()

    def _night_due(self, now: datetime) -> bool:
        key = self._night_key(now)
        self._state.setdefault("night_key", "")
        self._state.setdefault("night_count", 0)
        self._state.setdefault("night_last_ts", 0.0)
        if self._state["night_key"] != key:
            self._state["night_key"] = key
            self._state["night_count"] = 0
            self._state["night_last_ts"] = 0.0
        if _as_int(self._state["night_count"], 0) >= _as_int(
            self._cfg("night", "max_per_night", 2), 2
        ):
            return False
        gap = max(0.0, _as_float(self._cfg("night", "min_gap_hours", 2), 2)) * 3600
        if now.timestamp() - _as_float(self._state["night_last_ts"], 0.0) < gap:
            return False
        self._state["night_count"] = _as_int(self._state["night_count"], 0) + 1
        self._state["night_last_ts"] = now.timestamp()
        return True

    # ---------- 3. 睡前故事 + 洛琪希语音 ----------

    async def _provider(self, event: AstrMessageEvent):
        try:
            getter = getattr(self.context, "get_using_provider_async", None)
            if getter is not None:
                return await getter(event.unified_msg_origin)
            return self.context.get_using_provider(umo=event.unified_msg_origin)
        except Exception:
            return None

    async def _generate_story(self, event: AstrMessageEvent) -> str:
        provider = await self._provider(event)
        if provider is None or not hasattr(provider, "text_chat"):
            return ""
        min_chars = _as_int(self._cfg("story", "min_chars", 150), 150)
        max_chars = _as_int(self._cfg("story", "max_chars", 250), 250)
        timeout = max(10.0, _as_float(self._cfg("story", "llm_timeout", 60), 60))
        system = (
            "你是「大肥鱼」，蓝白双马尾的傲娇大小姐，嘴硬心软。"
            "现在你在深夜电台里给主人讲一个只属于他的小故事。"
        )
        text = ""
        for _ in range(2):
            prompt = (
                f"写一段 {min_chars}~{max_chars} 字的微小说，主题温暖治愈或轻松奇幻，"
                "适合睡前听。要有一个小小的心跳瞬间或温柔反转，结尾落在安静的画面。"
                "只用中文正文，不要标题，不要分点，不要解释，不要括号旁白，"
                "不要出现“微小说”三个字。"
            )
            try:
                resp = await asyncio.wait_for(
                    provider.text_chat(
                        prompt=prompt,
                        system_prompt=system,
                        request_max_retries=1,
                    ),
                    timeout=timeout,
                )
            except Exception as exc:
                logger.warning("[电台] 故事生成失败: %r", exc)
                return text
            raw = str(getattr(resp, "completion_text", "") or "").strip()
            text = self._clean_story(raw, min_chars, max_chars)
            if len(text) >= min_chars:
                break
        return text

    @staticmethod
    def _clean_story(raw: str, min_chars: int, max_chars: int) -> str:
        text = str(raw or "").strip()
        text = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", text)
        text = re.sub(r"^(微小说|睡前故事|小故事|故事)[:：]\s*", "", text)
        text = re.sub(r"^《[^》]{1,30}》\s*", "", text)
        text = re.sub(r"[*#_`>]+", "", text)
        text = re.sub(r"\s*\n+\s*", "", text)
        text = re.sub(r"[ \t]+", " ", text).strip().strip("“”\"'")
        if len(text) > max_chars:
            cut = text[:max_chars]
            positions = [cut.rfind(p) for p in "。！？…"]
            pos = max(positions)
            text = cut[: pos + 1] if pos >= min_chars else cut.rstrip() + "。"
        return text.strip()

    def _tts_enabled(self) -> bool:
        return bool(self._cfg("story", "tts", {}).get("enabled", True))

    @staticmethod
    def _tts_urls(api_url: str) -> list[str]:
        urls = [api_url]
        try:
            parts = urlsplit(api_url)
            if parts.hostname in {"127.0.0.1", "localhost"}:
                port = parts.port or (443 if parts.scheme == "https" else 80)
                urls.append(
                    urlunsplit(
                        (
                            parts.scheme,
                            f"host.docker.internal:{port}",
                            parts.path,
                            parts.query,
                            parts.fragment,
                        )
                    )
                )
        except ValueError:
            pass
        return list(dict.fromkeys(url for url in urls if url))

    async def _tts_record(self, text: str) -> Record | None:
        cfg = self._cfg("story", "tts", {}) or {}
        if not cfg.get("enabled"):
            return None
        api_url = str(cfg.get("api_url") or "").rstrip("/")
        if not api_url:
            return None
        payload = {
            "text": text,
            "text_lang": str(cfg.get("text_lang") or "zh"),
            "ref_audio_path": str(cfg.get("refer_wav_path") or ""),
            "prompt_text": str(cfg.get("prompt_text") or ""),
            "prompt_lang": str(cfg.get("prompt_lang") or "zh"),
            "text_split_method": "cut5",
            "batch_size": 1,
            "media_type": "wav",
            "streaming_mode": False,
            "speed_factor": _as_float(cfg.get("speed_factor"), 1.0),
        }
        headers = {}
        if cfg.get("api_key"):
            headers["Authorization"] = f"Bearer {cfg['api_key']}"
        timeout = aiohttp.ClientTimeout(
            total=max(10.0, _as_float(cfg.get("timeout"), 90))
        )
        data: bytes | None = None
        last_error: Exception | None = None
        for base_url in self._tts_urls(api_url):
            try:
                session = await self._get_session()
                async with session.post(
                    f"{base_url}/tts",
                    json=payload,
                    headers=headers,
                    timeout=timeout,
                ) as resp:
                    if resp.status != 200:
                        body = (await resp.text())[:200]
                        raise RuntimeError(f"HTTP {resp.status}: {body}")
                    data = await resp.read()
                if data:
                    break
            except Exception as exc:
                last_error = exc
        try:
            if data is None:
                raise RuntimeError(f"TTS 不可用: {last_error!r}")
            if len(data) < 2000:
                raise ValueError(f"音频过短: {len(data)}")
            temp_dir = Path(get_astrbot_temp_path()) / PLUGIN_NAME
            temp_dir.mkdir(parents=True, exist_ok=True)
            out = temp_dir / f"story_{uuid.uuid4().hex[:8]}.wav"
            out.write_bytes(data)
            return Record.fromFileSystem(str(out))
        except Exception as exc:
            if not self._tts_warned:
                self._tts_warned = True
                logger.warning("[电台] 洛琪希 TTS 失败，降级纯文本: %r", exc)
            return None

    @filter.event_message_type(filter.EventMessageType.ALL, priority=95)
    async def on_story(self, event: AstrMessageEvent):
        if "aiocqhttp" not in str(event.get_platform_name() or ""):
            return
        self._reload_config()
        if not self._conf.get("enabled", True):
            return
        if not (self._cfg("story", "enabled", True)):
            return
        if not self._is_owner(event):
            return
        if not STORY_RE.search(event.message_str or ""):
            return
        event.stop_event()
        try:
            story = await self._generate_story(event)
            if not story:
                await self._send_text(
                    event, "（把被子往你身上一盖）今晚的故事还没写好……先睡，明天补给你。"
                )
                return
            record = await self._tts_record(story)
            if record is not None:
                await event.send(MessageChain([record]))
                logger.info("[电台] 已发送洛琪希睡前故事语音（%s 字）", len(story))
                return
            await self._send_text(event, story)
            logger.info("[电台] 已发送睡前故事文本（%s 字）", len(story))
        except Exception:
            logger.warning("[电台] 睡前故事处理异常", exc_info=True)
            await self._send_text(
                event, "（揉了揉眼睛）电台刚才短路了一下……你先睡，本小姐等下再讲。"
            )

    # ---------- 4. B站冲浪雷达 ----------

    async def _fetch_radar(self, force: bool = False) -> list[dict]:
        cfg = self._conf.get("radar") or {}
        cache_seconds = max(60, _as_int(cfg.get("cache_minutes"), 30) * 60)
        if (
            not force
            and self._radar_items
            and time.time() - self._radar_ts < cache_seconds
        ):
            return self._radar_items
        timeout = max(2.0, _as_float(cfg.get("timeout"), 8))
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
            ),
            "Referer": "https://www.bilibili.com/",
        }
        sources = [
            str(cfg.get("ranking_url") or DEFAULT_CONFIG["radar"]["ranking_url"]),
            str(cfg.get("pgc_url") or DEFAULT_CONFIG["radar"]["pgc_url"]),
            str(cfg.get("popular_url") or DEFAULT_CONFIG["radar"]["popular_url"]),
        ]
        best: list[dict] = []
        for url in sources:
            if not url:
                continue
            try:
                payload = await self._get_json(url, timeout, headers)
            except Exception as exc:
                logger.info("[电台] B站接口失败（继续兜底）: %r", exc)
                continue
            items = self._parse_radar(payload)
            if len(items) > len(best):
                best = items
            if len(best) >= 2:
                break
        if best:
            self._radar_items = best
            self._radar_ts = time.time()
        return best

    @staticmethod
    def _parse_radar(payload: Any) -> list[dict]:
        if not isinstance(payload, dict):
            return []
        data = payload.get("data") or payload.get("result") or {}
        raw_list = data.get("list") if isinstance(data, dict) else None
        if not isinstance(raw_list, list):
            return []
        items: list[dict] = []
        seen: set[str] = set()
        for raw in raw_list:
            if not isinstance(raw, dict):
                continue
            title = _clean_line(raw.get("title"), 36)
            if not title or title in seen:
                continue
            stat = raw.get("stat") if isinstance(raw.get("stat"), dict) else {}
            view = _as_int(stat.get("view") or stat.get("views"), 0)
            owner = raw.get("owner") if isinstance(raw.get("owner"), dict) else {}
            author = _clean_line(owner.get("name") or raw.get("author"), 20)
            seen.add(title)
            items.append({"title": title, "view": view, "author": author})
            if len(items) >= 6:
                break
        return items

    def _radar_digest(self, items: list[dict]) -> str:
        max_items = max(2, _as_int(self._cfg("radar", "max_items", 3), 3))
        lines = [random.choice(RADAR_OPENERS)]
        for index, item in enumerate(items[:max_items], 1):
            extra = f" · UP主 {item['author']}" if item.get("author") else ""
            views = _format_view(_as_int(item.get("view"), 0))
            lines.append(f"{index}.《{item['title']}》  播放 {views}{extra}")
        lines.append(random.choice(RADAR_CLOSERS))
        return "\n".join(lines)

    @filter.event_message_type(filter.EventMessageType.ALL, priority=94)
    async def on_radar(self, event: AstrMessageEvent):
        if "aiocqhttp" not in str(event.get_platform_name() or ""):
            return
        self._reload_config()
        if not self._conf.get("enabled", True) or not (
            self._cfg("radar", "enabled", True)
        ):
            return
        if not RADAR_RE.search(event.message_str or ""):
            return
        event.stop_event()
        try:
            items = await self._fetch_radar()
            if not items:
                await self._send_text(
                    event, "（戳了戳手机屏幕）B站这会儿刷不出来……等本小姐网络缓过来再安利你。"
                )
                return
            await self._send_text(event, self._radar_digest(items))
        except Exception:
            logger.warning("[电台] 冲浪雷达异常", exc_info=True)
            await self._send_text(
                event, "（把手机往沙发上一扔）冲浪失败，B站今天不给本小姐面子。"
            )

    # ---------- 事件钩子：把天气/查岗/随机雷达顺带进正常回复 ----------

    def _append_text(self, event: AstrMessageEvent, text: str) -> bool:
        result = event.get_result()
        if not result or not getattr(result, "chain", None):
            return False
        result.chain.append(Plain("\n\n" + text))
        return True

    @filter.on_decorating_result(priority=-100)
    async def on_decorating_result(self, event: AstrMessageEvent):
        if "aiocqhttp" not in str(event.get_platform_name() or ""):
            return
        self._reload_config()
        if not self._conf.get("enabled", True):
            return
        try:
            result = event.get_result()
            if not result or not getattr(result, "chain", None):
                return
            if not result.is_model_result():
                return
            if not (event.message_str or "").strip():
                return
            now = self._now()
            day = now.date().isoformat()
            parts: list[str] = []
            async with self._lock:
                owner = self._is_owner(event)
                if (
                    owner
                    and self._cfg("night", "enabled", True)
                    and self._night_window(now)
                    and self._night_due(now)
                ):
                    parts.append(random.choice(NIGHT_LINES))
                if (
                    owner
                    and self._cfg("weather", "enabled", True)
                    and self._state.get("weather_date") != day
                ):
                    weather = await self._weather_data()
                    if weather:
                        parts.append(self._weather_line(weather))
                        self._state["weather_date"] = day
                if (
                    owner
                    and self._is_private(event)
                    and self._cfg("radar", "enabled", True)
                    and self._state.get("radar_random_date") != day
                    and self._daytime(now)
                ):
                    chance = max(
                        0.0,
                        min(
                            1.0,
                            _as_float(self._cfg("radar", "daytime_chance", 0.015), 0.015),
                        ),
                    )
                    if random.random() < chance:
                        items = await self._fetch_radar()
                        if items:
                            parts.append(self._radar_digest(items))
                            self._state["radar_random_date"] = day
                if parts:
                    changed = False
                    for text in parts:
                        changed = self._append_text(event, text) or changed
                    if changed:
                        self._save_state()
                    if self._conf.get("debug"):
                        logger.info("[电台] 本次追加 %s 条", len(parts))
        except Exception as exc:
            logger.warning("[电台] 结果追加失败: %r", exc)

    def _daytime(self, now: datetime) -> bool:
        start = _as_int(self._cfg("radar", "day_start", 9), 9)
        end = _as_int(self._cfg("radar", "day_end", 21), 21)
        return start <= now.hour < end

    async def _send_text(self, event: AstrMessageEvent, text: str) -> bool:
        try:
            await event.send(MessageChain([Plain(str(text))]))
            return True
        except Exception as exc:
            logger.warning("[电台] 文本发送失败: %r", exc)
            return False
