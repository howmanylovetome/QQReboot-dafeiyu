#Requires -Version 5.1
<#
.SYNOPSIS
  大肥鱼 · 抖音扫码登录（宿主机侧，有头模式）
.DESCRIPTION
  用本机已安装的 Edge/Chrome 打开抖音，扫码一次后 Cookie 持久化到
  <InstallDir>\data\douyin_profile，之后插件刷视频不再需要登录。
  不下载任何浏览器内核；只按需 pip 安装 playwright。
.PARAMETER InstallDir
  安装目录。缺省读取 .dafeiyu-install.json，再缺省用仓库根目录。
.EXAMPLE
  .\login_douyin.ps1 -InstallDir "E:\bots\dafeiyu"
#>
[CmdletBinding()]
param(
    [string]$InstallDir,
    [int]$TimeoutSec = 180,
    [switch]$Serve
)

$ErrorActionPreference = 'Stop'
function Say($m, $c = 'Gray') { Write-Host $m -ForegroundColor $c }

$scriptDir = Split-Path -Parent $PSScriptRoot
if ([string]::IsNullOrWhiteSpace($InstallDir)) { $InstallDir = $env:DAFEIYU_INSTALL_DIR }
if ([string]::IsNullOrWhiteSpace($InstallDir)) {
    foreach ($c in @($PSScriptRoot, $scriptDir)) {
        if (Test-Path (Join-Path $c '.dafeiyu-install.json')) {
            $InstallDir = (Get-Content (Join-Path $c '.dafeiyu-install.json') -Raw | ConvertFrom-Json).installDir.Replace('/', '\')
            break
        }
    }
}
if ([string]::IsNullOrWhiteSpace($InstallDir)) { $InstallDir = $scriptDir }
$InstallDir = [IO.Path]::GetFullPath($InstallDir.Trim().Trim('"')).TrimEnd('\', '/')
Say "安装目录: $InstallDir" 'Cyan'

$agent = Join-Path $PSScriptRoot 'douyin_browser.py'
if (-not (Test-Path $agent)) { throw "找不到 douyin_browser.py（应与本脚本同目录）" }

$py = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $py) { throw "未找到 python，请先安装 Python 3.10+" }

Say ""
Say "[1/3] 环境自检" 'Cyan'
& $py $agent --install-dir $InstallDir --selftest

$probe = & $py -c "import playwright" 2>&1
if ($LASTEXITCODE -ne 0) {
    Say ""
    Say "缺少 playwright，开始安装（只装 Python 包，不下浏览器内核）..." 'Yellow'
    & $py -m pip install --disable-pip-version-check playwright
    if ($LASTEXITCODE -ne 0) { throw "playwright 安装失败，请手动执行：python -m pip install playwright" }
}

if ($Serve) {
    Say ""
    Say "[2/2] 启动常驻代理（插件通过 host.docker.internal:7980 调用）" 'Cyan'
    Say "  保持本窗口开着；Ctrl+C 结束。" 'Yellow'
    & $py $agent --install-dir $InstallDir --serve --port 7980
    return
}

Say ""
Say "[2/3] 打开抖音扫码（有头模式，扫码后自动关闭）" 'Cyan'
& $py $agent --install-dir $InstallDir --login --login-timeout $TimeoutSec
$code = $LASTEXITCODE

Say ""
if ($code -eq 0) {
    Say "[3/3] 登录成功，Cookie 已保存到 $InstallDir\data\douyin_profile" 'Green'
    Say "     下一步：启常驻代理 -> .\login_douyin.ps1 -InstallDir `"$InstallDir`" -Serve" 'Green'
}
else {
    Say "[3/3] 登录未完成（超时或被拦），检查是否有验证码，重跑本脚本即可" 'Yellow'
}
