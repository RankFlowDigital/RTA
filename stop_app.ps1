# Stops the running copy of the Local Attendance & Payroll Tracker that belongs to THIS folder, so a fresh one
# can start. Targets: (a) a "uvicorn app.main:app" process started from this folder's .venv or serving this
# port, (b) a python process listening on the app port. A second copy in another folder (e.g. a test copy on
# another port) is left running.
# If Windows refuses (the old copy runs as another user / elevated, e.g. from Task Scheduler), it asks for
# administrator permission through the standard UAC prompt and retries. Used by run.bat and stop.bat.
param([int]$Port = 8000, [switch]$Elevated)
$ErrorActionPreference = 'SilentlyContinue'

function Get-Targets {
    $found = @()
    foreach ($c in (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)) {
        $p = Get-Process -Id $c.OwningProcess -ErrorAction SilentlyContinue
        if ($p -and $p.ProcessName -match '^python') { $found += [int]$c.OwningProcess }
        elseif ($p) { Write-Host "[warn] Port $Port is held by '$($p.ProcessName)' (PID $($p.Id)), which is not this app. Change PORT in .env if it stays busy." }
    }
    $root = $PSScriptRoot
    foreach ($w in (Get-CimInstance Win32_Process -ErrorAction SilentlyContinue)) {
        $cl = $w.CommandLine
        if (-not $cl -or $cl -notmatch 'uvicorn' -or $cl -notmatch 'app\.main:app') { continue }
        $mine = ($root -and $cl.IndexOf($root, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) -or
                ($cl -match ("--port\s+" + $Port + "(\s|$)"))
        if ($mine) { $found += [int]$w.ProcessId }
    }
    $found | Where-Object { $_ -and $_ -ne $PID } | Sort-Object -Unique
}

$targets = @(Get-Targets)
if ($targets.Count -eq 0) { Write-Host "[ok] No running copy of the app found."; exit 0 }
foreach ($t in $targets) {
    $p = Get-Process -Id $t -ErrorAction SilentlyContinue
    Write-Host "[stop] Stopping old copy: PID $t ($(if ($p) { $p.ProcessName } else { '?' }))"
    Stop-Process -Id $t -Force -ErrorAction SilentlyContinue
}
Start-Sleep -Seconds 2
$left = @(Get-Targets)
if ($left.Count -gt 0 -and -not $Elevated) {
    Write-Host "[warn] Windows refused to stop PID $($left -join ', ') (it runs as another user or elevated)."
    Write-Host "       Asking for administrator permission (UAC prompt)..."
    $argList = "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" -Port $Port -Elevated"
    try { Start-Process powershell -Verb RunAs -ArgumentList $argList -Wait -WindowStyle Hidden } catch { Write-Host "[warn] Administrator permission was not granted." }
    Start-Sleep -Seconds 1
    $left = @(Get-Targets)
}
if ($left.Count -gt 0) { Write-Host "[ERROR] Still running: PID $($left -join ', '). Stop it from Task Manager (run as administrator) or reboot."; exit 1 }
Write-Host "[ok] Old copy stopped; port $Port is free."
exit 0
