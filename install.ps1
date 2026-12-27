param(
    [switch]$Uninstall,
    [string]$PluginDir = (Join-Path $env:USERPROFILE ".gemini\config\plugins\agy-cursor")
)

$ErrorActionPreference = "Stop"
$RepoDir = Split-Path -Parent $MyInvocation.MyCommand.Path

if ($Uninstall) {
    if (Test-Path $PluginDir) {
        Remove-Item -Recurse -Force $PluginDir
    }
    Write-Host "Uninstalled agy-cursor plugin from $PluginDir."
    Write-Host "To also uninstall the Python package, run: python -m pip uninstall -y agy-cursor"
    exit 0
}

function Find-Python {
    foreach ($cand in @(@("py", "-3"), @("python"), @("python3"))) {
        $exe = $cand[0]
        $prefix = @()
        if ($cand.Length -gt 1) { $prefix = $cand[1..($cand.Length - 1)] }
        if (Get-Command $exe -ErrorAction SilentlyContinue) {
            & $exe @prefix -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" 2>$null
            if ($LASTEXITCODE -eq 0) {
                $resolved = (& $exe @prefix -c "import sys; print(sys.executable)").Trim()
                return $resolved
            }
        }
    }
    throw "Python 3.10+ not found. Install Python from https://www.python.org/downloads/ and re-run."
}

$PythonExe = Find-Python
Write-Host "Using Python: $PythonExe"

$InVenv = (& $PythonExe -c "import sys; print('1' if sys.prefix != sys.base_prefix else '0')").Trim()
$PipArgs = @("-m", "pip", "install")
if ($InVenv -ne "1") {
    $PipArgs += "--user"
}

& $PythonExe @PipArgs -e $RepoDir
if ($LASTEXITCODE -ne 0) {
    Write-Warning "Editable install failed; retrying standard install..."
    & $PythonExe @PipArgs $RepoDir
    if ($LASTEXITCODE -ne 0) {
        throw "pip install failed."
    }
}

if (Test-Path $PluginDir) {
    Remove-Item -Recurse -Force $PluginDir
}
New-Item -ItemType Directory -Force -Path (Join-Path $PluginDir "skills\screen-control") | Out-Null
Copy-Item (Join-Path $RepoDir "plugin\plugin.json") (Join-Path $PluginDir "plugin.json") -Force
Copy-Item (Join-Path $RepoDir "plugin\skills\screen-control\SKILL.md") (Join-Path $PluginDir "skills\screen-control\SKILL.md") -Force

# Invoke via python.exe -m agy_cursor.cli mcp so Antigravity GUI works even if
# Python's Scripts\ directory is not on PATH.
$McpConfig = @{
    mcpServers = @{
        "agy-cursor" = @{
            command = $PythonExe
            args = @("-m", "agy_cursor.cli", "mcp")
        }
    }
} | ConvertTo-Json -Depth 4
[System.IO.File]::WriteAllText((Join-Path $PluginDir "mcp_config.json"), $McpConfig + "`n", [System.Text.UTF8Encoding]::new($false))

Write-Host ""
Write-Host "Installed agy-cursor:"
Write-Host "  Plugin: $PluginDir"
Write-Host "  Python: $PythonExe"
Write-Host ""
Write-Host "Environment check (agy-cursor doctor):"
& $PythonExe -m agy_cursor.cli doctor
Write-Host ""
Write-Host "Next: run /mcp (or restart agy) in CLI, or check Plugins > Installed in Antigravity GUI."
