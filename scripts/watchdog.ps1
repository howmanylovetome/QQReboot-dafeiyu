#Requires -Version 5.1
<#
.SYNOPSIS
  大肥鱼 · 断线自愈看门狗 v5（心跳探测 + 分级恢复 + 故障留痕）
.DESCRIPTION
  由计划任务每 5 分钟以 -Once 单实例跑一轮，依次检查：
    1) 本机网络      —— 是否还能连出去
    2) Docker 引擎   —— ServerVersion 是否可读
    3) 容器存活      —— astrbot / napcat 是否 running
    4) 容器健康      —— astrbot healthcheck 是否 healthy
    5) WebSocket     —— 容器内 6199(0x1837) 是否 ESTABLISHED（真正的「在线」判据）
  分级恢复：引擎没起 → 拉起 Docker Desktop；容器没起 → docker start；
  WS 断开 → 先重启 astrbot，仍断且过了退避窗口再重启 napcat；
  需要人工扫码 → 不再硬重启（避免触发 QQ 风控），只记 flag + WebUI 地址。
  所有事件写入 logs\watchdog-events.jsonl（最近 500 条）+ watchdog.log 摘要。
.PARAMETER InstallDir
  安装目录。缺省读取 .dafeiyu-install.json，再缺省用本脚本所在目录。
.PARAMETER Once
  只跑一轮就退出（计划任务/自检使用）。
.EXAMPLE
  .\watchdog.ps1 -InstallDir "E:\bots\dafeiyu" -Once
#>
param(
    [string]$InstallDir = $PSScriptRoot,
    [switch]$Once
)

# 单实例锁：计划任务每轮以 -Once 方式启动，上一轮未结束时本轮直接退出，避免进程无限堆积
$watchdogMutex = New-Object System.Threading.Mutex($false, 'Local\DafeiyuWatchdog')
if (-not $watchdogMutex.WaitOne(0)) { exit }

$ErrorActionPreference = 'SilentlyContinue'

if ([string]::IsNullOrWhiteSpace($InstallDir)) { $InstallDir = $PSScriptRoot }
$InstallDir = [IO.Path]::GetFullPath($InstallDir).TrimEnd('\', '/')
$manifest = Join-Path $InstallDir '.dafeiyu-install.json'
if (Test-Path $manifest) {
    try { $InstallDir = (Get-Content $manifest -Raw | ConvertFrom-Json).installDir.Replace('/', '\') } catch { }
}

$logDir   = Join-Path $InstallDir 'logs'
New-Item -ItemType Directory -Path $logDir -Force | Out-Null
$log      = Join-Path $InstallDir 'watchdog.log'
$events   = Join-Path $logDir 'watchdog-events.jsonl'
$flag     = Join-Path $InstallDir '.need_verify'
$stamp    = Join-Path $InstallDir '.last_restart'
$heart    = Join-Path $logDir 'heartbeat.json'
$backoffMinutes = 30

# ---------- docker 定位 ----------
$docker = (Get-Command docker -ErrorAction SilentlyContinue).Source
if (-not $docker) { $docker = "$env:ProgramFiles\Docker\Docker\resources\bin\docker.exe" }
if (-not (Test-Path $docker)) { return }
$desktopExe = "$env:ProgramFiles\Docker\Docker\Docker Desktop.exe"

# NapCat WebUI token 动态读取，绝不硬编码
$webuiToken = ''
$webuiCfg = Join-Path $InstallDir 'napcat\config\webui.json'
if (Test-Path $webuiCfg) {
    try { $webuiToken = (Get-Content $webuiCfg -Raw | ConvertFrom-Json).token } catch { $webuiToken = '' }
}
$webui = if ($webuiToken) { "http://127.0.0.1:6099/webui/?token=$webuiToken" } else { 'http://127.0.0.1:6099/webui/' }

function Write-Log([string]$m) {
    "$(Get-Date -Format 'MM-dd HH:mm:ss')  $m" | Add-Content -Path $log -Encoding UTF8
}

function Write-Event([string]$kind, [string]$detail, [string]$action = 'none') {
    $row = [ordered]@{
        ts     = (Get-Date).ToString('o')
        kind   = $kind
        detail = $detail
        action = $action
        install = $InstallDir
    }
    try {
        Add-Content -Path $events -Value ($row | ConvertTo-Json -Compress) -Encoding UTF8
        $lines = Get-Content $events -Tail 600 -ErrorAction SilentlyContinue
        if ($lines.Count -gt 500) { $lines | Select-Object -Last 500 | Set-Content $events -Encoding UTF8 }
    } catch { }
    Write-Log "[$kind] $detail $(if ($action -ne 'none') { "-> $action" })"
}

function Minutes-SinceRestart {
    if (-not (Test-Path $stamp)) { return 9999 }
    try {
        $t = [datetime]::Parse((Get-Content $stamp -Raw).Trim(), [Globalization.CultureInfo]::InvariantCulture)
        return ((Get-Date) - $t).TotalMinutes
    } catch { return 9999 }
}

function Test-Online {
    $est = (& $docker exec astrbot sh -c "grep 1837 /proc/net/tcp | grep -c ' 01 '").Trim()
    return ($est -and [int]$est -gt 0)
}

function Test-NapcatNeedsVerify {
    $text = ''
    try {
        $text = (& $docker logs --tail 1000 napcat 2>&1 | Out-String)
    } catch { return $false }
    if ([string]::IsNullOrWhiteSpace($text)) { return $false }
    return [bool]($text -match '二维码|扫码|扫描|qrcode|qr code|登录失效|登录态已失效|快速登录错误|请重新登录|需要重新登录|login.*(?:expired|failed)|scan.*qr')
}

function Invoke-Check {
    $hb = [ordered]@{
        ts       = (Get-Date).ToString('o')
        network  = $false
        engine   = $false
        astrbot  = 'absent'
        napcat   = 'absent'
        health   = 'unknown'
        ws       = $false
        action   = 'none'
    }

    # ---------- 1. 本机网络 ----------
    try {
        $tcp = New-Object Net.Sockets.TcpClient
        $ar = $tcp.BeginConnect('223.5.5.5', 53, $null, $null)
        if ($ar.AsyncWaitHandle.WaitOne(3000)) { $tcp.EndConnect($ar); $hb.network = $tcp.Connected }
        $tcp.Close()
    } catch { $hb.network = $false }
    if (-not $hb.network) { Write-Event 'network' 'NETWORK DOWN - skip this round'; $hb.action = 'skip'; return $hb }

    # ---------- 2. Docker 引擎 ----------
    $ver = & $docker info --format '{{.ServerVersion}}' 2>$null
    if (-not $ver) {
        Write-Event 'engine' 'docker engine down -> launching Docker Desktop' 'start-desktop'
        if (Test-Path $desktopExe) { Start-Process $desktopExe }
        $hb.action = 'start-desktop'
        return $hb
    }
    $hb.engine = $true

    # ---------- 3. 容器存活 ----------
    $ps = & $docker ps -a --format '{{.Names}}|{{.State}}|{{.Status}}'
    foreach ($line in $ps) {
        $parts = $line -split '\|'
        if ($parts[0] -eq 'astrbot') { $hb.astrbot = $parts[1]; $hb.health = $parts[2] }
        if ($parts[0] -eq 'napcat') { $hb.napcat = $parts[1] }
    }
    if ($hb.astrbot -ne 'running') {
        Write-Event 'container' "astrbot=$($hb.astrbot) -> docker start astrbot" 'start-astrbot'
        & $docker start astrbot | Out-Null
        $hb.action = 'start-astrbot'
        return $hb
    }
    if ($hb.napcat -ne 'running') {
        Write-Event 'container' "napcat=$($hb.napcat) -> docker start napcat" 'start-napcat'
        & $docker start napcat | Out-Null
        $hb.action = 'start-napcat'
        return $hb
    }

    # ---------- 4. WS 在线判定 ----------
    if (Test-Online) {
        $hb.ws = $true
        if (Test-Path $flag) { Remove-Item $flag -Force; Write-Event 'recover' 'WS back online - cleared verify flag' 'clear-flag' }
        if (Test-Path $stamp) { Remove-Item $stamp -Force }
        return $hb
    }

    # ---------- 5. 离线：识别二维码/待扫码/登录失效，自动落人工验证标记 ----------
    if (-not (Test-Path $flag) -and (Test-NapcatNeedsVerify)) {
        Set-Content -Path $flag -Value "需要人工扫码验证 QQ 登录：$webui" -Encoding UTF8
        Write-Event 'verify' 'QR/pending login detected - created verify flag' 'set-flag'
    }

    # ---------- 6. 已判定需人工验证：不重启，只提醒 ----------
    if (Test-Path $flag) {
        $age = ((Get-Date) - (Get-Item $flag).LastWriteTime).TotalMinutes
        if ($age -ge 10) {
            Set-Content -Path $flag -Value "需要人工扫码验证 QQ 登录：$webui" -Encoding UTF8
            Write-Event 'verify' 'still waiting for human verification' 'remind'
        }
        $hb.action = 'wait-verify'
        return $hb
    }

    # ---------- 7. 先重启 astrbot（成本最低）----------
    if ($hb.health -notmatch 'healthy') {
        Write-Event 'recover' 'astrbot not healthy -> docker restart astrbot' 'restart-astrbot'
        & $docker restart astrbot | Out-Null
        $hb.action = 'restart-astrbot'
        Start-Sleep -Seconds 20
        if (Test-Online) { $hb.ws = $true; Write-Event 'recover' 'WS restored after astrbot restart' 'ok'; return $hb }
    }

    # ---------- 8. 再重启 napcat，带 30 分钟退避 ----------
    $since = Minutes-SinceRestart
    if ($since -lt $backoffMinutes) {
        Write-Event 'backoff' ("WS dead but backoff active ({0:N0} min < {1} min)" -f $since, $backoffMinutes) 'none'
        $hb.action = 'backoff'
        return $hb
    }
    Write-Event 'recover' 'WS dead -> docker restart napcat (backoff 30 min)' 'restart-napcat'
    & $docker restart napcat | Out-Null
    (Get-Date).ToString('o') | Set-Content -Path $stamp -Encoding UTF8
    $hb.action = 'restart-napcat'
    return $hb
}

# ---------- 主流程 ----------
do {
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null
    $hb = Invoke-Check
    try { $hb | ConvertTo-Json -Compress | Set-Content -Path $heart -Encoding UTF8 } catch { }
    if ($Once) { $hb | ConvertTo-Json; break }
    Start-Sleep -Seconds 120
} while ($true)
