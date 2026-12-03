# Quick end-to-end validation without packaging.
# Prereqs on the Windows machine: uv installed (frpc not needed for this link test).
# Usage: .\start.ps1 -ProjectPath D:\projects\my-repo

param(
    [Parameter(Mandatory = $true)][string]$ProjectPath,
    [int]$SerenaPort = 9121,
    [int]$McpoPort = 8200
)

$jobs = @()

$jobs += Start-Job -Name serena -ScriptBlock {
    param($p, $port)
    uvx --from git+https://github.com/oraios/serena serena start-mcp-server `
        --context ide-assistant --transport streamable-http --port $port --project $p
} -ArgumentList $ProjectPath, $SerenaPort

Write-Host "waiting for serena on :$SerenaPort ..."
while (-not (Test-NetConnection 127.0.0.1 -Port $SerenaPort -InformationLevel Quiet -WarningAction SilentlyContinue)) {
    Start-Sleep -Seconds 1
}

$jobs += Start-Job -Name mcpo -ScriptBlock {
    param($port, $serena)
    uvx mcpo --port $port --server-type streamable_http "http://127.0.0.1:$serena/mcp"
} -ArgumentList $McpoPort, $SerenaPort

Write-Host "serena -> http://127.0.0.1:$SerenaPort/mcp"
Write-Host "mcpo   -> http://127.0.0.1:$McpoPort/docs"
Write-Host "Jobs: $($jobs.Name). Stop with: Get-Job | Stop-Job | Remove-Job"
