#Requires -Version 5.1
<#
.SYNOPSIS
  换电脑迁移：把旧安装目录的配置迁到新目录，并统一改写路径。
.DESCRIPTION
  1) 在新目录跑一遍 install_dafeiyu.ps1（装插件、渲染 compose）；
  2) 从 -SourceDir 复制用户配置（排除登录态、状态文件、webui token）；
  3) 把所有绝对路径重写为新 `-InstallDir`。
.PARAMETER InstallDir
  新的安装目录（必填，或交互提示）。
.PARAMETER SourceDir
  旧安装目录（如 D:\qqbot）。不传则只做全新安装。
.EXAMPLE
  .\restore_on_new_pc.ps1 -InstallDir "E:\bots\dafeiyu" -SourceDir "D:\qqbot"
#>
[CmdletBinding()]
param(
    [string]$InstallDir,
    [string]$SourceDir,
    [switch]$NonInteractive,
    [switch]$RegisterAutostart
)

$ErrorActionPreference = 'Stop'
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
function Say($m, $c = 'Gray') { Write-Host $m -ForegroundColor $c }
function Write-Utf8($p, $t) { [IO.File]::WriteAllText($p, $t, $Utf8NoBom) }

# ---------------- 1. 解析目录 ----------------
if ([string]::IsNullOrWhiteSpace($InstallDir)) { $InstallDir = $env:DAFEIYU_INSTALL_DIR }
if ([string]::IsNullOrWhiteSpace($InstallDir)) {
    if ($NonInteractive -or -not [Environment]::UserInteractive) {
        $InstallDir = (Get-Location).Path
    }
    else {
        $ans = Read-Host "新安装目录（直接回车 = 当前目录 $(Get-Location).Path）"
        $InstallDir = if ([string]::IsNullOrWhiteSpace($ans)) { (Get-Location).Path } else { $ans }
    }
}
$InstallDir = [IO.Path]::GetFullPath($InstallDir.Trim().Trim('"')).TrimEnd('\', '/')
$posixDir = $InstallDir.Replace('\', '/')

Say ""
Say "==== 迁移还原 ====" 'Cyan'
Say "  新目录 : $InstallDir"
if ($SourceDir) { Say "  旧目录 : $SourceDir" }

# ---------------- 2. 先跑标准安装 ----------------
$installer = Join-Path $PSScriptRoot 'install_dafeiyu.ps1'
if (-not (Test-Path $installer)) { throw "找不到 $installer，请从仓库 scripts 目录运行" }
$installArgs = @{ InstallDir = $InstallDir; NonInteractive = $true }
if ($RegisterAutostart) { $installArgs['RegisterAutostart'] = $true }
& $installer @installArgs
if ($LASTEXITCODE -ne 0 -and $null -ne $LASTEXITCODE) { throw "install_dafeiyu.ps1 执行失败" }

# ---------------- 3. 迁移用户配置 ----------------
if ($SourceDir -and (Test-Path $SourceDir)) {
    $srcPosix = [IO.Path]::GetFullPath($SourceDir).Replace('\', '/')
    $copied = 0
    $exclude = @('cmd_config.json', 'webui.json', 'bond_state.json', 'interact_state.json',
                 'life_state.json', 'radio_state.json', 'memory.db', 'data_v3.db')

    $pairs = @(
        @{ From = Join-Path $SourceDir 'astrbot-data\config'; To = Join-Path $InstallDir 'astrbot-data\config' },
        @{ From = Join-Path $SourceDir 'astrbot-data\plugins'; To = Join-Path $InstallDir 'astrbot-data\plugins' }
    )
    foreach ($pair in $pairs) {
        if (-not (Test-Path $pair.From)) { continue }
        Get-ChildItem $pair.From -Recurse -File -Filter '*.json' -ErrorAction SilentlyContinue | ForEach-Object {
            if ($exclude -contains $_.Name) { return }
            $rel = $_.FullName.Substring($pair.From.Length).TrimStart('\')
            $target = Join-Path $pair.To $rel
            $dir = Split-Path $target -Parent
            if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
            $raw = [IO.File]::ReadAllText($_.FullName, [Text.Encoding]::UTF8)
            $raw = $raw.Replace('D:/qqbot', $posixDir).Replace('D:\qqbot', $posixDir).Replace($srcPosix, $posixDir)
            Write-Utf8 $target $raw
            $copied++
        }
    }
    Say "  [restore] 已迁移 $copied 个配置文件（已排除登录态/状态文件）" 'Green'

    $srcEnv = Join-Path $SourceDir '.env'
    $newEnv = Join-Path $InstallDir '.env'
    if ((Test-Path $srcEnv) -and (Test-Path $newEnv)) {
        $qq = (Get-Content $srcEnv -Raw) -split "`n" | Where-Object { $_ -match '^QQ_ACCOUNT=' } | Select-Object -First 1
        if ($qq) {
            $txt = [IO.File]::ReadAllText($newEnv, [Text.Encoding]::UTF8)
            $txt = [regex]::Replace($txt, 'QQ_ACCOUNT=.*', $qq.Trim())
            Write-Utf8 $newEnv $txt
            Say "  [env] 已沿用旧 .env 的 $qq"
        }
    }
}
elseif ($SourceDir) {
    Say "  ! 旧目录不存在，跳过配置迁移：$SourceDir" 'Yellow'
}

Say ""
Say "==== 迁移完成 ====" 'Cyan'
Say "  1) 检查 $InstallDir\.env（QQ_ACCOUNT 是否正确，密码留空）"
Say "  2) docker load -i <napcat 归档>.tar"
Say "  3) docker compose -f `"$InstallDir\docker-compose.yml`" up -d"
Say "  4) 扫码一次，之后开关机自动登录"
Say ""
