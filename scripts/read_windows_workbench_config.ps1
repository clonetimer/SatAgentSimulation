<#
用途：解析 Windows 工作台的服务启动配置
参数：Root、HostName、Port
输出：运行目录、制品目录和交互服务开关
#>
param(
    [string]$Root,
    [string]$HostName,
    [string]$Port
)

$localPath = Join-Path $Root ".env.workbench-8000.psd1"
$local = @{}
if ($HostName -eq "127.0.0.1" -and $Port -eq "8000" -and (Test-Path -LiteralPath $localPath)) {
    $local = Import-PowerShellDataFile -LiteralPath $localPath -ErrorAction Stop
}

function Resolve-WorkspacePath([string]$Value) {
    if ([IO.Path]::IsPathRooted($Value)) { return $Value }
    return Join-Path $Root $Value
}

$runs = if ($env:SAT_SIM_RUNS_ROOT) { $env:SAT_SIM_RUNS_ROOT } elseif ($local.RunsRoot) { $local.RunsRoot } else { "runs" }
$artifacts = if ($env:SAT_SIM_API_ARTIFACTS_ROOT) { $env:SAT_SIM_API_ARTIFACTS_ROOT } elseif ($local.ArtifactsRoot) { $local.ArtifactsRoot } else { ".sat_sim_api" }
$interactive = if ($env:SAT_SIM_INTERACTIVE_ENABLED) { $env:SAT_SIM_INTERACTIVE_ENABLED } else { $local.InteractiveEnabled }
@{
    RunsRoot = Resolve-WorkspacePath $runs
    ArtifactsRoot = Resolve-WorkspacePath $artifacts
    InteractiveEnabled = $interactive
}
