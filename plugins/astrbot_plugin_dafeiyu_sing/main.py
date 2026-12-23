"""大肥鱼·唱歌扩展（astrbot_plugin_dafeiyu_sing）v2

新规则：
- 静音加载：不先发任何台词/卡片，音频就绪后只发一条 Record。
- 拒绝原唱：网易云原曲只用于歌词/能量分析，绝不直接发给用户。
- 副歌裁剪：LRC 定位副歌 + RMS 能量微调，默认 30 秒，支持“唱30s/20秒/一分钟”。
- 洛琪希清唱：把副歌歌词交给 GPT-SoVITS 洛琪希声线合成，按目标时长缓存。
- 缓存：``sing_audio/<歌名>_副歌_<时长>s.wav``，同歌同时长直接秒出。
"""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import random
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import aiohttp

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Plain, Record
from astrbot.api.star import Context, Star
from astrbot.core.utils.astrbot_path import (
    get_astrbot_config_path,
    get_astrbot_data_path,
    get_astrbot_root,
    get_astrbot_temp_path,
)

PLUGIN_NAME = "astrbot_plugin_dafeiyu_sing"
CONFIG_FILENAME = "sing_config.json"
CACHE_RE = re.compile(r"^(?P<name>.+)_副歌_(?P<sec>\d+)s\.wav$")
NETEASE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Referer": "https://music.163.com/",
}
MIN_AUDIO_BYTES = 80_000

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": True,
    "audio_dir": "sing_audio",
    "duration_default": 30,
    "duration_min": 5,
    "duration_max": 60,
    "fallback_songs": ["起风了", "小幸运", "告白气球"],
    "hot_chart_id": 3778678,
    "failed_lines": [
        "这次没唱成，等会儿再让本小姐试一次。",
        "嗓子没准备好，刚才那段不算。",
    ],
    "netease": {
        "enabled": True,
        "search_url": "https://music.163.com/api/search/get/web",
        "lyric_url": "https://music.163.com/api/song/lyric",
        "playlist_url": "https://music.163.com/api/playlist/detail",
        "outer_url_template": "https://music.163.com/song/media/outer/url?id={id}.mp3",
        "timeout": 15,
        "max_candidates": 5,
        "max_audio_mb": 12,
        "min_score": 20,
        "energy_tune": True,
    },
    "local_gpu_tts": {
        "enabled": True,
        "api_url": "http://127.0.0.1:9880",
        "character_name": "洛琪希",
        "refer_wav_path": "voice_models/roxy/roxy_ref.wav",
        "prompt_text": "はいそうですねルディ身長大きくなりましたね",
        "prompt_lang": "ja",
        "text_lang": "zh",
        "speed_factor": 1.0,
        "timeout": 90,
        "api_key": "",
    },
    # ---------- RVC 真唱（可选，台式机显卡；默认开着但无模型/无端口时静默降级）----------
    "rvc_enabled": True,
    "rvc_api_url": "http://127.0.0.1:7865",
    "rvc_model_name": "",
    "rvc_pitch": 0,
    "rvc_probe_timeout": 1.5,
    "rvc_timeout": 180,
    "rvc_f0_method": "rmvpe",
    "rvc_index_rate": 0.75,
    "rvc_protect": 0.33,
    "rvc_vocal_gain": 1.0,
    "rvc_inst_gain": 0.9,
    # ---------- 云端活人感 TTS / 零样本声音克隆（可选；未配置时静默走本地 TTS）----------
    # provider: breeze / elevenlabs（ElevenLabs 兼容，含 BreezeBlue）| fish（Fish-Speech）| openai（/v1/audio/speech）
    "voice_clone_mode": {
        "enabled": False,
        "provider": "breeze",
        "api_url": "",
        "api_key": "",
        "voice_id": "",
        "model": "eleven_multilingual_v2",
        "ref_audio_dir": "models/ref_audio",
        "ref_audio_file": "",
        "stability": 0.45,
        "similarity_boost": 0.8,
        "style": 0.35,
        "speaker_boost": True,
        "speed": 1.0,
        "timeout": 60,
        "max_chars": 220,
        "humanize": True,
    },
    "temp_keep_hours": 6,
}

_CN_DIGITS = {
    "零": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}
_CN_UNITS = {"十": 10, "百": 100}


def _cn_to_int(text: str) -> int | None:
    if not text:
        return None
    if text.isdigit():
        return int(text)
    total = 0
    current = 0
    for char in text:
        if char in _CN_DIGITS:
            current = _CN_DIGITS[char]
        elif char in _CN_UNITS:
            unit = _CN_UNITS[char]
            if current == 0:
                current = 1
            total += current * unit
            current = 0
        else:
            return None
    return total + current


def _extract_duration(raw: str, default: int) -> tuple[int, str]:
    """从自由文本里抽取时长，并返回去掉时长片段后的文本。"""
    text = str(raw)
    patterns = [
        (
            r"(\d{1,2})\s*分\s*(\d{1,2})\s*秒?",
            lambda m: int(m.group(1)) * 60 + int(m.group(2)),
        ),
        (
            r"([零一二两三四五六七八九十百]+)\s*分\s*(\d{1,2})\s*秒?",
            lambda m: (_cn_to_int(m.group(1)) or 0) * 60 + int(m.group(2)),
        ),
        (
            r"([零一二两三四五六七八九十百]+)\s*分半",
            lambda m: (_cn_to_int(m.group(1)) or 1) * 60 + 30,
        ),
        (r"半\s*分钟?", lambda m: 30),
        (r"(\d{1,3})\s*(?:s|sec(?:ond)?s?|秒)", lambda m: int(m.group(1))),
        (r"([零一二两三四五六七八九十百]+)\s*秒", lambda m: _cn_to_int(m.group(1))),
        (r"(\d{1,2})\s*分钟?", lambda m: int(m.group(1)) * 60),
        (
            r"([零一二两三四五六七八九十百]+)\s*分钟?",
            lambda m: (_cn_to_int(m.group(1)) or 1) * 60,
        ),
    ]
    for pattern, converter in patterns:
        match = re.search(pattern, text, flags=re.I)
        if not match:
            continue
        value = converter(match)
        if value is None or value <= 0:
            continue
        text = text[: match.start()] + " " + text[match.end() :]
        return int(value), text
    return default, text


# ---------------------------------------------------------------------------
# 触发词解析
# ---------------------------------------------------------------------------

_PERSONA_HEAD = ("大肥鱼", "鱼鱼", "肥鱼", "大小姐")
_POLITE_HEAD = (
    "麻烦你",
    "麻烦",
    "请你",
    "请",
    "帮我",
    "给我",
    "快",
    "赶紧",
    "现在",
    "再",
    "能不能",
    "可以",
)
_QUANT = re.compile(r"^(?:一?首|一?个|一?段|一下|两句|首|个|段|句)\s*")
_AT_HEAD = re.compile(r"^(?:@\S{1,30}?\s+)+")
_EDGE_CHARS = " \t\r\n，,。.!！?？~～、:：;；"
_TAIL_CHARS = " \t\r\n吧呗呀啊嘛哦哟喔哈啦吗么呢~～。.!！?？，,"
_TAIL_WORDS = (
    "好不好",
    "可不可以",
    "可以吗",
    "行不行",
    "好吗",
    "行吗",
    "谢谢",
    "给我听",
    "唱给我听",
    "听听",
    "只唱副歌",
    "只唱高潮",
    "副歌部分",
    "副歌",
    "高潮部分",
    "高潮",
    "片段",
    "只唱",
    "部分",
)
_STOP_NAMES = {
    "",
    "歌",
    "首歌",
    "曲",
    "个",
    "首",
    "段",
    "句",
    "两句",
    "一下",
    "一个",
    "一首",
    "一段",
    "点",
    "歌听",
}
_QUESTION_TAIL = re.compile(
    r"(怎样|怎么|如何|好不好听|难听|好听|会不会|能不能|为什么)$"
)


def _clean_head(text: str) -> str:
    text = _AT_HEAD.sub("", text).lstrip(_EDGE_CHARS)
    for name in _PERSONA_HEAD:
        if text.startswith("@" + name):
            text = text[len(name) + 1:].lstrip(_EDGE_CHARS)
            break
    for _ in range(5):
        changed = False
        for word in _PERSONA_HEAD + _POLITE_HEAD:
            if text.startswith(word):
                text = text[len(word):].lstrip(_EDGE_CHARS)
                changed = True
        if not changed:
            break
    return text


def _clean_tail(text: str) -> str:
    for _ in range(4):
        before = text
        text = text.strip(_EDGE_CHARS)
        for word in _TAIL_WORDS:
            if text.endswith(word):
                text = text[: -len(word)]
                break
        text = text.rstrip(_TAIL_CHARS)
        text = text.strip(_EDGE_CHARS).strip("《》〈〉<>「」『』\"'“”‘’ ")
        if text == before:
            break
    return text


def _parse_line(line: str) -> tuple[str, str] | None:
    text = _clean_head(line.strip())
    if not text:
        return None
    if text.startswith("点歌"):
        rest = text[2:].lstrip(_EDGE_CHARS)
        match = _QUANT.match(rest)
        if match:
            rest = rest[match.end():]
    elif text.startswith("唱歌"):
        rest = text[2:].lstrip(_EDGE_CHARS)
    elif text.startswith("唱"):
        rest = text[1:].lstrip(_EDGE_CHARS)
        match = _QUANT.match(rest)
        if match:
            rest = rest[match.end():]
    elif text.startswith("来") or text.startswith("放"):
        rest = text[1:].lstrip(_EDGE_CHARS)
        match = re.match(r"^(?:一?首|一?个|一?段|首歌|首|个|段)\s*(.*)$", rest)
        if not match:
            return None
        rest = match.group(1)
    else:
        return None

    rest = _clean_tail(rest)
    if rest in _STOP_NAMES:
        return ("random", "")
    if _QUESTION_TAIL.search(rest):
        return None
    if len(rest) > 30:
        return None
    return ("song", rest)


def parse_sing_command(
    raw: str, default_duration: int = 30
) -> tuple[str, str, int] | None:
    if not raw:
        return None
    for line in str(raw).splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("/", "!")):
            continue
        duration, without_duration = _extract_duration(stripped, default_duration)
        parsed = _parse_line(without_duration)
        if parsed:
            return parsed[0], parsed[1], duration
    return None


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _deep_merge(base: dict, override: dict) -> dict:
    merged = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _norm(text: str) -> str:
    return re.sub(
        r"[\s《》〈〉<>「」『』\"'“”‘’()（）\-—_·.。!！?？,，、:：;；]",
        "",
        str(text),
    ).lower()


def _safe_name(text: str) -> str:
    value = re.sub(r'[\\/:*?"<>|\s]+', "_", str(text)).strip("_")
    return value[:60] or "song"


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------


class DafeiyuSingPlugin(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self._config_path = Path(get_astrbot_config_path()) / CONFIG_FILENAME
        self._conf: dict = copy.deepcopy(DEFAULT_CONFIG)
        self._conf_mtime: int | None = None
        self._session: aiohttp.ClientSession | None = None
        self._tts_warned = False
        self._last_cached: str | None = None

        self._ensure_config()
        self._reload_config(force=True)

    async def initialize(self) -> None:
        self._ensure_dirs()
        self._cleanup_temp()
        logger.info(
            "[唱歌] v2 就绪 | 缓存目录=%s | 默认时长=%ss | 洛琪希TTS=%s",
            self._audio_dir(),
            self._duration("default"),
            "开" if self._tts_enabled() else "关",
        )

    async def terminate(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    # ---------- 配置 ----------

    def _ensure_config(self) -> None:
        try:
            self._config_path.parent.mkdir(parents=True, exist_ok=True)
            if not self._config_path.exists():
                self._config_path.write_text(
                    json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
        except OSError as exc:
            logger.warning("[唱歌] 创建配置失败: %s", exc)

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
            logger.warning("[唱歌] 配置读取失败，继续用上一版: %s", exc)
            return
        if isinstance(raw, dict):
            self._conf = _deep_merge(DEFAULT_CONFIG, raw)
            self._conf_mtime = mtime

    def _ensure_dirs(self) -> None:
        try:
            self._audio_dir().mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.warning("[唱歌] 创建缓存目录失败: %s", exc)

    def _audio_dir(self) -> Path:
        raw = str(self._conf.get("audio_dir") or "sing_audio").strip()
        path = Path(raw)
        if path.is_absolute():
            return path
        if raw.replace("\\", "/").startswith("data/"):
            return Path(get_astrbot_root()) / raw
        return Path(get_astrbot_data_path()) / raw

    def _temp_dir(self) -> Path:
        return Path(get_astrbot_temp_path()) / "dafeiyu_sing"

    def _duration(self, key: str) -> int:
        if key == "default":
            return _as_int(self._conf.get("duration_default"), 30)
        if key == "min":
            return _as_int(self._conf.get("duration_min"), 5)
        return _as_int(self._conf.get("duration_max"), 60)

    # ---------- 入口 ----------

    @filter.event_message_type(filter.EventMessageType.ALL, priority=90)
    async def on_sing(self, event: AstrMessageEvent):
        if "aiocqhttp" not in str(event.get_platform_name() or ""):
            return
        self._reload_config()
        if not self._conf.get("enabled", True):
            return
        default = self._duration("default")
        parsed = parse_sing_command(event.message_str or "", default)
        if parsed is None:
            return
        mode, song, duration = parsed
        duration = max(self._duration("min"), min(self._duration("max"), duration))

        event.stop_event()
        path: Path | None = None
        try:
            path = await self._get_clip(mode, song, duration)
            if path and await self._send_record(event, path):
                logger.info(
                    "[唱歌] 已发送洛琪希唱段: %s（%ss）", path.name, duration
                )
                return
            logger.warning("[唱歌] 没有可用唱段: mode=%s song=%s", mode, song)
        except Exception:
            logger.exception("[唱歌] 生成唱段失败")
        await self._send_text(event, self._line("failed_lines"))

    async def _get_clip(
        self, mode: str, song: str, duration: int
    ) -> Path | None:
        if mode == "random":
            cached = self._pick_cached(duration)
            if cached:
                return cached
            for title in await self._random_hot_titles():
                built = await self._build_cached(title, duration)
                if built:
                    return built
            for title in [
                str(item).strip()
                for item in (self._conf.get("fallback_songs") or [])
                if str(item).strip()
            ]:
                built = await self._build_cached(title, duration)
                if built:
                    return built
            return None
        return await self._build_cached(song, duration)

    def _cache_path(self, song: str, duration: int) -> Path:
        return self._audio_dir() / f"{_safe_name(song)}_副歌_{duration}s.wav"

    def _pick_cached(self, duration: int) -> Path | None:
        try:
            files = [
                path
                for path in self._audio_dir().iterdir()
                if path.is_file() and CACHE_RE.match(path.name)
            ]
        except OSError:
            return None
        if not files:
            return None
        exact = [path for path in files if path.name.endswith(f"_{duration}s.wav")]
        if not exact:
            return None
        pool = [path for path in exact if path.name != self._last_cached] or exact
        chosen = random.choice(pool)
        self._last_cached = chosen.name
        return chosen

    async def _build_cached(self, song: str, duration: int) -> Path | None:
        cache = self._cache_path(song, duration)
        if cache.is_file() and cache.stat().st_size > 2048:
            logger.info("[唱歌] 命中缓存: %s", cache.name)
            return cache
        return await self._build_clip(song, duration)

    # ---------- 副歌定位 + 洛琪希清唱 ----------

    async def _build_clip(self, song: str, duration: int) -> Path | None:
        songs = await self._search_songs(song)
        cfg = self._conf.get("netease", {})
        max_candidates = max(1, _as_int(cfg.get("max_candidates"), 5))
        max_bytes = max(1, _as_int(cfg.get("max_audio_mb"), 12)) * 1024 * 1024
        audio_template = str(
            cfg.get("outer_url_template")
            or "https://music.163.com/song/media/outer/url?id={id}.mp3"
        )

        for info in songs[:max_candidates]:
            sid = _as_int(info.get("id"), 0)
            if sid <= 0:
                continue
            lrc = await self._fetch_lrc(sid)
            lines = self._parse_lrc(lrc)
            if not lines:
                continue
            total_seconds = _as_float(info.get("duration"), 0) / 1000.0
            start = self._find_chorus_start(lines, total_seconds, duration)
            audio: bytes | None = None
            if bool(cfg.get("energy_tune", True)):
                audio = await self._download_audio(
                    audio_template.format(id=sid), max_bytes
                )
                if audio:
                    start = await self._energy_tune(audio, start, duration)
            lyrics = self._lyrics_window(lines, start, duration)
            if not lyrics:
                continue
            logger.info(
                "[唱歌] 副歌定位: %s | 起点=%.1fs | 歌词=%s",
                song,
                start,
                lyrics[:60].replace("\n", " "),
            )
            # 双模路由：RVC 在线且配了模型 → 真唱；否则静默降级 GPT-SoVITS 清唱
            if await self._rvc_ready():
                sung: Path | None = None
                try:
                    if audio is None:
                        audio = await self._download_audio(
                            audio_template.format(id=sid), max_bytes
                        )
                    if audio:
                        sung = await self._rvc_cover(song, audio, start, duration)
                except Exception:
                    logger.exception("[唱歌] RVC 真唱异常，回退 TTS")
                if sung:
                    logger.info("[唱歌] RVC 真唱完成: %s", sung.name)
                    return sung
                logger.info("[唱歌] RVC 不可用/失败，回退洛琪希清唱")
            record = await self._tts_record(lyrics)
            if record is None or not record.path:
                continue
            rendered = await self._render_duration(
                Path(record.path), duration, self._cache_path(song, duration)
            )
            if rendered:
                return rendered
        return None

    async def _fetch_lrc(self, song_id: int) -> str:
        cfg = self._conf.get("netease", {})
        url = str(
            cfg.get("lyric_url") or "https://music.163.com/api/song/lyric"
        ).strip()
        if not url:
            return ""
        timeout = aiohttp.ClientTimeout(total=_as_float(cfg.get("timeout"), 15))
        try:
            session = await self._get_session()
            async with session.get(
                url,
                params={"id": song_id, "lv": 1, "kv": 1, "tv": -1},
                headers=NETEASE_HEADERS,
                timeout=timeout,
            ) as resp:
                if resp.status != 200:
                    return ""
                payload = await resp.json(content_type=None)
        except Exception as exc:
            logger.debug("[唱歌] 拉取歌词失败 %s: %r", song_id, exc)
            return ""
        lrc = payload.get("lrc") if isinstance(payload, dict) else None
        return str(lrc.get("lyric") or "") if isinstance(lrc, dict) else ""

    @staticmethod
    def _parse_lrc(lrc: str) -> list[tuple[float, str]]:
        lines: list[tuple[float, str]] = []
        pattern = re.compile(r"^\[(\d{1,2}):(\d{2})(?:[.:](\d{1,3}))?\]\s*(.*)$")
        for raw in str(lrc or "").splitlines():
            match = pattern.match(raw.strip())
            if not match:
                continue
            minutes = int(match.group(1))
            seconds = int(match.group(2))
            fraction = match.group(3) or "0"
            milliseconds = int(fraction.ljust(3, "0")[:3]) if fraction else 0
            text = match.group(4).strip()
            if not text:
                continue
            lines.append((minutes * 60 + seconds + milliseconds / 1000.0, text))
        lines.sort(key=lambda item: item[0])
        return lines

    @staticmethod
    def _find_chorus_start(
        lines: list[tuple[float, str]], total_seconds: float, duration: int
    ) -> float:
        if not lines:
            return 0.0
        total = total_seconds or (lines[-1][0] + duration)
        counts: dict[str, int] = {}
        first_at: dict[str, float] = {}
        for at, text in lines:
            key = _norm(text)
            if len(key) < 4:
                continue
            counts[key] = counts.get(key, 0) + 1
            first_at.setdefault(key, at)
        candidates = [
            (count, first_at[key])
            for key, count in counts.items()
            if count >= 2 and key in first_at
        ]
        if candidates:
            candidates.sort(key=lambda item: (-item[0], item[1]))
            for _, at in candidates:
                if 0.12 * total <= at <= 0.78 * total:
                    return at
            return candidates[0][1]
        return max(0.0, min(total * 0.4, total - duration))

    def _lyrics_window(
        self, lines: list[tuple[float, str]], start: float, duration: int
    ) -> str:
        end = start + duration
        picked = [text for at, text in lines if start - 0.3 <= at < end]
        if not picked:
            picked = [text for at, text in lines if at >= start][:6]
        if not picked:
            return ""
        text = "，".join(picked)
        if len(text) > 220:
            text = text[:220]
        return text

    async def _energy_tune(self, audio: bytes, start: float, duration: int) -> float:
        """在原曲副歌附近找 RMS 最高点，避开静音/低谷。"""
        try:
            import numpy as np
        except Exception:
            return start
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            return start
        self._temp_dir().mkdir(parents=True, exist_ok=True)
        src = self._temp_dir() / f"energy_{uuid.uuid4().hex[:8]}.mp3"
        src.write_bytes(audio)
        base = max(0.0, start - 3.0)
        window = 7.0
        try:
            proc = await asyncio.create_subprocess_exec(
                ffmpeg,
                "-v",
                "error",
                "-ss",
                f"{base:.3f}",
                "-t",
                f"{window:.3f}",
                "-i",
                str(src),
                "-f",
                "f32le",
                "-ac",
                "1",
                "-ar",
                "16000",
                "pipe:1",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except Exception:
                    pass
                await proc.wait()
                logger.debug("[唱歌] 能量分析超时，已终止 ffmpeg")
                return start
            if proc.returncode != 0 or not stdout:
                return start
            samples = np.frombuffer(stdout, dtype=np.float32)
            frame = 4000  # 0.25s
            if samples.size < frame:
                return start
            usable = samples[: samples.size // frame * frame].reshape(-1, frame)
            rms = np.sqrt(np.mean(np.square(usable), axis=1))
            best = int(np.argmax(rms))
            tuned = base + best * 0.25
            if abs(tuned - start) <= 5.0 and tuned >= 0:
                if abs(tuned - start) > 0.4:
                    logger.info(
                        "[唱歌] 能量微调副歌起点: %.1fs -> %.1fs", start, tuned
                    )
                return tuned
        except Exception as exc:
            logger.debug("[唱歌] 能量分析失败: %r", exc)
        finally:
            try:
                src.unlink()
            except OSError:
                pass
        return start

    async def _render_duration(
        self, src: Path, duration: int, out: Path
    ) -> Path | None:
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            logger.warning("[唱歌] 缺少 ffmpeg，无法裁剪")
            return None
        try:
            out.parent.mkdir(parents=True, exist_ok=True)
            tmp = out.with_suffix(".wav.tmp")
            fade_start = max(0.0, duration - 0.6)
            proc = await asyncio.create_subprocess_exec(
                ffmpeg,
                "-v",
                "error",
                "-y",
                "-stream_loop",
                "-1",
                "-i",
                str(src),
                "-t",
                str(duration),
                "-ar",
                "32000",
                "-ac",
                "1",
                "-c:a",
                "pcm_s16le",
                "-af",
                f"afade=t=out:st={fade_start:.2f}:d=0.6",
                "-f",
                "wav",
                str(tmp),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                _, stderr = await asyncio.wait_for(proc.communicate(), timeout=60)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except Exception:
                    pass
                await proc.wait()
                logger.warning("[唱歌] 渲染唱段超时，已终止 ffmpeg")
                return None
            if proc.returncode != 0:
                logger.warning(
                    "[唱歌] 渲染唱段失败: %s",
                    (stderr or b"").decode("utf-8", "ignore")[:200],
                )
                return None
            if tmp.stat().st_size < 2048:
                return None
            tmp.replace(out)
            logger.info("[唱歌] 已缓存洛琪希唱段: %s", out.name)
            return out
        except Exception as exc:
            logger.warning("[唱歌] 渲染唱段异常: %r", exc)
            return None

    # ---------- 热歌 / 网易云 ----------

    async def _random_hot_titles(self) -> list[str]:
        cfg = self._conf.get("netease", {})
        url = str(
            cfg.get("playlist_url") or "https://music.163.com/api/playlist/detail"
        ).strip()
        playlist_id = _as_int(self._conf.get("hot_chart_id"), 3778678)
        if not url:
            return []
        timeout = aiohttp.ClientTimeout(total=_as_float(cfg.get("timeout"), 15))
        try:
            session = await self._get_session()
            async with session.get(
                url,
                params={"id": playlist_id},
                headers=NETEASE_HEADERS,
                timeout=timeout,
            ) as resp:
                if resp.status != 200:
                    return []
                payload = await resp.json(content_type=None)
            tracks = (
                payload.get("playlist", {}).get("tracks", [])
                if isinstance(payload, dict)
                else []
            )
            titles = [
                str(track.get("name") or "").strip()
                for track in tracks[:30]
                if isinstance(track, dict) and track.get("name")
            ]
            random.shuffle(titles)
            return titles[:5]
        except Exception as exc:
            logger.debug("[唱歌] 拉取热歌榜失败: %r", exc)
            return []

    async def _search_songs(self, keyword: str) -> list[dict]:
        cfg = self._conf.get("netease", {})
        url = str(cfg.get("search_url") or "").strip()
        if not url or not keyword:
            return []
        timeout = aiohttp.ClientTimeout(total=_as_float(cfg.get("timeout"), 15))
        params = {
            "s": keyword,
            "type": 1,
            "offset": 0,
            "limit": 10,
            "total": "true",
        }
        try:
            session = await self._get_session()
            async with session.get(
                url, params=params, headers=NETEASE_HEADERS, timeout=timeout
            ) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"HTTP {resp.status}")
                payload = await resp.json(content_type=None)
        except Exception as exc:
            logger.warning("[唱歌] 网易云搜索失败（%s）: %r", keyword, exc)
            return []
        result = payload.get("result") if isinstance(payload, dict) else None
        songs = result.get("songs") if isinstance(result, dict) else None
        if not isinstance(songs, list):
            return []
        min_score = _as_int(cfg.get("min_score"), 20)
        return self._rank_songs(
            [song for song in songs if isinstance(song, dict)], keyword, min_score
        )

    @staticmethod
    def _rank_songs(
        songs: list[dict], keyword: str, min_score: float = 0
    ) -> list[dict]:
        key = _norm(keyword)

        def score(song: dict) -> float:
            name = _norm(song.get("name") or "")
            artists = _norm(
                "/".join(
                    str(artist.get("name") or "")
                    for artist in (song.get("artists") or [])
                )
            )
            value = 0.0
            if name == key:
                value += 100
            elif key and key in name:
                value += 50
            elif name and name in key:
                value += 30
            if artists and artists in key:
                value += 40
            if re.search(
                r"伴奏|纯音乐|钢琴|吉他|dj|remix|片段|铃声|翻自|cover",
                str(song.get("name") or ""),
                re.I,
            ):
                value -= 60
            value -= abs(len(name) - len(key)) * 0.5
            return value

        ranked = sorted(songs, key=score, reverse=True)
        seen: set = set()
        unique: list[dict] = []
        for song in ranked:
            if min_score and score(song) < min_score:
                continue
            sid = song.get("id")
            if sid in seen:
                continue
            seen.add(sid)
            unique.append(song)
        return unique

    async def _download_audio(self, url: str, max_bytes: int) -> bytes | None:
        cfg = self._conf.get("netease", {})
        timeout = aiohttp.ClientTimeout(total=_as_float(cfg.get("timeout"), 15))
        try:
            session = await self._get_session()
            async with session.get(
                url,
                headers=NETEASE_HEADERS,
                timeout=timeout,
                allow_redirects=True,
            ) as resp:
                if resp.status != 200:
                    return None
                if str(resp.url).rstrip("/").endswith("/404"):
                    return None
                content_type = (resp.headers.get("Content-Type") or "").lower()
                if "text/html" in content_type:
                    return None
                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.content.iter_chunked(64 * 1024):
                    total += len(chunk)
                    if total > max_bytes:
                        return None
                    chunks.append(chunk)
        except Exception:
            return None
        if total < MIN_AUDIO_BYTES:
            return None
        return b"".join(chunks)

    # ---------- RVC 真唱（预埋，台式机）----------

    def _rvc_cfg(self) -> dict[str, Any]:
        return {
            "enabled": bool(self._conf.get("rvc_enabled", True)),
            "api_url": str(self._conf.get("rvc_api_url") or "").strip(),
            "model": str(self._conf.get("rvc_model_name") or "").strip(),
            "pitch": _as_int(self._conf.get("rvc_pitch"), 0),
            "probe_timeout": max(
                0.3, _as_float(self._conf.get("rvc_probe_timeout"), 1.5)
            ),
            "timeout": max(10.0, _as_float(self._conf.get("rvc_timeout"), 180)),
            "f0_method": str(self._conf.get("rvc_f0_method") or "rmvpe"),
            "index_rate": _as_float(self._conf.get("rvc_index_rate"), 0.75),
            "protect": _as_float(self._conf.get("rvc_protect"), 0.33),
            "vocal_gain": _as_float(self._conf.get("rvc_vocal_gain"), 1.0),
            "inst_gain": _as_float(self._conf.get("rvc_inst_gain"), 0.9),
        }

    async def _rvc_ready(self) -> str | None:
        """1.5 秒 TCP 探测；容器内自动尝试 host.docker.internal，全失败即降级。"""
        cfg = self._rvc_cfg()
        if not cfg["enabled"] or not cfg["model"] or not cfg["api_url"]:
            return None
        try:
            parts = urlsplit(cfg["api_url"])
            hostname = parts.hostname or ""
            port = parts.port or (443 if parts.scheme == "https" else 80)
        except ValueError:
            return None
        targets = [(hostname, port)]
        if hostname in {"127.0.0.1", "localhost"}:
            targets.append(("host.docker.internal", port))
        for host, target_port in targets:
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(host, target_port),
                    cfg["probe_timeout"],
                )
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass
                base = cfg["api_url"].rstrip("/")
                if host == "host.docker.internal":
                    base = urlunsplit(
                        (
                            parts.scheme,
                            f"host.docker.internal:{target_port}",
                            parts.path,
                            parts.query,
                            parts.fragment,
                        )
                    ).rstrip("/")
                logger.info("[唱歌] RVC 在线：%s（模型 %s）", base, cfg["model"])
                return base
            except Exception:
                continue
        logger.info("[唱歌] RVC 端口未就绪，自动降级洛琪希 TTS")
        return None

    async def _ffmpeg_run(self, args: list[str], timeout: float = 150) -> bool:
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            return False
        try:
            proc = await asyncio.create_subprocess_exec(
                ffmpeg,
                "-v",
                "error",
                "-y",
                *args,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except Exception:
                    pass
                await proc.wait()
                logger.warning("[唱歌] ffmpeg 超时（%.0fs），已终止", timeout)
                return False
            if proc.returncode != 0:
                logger.debug(
                    "[唱歌] ffmpeg 失败: %s",
                    (stderr or b"").decode("utf-8", "ignore")[:200],
                )
                return False
            return True
        except Exception as exc:
            logger.debug("[唱歌] ffmpeg 异常: %r", exc)
            return False

    async def _rvc_infer(
        self, base: str, vocal: Path, cfg: dict[str, Any]
    ) -> bytes | None:
        session = await self._get_session()
        timeout = aiohttp.ClientTimeout(total=cfg["timeout"])
        payload = vocal.read_bytes()
        for url in (f"{base}/infer", f"{base}/api/infer"):
            try:
                form = aiohttp.FormData()
                form.add_field("model_name", cfg["model"])
                form.add_field("pitch", str(cfg["pitch"]))
                form.add_field("f0_method", cfg["f0_method"])
                form.add_field("index_rate", str(cfg["index_rate"]))
                form.add_field("protect", str(cfg["protect"]))
                form.add_field("filter_radius", "3")
                form.add_field("resample_sr", "0")
                form.add_field("rms_mix_rate", "0.25")
                form.add_field(
                    "audio", payload, filename="vocal.wav", content_type="audio/wav"
                )
                async with session.post(url, data=form, timeout=timeout) as resp:
                    if resp.status != 200:
                        continue
                    ctype = resp.headers.get("Content-Type", "")
                    body = await resp.read()
                    if "audio" in ctype or body[:4] == b"RIFF":
                        if len(body) > 4096:
                            logger.info("[唱歌] RVC 推理命中: %s", url)
                            return body
                        continue
                    try:
                        info = json.loads(body.decode("utf-8", "ignore"))
                    except Exception:
                        continue
                    audio = info.get("audio") or info.get("data")
                    if isinstance(audio, str) and len(audio) > 500:
                        try:
                            return base64.b64decode(audio)
                        except Exception:
                            pass
                    link = info.get("audio_url") or info.get("url")
                    if isinstance(link, str) and link.startswith("http"):
                        async with session.get(link, timeout=timeout) as r2:
                            got = await r2.read()
                            if len(got) > 4096:
                                return got
            except Exception as exc:
                logger.debug("[唱歌] RVC 接口失败 %s: %r", url, exc)
        return None

    async def _rvc_cover(
        self, song: str, audio: bytes, start: float, duration: int
    ) -> Path | None:
        """副歌切片 → ffmpeg 中置声道分离人声/伴奏 → RVC 换声 → 混音 → 成片。"""
        cfg = self._rvc_cfg()
        base = await self._rvc_ready()
        if not base or not audio:
            return None
        out = self._audio_dir() / f"{_safe_name(song)}_RVC_{duration}s.wav"
        if out.is_file() and out.stat().st_size > 4096:
            logger.info("[唱歌] 命中 RVC 缓存: %s", out.name)
            return out
        work = self._temp_dir() / f"rvc_{uuid.uuid4().hex[:8]}"
        try:
            work.mkdir(parents=True, exist_ok=True)
            raw = work / "seg.mp3"
            raw.write_bytes(audio)
            vocal = work / "vocal.wav"
            inst = work / "inst.wav"
            if not await self._ffmpeg_run(
                [
                    "-ss", f"{max(0.0, start):.3f}", "-t", f"{duration + 0.5}",
                    "-i", str(raw), "-af", "pan=mono|c0=0.5*c0+0.5*c1",
                    "-ar", "40000", "-ac", "1", str(vocal),
                ]
            ):
                return None
            if not await self._ffmpeg_run(
                [
                    "-ss", f"{max(0.0, start):.3f}", "-t", f"{duration + 0.5}",
                    "-i", str(raw), "-af", "pan=stereo|c0=c0-c1|c1=c1-c0",
                    "-ar", "44100", "-ac", "2", str(inst),
                ]
            ):
                return None
            converted = await self._rvc_infer(base, vocal, cfg)
            if not converted:
                return None
            conv = work / "conv.wav"
            conv.write_bytes(converted)
            fade = max(0.0, duration - 0.6)
            out.parent.mkdir(parents=True, exist_ok=True)
            tmp = out.with_suffix(".wav.tmp")
            mixed = await self._ffmpeg_run(
                [
                    "-i", str(conv), "-i", str(inst),
                    "-filter_complex",
                    (
                        f"[0:a]volume={cfg['vocal_gain']:.2f}[v];"
                        f"[1:a]volume={cfg['inst_gain']:.2f}[i];"
                        f"[v][i]amix=inputs=2:duration=longest:dropout_transition=0,"
                        f"afade=t=out:st={fade:.2f}:d=0.6"
                    ),
                    "-t", str(duration), "-ar", "32000", "-ac", "1",
                    "-c:a", "pcm_s16le", str(tmp),
                ]
            )
            if not mixed or not tmp.is_file() or tmp.stat().st_size < 4096:
                return None
            tmp.replace(out)
            logger.info("[唱歌] 已缓存 RVC 真唱: %s", out.name)
            return out
        except Exception as exc:
            logger.warning("[唱歌] RVC 真唱异常: %r", exc)
            return None
        finally:
            shutil.rmtree(work, ignore_errors=True)

    # ---------- TTS ----------

    def _tts_enabled(self) -> bool:
        return self._clone_enabled() or bool((self._conf.get("local_gpu_tts") or {}).get("enabled"))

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

    # ---------- 云端活人感 TTS / 零样本声音克隆 ----------

    def _clone_cfg(self) -> dict[str, Any]:
        return self._conf.get("voice_clone_mode") or {}

    def _clone_enabled(self) -> bool:
        cfg = self._clone_cfg()
        return bool(cfg.get("enabled")) and bool(str(cfg.get("api_url") or "").strip())

    def _clone_ref_audio(self) -> Path | None:
        """参考干声：优先 ref_audio_file；否则取 models/ref_audio 下第一段音频。"""
        cfg = self._clone_cfg()
        exts = {".wav", ".mp3", ".m4a", ".flac", ".ogg", ".aac"}
        raw = str(cfg.get("ref_audio_file") or "").strip()
        if raw:
            p = Path(raw)
            if not p.is_absolute():
                p = PLUGIN_DIR / raw
            if p.is_file():
                return p
        root = Path(str(cfg.get("ref_audio_dir") or "models/ref_audio"))
        if not root.is_absolute():
            root = PLUGIN_DIR / root
        if root.is_dir():
            for f in sorted(root.iterdir()):
                if f.is_file() and f.suffix.lower() in exts:
                    return f
        return None

    @staticmethod
    def _humanize_text(text: str, max_chars: int = 220) -> str:
        """去 markdown/表情、长句断句、补停顿标点，让克隆音听起来像在换气。"""
        t = re.sub(r"[*_`#>\[\]【】]", "", str(text or ""))
        t = re.sub(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", "", t)
        t = re.sub(r"\s+", " ", t).strip()
        t = t.replace("……", "，").replace("...", "，").replace("…", "，")
        t = re.sub(r"[，,]{2,}", "，", t)
        parts = re.split(r"(?<=[。！？!?；;])", t)
        chunks: list[str] = []
        for seg in [p.strip() for p in parts if p.strip()]:
            while len(seg) > 28:
                cut = max(seg.rfind("，", 0, 28), seg.rfind(" ", 0, 28), 26)
                if cut <= 4:
                    cut = 28
                chunks.append(seg[: cut + 1].strip())
                seg = seg[cut + 1 :].strip()
            if seg:
                chunks.append(seg)
        out = ""
        for c in chunks:
            if out and len(out) + len(c) > max_chars:
                break
            out += c + ("" if c[-1] in "。！？!?；;，," else "，")
        out = out.rstrip("，")
        if out and out[-1] not in "。！？!?；;…":
            out += "。"
        return out[:max_chars]

    async def _tts_clone_record(self, text: str) -> Record | None:
        if not self._clone_enabled():
            return None
        cfg = self._clone_cfg()
        ref = self._clone_ref_audio()
        clean = self._humanize_text(text, int(_as_float(cfg.get("max_chars"), 220)))
        if not clean:
            return None
        provider = str(cfg.get("provider") or "breeze").lower()
        base = str(cfg.get("api_url") or "").rstrip("/")
        key = str(cfg.get("api_key") or "")
        headers = {"Content-Type": "application/json"}
        if key:
            if provider in {"breeze", "elevenlabs"}:
                headers["xi-api-key"] = key
            else:
                headers["Authorization"] = f"Bearer {key}"
        timeout = aiohttp.ClientTimeout(total=_as_float(cfg.get("timeout"), 60))
        try:
            session = await self._get_session()
            if provider in {"breeze", "elevenlabs"}:
                voice = str(cfg.get("voice_id") or "21m00Tcm4TlvDq8ikWAM")
                url = f"{base}/v1/text-to-speech/{voice}?output_format=mp3_44100_128"
                payload = {
                    "text": clean,
                    "model_id": str(cfg.get("model") or "eleven_multilingual_v2"),
                    "voice_settings": {
                        "stability": _as_float(cfg.get("stability"), 0.45),
                        "similarity_boost": _as_float(cfg.get("similarity_boost"), 0.8),
                        "style": _as_float(cfg.get("style"), 0.35),
                        "use_speaker_boost": bool(cfg.get("speaker_boost", True)),
                    },
                }
                suffix = ".mp3"
            elif provider == "fish":
                if ref is None:
                    raise RuntimeError("fish 需要 models/ref_audio 下的参考干声")
                import base64 as _b64

                url = f"{base}/v1/tts"
                payload = {
                    "text": clean,
                    "reference_audio": _b64.b64encode(ref.read_bytes()).decode(),
                    "format": "wav",
                }
                suffix = ".wav"
            else:
                url = f"{base}/audio/speech" if base.endswith("/v1") else f"{base}/v1/audio/speech"
                payload = {
                    "model": str(cfg.get("model") or "tts-1"),
                    "voice": str(cfg.get("voice_id") or "alloy"),
                    "input": clean,
                    "speed": _as_float(cfg.get("speed"), 1.0),
                    "response_format": "mp3",
                }
                suffix = ".mp3"

            async with session.post(url, json=payload, headers=headers, timeout=timeout) as resp:
                if resp.status != 200:
                    err_txt = (await resp.text())[:200]
                    raise RuntimeError(f"HTTP {resp.status}: {err_txt}")
                data = await resp.read()
            if not data or len(data) < 1500:
                raise ValueError(f"音频过短: {len(data) if data else 0}")
            self._temp_dir().mkdir(parents=True, exist_ok=True)
            out = self._temp_dir() / f"clone_{uuid.uuid4().hex[:8]}{suffix}"
            out.write_bytes(data)
            logger.info("[唱歌] 语音克隆命中: %s -> %s", provider, out.name)
            return Record.fromFileSystem(str(out))
        except Exception as exc:
            if not getattr(self, "_clone_warned", False):
                self._clone_warned = True
                logger.warning("[唱歌] 语音克隆失败，回退本地 TTS: %r", exc)
            return None

    async def _tts_record(self, text: str) -> Record | None:
        cloned = await self._tts_clone_record(text)
        if cloned is not None:
            return cloned
        cfg = self._conf.get("local_gpu_tts") or {}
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
        timeout = aiohttp.ClientTimeout(total=_as_float(cfg.get("timeout"), 60))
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
                    logger.info("[唱歌] 洛琪希 TTS 命中: %s", base_url)
                    break
            except Exception as exc:
                last_error = exc
        try:
            if data is None:
                raise RuntimeError(f"TTS 不可用: {last_error!r}")
            if len(data) < 2000:
                raise ValueError(f"音频过短: {len(data)}")
            self._temp_dir().mkdir(parents=True, exist_ok=True)
            out = self._temp_dir() / f"tts_{uuid.uuid4().hex[:8]}.wav"
            out.write_bytes(data)
            return Record.fromFileSystem(str(out))
        except Exception as exc:
            if not self._tts_warned:
                self._tts_warned = True
                logger.warning("[唱歌] 洛琪希 TTS 失败: %r", exc)
            return None

    # ---------- 发送 ----------

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=30)
            )
        return self._session

    async def _send_record(self, event: AstrMessageEvent, path: Path) -> bool:
        try:
            await event.send(
                MessageChain(chain=[Record.fromFileSystem(str(path))])
            )
            return True
        except Exception as exc:
            logger.warning("[唱歌] 发送语音失败: %r", exc)
            return False

    async def _send_text(self, event: AstrMessageEvent, text: str) -> bool:
        try:
            await event.send(MessageChain(chain=[Plain(str(text))]))
            return True
        except Exception as exc:
            logger.warning("[唱歌] 发送失败提示失败: %r", exc)
            return False

    def _line(self, key: str) -> str:
        lines = self._conf.get(key) or DEFAULT_CONFIG.get(key) or [""]
        return random.choice(lines) if isinstance(lines, list) and lines else ""

    def _cleanup_temp(self) -> None:
        keep_hours = _as_float(self._conf.get("temp_keep_hours"), 6)
        if keep_hours <= 0:
            return
        directory = self._temp_dir()
        if not directory.exists():
            return
        deadline = time.time() - keep_hours * 3600
        for path in directory.iterdir():
            try:
                if path.is_file() and path.stat().st_mtime < deadline:
                    path.unlink()
            except OSError:
                continue
