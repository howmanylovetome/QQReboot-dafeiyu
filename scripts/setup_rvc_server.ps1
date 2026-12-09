#Requires -Version 5.1
<#
.SYNOPSIS
  配置 RVC 真唱服务（可选）。默认关闭，不影响清唱。
.DESCRIPTION
  1) 把 -Pth / -Index 归位到 $InstallDir\rvc\models；
  2) 改写 $InstallDir\astrbot-data\config\sing_config.json 的 rvc_* 字段；
  3) 打印启动命令（需要你已装好 GPU 版 RVC 与 rvc-python）。
  没有显卡 / 没有模型时不要运行本脚本，保持 rvc_model_name 为空即可自动降级。
.PARAMETER InstallDir
  安装目录。缺省读取 .dafeiyu-install.json，再缺省用当前目录。
.EXAMPLE
  .\setup_rvc_server.ps1 -InstallDir "E:\bots\dafeiyu" -Pth "D:\models\roxy.pth" -Index "D:\models\roxy.index" -ModelName roxy
#>
[CmdletBinding()]
param(
    [string]$InstallDir,
    [string]$Pth,
    [string]$Index,
    [string]$ModelName = 'roxy',
    [int]$ApiPort = 7865,
    [int]$Pitch = 0,
    [string]$F0Method = 'rmvpe',
    [switch]$Disable,
    [switch]$NonInteractive
)

$ErrorActionPreference = 'Stop'
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
function Say($m, $c = 'Gray') { Write-Host $m -ForegroundColor $c }
function Write-Utf8($p, $t) { [IO.File]::WriteAllText($p, $t, $Utf8NoBom) }

# ---------------- 1. 解析安装目录 ----------------
if ([string]::IsNullOrWhiteSpace($InstallDir)) { $InstallDir = $env:DAFEIYU_INSTALL_DIR }
if ([string]::IsNullOrWhiteSpace($InstallDir)) { $InstallDir = (Get-Location).Path }
$InstallDir = [IO.Path]::GetFullPath($InstallDir.Trim().Trim('"')).TrimEnd('\', '/')
$manifest = Join-Path $InstallDir '.dafeiyu-install.json'
if (Test-Path $manifest) {
    $InstallDir = (Get-Content $manifest -Raw | ConvertFrom-Json).installDir.Replace('/', '\')
}
if (-not (Test-Path (Join-Path $InstallDir 'astrbot-data'))) {
    throw "在 $InstallDir 下找不到 astrbot-data，请先运行 install_dafeiyu.ps1 -InstallDir `"$InstallDir`""
}
$posixDir = $InstallDir.Replace('\', '/')

Say ""
Say "==== RVC 真唱服务配置 ====" 'Cyan'
Say "  安装目录 : $InstallDir"
Say "  API 端口 : $ApiPort"

# ---------------- 2. 模型归位 ----------------
$modelDir = Join-Path $InstallDir 'rvc\models'
$apiDir   = Join-Path $InstallDir 'rvc\api'
New-Item -ItemType Directory -Path $modelDir, $apiDir -Force | Out-Null

function Copy-Model($srcPath, $ext) {
    if ([string]::IsNullOrWhiteSpace($srcPath)) { return $null }
    if (-not (Test-Path $srcPath)) { throw "模型文件不存在：$srcPath" }
    $dst = Join-Path $modelDir ("$ModelName$ext")
    Copy-Item $srcPath $dst -Force
    Say "  [model] $srcPath -> $dst" 'Green'
    return $dst
}
$pthDst   = Copy-Model $Pth '.pth'
$indexDst = Copy-Model $Index '.index'

# ---------------- 3. 改写 sing_config.json ----------------
$singCfg = Join-Path $InstallDir 'astrbot-data\config\sing_config.json'
if (-not (Test-Path $singCfg)) { throw "找不到配置：$singCfg" }
$cfg = Get-Content $singCfg -Raw -Encoding UTF8 | ConvertFrom-Json

if ($Disable) {
    $cfg.rvc_enabled = $false
    $cfg.rvc_model_name = ''
    Say "  [config] RVC 已关闭（rvc_model_name 置空，插件自动清唱）" 'Yellow'
}
else {
    if (-not $pthDst -and -not $cfg.rvc_model_name) {
        Say "  ! 没有传入 -Pth，也没有已配置的 rvc_model_name：保持关闭状态" 'Yellow'
        $cfg.rvc_enabled = $false
    }
    else {
        $cfg.rvc_enabled = $true
        $cfg.rvc_model_name = $ModelName
        $cfg.rvc_api_url = "http://127.0.0.1:$ApiPort"
        $cfg.rvc_pitch = $Pitch
        $cfg.rvc_f0_method = $F0Method
        Say "  [config] rvc_enabled=true, model=$ModelName, pitch=$Pitch, url=http://127.0.0.1:$ApiPort" 'Green'
    }
}

$json = $cfg | ConvertTo-Json -Depth 20
Write-Utf8 $singCfg $json
Say "  [config] $singCfg 已更新"

# ---------------- 4. 部署 /infer 适配器 ----------------
$adapter = Join-Path $PSScriptRoot 'rvc_api_server.py'
if (Test-Path $adapter) {
    Copy-Item $adapter (Join-Path $apiDir 'rvc_api_server.py') -Force
    Say "  [api] 适配器 -> $apiDir\rvc_api_server.py"
}

$python = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $python) { $python = (Get-Command py -ErrorAction SilentlyContinue).Source }

Say ""
Say "==== 收尾 ====" 'Cyan'
Say "  RVC 服务需要 GPU + Python 环境，请先安装依赖："
Say "    python -m pip install -r https://raw.githubusercontent.com/RVC-Project/Retrieval-based-Voice-Conversion-WebUI/main/requirements.txt"
Say "    python -m pip install rvc-python fastapi uvicorn python-multipart"
Say ""
Say "  启动服务："
Say "    python `"$apiDir\rvc_api_server.py`" --models `"$modelDir`" --port $ApiPort --device cuda:0"
Say ""
Say "  模型说明：$modelDir 下需有 $ModelName.pth（必需）与 $ModelName.index（可选，检索增强）"
Say "  自检：浏览器打开 http://127.0.0.1:$ApiPort/health"
Say "  验证：发「唱首歌」，日志出现 rvc 调用即成功；失败插件会静默降级为清唱"
Say ""
