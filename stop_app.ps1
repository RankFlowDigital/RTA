# Stops every running copy of the Local Attendance & Payroll Tracker on this PC, so a fresh one can start.
# Targets: (a) any process serving "uvicorn app.main:app", (b) a python process listening on the app port.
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
    foreach ($w in (Get-CimInstance Win32_Process -ErrorAction SilentlyContinue)) {
        if ($w.CommandLine -and $w.CommandLine -match 'uvicorn' -and $w.CommandLine -match 'app\.main:app') { $found += [int]$w.ProcessId }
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
