[CmdletBinding()]
param(
    [ValidateSet("fg", "daemon", "service", "stop", "status")]
    [string]$Mode = "fg"
)

$ErrorActionPreference = "Stop"
$Dir = $PSScriptRoot
Set-Location $Dir

function Load-DotEnv {
    param([string]$EnvPath)
    if (-not (Test-Path -LiteralPath $EnvPath)) { return }
    Get-Content -LiteralPath $EnvPath -Encoding UTF8 | ForEach-Object {
        $line = $_.Trim()
        if (-not $line -or $line.StartsWith("#")) { return }
        $idx = $line.IndexOf("=")
        if ($idx -lt 1) { return }
        $key = $line.Substring(0, $idx).Trim()
        $val = $line.Substring($idx + 1).Trim()
        if (($val.StartsWith('"') -and $val.EndsWith('"')) -or ($val.StartsWith("'") -and $val.EndsWith("'"))) {
            $val = $val.Substring(1, $val.Length - 2)
        }
        if ($val.StartsWith("~/") -or $val.StartsWith("~\")) {
            $val = Join-Path $env:USERPROFILE $val.Substring(2)
        }
        [Environment]::SetEnvironmentVariable($key, $val, "Process")
    }
}

Load-DotEnv (Join-Path $Dir ".env")
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

# Ensure user PATH (herdr, agy, uv, .local/bin) is visible
$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
$machinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
if ($userPath -or $machinePath) {
    $env:Path = "$userPath;$machinePath"
}

$Port = if ($env:HUB_PORT) { [int]$env:HUB_PORT } else { 8795 }
$DataDir = Join-Path $Dir "data"
$ConfigDir = Join-Path $Dir "config"
$PidFile = Join-Path $DataDir "hub.pid"
$LogFile = Join-Path $DataDir "hub.log"
$ErrLogFile = Join-Path $DataDir "hub.err.log"

New-Item -ItemType Directory -Force -Path $DataDir, $ConfigDir | Out-Null

$AgentsCfg = Join-Path $ConfigDir "agents.json"
$AgentsExample = Join-Path $ConfigDir "agents.example.json"
if (-not (Test-Path -LiteralPath $AgentsCfg) -and (Test-Path -LiteralPath $AgentsExample)) {
    Copy-Item -LiteralPath $AgentsExample -Destination $AgentsCfg
    Write-Host "Initialized config/agents.json from config/agents.example.json"
}

$VenvPy = Join-Path $Dir ".venv\Scripts\python.exe"
$PythonBin = if (Test-Path -LiteralPath $VenvPy) { $VenvPy } else { (Get-Command python -ErrorAction SilentlyContinue).Source }
if (-not $PythonBin) {
    Write-Error "Python not found. Create .venv first."
    exit 1
}

function Get-ListeningPortPids {
    param([int]$TargetPort)
    try {
        return @(Get-NetTCPConnection -LocalPort $TargetPort -State Listen -ErrorAction SilentlyContinue |
            Select-Object -ExpandProperty OwningProcess -Unique)
    } catch {
        return @()
    }
}

function Stop-ProcessTree {
    param([int]$TargetPid)
    if ($TargetPid -le 0 -or $TargetPid -eq $PID) { return }
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $proc = Get-CimInstance Win32_Process -Filter "ProcessId = $TargetPid" -ErrorAction SilentlyContinue
        if ($proc -and $proc.ParentProcessId -gt 0 -and $proc.ParentProcessId -ne $PID) {
            $parent = Get-CimInstance Win32_Process -Filter "ProcessId = $($proc.ParentProcessId)" -ErrorAction SilentlyContinue
            if ($parent -and $parent.CommandLine -match 'uvicorn' -and $parent.CommandLine -match 'backend\.server:app') {
                & taskkill.exe /F /T /PID $parent.ProcessId *> $null
            }
        }
        & taskkill.exe /F /T /PID $TargetPid *> $null
        Stop-Process -Id $TargetPid -Force -ErrorAction SilentlyContinue
    } finally {
        $ErrorActionPreference = $prevEap
    }
}

function Stop-ExistingHub {
    $targets = New-Object System.Collections.Generic.HashSet[int]

    if (Test-Path -LiteralPath $PidFile) {
        $oldPidRaw = (Get-Content -LiteralPath $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
        if ($oldPidRaw -and ($oldPidRaw -match '^\d+$')) {
            [void]$targets.Add([int]$oldPidRaw)
        }
        Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue
    }

    foreach ($p in (Get-ListeningPortPids -TargetPort $Port)) {
        if ($p -gt 0 -and $p -ne $PID) {
            [void]$targets.Add([int]$p)
        }
    }

    try {
        $stray = Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" -ErrorAction SilentlyContinue |
            Where-Object { $_.CommandLine -match 'uvicorn' -and $_.CommandLine -match 'backend\.server:app' }
        foreach ($s in $stray) {
            if ($s.ProcessId -gt 0 -and $s.ProcessId -ne $PID) {
                [void]$targets.Add([int]$s.ProcessId)
            }
        }
    } catch {}

    foreach ($tPid in $targets) {
        Stop-ProcessTree -TargetPid $tPid
    }

    # Wait until the port is actually released before starting a new instance
    for ($i = 0; $i -lt 25; $i++) {
        $remaining = Get-ListeningPortPids -TargetPort $Port
        if ($remaining.Count -eq 0) { break }
        foreach ($p in $remaining) {
            Stop-ProcessTree -TargetPid $p
        }
        Start-Sleep -Milliseconds 200
    }
}

function Get-TailscaleIp {
    $ts = Get-Command tailscale -ErrorAction SilentlyContinue
    if (-not $ts) { return "" }
    try {
        $ip = (& $ts.Source ip -4 2>$null | Select-Object -First 1)
        if ($ip) { return $ip.Trim() }
    } catch {}
    return ""
}

if ($Mode -eq "status") {
    $pids = Get-ListeningPortPids -TargetPort $Port
    if ($pids.Count -gt 0) {
        Write-Host "Agent Command Center is RUNNING (PID: $($pids -join ', '), Port: $Port)"
        Write-Host "  Local: http://127.0.0.1:$Port"
    } else {
        Write-Host "Agent Command Center is STOPPED (Port: $Port)"
    }
    exit 0
}

if ($Mode -eq "stop") {
    Stop-ExistingHub
    Write-Host "Agent Command Center stopped."
    exit 0
}

function Ensure-HerdrAndProjects {
    $herdrCmd = Get-Command herdr -ErrorAction SilentlyContinue
    if (-not $herdrCmd) {
        Write-Warning "herdr CLI not found; skipping Herdr startup."
        return
    }
    $statusOut = (& $herdrCmd.Source status server 2>$null | Out-String)
    if ($statusOut -notmatch 'status:\s*running') {
        Write-Host "Starting headless herdr server..."
        $herdrLauncher = @'
import subprocess, sys
flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
subprocess.Popen(
    [sys.argv[1], "server"],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    close_fds=True,
    creationflags=flags,
)
'@
        $herdrLauncher | & $PythonBin - $herdrCmd.Source
        for ($i = 0; $i -lt 20; $i++) {
            Start-Sleep -Milliseconds 500
            $checkOut = (& $herdrCmd.Source status server 2>$null | Out-String)
            if ($checkOut -match 'status:\s*running') { break }
        }
    }
    $restoreScript = Join-Path $Dir "scripts\restore-herdr-projects.ps1"
    if (Test-Path -LiteralPath $restoreScript) {
        try {
            & $restoreScript
        } catch {
            Write-Warning "restore-herdr-projects.ps1 failed: $_"
        }
    }
}

Stop-ExistingHub
Ensure-HerdrAndProjects
$TsIp = Get-TailscaleIp

if ($Mode -eq "service") {
    $proc = Start-Process -FilePath $PythonBin `
        -ArgumentList @("-m", "uvicorn", "backend.server:app", "--host", "0.0.0.0", "--port", "$Port") `
        -WorkingDirectory $Dir `
        -WindowStyle Hidden `
        -RedirectStandardOutput $LogFile `
        -RedirectStandardError $ErrLogFile `
        -PassThru
    Start-Sleep -Seconds 2
    $listenPids = Get-ListeningPortPids -TargetPort $Port
    $actualPid = if ($listenPids.Count -gt 0) { $listenPids[0] } else { $proc.Id }
    Set-Content -LiteralPath $PidFile -Value $actualPid -Encoding ASCII
    $proc.WaitForExit()
    exit $proc.ExitCode
} elseif ($Mode -eq "daemon") {
    $launcher = @'
import os, subprocess, sys
py, log_path, err_path, workdir, port = sys.argv[1:6]
flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
with open(log_path, "ab") as out_f, open(err_path, "ab") as err_f:
    p = subprocess.Popen(
        [py, "-m", "uvicorn", "backend.server:app", "--host", "0.0.0.0", "--port", port],
        cwd=workdir,
        stdin=subprocess.DEVNULL,
        stdout=out_f,
        stderr=err_f,
        close_fds=True,
        creationflags=flags,
    )
    print(p.pid)
'@
    $spawnedPid = $launcher | & $PythonBin - $PythonBin $LogFile $ErrLogFile $Dir "$Port"
    $listenPids = @()
    for ($i = 0; $i -lt 30; $i++) {
        Start-Sleep -Milliseconds 300
        $listenPids = Get-ListeningPortPids -TargetPort $Port
        if ($listenPids.Count -gt 0) { break }
    }
    if ($listenPids.Count -eq 0) {
        Write-Error "Agent Command Center failed to listen on port $Port. Check $ErrLogFile"
        exit 1
    }
    $actualPid = $listenPids[0]
    Set-Content -LiteralPath $PidFile -Value $actualPid -Encoding ASCII
    Write-Host "Agent Command Center running in background (PID $actualPid)"
    Write-Host "  Local:     http://127.0.0.1:$Port"
    if ($TsIp) {
        Write-Host "  Tailscale: http://${TsIp}:$Port"
    }
    Write-Host "  Log:       $LogFile"
    Write-Host "  ErrLog:    $ErrLogFile"
} else {
    Write-Host "Starting Agent Command Center on http://127.0.0.1:$Port"
    if ($TsIp) {
        Write-Host "  Tailscale: http://${TsIp}:$Port"
    }
    & $PythonBin -m uvicorn backend.server:app --host 0.0.0.0 --port "$Port"
}
