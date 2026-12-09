# 大肥鱼·唱歌 v2.1（astrbot_plugin_dafeiyu_sing）

> 2026-12-09 重构：静音加载、拒绝原唱、LRC 副歌定位、洛琪希声线清唱缓存。
> 2026-12-09 v2.1.0：新增 RVC 显卡真唱，与本地 GPT-SoVITS 双模自动切换/降级。

## 触发与时长

| 用户说 | 行为 |
|---|---|
| `唱首歌` / `唱两句` / `唱歌` | 默认 30 秒；优先随机本地洛琪希唱段缓存 |
| `唱30s` / `唱20秒` / `唱一分钟` | 指定时长（5–60 秒），未指定歌名则走热歌/缓存 |
| `唱一首晴天30s` / `唱起风了20秒` | 指定歌名 + 时长 |
| `唱起风了30s只唱副歌` | 同上；“副歌/高潮/片段”等词会被忽略 |

**没有任何前置台词**：触发后静默搜索、定位、合成、裁剪，音频完全就绪后
只发一条 `Record` 语音条。失败时才发一句简短提示。

**绝不发送原唱**：网易云下载的原曲只用于歌词/能量分析，分析完立即删除；
发出去的永远是洛琪希声线处理后的 WAV。

## 副歌定位

1. 拉取网易云 LRC，解析时间戳；
2. 找重复出现的歌词句（副歌常重复），取第一个落在全曲 12%–78% 的重复句起点；
3. 没有重复句时，回退到全曲 40% 的黄金分割位；
4. 下载原曲做 7 秒窗口 RMS 能量分析（ffmpeg + numpy），在候选点 ±3 秒内
   找响度最高点，避开静音/低谷；
5. 取该时间窗内的歌词，交给 GPT-SoVITS 洛琪希 TTS 合成清唱。

## 缓存

成品命名：

```text
<歌名>_副歌_<时长>s.wav
```

例如 `起风了_副歌_30s.wav`、`起风了_副歌_20s.wav`，存放在
`sing_audio\`。点同名同时长直接秒出语音条。

`唱首歌` 未指定歌名时，先随机抽本地 `*_副歌_*s.wav`；缓存不足时从网易云
热歌榜（默认 playlist `3778678`）随机取 5 首候选，逐首尝试。

## 双模：RVC 显卡真唱 / 洛琪希清唱（自动切换）

副歌切片完成后按顺序判定，**任一步失败都静默降级，不报错、不打断**：

1. `rvc_enabled=true` 且 `rvc_model_name` 非空 → 用 **1.5 秒**探测 `rvc_api_url`；
2. 端口通 → 原曲切片 → ffmpeg 中置声道分离人声/伴奏 → RVC `/infer`（或 `/api/infer`）换声 → 伴奏混音 + 0.6s 淡出，产出带旋律的真唱，缓存为 `<歌名>_RVC_<时长>s.wav`；
3. 端口不通 / 未配模型 / 推理失败 → 回落 `local_gpu_tts`（GPT-SoVITS `:9880`）念唱，缓存为 `<歌名>_副歌_<时长>s.wav`。

| 配置键 | 默认 | 说明 |
|---|---|---|
| `rvc_enabled` | true | 总开关；无显卡机器保持 true 也无害 |
| `rvc_api_url` | `http://127.0.0.1:7865` | 容器内自动回退 `host.docker.internal` |
| `rvc_model_name` | `""` | **留空即关闭真唱**，直接走 TTS |
| `rvc_pitch` | 0 | 男声翻唱一般 +12，女声 0 |
| `rvc_probe_timeout` / `rvc_timeout` | 1.5 / 180 | 探测与推理超时（秒） |

本机（笔记本，无独立显卡）保持 `rvc_model_name=""`，实测 1.5 秒内探测失败并降级，日志仅一条 `[唱歌] RVC 端口未就绪，自动降级洛琪希 TTS`，无 Traceback。

`local_gpu_tts` 指向 `voice_models/roxy/roxy_ref.wav` 与
`http://127.0.0.1:9880`，插件先试 `127.0.0.1`，容器内自动回退
`http://host.docker.internal:9880`。**任何模式下都不会发送原唱。**

## 配置要点

| 键 | 默认 | 说明 |
|---|---|---|
| `duration_default` | 30 | 未指定时长 |
| `duration_min` / `duration_max` | 5 / 60 | 时长夹取范围 |
| `netease.energy_tune` | true | RMS 能量微调副歌起点 |
| `netease.max_candidates` | 5 | 每首歌最多试几个搜索结果 |
| `hot_chart_id` | 3778678 | 网易云热歌榜 |
| `temp_keep_hours` | 6 | 临时文件保留 |

## 目录

- 源码：`astrbot-data/plugins/astrbot_plugin_dafeiyu_sing/`
- 缓存：`astrbot-data/sing_audio/`
- 配置：`astrbot-data/config/sing_config.json`
- 试听样本：`astrbot-data/sing_audio/roxy_test.wav`（TTS 试听，不是歌曲缓存）
