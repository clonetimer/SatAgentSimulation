<#
.SYNOPSIS
以前台方式启动 Windows 本地工作台服务。
.DESCRIPTION
用途：从当前仓库源码启动本地服务；相对 VENV_DIR 按仓库根目录解析。
启动前检查 FastAPI、当前源码导入位置和 13 项已登记遥控指令，
并强制确认载荷观测与数据生成率指令已加载。
参数：环境变量 VENV_DIR、SAT_SIM_HOST、SAT_SIM_PORT、SAT_SIM_RUNS_ROOT、SAT_SIM_API_ARTIFACTS_ROOT。
输出：启动 sat_sim.agent_cli serve。
#>
$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$VenvSetting = if ($env:VENV_DIR) { $env:VENV_DIR } else { ".venv" }
$Venv = if ([System.IO.Path]::IsPathRooted($VenvSetting)) { $VenvSetting } else { Join-Path $Root $VenvSetting }
$Python = Join-Path $Venv "Scripts\python.exe"
$HostName = if ($env:SAT_SIM_HOST) { $env:SAT_SIM_HOST } else { "127.0.0.1" }
$Port = if ($env:SAT_SIM_PORT) { $env:SAT_SIM_PORT } else { "8000" }
$Config = & "$PSScriptRoot\read_windows_workbench_config.ps1" -Root $Root -HostName $HostName -Port $Port
if (-not (Test-Path $Python)) { throw "找不到当前工作区 Python 环境：$Python" }

$PreviousLocation = Get-Location
$PreviousInteractive = $env:SAT_SIM_INTERACTIVE_ENABLED
$PreviousPythonPath = $env:PYTHONPATH
try {
    Set-Location $Root
    $SourcePath = Join-Path $Root "src"
    $env:PYTHONPATH = if ($PreviousPythonPath) {
        "$SourcePath$([System.IO.Path]::PathSeparator)$PreviousPythonPath"
    } else {
        $SourcePath
    }
    $env:SAT_SIM_INTERACTIVE_ENABLED = $Config.InteractiveEnabled
    & $Python -c "import pathlib, sat_sim; from sat_sim.api import create_app; from sat_sim.interactive.command_catalog import CommandCatalog; create_app(embedded_worker=False); operations=set(CommandCatalog.default().operations()); required={'payload.observation.set','payload.data_rate.set'}; print('[sat-sim] source:', pathlib.Path(sat_sim.__file__).resolve()); print('[sat-sim] registered telecommands:', len(operations)); print('[sat-sim] payload telecommands:', ', '.join(sorted(operations & required))); missing=required-operations; raise SystemExit('missing required payload telecommands: '+', '.join(sorted(missing)) if missing else 0)"
    if ($LASTEXITCODE -ne 0) { throw "FastAPI 或遥控目录启动前检查失败，退出码：$LASTEXITCODE" }
    & $Python -m sat_sim.agent_cli serve --host $HostName --port $Port --runs-root $Config.RunsRoot --artifacts-root $Config.ArtifactsRoot
} finally {
    if ($null -eq $PreviousInteractive) {
        Remove-Item Env:SAT_SIM_INTERACTIVE_ENABLED -ErrorAction SilentlyContinue
    } else {
        $env:SAT_SIM_INTERACTIVE_ENABLED = $PreviousInteractive
    }
    if ($null -eq $PreviousPythonPath) {
        Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
    } else {
        $env:PYTHONPATH = $PreviousPythonPath
    }
    Set-Location $PreviousLocation
}
