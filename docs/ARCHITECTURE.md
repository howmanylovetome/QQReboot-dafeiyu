# 大肥鱼 · 架构说明（v1.1.0）

## 1. 分层

```
QQ 客户端 ←→ NapCat(容器, 协议端) ←WS→ AstrBot(容器, 插件+大模型)
                                          │
        ┌─────────────────────────────────┼──────────────────────────────┐
        │                                 │                              │
   6 个原创插件                     宿主机代理(可选)                外部 API
   sing/life/bond/interact/radio/surf   douyin_browser.py:7980     网易云/B站/抖音/LLM
```

- **容器内**：只有 Python 插件，不装浏览器、不装重模型。
- **宿主机**：需要图形能力的东西（Playwright 刷抖音）跑在 `scripts/douyin_browser.py`，插件通过 `host.docker.internal:7980` 调用。这样容器镜像保持轻量，也避免把登录态拷进容器。

## 2. 插件职责边界

| 插件 | 只负责 | 明确不碰 |
|---|---|---|
| sing | 搜歌、副歌定位、TTS/克隆/RVC 合成、发一条语音 | 不改人格、不管理好感度 |
| life | 即兴行为（头像/空间/签名/节日/抖音分享）+ 节律自主冒泡 | 不写日记、不判好感 |
| bond | 好感度/心情/阶段、手账、小剧场 | 不发空间、不换头像 |
| interact | 戳一戳、护短、看图、群聊门禁接话、表情包 | 不做长对话、不唱歌 |
| radio | 天气、深夜查岗、微小说、B站雷达 | 不主动私聊 |
| surf | 链接解析锐评、热榜分享、真实浏览器刷抖音 | 不做陪伴对话 |

插件间通信只走两条路：模块级单例（`_DFY_SURF_INSTANCE`）与文件（`data/*.json`），不相互 import，避免加载顺序问题。

## 3. surf 的抖音浏览器模块

```
QQ 指令 ──► surf/main.py ──HTTP──► douyin_browser.py ──► Edge(msedge channel)
             (容器内)                (宿主机 :7980)       独立 user-data-dir
```

- 登录态：`<InstallDir>/data/douyin_profile`（Playwright 持久化上下文，Cookie 自动落盘）
- 不用 `playwright install`：直接 `channel="msedge"` 复用本机 Edge，找不到再试 Chrome
- 状态计数：`<InstallDir>/data/douyin_state.json`（当日评论数、浏览次数、最后登录时间）

### 防风控硬限制

| 限制 | 默认值 | 行为 |
|---|---|---|
| `auto_comment` | `false` | 关闭时只浏览 + 抓标题/热评，不输入任何内容 |
| `max_daily_comments` | `8` | 到顶当天不再评论，只浏览 |
| `videos_per_run` | `3` | 代码强制夹在 1~5 |
| `dwell_min/max` | `8/20` | 每条之间随机停留，模拟真人节奏 |
| 验证码/登录失效 | — | 立即中止并返回错误 → 插件转告主人，**不重试** |
| 评论长度 | `35` 字 | 硬截断，防被识别为营销号 |

## 4. 失败与降级

| 环节 | 失败表现 | 降级 |
|---|---|---|
| 抖音代理未启动 | 连接被拒 | 回「代理没起，先跑 login_douyin.ps1 -Serve」 |
| 未登录 | `logged_in=false` | 提示先扫码，不尝试匿名浏览 |
| 撞验证码 | 返回 error | 立即停止，不乱试 |
| LLM 不可用 | 生成评论为空 | 不评论，只浏览与汇报 |
| RVC 无服务 | 1.5s 探测超时 | 静默清唱 |
| 云端 TTS 失败 | HTTP 错误 | 回退本地 GPT-SoVITS → 再失败只发文字 |

## 5. 运维

- `scripts/install_dafeiyu.ps1 -InstallDir <path>`：渲染 compose、写 .env、装插件
- `scripts/login_douyin.ps1 -Serve`：起抖音代理（常驻窗口）
- `scripts/watchdog.ps1 -Once`：计划任务每 5 分钟单实例跑一轮（`loop` 仅手动调试）；五级心跳 + 分级恢复 + 30 分钟退避
- 事件留痕：`logs/watchdog-events.jsonl`、`data/autonomy_log.json`
