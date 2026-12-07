[CmdletBinding()]
param(
    [string]$ConfigPath = ""
)

$ErrorActionPreference = "Stop"

if (-not $ConfigPath) {
    $ConfigPath = Join-Path (Split-Path -Parent $PSScriptRoot) "config\herdr_projects.json"
}

if (-not (Test-Path -LiteralPath $ConfigPath)) {
    Write-Error "Config not found: $ConfigPath"
    exit 1
}

function Normalize-Cwd {
    param([string]$PathText)
    if (-not $PathText) { return "" }
    return $PathText.Trim().TrimEnd('\', '/').ToLowerInvariant()
}

$projects = Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json

# Ensure herdr server is reachable
$panesJson = herdr pane list 2>$null
if ($LASTEXITCODE -ne 0 -or -not $panesJson) {
    Write-Error "herdr server is not running. Start herdr first."
    exit 1
}

$paneList = ($panesJson | ConvertFrom-Json).result.panes
$wsList = ((herdr workspace list | ConvertFrom-Json).result.workspaces)

foreach ($proj in $projects) {
    $targetCwd = Normalize-Cwd $proj.cwd
    if (-not (Test-Path -LiteralPath $proj.cwd)) {
        Write-Warning "Skipping missing directory: $($proj.cwd)"
        continue
    }

    $matchedPane = $paneList | Where-Object { (Normalize-Cwd $_.cwd) -eq $targetCwd } | Select-Object -First 1
    if (-not $matchedPane) {
        Write-Host "Creating workspace '$($proj.label)' ($($proj.cwd))..."
        $created = (herdr workspace create --cwd $proj.cwd --label $proj.label --no-focus | ConvertFrom-Json).result
        $paneId = $created.root_pane.pane_id
        $tabId = $created.tab.tab_id
        if ($proj.tab_label) {
            herdr tab rename $tabId $proj.tab_label | Out-Null
        }
        if ($proj.pane_label) {
            herdr pane rename $paneId $proj.pane_label | Out-Null
        }
        if ($proj.launch_agy) {
            Write-Host "Launching agy in $paneId..."
            herdr pane run $paneId "agy" | Out-Null
        }
    } else {
        $paneId = $matchedPane.pane_id
        if ($proj.launch_agy -and $matchedPane.agent -ne "agy") {
            Write-Host "Launching agy in existing pane $paneId ($($proj.cwd))..."
            herdr pane run $paneId "agy" | Out-Null
        } else {
            Write-Host "OK: '$($proj.label)' already active at $paneId (agent=$($matchedPane.agent), status=$($matchedPane.agent_status))"
        }
    }
}
