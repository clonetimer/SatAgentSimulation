<#
.SYNOPSIS
停止 Windows 工作台后台进程。
.DESCRIPTION
用途：停止 Windows 工作台后台进程。
参数：环境变量 SAT_SIM_API_ARTIFACTS_ROOT。
输出：停止进程并清理 PID 文件。
#>
$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$HostName = if ($env:SAT_SIM_HOST) { $env:SAT_SIM_HOST } else { "127.0.0.1" }
$Port = if ($env:SAT_SIM_PORT) { $env:SAT_SIM_PORT } else { "8000" }
$Config = & "$PSScriptRoot\read_windows_workbench_config.ps1" -Root $Root -HostName $HostName -Port $Port
$PidFile = Join-Path $Config.ArtifactsRoot "control_plane.pid"
if (-not (Test-Path $PidFile)) { Write-Host "[sat-sim] 未发现运行中的服务。"; exit 0 }
$PidValue = [int](Get-Content $PidFile)
$Process = Get-Process -Id $PidValue -ErrorAction SilentlyContinue
if ($Process) {
    Stop-Process -Id $PidValue
    $Process.WaitForExit(10000) | Out-Null
    if (Get-Process -Id $PidValue -ErrorAction SilentlyContinue) { Stop-Process -Id $PidValue -Force }
}
Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
Write-Host "[sat-sim] 服务已停止。" -ForegroundColor Green
