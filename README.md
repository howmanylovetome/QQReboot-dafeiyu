# 大肥鱼 QQ 陪伴机器人 · 开源版

> **AstrBot（大脑）+ NapCat（QQ 协议端）+ 6 个原创插件**，跑在 Windows + Docker Desktop 上。
> **零硬编码**：装到哪个盘、哪个目录都行，脚本会按你给的路径生成 `docker-compose.yml`。
> **AI 可接管**：把本仓库链接丢给你的 AI 编程助手，它会先核对清单再全自动部署。

---

## 📋 部署前信息确认清单（先答完这 7 条，再动手）

| # | 要确认的事 | 你要提供什么 | 不提供的后果 |
|---|---|---|---|
| 1 | **自定义安装目录** | 一个可写的绝对路径，例如 `E:\bots\dafeiyu`（推荐空目录） | 安装脚本会提示你输入；直接回车 = 用当前目录 |
| 2 | **小号 QQ** | 能扫码登录的 QQ 号，**密码一定留空** | 登录不上，机器人收不到任何消息 |
| 3 | **大模型 API Key** | DeepSeek / OpenAI 兼容 Key。长期记忆另需向量模型（如 `bge-m3`），看图另需 VL 模型 | 机器人能上线，但不会说话 |
| 4 | **显卡 / RVC 真唱开关** | 有没有 NVIDIA 显卡？要不要开 RVC 换声真唱 | 默认关闭，自动走清唱，**不报错** |
| 5 | **自备 `.pth / .index` 模型** | 想真唱必须自己有 RVC 模型；洛琪希声线需 GPT-SoVITS 权重 + 参考音频 | 模型体积大且涉及版权，**不进仓库**，没有就只清唱 |
| 6 | **参考干声（可选）** | 5~15 秒纯人声片段（无 BGM），放进 `plugins\astrbot_plugin_dafeiyu_sing\models\ref_audio\`；想开云端克隆再给 Breeze / ElevenLabs / Fish 的 Key | 不影响跑通，只影响音色像不像 |
| 7 | **Docker Desktop** | 已安装并能正常启动 | 两个容器都起不来 |

> **一句话给普通用户**：你不需要会用命令行。把这行仓库地址发给你的 AI 编程助手（DeepSeek / Claude Code / 豆包 / Cursor 都行），说「照 README 和 AGENT_INSTALL.md 帮我装一个」，它会先逐条问你上面 7 项，确认后再全自动完成部署。
>
> **版本提示**：新机请按 `main` 或标签 `v1.1.1` 部署；`v1.0.0` / `v1.1.0` 不含看门狗防风控修复，不建议用于新部署。

---

## 🚀 快速开始（3 步）

```powershell
git clone https://github.com/howmanylovetome/QQReboot-dafeiyu.git
cd QQReboot-dafeiyu
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\install_dafeiyu.ps1 -InstallDir "E:\bots\dafeiyu"
```

安装脚本会做这些事（全程无写死路径）：

1. 建好 `astrbot-data / napcat / qr / voice_engine` 目录结构；
2. 把 6 个插件复制进 `astrbot-data\plugins`；
3. 生成 `.env`、`docker-compose.yml`（挂载路径 = 你的 `-InstallDir`）、`start_dafeiyu.bat`；
4. 生成 `start-bot.ps1` / `watchdog.ps1` 两个守护脚本（自动定位它们所在目录，不认死盘符）；
5. 打印下一步：填 Key → `docker load` NapCat 镜像 → 扫一次码。

> 重复运行安装器默认会先备份并保留已有的 `*_config.json`、`*_state.json`、`data/`、`.env` 与 `docker-compose.yml`；只有显式加 `-Force` 才允许重置这些内容。

> 不想用命令行？也可以只把仓库下载下来，然后对 AI 说："读 AGENT_INSTALL.md，逐条问我，然后装。"

## 🎭 6 个插件

| 插件 | 版本 | 玩法 | 怎么触发 |
|---|---|---|---|
| **sing** | v2.1.0 | 网易云搜歌 → LRC 定位副歌 → 洛琪希声线清唱 → 只发一条语音 | `唱首歌`、`唱一首晴天30s`、`唱起风了30s只唱副歌` |
| **life** | v1.1.0 | 遇到好梗 / 斗嘴赢 / 聊唱歌 / 情绪波动时，随机发空间、改签名、换头像；**新增外部节律 + 概率掷骰自主意识**：按午饭/深夜/周末加权，25~60 分钟掷一次骰，决定要不要主动冒泡 | 全自动；手动：`换个头像`、`发条空间`、`刷抖音`、`生活系统状态` |
| **interact** | v1.0.0 | 戳一戳多态回戳、群聊护短插话、看图吐槽；**新增省 Token 群聊门禁**（本地正则+冷却打分，达标才调 LLM）与**语义表情包库** | 直接戳头像；群里有人怼主人时可能插话；回复表情发 `收表情包 happy` |
| **bond** | v1.0.0 | 好感度 / 心情值 / 关系阶段 + 大小姐秘密手账；**新增节律驱动的心情微调与决策留痕**（不主动发消息，避免和 life 抢话） | `查看好感度`、`秘密档案`、`写篇秘密日记`、`偷看日记` |
| **radio** | v1.0.0 | 天气问候、深夜查岗催睡、睡前微小说、B站新番安利 | `讲个睡前故事`、`来段小电台`、`最近有什么新番` |
| **surf** | v1.0.0 | 群友甩 B 站/抖音链接 → 解析标题、简介、热评后锐评；指令抓热榜挑一条分享。只在触发时联网 | 直接发链接；`刷B站`、`刷抖音`、`刷视频`、`B站热榜`、`抖音热点` |

## ⚙️ 新增可调开关（都在对应插件目录的 `*_config.json` 里，改完自动热读）

| 开关 | 默认 | 作用 |
|---|---|---|
| `autonomy.enabled` | `true` | 生活插件自主冒泡总开关；关掉就退回纯事件驱动 |
| `autonomy.base_chance` | `0.35` | 基础开口概率，实际概率 = 基础 × 节律权重（午饭 1.35 / 深夜 1.5 / 上班 0.7 / 周末 ×1.2） |
| `autonomy.min_interval_min` / `max_interval_min` | `25 / 60` | 两次掷骰的随机间隔，禁止整点死板触发 |
| `autonomy.daily_max` | `6` | 每天最多主动开口次数 |
| `autonomy.quiet_start` / `quiet_end` | `01:30 / 07:30` | 静默时段，掷到也不说话 |
| `gate.enabled` | `true` | 群聊接话门禁；只对没 @ 的普通消息生效 |
| `gate.min_score` | `6` | 本地打分阈值，低于它连模型都不调 |
| `gate.cooldown_minutes` / `daily_max` | `10 / 5` | 每个群冷却与每日上限，防刷屏烧额度 |
| `gate.reply_chance` | `0.55` | 过线后还要再掷一次，避免每句都接 |

决策留痕：`plugins\astrbot_plugin_dafeiyu_life\data\autonomy_log.json`（bond 同名文件，`scope: bond`），每条都带权重、概率、掷骰结果与简短理由，最多保留 200 条。

看门狗：`scripts\watchdog.ps1` 升级为**心跳探测 + 分级恢复**，计划任务每 5 分钟以 `-Once` 单实例运行一轮（内置互斥锁，避免无限循环进程堆积），每轮检查 网络 → 引擎 → 容器 → healthcheck → WebSocket(6199/0x1837)，事件写 `logs\watchdog-events.jsonl`。检测到 WS 离线且 NapCat 日志出现二维码、扫码或登录失效特征时，会自动在安装目录创建 `.need_verify`，此后只记录提醒日志、不再重启 NapCat；人工扫码成功后删除 `.need_verify`（WS 恢复在线时也会自动清除）即可让看门狗恢复自动恢复逻辑。

### 刷抖音（真实浏览器，可选；v1.1.0 新增）

前提：本机装了 **Edge 或 Chrome**（不下载任何浏览器内核）+ 宿主机 Python 3.10+。

1. 装依赖（只装 Python 包）：`python -m pip install playwright`
2. 首次登录：`powershell -File scripts\login_douyin.ps1 -InstallDir "E:\bots\dafeiyu"` → 弹出有头浏览器，手机扫码
3. 起常驻代理：同一条命令加 `-Serve`（窗口留着，监听 `127.0.0.1:7980`）
4. 开开关：`plugins\astrbot_plugin_dafeiyu_surf\surf_config.json` → `douyin_browser.enabled = true`
5. 使用：`登录抖音`、`去刷会抖音`、`抖音状态`

| 参数 | 默认 | 说明 |
|---|---|---|
| `auto_comment` | `false` | 默认只浏览不评论，开了才会输入 |
| `max_daily_comments` | `8` | 每日评论硬上限，到顶当天只浏览 |
| `videos_per_run` | `3` | 单次 1~5 条（代码强制夹取） |
| `dwell_min` / `dwell_max` | `8 / 20` | 每条视频随机停留秒数 |
| `like` | `true` | 是否顺手点赞 |
| `comment_max_chars` | `35` | 神评论硬截断 |

遇到验证码或登录失效 **立即中止**，插件会转告主人，绝不死循环重试；容器内不装浏览器，代理只跑在宿主机。

## 📁 仓库结构

```
QQReboot-dafeiyu/
├─ plugins/                     # 6 个插件源码（进 AstrBot 的 plugins 目录）
├─ config/sing_config.example.json
├─ scripts/
│  ├─ install_dafeiyu.ps1       # 主安装器，-InstallDir 自定义路径
│  ├─ restore_on_new_pc.ps1     # 换机迁移
│  ├─ setup_rvc_server.ps1      # RVC 真唱服务配置
│  ├─ rvc_api_server.py         # /infer 适配器（可选）
│  ├─ start-bot.ps1             # 开机拉起容器
│  └─ watchdog.ps1              # 掉线守护（带 30 分钟退避）
├─ docker-compose.example.yml   # 用 {{INSTALL_DIR}} 占位，由安装器渲染
├─ .env.example
└─ AGENT_INSTALL.md             # 给 AI 看的详细安装流程
```

## 🔐 安全边界

- 仓库里**不含**任何 QQ 号、API Key、登录态、运行日志、二维码、模型权重；
- `.gitignore` 已屏蔽 `.env`、`*.pth`、`*.index`、`astrbot-data/`、`napcat/`、`*.zip`、二维码图片；
- 建议永远用**小号**跑机器人，主号只做「主人」身份绑定。

## ❓ 常见问题

| 现象 | 处理 |
|---|---|
| 突然不说话 | 登录态失效：重新扫码一次（脚本绕不过），见 `AGENT_INSTALL.md` 阶段 4 |
| 容器起不来 | **不要** `docker compose pull napcat`（官方镜像已下架），用本地归档 `docker load` |
| 唱歌没声音 | 本地 TTS 没启动；RVC 误开时把 `rvc_model_name` 置空即自动降级 |
| 改了配置不生效 | AstrBot 主配置改完要 `docker restart astrbot`；插件自己的 `*_config.json` 自动热读 |
| 端口冲突 | 默认 6185 / 6199 / 6099，本机已有占用就同时改 `docker-compose.yml` 与插件配置 |

## 📄 许可

MIT，见 [LICENSE](LICENSE)。插件里的「洛琪希」角色设定与语音素材仅供个人学习，请勿商用或再分发他人版权素材。
