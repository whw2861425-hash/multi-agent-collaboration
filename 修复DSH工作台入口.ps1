#requires -Version 7.0
<#
.SYNOPSIS
  修复 DSH 侧边栏“打开模型工作台”404：卸载 0.2.19-rc5 旧包，安装已修复的同名插件。
.DESCRIPTION
  只在 DSH 完全退出后执行；按旧安装收据卸载，再用官方 CLI 安装新包。
  任何一步无法确认都会中止，不自动重试，不删除未知插件或其他设置。
.PARAMETER CheckOnly
  只检查前置条件并打印计划，不修改任何文件/注册表。
.PARAMETER NoStart
  安装并验证插件后保留 DSH 关闭。
.PARAMETER ResolveOfflineUninstall
  仅当旧收据明确记录卸载缺少离线缓存时，核对原包后联网恢复一次。
#>
[CmdletBinding()]
param(
  [string]$Workbench = $PSScriptRoot,
  [string]$DshHome = (Join-Path $env:USERPROFILE '.dsh'),
  [string]$Executable = 'D:\deepseek harness\DeepSeek Harness.exe',
  [string]$PanelUrl = 'http://127.0.0.1:8765',
  [string]$OldInstall = '',
  [switch]$CheckOnly,
  [switch]$NoStart,
  [switch]$ResolveOfflineUninstall
)

$ErrorActionPreference = 'Stop'
if (Test-Path Variable:PSNativeCommandUseErrorActionPreference) {
  $PSNativeCommandUseErrorActionPreference = $false
}
function Fail([string]$message) { Write-Host "❌ $message" -ForegroundColor Red; exit 1 }
function Info([string]$message) { Write-Host "• $message" }
function Ok([string]$message) { Write-Host "✅ $message" -ForegroundColor Green }

foreach ($p in @($Workbench, $DshHome, $Executable)) {
  if (-not (Test-Path -LiteralPath $p)) { Fail "路径不存在：$p" }
}
$Workbench = (Resolve-Path -LiteralPath $Workbench).ProviderPath
$DshHome = (Resolve-Path -LiteralPath $DshHome).ProviderPath
$Executable = (Resolve-Path -LiteralPath $Executable).ProviderPath
$python = Join-Path $Workbench '.local-worker\venv\Scripts\python.exe'
$desktopCli = Join-Path $Workbench '.local-worker\dsh_brain_desktop.py'
$profile = Join-Path $DshHome 'profiles\desktop'
foreach ($p in @($python, $desktopCli)) {
  if (-not (Test-Path -LiteralPath $p -PathType Leaf)) { Fail "文件不存在：$p" }
}
$env:PYTHONIOENCODING = 'utf-8'

Info '检查 DSH 是否完全退出…'
try {
  $exeName = [IO.Path]::GetFileName($Executable).Replace("'", "''")
  $running = @(Get-CimInstance Win32_Process -Filter "Name = '$exeName'" | Where-Object {
    -not $_.ExecutablePath -or ($_.ExecutablePath -ieq $Executable)
  })
} catch {
  Fail "无法核对 DSH 进程：$($_.Exception.Message)"
}
if ($running.Count -gt 0) {
  Fail "DSH 仍在运行（PID: $($running.ProcessId -join ', ')）。请完全退出 DSH 后重新运行本脚本。"
}
Ok 'DSH 未运行'

$manifestFile = Join-Path $profile 'package.json'
if (-not (Test-Path -LiteralPath $manifestFile)) { Fail "找不到 DSH profile：$manifestFile" }
try {
  $manifest = Get-Content -LiteralPath $manifestFile -Raw -Encoding UTF8 | ConvertFrom-Json
} catch {
  Fail "无法读取 DSH profile：$($_.Exception.Message)"
}
$dep = $manifest.dependencies.'model-desk-dsh-brain'
$registeredDirectory = $null
if ($dep -is [string] -and $dep.StartsWith('file:')) {
  $tgz = $dep.Substring(5) -replace '/', '\'
  if (-not [IO.Path]::IsPathRooted($tgz)) { $tgz = Join-Path $profile $tgz }
  $registeredDirectory = Split-Path -Parent ([IO.Path]::GetFullPath($tgz))
}
if (-not $OldInstall) {
  if ($registeredDirectory) {
    $OldInstall = $registeredDirectory
  } elseif ($dep -or $manifest.dsh.profile.bundles -contains 'model-desk-dsh-brain') {
    Fail '插件已登记但无法从 dependencies 定位安装目录；请用 -OldInstall 指定原 ToolConfigs\dsh-brain-* 目录。'
  }
}

if ($OldInstall) {
  $receipt = Join-Path $OldInstall 'receipt.json'
  $planFile = Join-Path $OldInstall 'plan.json'
  if (-not (Test-Path -LiteralPath $receipt -PathType Leaf) -or -not (Test-Path -LiteralPath $planFile -PathType Leaf)) {
    Fail "旧安装目录缺少 receipt.json 或 plan.json：$OldInstall"
  }
  try {
    $oldPlan = Get-Content -LiteralPath $planFile -Raw -Encoding UTF8 | ConvertFrom-Json
    $record = Get-Content -LiteralPath $receipt -Raw -Encoding UTF8 | ConvertFrom-Json
    $OldInstall = (Resolve-Path -LiteralPath $OldInstall).ProviderPath
    $oldDshHome = (Resolve-Path -LiteralPath $oldPlan.dsh_home).ProviderPath
    $oldExecutable = (Resolve-Path -LiteralPath $oldPlan.dsh_exe).ProviderPath
  } catch {
    Fail "无法核对旧安装计划或收据：$($_.Exception.Message)"
  }
  if ($oldDshHome -ine $DshHome -or $oldExecutable -ine $Executable -or
      ($registeredDirectory -and $OldInstall -ine $registeredDirectory)) {
    Fail '旧安装计划、当前插件引用或目标 DSH 不匹配。'
  }
  if ($record.state -notin @('installed', 'installing', 'attention', 'uninstalled')) {
    Fail '旧安装收据尚未确认，请先核对收据状态。'
  }
  if ($ResolveOfflineUninstall) {
    $codes = @($record.cli_diagnostic.error_codes | Where-Object { $_ })
    if ($record.state -ne 'attention' -or $record.effect_unknown -ne $true -or -not $record.package_confirmed -or
        $record.uninstall_network -or $record.uninstall_attempt_history -or $codes.Count -eq 0 -or
        @($codes | Where-Object { $_ -notin @('ERR_PNPM_NO_OFFLINE_META', 'ERR_PNPM_NO_OFFLINE_TARBALL') }).Count -gt 0) {
      Fail '旧收据没有可联网恢复的首次离线卸载失败。'
    }
  } elseif ($record.effect_unknown -ne $false) {
    Fail '上次卸载效果未确认。若原收据记录缺少离线缓存，可用 -ResolveOfflineUninstall 核对后联网恢复一次。'
  }
  Info "旧安装目录：$OldInstall"
} else {
  if ($ResolveOfflineUninstall) { Fail '没有原插件安装收据可供恢复。' }
  Info '未发现已安装的 model-desk-dsh-brain（将只做新装）'
}

Info '检查模型工作台后台…'
$panelUri = $null
if (-not [uri]::TryCreate($PanelUrl, [UriKind]::Absolute, [ref]$panelUri) -or $panelUri.Scheme -ne 'http' -or
    $panelUri.Host -notin @('127.0.0.1', 'localhost', '[::1]') -or $panelUri.UserInfo -or
    $panelUri.AbsolutePath -ne '/' -or $panelUri.Query -or $panelUri.Fragment) {
  Fail 'PanelUrl 需要是本机回环 HTTP 地址，且不能带路径、账号或查询参数。'
}
$PanelUrl = $panelUri.GetLeftPart([UriPartial]::Authority)
try {
  $ready = Invoke-RestMethod -Uri "$PanelUrl/api/ready" -TimeoutSec 5 -MaximumRedirection 0
  $panelRoot = [IO.Path]::GetFullPath([string]$ready.workspace)
} catch {
  Fail "模型工作台就绪检查失败，请先打开当前安装的工作台：$($_.Exception.Message)"
}
if ($ready.service -ne 'model-desk' -or $ready.ready -ne $true -or $panelRoot -ine $Workbench) {
  Fail '端口上的工作台与当前安装目录不匹配。'
}
Ok '模型工作台已就绪'

$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$suffix = [guid]::NewGuid().ToString('N').Substring(0, 8)
$toolsRoot = Join-Path $env:LOCALAPPDATA 'ToolConfigs\ModelDesk'
$newInstall = Join-Path $toolsRoot "dsh-brain-$stamp-$suffix-fix"
Info "新安装目录：$newInstall"
if ($CheckOnly) {
  Ok '前置检查通过（仅检查；未做任何修改）'
  Write-Host '执行修复时，请沿用原参数并去掉 -CheckOnly。'
  exit 0
}

try {
  [void][IO.Directory]::CreateDirectory($toolsRoot)
} catch {
  Fail "无法创建新安装的父目录：$($_.Exception.Message)"
}
if ($OldInstall) {
  if ($ResolveOfflineUninstall) {
    Info '按原收据核对后联网完成旧插件卸载…'
    & $python $desktopCli uninstall --directory $OldInstall --resolve-offline-cache
  } else {
    Info '按旧收据联网卸载旧插件…'
    & $python $desktopCli uninstall --directory $OldInstall --online
  }
  if ($LASTEXITCODE -ne 0) { Fail '卸载未完成；保留原收据，未继续安装。' }
  Ok '旧插件已卸载'
}

Info '准备修复包…'
& $python $desktopCli prepare --output $newInstall --workbench $Workbench --python $python --executable $Executable --home $DshHome --panel-url $PanelUrl
if ($LASTEXITCODE -ne 0) { Fail "新包准备失败。请核对旧收据和准备目录：$newInstall" }
Ok '修复包已生成'

Info '安装修复包…'
& $python $desktopCli install --directory $newInstall --online
if ($LASTEXITCODE -ne 0) { Fail "安装未确认，请核对收据：$newInstall" }

Info '核对安装结果…'
$result = & $python $desktopCli check --directory $newInstall
if ($LASTEXITCODE -ne 0) { Fail "安装核查未通过，请保留收据：$newInstall" }
try {
  $verified = $result | ConvertFrom-Json
} catch {
  Fail "无法解析安装核查结果，请保留收据：$newInstall"
}
$configPath = Join-Path $newInstall 'config.json'
if ($verified.installed -ne $true -or $verified.ready -ne $true) {
  Fail "安装状态或用户配置未确认，请核对收据：$newInstall"
}
Ok '插件已安装，收据及用户配置已核对'

if (-not $NoStart) {
  Info '启动 DSH…'
  $previousConfig = $env:MODEL_DESK_DSH_BRAIN_CONFIG
  try {
    $env:MODEL_DESK_DSH_BRAIN_CONFIG = $configPath
    Start-Process -FilePath $Executable | Out-Null
  } finally {
    $env:MODEL_DESK_DSH_BRAIN_CONFIG = $previousConfig
  }
  Ok '已启动 DSH，请点击侧边栏「打开模型工作台」验证。'
} else {
  Ok '下次启动 DSH 后，请点击侧边栏「打开模型工作台」验证。'
}
Write-Host ''
Write-Host "卸载新包：& `"$python`" `"$desktopCli`" uninstall --directory `"$newInstall`""
