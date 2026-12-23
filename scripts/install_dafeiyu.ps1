#Requires -Version 5.1
<#
.SYNOPSIS
  大肥鱼 QQ 陪伴机器人 · 一键部署（零硬编码，支持任意安装路径）
.DESCRIPTION
  在 $InstallDir 下生成 astrbot-data / napcat / qr / voice_engine 目录，
  渲染 docker-compose.yml（挂载路径 = $InstallDir），写 .env，
  装入 5 个插件与运行时守护脚本。
.PARAMETER InstallDir
  安装目录绝对路径。缺省时：非交互模式 = 当前目录；交互模式 = 提示输入（回车用当前目录）。
.PARAMETER QQAccount
  小号 QQ 号（建议小号）。可留空，稍后改 .env。
.PARAMETER RegisterAutostart
  注册开机自启快捷方式 + 每 5 分钟的掉线守护计划任务（-Once 单实例，防止进程堆积）。
.EXAMPLE
  .\install_dafeiyu.ps1 -InstallDir "E:\bots\dafeiyu" -QQAccount 123456789
#>
[CmdletBinding()]
param(
    [string]$InstallDir,
    [string]$QQAccount,
    [switch]$NonInteractive,
    [switch]$RegisterAutostart,
    [switch]$SkipDockerCheck
)

$ErrorActionPreference = 'Stop'
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)

function Say($msg, $color = 'Gray') { Write-Host $msg -ForegroundColor $color }
function Write-Utf8($path, $text) { [IO.File]::WriteAllText($path, $text, $Utf8NoBom) }

$RepoRoot = Split-Path -Parent $PSScriptRoot
if (-not (Test-Path (Join-Path $RepoRoot 'plugins'))) {
    throw "未在 $RepoRoot 找到 plugins 目录。请从仓库根目录运行 scripts\install_dafeiyu.ps1"
}

# ---------------- 1. 解析安装目录 ----------------
if ([string]::IsNullOrWhiteSpace($InstallDir)) { $InstallDir = $env:DAFEIYU_INSTALL_DIR }
if ([string]::IsNullOrWhiteSpace($InstallDir)) {
    if ($NonInteractive -or -not [Environment]::UserInteractive) {
        $InstallDir = (Get-Location).Path
        Say "未指定 -InstallDir，非交互模式回退到当前目录：$InstallDir" 'Yellow'
    }
    else {
        $default = (Get-Location).Path
        $ans = Read-Host "请输入安装目录（直接回车 = 当前目录 $default）"
        $InstallDir = if ([string]::IsNullOrWhiteSpace($ans)) { $default } else { $ans }
    }
}
$InstallDir = [IO.Path]::GetFullPath($InstallDir.Trim().Trim('"')).TrimEnd('\', '/')
if ($InstallDir -match '^[A-Za-z]:$') { throw "安装目录不能是盘符根目录：$InstallDir" }
$posixDir = $InstallDir.Replace('\', '/')

Say ""
Say "==== 大肥鱼 · 部署 ====" 'Cyan'
Say "  仓库   : $RepoRoot"
Say "  安装到 : $InstallDir"

# ---------------- 2. 目录结构 ----------------
$dirs = @(
    $InstallDir,
    (Join-Path $InstallDir 'astrbot-data\plugins'),
    (Join-Path $InstallDir 'astrbot-data\config'),
    (Join-Path $InstallDir 'astrbot-data\plugin_data'),
    (Join-Path $InstallDir 'astrbot-data\voice_models\roxy'),
    (Join-Path $InstallDir 'astrbot-data\sing_audio'),
    (Join-Path $InstallDir 'napcat\config'),
    (Join-Path $InstallDir 'napcat\QQ'),
    (Join-Path $InstallDir 'qr'),
    (Join-Path $InstallDir 'voice_engine')
)
foreach ($d in $dirs) { New-Item -ItemType Directory -Path $d -Force | Out-Null }
Say "  [1/6] 目录结构就绪" 'Green'

# ---------------- 3. 插件 ----------------
$pluginDst = Join-Path $InstallDir 'astrbot-data\plugins'
$count = 0
Get-ChildItem (Join-Path $RepoRoot 'plugins') -Directory | ForEach-Object {
    $target = Join-Path $pluginDst $_.Name
    if (Test-Path $target) { Remove-Item $target -Recurse -Force }
    Copy-Item $_.FullName $target -Recurse -Force
    Get-ChildItem $target -Recurse -Directory -Filter '__pycache__' -ErrorAction SilentlyContinue |
        Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
    $count++
    Say "        + $($_.Name)"
}
Say "  [2/6] 插件已装入（$count 个）" 'Green'

# ---------------- 4. 配置 ----------------
$cfgDst = Join-Path $InstallDir 'astrbot-data\config'
$singCfg = Join-Path $cfgDst 'sing_config.json'
if (-not (Test-Path $singCfg)) {
    Copy-Item (Join-Path $RepoRoot 'config\sing_config.example.json') $singCfg -Force
    Say "        + astrbot-data\config\sing_config.json"
}
foreach ($c in 'life_config.json', 'astrbot_plugin_group_context_flow_config.json') {
    $src = Join-Path $RepoRoot "config\$c"
    if ((Test-Path $src) -and -not (Test-Path (Join-Path $cfgDst $c))) { Copy-Item $src $cfgDst -Force }
}

# 参考音频必须给宿主机的绝对路径（本地 TTS 跑在宿主机，不认相对路径）
try {
    $singObj = Get-Content $singCfg -Raw -Encoding UTF8 | ConvertFrom-Json
    $refWav = [string]$singObj.local_gpu_tts.refer_wav_path
    if ([string]::IsNullOrWhiteSpace($refWav) -or $refWav -notmatch '^([A-Za-z]:|/)') {
        $singObj.local_gpu_tts.refer_wav_path = "$posixDir/astrbot-data/voice_models/roxy/roxy_ref.wav"
        Write-Utf8 $singCfg ($singObj | ConvertTo-Json -Depth 20)
    }
}
catch { Say "  ! sing_config.json 参考音频路径改写失败：$($_.Exception.Message)" 'Yellow' }

# 把任何残留的旧绝对路径改写成当前安装目录（幂等）
$rewritten = 0
Get-ChildItem (Join-Path $InstallDir 'astrbot-data') -Recurse -File -Filter '*.json' -ErrorAction SilentlyContinue | ForEach-Object {
    $raw = [IO.File]::ReadAllText($_.FullName, [Text.Encoding]::UTF8)
    $new = $raw.Replace('D:/qqbot', $posixDir).Replace('D:\qqbot', $posixDir)
    if ($new -ne $raw) { Write-Utf8 $_.FullName $new; $rewritten++ }
}
Say "  [3/6] 配置已落盘（路径改写 $rewritten 处）" 'Green'

# ---------------- 5. .env + docker-compose.yml ----------------
if ([string]::IsNullOrWhiteSpace($QQAccount) -and -not $NonInteractive -and [Environment]::UserInteractive) {
    $ans = Read-Host "小号 QQ 号（可留空，稍后改 .env）"
    if (-not [string]::IsNullOrWhiteSpace($ans)) { $QQAccount = $ans.Trim() }
}
if ($QQAccount -and $QQAccount -notmatch '^\d{5,12}$') {
    Say "  ! QQ 号 '$QQAccount' 看起来不像纯数字 QQ，已按原样写入，请自行核对" 'Yellow'
}

$envFile = Join-Path $InstallDir '.env'
$envText = @"
# 由 install_dafeiyu.ps1 生成于 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')
# 本文件含账号信息，已被 .gitignore 屏蔽，绝不要提交到仓库。
QQ_ACCOUNT=$QQAccount
QQ_PASSWORD=
INSTALL_DIR=$posixDir
"@
Write-Utf8 $envFile $envText

$composeTpl = Join-Path $RepoRoot 'docker-compose.example.yml'
$composeOut = Join-Path $InstallDir 'docker-compose.yml'
$compose = [IO.File]::ReadAllText($composeTpl, [Text.Encoding]::UTF8).Replace('{{INSTALL_DIR}}', $posixDir)
Write-Utf8 $composeOut $compose
Say "  [4/6] .env 与 docker-compose.yml 已生成（挂载路径 = 安装目录）" 'Green'

# ---------------- 6. 运行时脚本 ----------------
foreach ($f in 'start-bot.ps1', 'watchdog.ps1') {
    $src = Join-Path $PSScriptRoot $f
    if (Test-Path $src) { Copy-Item $src (Join-Path $InstallDir $f) -Force }
}

$bat = @"
@echo off
chcp 65001 >nul
title 大肥鱼 启动中
powershell -NoProfile -ExecutionPolicy Bypass -File "$InstallDir\start-bot.ps1"
echo.
echo 启动流程已执行，日志见 $InstallDir\boot.log
pause
"@
Write-Utf8 (Join-Path $InstallDir 'start_dafeiyu.bat') $bat

$manifest = [ordered]@{
    installDir = $posixDir
    repoRoot   = $RepoRoot.Replace('\', '/')
    createdAt  = (Get-Date).ToString('o')
    version    = '1.0.0'
} | ConvertTo-Json
Write-Utf8 (Join-Path $InstallDir '.dafeiyu-install.json') $manifest
Say "  [5/6] 启动/守护脚本已就位" 'Green'

# ---------------- 7. 可选：开机自启 ----------------
if ($RegisterAutostart) {
    $watchdogPs1 = Join-Path $InstallDir 'watchdog.ps1'
    if (Test-Path $watchdogPs1) {
        $tr = "powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$watchdogPs1`" -Once"
        schtasks.exe /Create /F /SC MINUTE /MO 5 /TN 'DaFeiYu-Watchdog' /TR $tr 2>&1 | Out-Null
        Say "        已注册计划任务 DaFeiYu-Watchdog（每 5 分钟，-Once 单实例）"
    }
    try {
        $startup = [Environment]::GetFolderPath('Startup')
        $ws = New-Object -ComObject WScript.Shell
        $lnk = $ws.CreateShortcut((Join-Path $startup 'DaFeiYu.lnk'))
        $lnk.TargetPath = Join-Path $InstallDir 'start_dafeiyu.bat'
        $lnk.WorkingDirectory = $InstallDir
        $lnk.WindowStyle = 7
        $lnk.Save()
        Say "        已创建开机启动快捷方式：$startup\DaFeiYu.lnk"
    }
    catch { Say "  ! 创建开机启动快捷方式失败：$($_.Exception.Message)" 'Yellow' }
}
Say "  [6/6] 完成" 'Green'

# ---------------- 8. Docker 环境提示 ----------------
if (-not $SkipDockerCheck) {
    $docker = Get-Command docker -ErrorAction SilentlyContinue
    if (-not $docker) {
        Say ""
        Say "  ! 未找到 docker 命令：请先安装 Docker Desktop 并启动" 'Yellow'
    }
    else {
        $images = & docker images --format '{{.Repository}}:{{.Tag}}' 2>$null
        if ($images -notmatch '^mlikiowa/napcat-docker') {
            Say ""
            Say "  ! 缺少 NapCat 镜像（官方已下架，只能本地导入）：" 'Yellow'
            Say "      docker load -i <你的 napcat v4.18.42 归档>.tar"
        }
    }
}

Say ""
Say "==== 部署完成 ====" 'Cyan'
Say "  安装目录 : $InstallDir"
Say "  下一步：" 
Say "    1) 编辑 $InstallDir\.env       填 QQ_ACCOUNT（密码留空）"
Say "    2) docker load -i napcat_v4.18.42.tar"
Say "    3) docker compose -f `"$InstallDir\docker-compose.yml`" up -d"
Say "    4) docker logs napcat --tail 30   扫码登录（人工一次）"
Say "    5) 在 AstrBot 面板 http://127.0.0.1:6185 配大模型 API Key"
Say ""
