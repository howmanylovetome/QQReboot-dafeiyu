#Requires -Version 5.1
<#
.SYNOPSIS
  开机拉起 AstrBot + NapCat（自动定位安装目录，不写死盘符）
.PARAMETER InstallDir
  安装目录。缺省 = 本脚本所在目录（由安装器复制到安装目录根下）。
#>
param([string]$InstallDir = $PSScriptRoot)

$ErrorActionPreference = 'SilentlyContinue'

if ([string]::IsNullOrWhiteSpace($InstallDir)) { $InstallDir = $PSScriptRoot }
$InstallDir = [IO.Path]::GetFullPath($InstallDir).TrimEnd('\', '/')
$manifest = Join-Path $InstallDir '.dafeiyu-install.json'
if (Test-Path $manifest) {
    try { $InstallDir = (Get-Content $manifest -Raw | ConvertFrom-Json).installDir.Replace('/', '\') } catch { }
}

$log = Join-Path $InstallDir 'boot.log'
$qrDir = Join-Path $InstallDir 'qr'
New-Item -ItemType Directory -Path $qrDir -Force | Out-Null

function Write-Log([string]$m) {
    "$(Get-Date -Format 'MM-dd HH:mm:ss')  $m" | Add-Content -Path $log -Encoding UTF8
}

# ---------- 定位 docker ----------
$docker = (Get-Command docker -ErrorAction SilentlyContinue).Source
if (-not $docker) {
    foreach ($p in "$env:ProgramFiles\Docker\Docker\resources\bin\docker.exe",
                  "$env:ProgramFiles\Docker\Docker\Docker Desktop.exe") {
        if (Test-Path $p) { if ($p -like '*docker.exe') { $docker = $p } }
    }
}
if (-not $docker) { Write-Log 'boot: docker not found - abort'; return }

$desktopExe = "$env:ProgramFiles\Docker\Docker\Docker Desktop.exe"

# ---------- 1. 确保 Docker Desktop 在跑 ----------
if (-not (Get-Process 'Docker Desktop' -ErrorAction SilentlyContinue)) {
    Write-Log 'boot: Docker Desktop not running -> launching'
    if (Test-Path $desktopExe) { Start-Process $desktopExe }
    Start-Sleep -Seconds 8
}
else { Write-Log 'boot: Docker Desktop already running' }

# ---------- 2. 等引擎就绪（最多 5 分钟）----------
$ready = $false
for ($i = 0; $i -lt 60; $i++) {
    $v = & $docker info --format '{{.ServerVersion}}' 2>$null
    if ($LASTEXITCODE -eq 0 -and $v) { $ready = $true; break }
    Start-Sleep -Seconds 5
}
if (-not $ready) { Write-Log 'boot: docker engine not ready after 5 min, giving up'; return }
Write-Log "boot: engine ready ($v)"

# ---------- 3. 拉起 compose 栈 ----------
& $docker compose -f (Join-Path $InstallDir 'docker-compose.yml') up -d 2>&1 | Out-Null
Write-Log 'boot: compose up -d executed'

# ---------- 3.5 edge-tts 依赖自愈（镜像更新会丢）----------
& $docker exec astrbot python -c "import edge_tts" 2>&1 | Out-Null
if ($LASTEXITCODE -ne 0) {
    & $docker exec astrbot pip install --no-cache-dir edge-tts 2>&1 | Out-Null
    Write-Log 'boot: edge-tts installed'
}
else { Write-Log 'boot: edge-tts present' }

# ---------- 4. 40 秒后检查是否在线 ----------
Start-Sleep -Seconds 40
$est = (& $docker exec astrbot sh -c "grep 1837 /proc/net/tcp | grep -c ' 01 '").Trim()
if ($est -and [int]$est -gt 0) {
    Write-Log 'boot: websocket established - bot online'
}
else {
    Write-Log 'boot: bot offline - login verification required (see watchdog.log)'
    Start-Sleep -Seconds 15
    & $docker cp napcat:/app/napcat/cache/qrcode.png (Join-Path $qrDir 'qrcode.png') 2>$null | Out-Null
    if (Test-Path (Join-Path $qrDir 'qrcode.png')) {
        Add-Type -AssemblyName System.Drawing
        $src = [System.Drawing.Image]::FromFile((Join-Path $qrDir 'qrcode.png'))
        $bmp = New-Object System.Drawing.Bitmap(600, 600)
        $g = [System.Drawing.Graphics]::FromImage($bmp)
        $g.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::NearestNeighbor
        $g.DrawImage($src, 0, 0, 600, 600)
        $g.Dispose()
        $bmp.Save((Join-Path $qrDir 'qrcode_big.png'), [System.Drawing.Imaging.ImageFormat]::Png)
        $bmp.Dispose(); $src.Dispose()
        Write-Log "boot: offline -> QR saved to $qrDir\qrcode_big.png, 请用手机 QQ 扫码"
    }
}
