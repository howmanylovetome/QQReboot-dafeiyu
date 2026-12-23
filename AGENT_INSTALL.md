# AGENT_INSTALL.md — 给 AI 助手的安装契约

> 你是 AI 编程助手。用户把本仓库链接发给你，让你把「大肥鱼 QQ 机器人」装到他的 Windows 电脑上。
> **规则：先核对清单，再动手；每一步先确认状态；报错只贴最后 30 行。**
> 本文所有路径都用 `$InstallDir` 代替，**不要**假设任何盘符，也不要创建 `D:\qqbot`。

---

## 第 0 步 · 部署前信息确认清单（必须先逐条问用户，不许跳过）

按顺序问，一次问 2~3 条，得到答案才能进第 1 步：

| # | 问题 | 期望答案 | 缺失时怎么办 |
|---|---|---|---|
| 1 | 想装到哪个目录？给一个绝对路径 | 例 `E:\bots\dafeiyu` | 默认建议 `$env:USERPROFILE\dafeiyu`，绝不默认 `D:\qqbot` |
| 2 | 用哪个 QQ 号登录？（建议小号） | 纯数字 QQ | 没有就先让用户注册，密码必须留空 |
| 3 | 用哪家大模型？Key 是多少？ | DeepSeek / OpenAI 兼容 Key | 没有 Key 就先装好框架，通对话最后补 |
| 4 | 电脑有 NVIDIA 显卡吗？要开 RVC 真唱吗？ | 是 / 否 | 默认**不开**：`rvc_model_name` 留空，自动清唱 |
| 5 | 有没有自己的 RVC `.pth` + `.index`？洛琪希声线模型有吗？ | 有 / 没有 | 没有就跳过 RVC，仓库不含模型 |
| 6 | 有没有 5~15 秒干净人声当参考干声？有 Breeze / ElevenLabs / Fish 的 Key 吗？ | 有 / 没有 | 没有就跳过云端克隆，走本地 TTS，不影响使用 |
| 7 | Docker Desktop 装了吗、能启动吗？ | 能 | 不能就先装 Docker Desktop 再回来 |

问完把结论复述给用户确认一次，再开始装。

---

## 第 1 步 · 环境与镜像

1. 确认 `docker info` 能返回 ServerVersion。
2. 镜像：
   - `soulter/astrbot@sha256:47a2c782e6c1946bbe02412bc1777bf87711fca4a6c471442acfb085dcb87687`：当前验证通过的稳定镜像，`docker pull` 时按此 digest 固定。
   - `mlikiowa/napcat-docker:v4.18.42`：**官方已下架**，只能 `docker load -i <归档>.tar`，禁止 `docker compose pull napcat`。
3. 依赖：PowerShell 5.1+、Git。

## 第 2 步 · 执行安装（唯一入口）

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\install_dafeiyu.ps1 `
  -InstallDir "E:\bots\dafeiyu" -QQAccount "123456789" -RegisterAutostart
```

- 脚本必须收到 `-InstallDir`；用户没给就由你问出来再传，**不要**依赖脚本的交互提示（AI 调用时加 `-NonInteractive` 更稳）。
- 加 `-NonInteractive` 时若仍未给 `-InstallDir`，脚本回退到**当前目录**。
- 装完检查这四个目录 / 文件都存在：`$InstallDir\docker-compose.yml`、`$InstallDir\.env`、`$InstallDir\astrbot-data\plugins\astrbot_plugin_dafeiyu_sing`、`$InstallDir\astrbot-data\plugins\astrbot_plugin_dafeiyu_surf`。
- 打开 `docker-compose.yml` 看 `volumes` 是否指向 `$InstallDir`；若是 `D:/qqbot` 说明渲染失败，停下重来。
- 重复运行安装器默认会先备份并保留已有的插件 `*_config.json`、`*_state.json`、`data/`、`.env` 与 `docker-compose.yml`；只有显式加 `-Force` 才允许重置这些内容，正常更新不要加。

## 第 3 步 · 模型与语音

在 AstrBot Dashboard（`http://127.0.0.1:6185`）配置：

| 能力 | 配置位置 | 说明 |
|---|---|---|
| 对话模型 | 服务提供商 | DeepSeek / OpenAI 兼容均可 |
| 向量 + 视觉 | 服务提供商 | 长期记忆 `bge-m3`，看图用 VL 模型 |
| 日常语音 | TTS 设置 | Edge TTS 即可，无需 GPU |

编辑 `$InstallDir\astrbot-data\config\sing_config.json`：

```json
"local_gpu_tts": {
  "enabled": true,
  "api_url": "http://127.0.0.1:9880",
  "refer_wav_path": "E:/bots/dafeiyu/astrbot-data/voice_models/roxy/roxy_ref.wav"
}
```

> 把 `E:/bots/dafeiyu` 换成本机实际 `$InstallDir`；JSON 里不能直接写 PowerShell 变量。

**活人感语音克隆（第 6 条答「有」才做）**：参考干声放进
`$InstallDir\astrbot-data\plugins\astrbot_plugin_dafeiyu_sing\models\ref_audio\`（一个文件就够，5~15 秒、无 BGM），
再改 `sing_config.json` 的 `voice_clone_mode`：

```json
"voice_clone_mode": {
  "enabled": true,
  "provider": "breeze",
  "api_url": "https://api.breeze.blue",
  "api_key": "<你的 key>",
  "voice_id": "<克隆音色 ID>",
  "stability": 0.45, "similarity_boost": 0.8, "style": 0.35
}
```

`provider` 支持 `breeze`（ElevenLabs 兼容）/ `elevenlabs` / `fish` / `openai`。
失败会自动回退本地 GPT-SoVITS，再失败只发文字，**绝不崩溃**；不想用就保持 `enabled: false`。

RVC（只有第 4 条答「要」才做）：

```powershell
powershell -File .\scripts\setup_rvc_server.ps1 -InstallDir "E:\bots\dafeiyu" `
  -Pth "D:\models\roxy.pth" -Index "D:\models\roxy.index" -ModelName roxy -Pitch 0
```

脚本会把 pth/index 归位、改写 `sing_config.json` 的 `rvc_*` 字段。**RVC 服务本身要你另外装**（GPU + `pip install rvc-python`），没装就保持 `rvc_model_name` 为空，插件 1.5 秒探测超时后静默降级。

## 第 4 步 · 首次登录（必须人工一次）

1. `docker compose -f $InstallDir\docker-compose.yml up -d`，等 `astrbot` 变 healthy。
2. `docker logs napcat --tail 30`，出现二维码或 `https://txz.qq.com/p?k=...`。
3. 让用户手机 QQ 扫码授权。之后开关机靠本地令牌自动登录；**离线太久令牌失效就得再扫一次，脚本绕不过**。
4. 判断在线只读容器内 TCP 表：

```powershell
docker exec astrbot sh -c "grep 1837 /proc/net/tcp | grep -c ' 01 '"   # 1=在线
```

5. 如果离线且 NapCat 日志出现二维码、扫码或登录失效特征，看门狗会自动创建 `$InstallDir\.need_verify`，此后只记录提醒、不再重启 NapCat。人工扫码成功后删除该文件（WS 恢复在线时也会自动清除）即可让看门狗恢复自动恢复逻辑。

## 第 5 步 · 验收

1. 私聊「唱首歌」→ 应收到一条语音；「查看好感度」→ 应有文字。
2. 「刷B站」或直接发一个 B 站链接 → 应返回一条热点分享 / 锐评，且 90 秒内再发会被冷却拦下。
3. `docker logs astrbot --tail 50` 搜 `Traceback`，无输出即通过。
4. 唱歌无声：查 `Get-NetTCPConnection -LocalPort 9880`，再查 `sing_config.json` 的 `rvc_model_name` 是否误开。
5. 掉线：先重启 `astrbot`；仍掉线再 `docker restart napcat` 并扫码，别连着重启（会触发 QQ 风控）。若 `.need_verify` 已存在，先人工扫码并删除它再恢复自动恢复。

---

## 红线

- 不要把用户的 QQ 号、API Key、`napcat\config\webui.json` 里的 token 写进任何文档或提交。
- 不要为了「修好」而改插件源码里的业务逻辑；只改 `$InstallDir` 下的配置文件。
- 不确定就停下来问用户，别猜路径、别猜端口。
