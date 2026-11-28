<#
.SYNOPSIS
以前台方式启动 Windows 本地工作台服务。
.DESCRIPTION
用途：以前台方式启动 Windows 本地工作台服务。
参数：环境变量 VENV_DIR、SAT_SIM_HOST、SAT_SIM_PORT、SAT_SIM_RUNS_ROOT、SAT_SIM_API_ARTIFACTS_ROOT。
输出：启动 sat_sim.agent_cli serve。
#>
$ErrorActionPreference = "Stop"
$Venv = if ($env:VENV_DIR) { $env:VENV_DIR } else { ".venv" }
$HostName = if ($env:SAT_SIM_HOST) { $env:SAT_SIM_HOST } else { "127.0.0.1" }
$Port = if ($env:SAT_SIM_PORT) { $env:SAT_SIM_PORT } else { "8000" }
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$Config = & "$PSScriptRoot\read_windows_workbench_config.ps1" -Root $Root -HostName $HostName -Port $Port
$PreviousInteractive = $env:SAT_SIM_INTERACTIVE_ENABLED
try {
    $env:SAT_SIM_INTERACTIVE_ENABLED = $Config.InteractiveEnabled
    & "$Venv\Scripts\python.exe" -c "from sat_sim.api import create_app; create_app(embedded_worker=False); print('[sat-sim] FastAPI lifespan preflight: PASS')"
    if ($LASTEXITCODE -ne 0) { throw "FastAPI 启动前检查失败，退出码：$LASTEXITCODE" }
    & "$Venv\Scripts\python.exe" -m sat_sim.agent_cli serve --host $HostName --port $Port --runs-root $Config.RunsRoot --artifacts-root $Config.ArtifactsRoot
} finally {
    $env:SAT_SIM_INTERACTIVE_ENABLED = $PreviousInteractive
}
