# RTA service control: install | uninstall | status | start | stop | restart | logs | menu (default).
# Run through RTA-Control.bat in the app folder. Asks for administrator permission (UAC) once, because the
# service runs as SYSTEM.
param([string]$Action = 'menu')
$ErrorActionPreference = 'Continue'
$TaskName = 'RTA Server'
$OldTaskName = 'Local Attendance Payroll Tracker'      # old "start at logon" task from install_autostart.bat
$Root = Split-Path -Parent $PSScriptRoot
$Supervisor = Join-Path $PSScriptRoot 'rta-service.ps1'
$StopFlag = Join-Path $PSScriptRoot 'stop.flag'
$Installed = Join-Path $PSScriptRoot 'installed.flag'
$LogDir = Join-Path $Root 'logs'

function Test-Admin {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    return (New-Object Security.Principal.WindowsPrincipal($id)).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

if (-not (Test-Admin)) {
    Write-Host 'Asking for administrator permission (the RTA service runs as SYSTEM)...'
    $argList = "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" -Action $Action"
    try { Start-Process powershell.exe -Verb RunAs -ArgumentList $argList -Wait } catch { Write-Host '[!] Administrator permission was not granted. Nothing changed.' }
    exit
}

function Get-EnvValue([string]$Name, [string]$Default) {
    $file = Join-Path $Root '.env'
    if (-not (Test-Path -LiteralPath $file)) { return $Default }
    foreach ($line in Get-Content -LiteralPath $file) {
        if ($line -match ('^\s*' + [regex]::Escape($Name) + '\s*=\s*(.*?)\s*$')) { return $Matches[1] }
    }
    return $Default
}
$Port = [int](Get-EnvValue 'PORT' '8000')

function Get-Task { Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue }

function Stop-App {
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $Root 'stop_app.ps1') -Port $Port -Elevated | Out-Host
}

function Test-Web {
    try {
        $r = Invoke-WebRequest -Uri "http://127.0.0.1:$Port/login" -UseBasicParsing -TimeoutSec 5
        return [int]$r.StatusCode
    } catch {
        if ($_.Exception.Response) { return [int]$_.Exception.Response.StatusCode }
        return 0
    }
}

function Wait-Up([int]$Seconds = 45) {
    for ($i = 0; $i -lt $Seconds; $i += 3) {
        Start-Sleep -Seconds 3
        if ((Test-Web) -eq 200) { return $true }
    }
    return $false
}

function Show-Status {
    $t = Get-Task
    Write-Host ''
    Write-Host '=== RTA status ==='
    if (-not $t) {
        Write-Host 'Background service : NOT INSTALLED (choose Install)'
    } else {
        $info = Get-ScheduledTaskInfo -TaskName $TaskName
        Write-Host ("Background service : installed, task state {0}; starts automatically when the PC starts" -f $t.State)
        Write-Host ("Last task start    : {0}" -f $info.LastRunTime)
    }
    if (Test-Path -LiteralPath $StopFlag) { Write-Host 'Stop flag          : SET (stopped on purpose; Start clears it)' }
    $conn = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($conn) {
        $p = Get-Process -Id $conn.OwningProcess -ErrorAction SilentlyContinue
        $since = if ($p) { $p.StartTime } else { '?' }
        Write-Host ("App process        : running, PID {0}, port {1}, since {2}" -f $conn.OwningProcess, $Port, $since)
    } else {
        Write-Host ("App process        : NOT running on port {0}" -f $Port)
    }
    $code = Test-Web
    $web = if ($code -eq 200) { 'OK (sign-in page answers)' } elseif ($code -gt 0) { "answered HTTP $code" } else { 'no answer' }
    Write-Host ("Web check          : {0}  http://localhost:{1}" -f $web, $Port)
    $public = Get-EnvValue 'PUBLIC_BASE_URL' ''
    if ($public) { Write-Host ("Online address     : {0}" -f $public) }
    $cf = Get-Service -Name 'cloudflared' -ErrorAction SilentlyContinue
    if ($cf) { Write-Host ("Cloudflare connector: {0}" -f $cf.Status) }
    $log = Get-ChildItem -LiteralPath $LogDir -Filter 'service-*.log' -ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if ($log) {
        Write-Host ''
        Write-Host "Last lines of $($log.Name):"
        Get-Content -LiteralPath $log.FullName -Tail 8 | ForEach-Object { Write-Host "  $_" }
    }
    Write-Host ''
}

function Start-Service-RTA {
    if (-not (Get-Task)) { Write-Host '[!] The background service is not installed. Choose Install first.'; return }
    Remove-Item -LiteralPath $StopFlag -Force -ErrorAction SilentlyContinue
    Start-ScheduledTask -TaskName $TaskName
    Write-Host 'Starting RTA in the background...'
    if (Wait-Up) { Write-Host "[ok] RTA is running: http://localhost:$Port" } else { Write-Host '[!] RTA did not answer yet. Check Status or the logs in a minute.' }
}

function Stop-Service-RTA {
    New-Item -ItemType File -Force -Path $StopFlag | Out-Null       # tells the supervisor not to start it again
    if (Get-Task) { Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue }
    Stop-App
    Write-Host '[ok] RTA is stopped. It stays stopped until you choose Start (or Restart), or run run.bat.'
}

function Install-Service-RTA {
    if (-not (Test-Path -LiteralPath (Join-Path $Root '.venv\Scripts\python.exe'))) {
        Write-Host '[!] The app is not set up yet. Run run.bat once (it installs everything), then Install again.'; return
    }
    if (Get-ScheduledTask -TaskName $OldTaskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $OldTaskName -Confirm:$false
        Write-Host "[ok] Removed the old start-at-logon task '$OldTaskName' (it opened a terminal window)."
    }
    Write-Host 'Stopping any copy of RTA that is running now...'
    New-Item -ItemType File -Force -Path $StopFlag | Out-Null
    if (Get-Task) { Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue }
    Stop-App
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -WorkingDirectory $Root `
        -Argument "-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$Supervisor`""
    $trigger = New-ScheduledTaskTrigger -AtStartup
    $trigger.Delay = 'PT30S'                                         # give the network a moment after boot
    $principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
        -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -MultipleInstances IgnoreNew
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings `
        -Description 'Local Attendance & Payroll Tracker (RTA). Runs in the background from PC start; restarts the app if it stops. Control: RTA-Control.bat' -Force | Out-Null
    Set-Content -LiteralPath $Installed -Value (Get-Date -Format 'yyyy-MM-dd HH:mm:ss') -Encoding ASCII
    Write-Host "[ok] Installed the background service '$TaskName' (starts when the PC starts, before anyone signs in)."
    Start-Service-RTA
}

function Uninstall-Service-RTA {
    Stop-Service-RTA
    if (Get-Task) { Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false }
    Remove-Item -LiteralPath $Installed, $StopFlag -Force -ErrorAction SilentlyContinue
    Write-Host '[ok] Background service removed. Start RTA with run.bat from now on.'
}

function Show-Logs {
    $log = Get-ChildItem -LiteralPath $LogDir -Filter 'service-*.log' -ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Descending | Select-Object -First 1
    foreach ($f in @($log.FullName, (Join-Path $LogDir 'rta-console.log.err'), (Join-Path $LogDir 'error.log'))) {
        if ($f -and (Test-Path -LiteralPath $f)) {
            Write-Host ''
            Write-Host "=== $f (last 25 lines) ==="
            Get-Content -LiteralPath $f -Tail 25 | ForEach-Object { Write-Host $_ }
        }
    }
    Start-Process explorer.exe -ArgumentList "`"$LogDir`""
}

function Invoke-Action([string]$a) {
    switch ($a.ToLower()) {
        'install'   { Install-Service-RTA }
        'uninstall' { Uninstall-Service-RTA }
        'status'    { Show-Status }
        'start'     { Start-Service-RTA }
        'stop'      { Stop-Service-RTA }
        'restart'   { Stop-Service-RTA; Start-Service-RTA }
        'logs'      { Show-Logs }
        default     { Write-Host "Unknown action '$a'." }
    }
}

if ($Action -ne 'menu') {
    Invoke-Action $Action
    if ($Host.Name -eq 'ConsoleHost') { Write-Host ''; Read-Host 'Press Enter to close' | Out-Null }
    exit
}

while ($true) {
    Show-Status
    Write-Host '  1  Status (refresh)'
    Write-Host '  2  Start'
    Write-Host '  3  Stop'
    Write-Host '  4  Restart'
    Write-Host '  5  Show logs (and open the logs folder)'
    Write-Host '  6  Install / repair the background service'
    Write-Host '  7  Remove the background service'
    Write-Host '  0  Close'
    $c = Read-Host 'Choose'
    switch ($c) {
        '1' { }
        '2' { Invoke-Action 'start' }
        '3' { Invoke-Action 'stop' }
        '4' { Invoke-Action 'restart' }
        '5' { Invoke-Action 'logs' }
        '6' { Invoke-Action 'install' }
        '7' { if ((Read-Host "Type REMOVE to remove the background service") -eq 'REMOVE') { Invoke-Action 'uninstall' } }
        '0' { exit }
        default { }
    }
    Write-Host ''
    Read-Host 'Press Enter to continue' | Out-Null
}
