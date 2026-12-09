#Requires -Version 5.1
<#
.SYNOPSIS
  AstrBot / NapCat 掉线守护（带 30 分钟重启退避，避免频繁登录触发 QQ 风控）
.DESCRIPTION
  判定依据：astrbot 容器内 /proc/net/tcp 里 6199(0x1837) 是否 ESTABLISHED。
  持续掉线不硬重启，只标记「需要人工验证」并给出 WebUI 地址。
.PARAMETER InstallDir
  安装目录。缺省 = 本脚本所在目录。
#>
param([string]$InstallDir = $PSScriptRoot)

$ErrorActionPreference = 'SilentlyContinue'

if ([string]::IsNullOrWhiteSpace($InstallDir)) { $InstallDir = $PSScriptRoot }
$InstallDir = [IO.Path]::GetFullPath($InstallDir).TrimEnd('\', '/')
$manifest = Join-Path $InstallDir '.dafeiyu-install.json'
if (Test-Path $manifest) {
    try { $InstallDir = (Get-Content $manifest -Raw | ConvertFrom-Json).installDir.Replace('/', '\') } catch { }
}

$log   = Join-Path $InstallDir 'watchdog.log'
$flag  = Join-Path $InstallDir '.need_verify'
$stamp = Join-Path $InstallDir '.last_restart'
$backoffMinutes = 30

$docker = (Get-Command docker -ErrorAction SilentlyContinue).Source
if (-not $docker) { $docker = "$env:ProgramFiles\Docker\Docker\resources\bin\docker.exe" }
if (-not (Test-Path $docker) -and -not (Get-Command docker -ErrorAction SilentlyContinue)) { return }

# WebUI token 动态读取，绝不硬编码
$webuiToken = ''
$webuiCfg = Join-Path $InstallDir 'napcat\config\webui.json'
if (Test-Path $webuiCfg) {
    try { $webuiToken = (Get-Content $webuiCfg -Raw | ConvertFrom-Json).token } catch { $webuiToken = '' }
}
$webui = if ($webuiToken) { "http://127.0.0.1:6099/webui/?token=$webuiToken" } else { 'http://127.0.0.1:6099/webui/' }

function Write-Log([string]$msg) {
    "$(Get-Date -Format 'MM-dd HH:mm:ss')  $msg" | Add-Content -Path $log -Encoding UTF8
}

function Minutes-SinceRestart {
    if (-not (Test-Path $stamp)) { return 9999 }
    try {
        $t = [datetime]::Parse((Get-Content $stamp -Raw).Trim(), [Globalization.CultureInfo]::InvariantCulture)
        return ((Get-Date) - $t).TotalMinutes
    }
    catch { return 9999 }
}

# ---------- 0. edge-tts 依赖自愈 ----------
& $docker exec astrbot python -c "import edge_tts" 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) {
    & $docker exec astrbot pip install --no-cache-dir edge-tts 2>&1 | Out-Null
    Write-Log 'edge-tts missing -> reinstalled'
}

# ---------- 1. 网络 ----------
$online = $false
try {
    $tcp = New-Object Net.Sockets.TcpClient
    $ar = $tcp.BeginConnect('223.5.5.5', 53, $null, $null)
    if ($ar.AsyncWaitHandle.WaitOne(3000)) { $tcp.EndConnect($ar); $online = $tcp.Connected }
    $tcp.Close()
}
catch { $online = $false }
if (-not $online) { Write-Log 'NETWORK DOWN - skip'; return }

# ---------- 2. 引擎 / 容器 ----------
$ver = & $docker info --format '{{.ServerVersion}}' 2>$null
if (-not $ver) { Write-Log 'docker engine down - skip (start-bot.ps1 handles launch)'; return }

$running = & $docker ps --format '{{.Names}}'
if ($running -notcontains 'astrbot') { & $docker start astrbot | Out-Null; Write-Log 'astrbot started'; return }
if ($running -notcontains 'napcat') { & $docker start napcat | Out-Null; Write-Log 'napcat started'; return }

# ---------- 3. 连接检测 ----------
$est = (& $docker exec astrbot sh -c "grep 1837 /proc/net/tcp | grep -c ' 01 '").Trim()
if ($est -and [int]$est -gt 0) {
    if (Test-Path $flag) { Remove-Item $flag -Force; Write-Log 'WS back online - cleared verify flag' }
    if (Test-Path $stamp) { Remove-Item $stamp -Force }
    return
}

# ---------- 4. 已判定需要人工验证：只提醒，不重启 ----------
if (Test-Path $flag) {
    $flagAge = ((Get-Date) - (Get-Item $flag).LastWriteTime).TotalMinutes
    if ($flagAge -ge 10) {
        Set-Content -Path $flag -Value "需要人工扫码验证 QQ 登录：$webui" -Encoding UTF8
        Write-Log 'still waiting for human verification'
    }
    return
}

# ---------- 5. 首次发现掉线：退避窗口内不重启 ----------
$since = Minutes-SinceRestart
if ($since -lt $backoffMinutes) {
    Write-Log ("WS dead but backoff active ({0:N0} min < {1} min) - not restarting" -f $since, $backoffMinutes)
    return
}

& $docker restart napcat | Out-Null
(Get-Date).ToString('o') | Set-Content -Path $stamp -Encoding UTF8
Write-Log 'WS dead -> napcat restarted (backoff 30 min)'
