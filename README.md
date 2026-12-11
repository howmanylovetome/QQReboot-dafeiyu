# 大肥鱼 QQ 陪伴机器人 · 开源版

> **AstrBot（大脑）+ NapCat（QQ 协议端）+ 6 个原创插件**，跑在 Windows + Docker Desktop 上。
> **零硬编码**：装到哪个盘、哪个目录都行，脚本会按你给的路径生成 `docker-compose.yml`。
> **AI 可接管**：把本仓库链接丢给你的 AI 编程助手，它会先核对清单再全自动部署。

---

## 📋 部署前信息确认清单（先答完这 6 条，再动手）

| # | 要确认的事 | 你要提供什么 | 不提供的后果 |
|---|---|---|---|
| 1 | **自定义安装目录** | 一个可写的绝对路径，例如 `E:\bots\dafeiyu`（推荐空目录） | 安装脚本会提示你输入；直接回车 = 用当前目录 |
| 2 | **小号 QQ** | 能扫码登录的 QQ 号，**密码一定留空** | 登录不上，机器人收不到任何消息 |
| 3 | **大模型 API Key** | DeepSeek / OpenAI 兼容 Key。长期记忆另需向量模型（如 `bge-m3`），看图另需 VL 模型 | 机器人能上线，但不会说话 |
| 4 | **显卡 / RVC 真唱开关** | 有没有 NVIDIA 显卡？要不要开 RVC 换声真唱 | 默认关闭，自动走清唱，**不报错** |
| 5 | **自备 `.pth / .index` 模型** | 想真唱必须自己有 RVC 模型；洛琪希声线需 GPT-SoVITS 权重 + 参考音频 | 模型体积大且涉及版权，**不进仓库**，没有就只清唱 |
| 6 | **参考干声（可选）** | 5~15 秒纯人声片段（无 BGM），放进 `plugins\astrbot_plugin_dafeiyu_sing\models\ref_audio\`；想开云端克隆再给 Breeze / ElevenLabs / Fish 的 Key | 不影响跑通，只影响音色像不像 |
| 7 | **Docker Desktop** | 已安装并能正常启动 | 两个容器都起不来 |

> **一句话给普通用户**：你不需要会用命令行。把这行仓库地址发给你的 AI 编程助手（DeepSeek / Claude Code / 豆包 / Cursor 都行），说「照 README 和 AGENT_INSTALL.md 帮我装一个」，它会先逐条问你上面 6 项，确认后再全自动完成部署。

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

> 不想用命令行？也可以只把仓库下载下来，然后对 AI 说："读 AGENT_INSTALL.md，逐条问我，然后装。"

## 🎭 6 个插件

| 插件 | 版本 | 玩法 | 怎么触发 |
|---|---|---|---|
| **sing** | v2.1.0 | 网易云搜歌 → LRC 定位副歌 → 洛琪希声线清唱 → 只发一条语音 | `唱首歌`、`唱一首晴天30s`、`唱起风了30s只唱副歌` |
| **life** | v1.1.0 | 遇到好梗 / 斗嘴赢 / 聊唱歌 / 情绪波动时，随机发空间、改签名、换头像 | 全自动；手动：`换个头像`、`发条空间`、`刷抖音` |
| **interact** | v1.0.0 | 戳一戳多态回戳、群聊护短插话、看图吐槽 | 直接戳头像；群里有人怼主人时可能插话 |
| **bond** | v1.0.0 | 好感度 / 心情值 / 关系阶段 + 大小姐秘密手账 | `查看好感度`、`秘密档案`、`写篇秘密日记`、`偷看日记` |
| **radio** | v1.0.0 | 天气问候、深夜查岗催睡、睡前微小说、B站新番安利 | `讲个睡前故事`、`来段小电台`、`最近有什么新番` |
| **surf** | v1.0.0 | 群友甩 B 站/抖音链接 → 解析标题、简介、热评后锐评；指令抓热榜挑一条分享。只在触发时联网 | 直接发链接；`刷B站`、`刷抖音`、`刷视频`、`B站热榜`、`抖音热点` |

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
