# RTA background service (supervisor). Started by the Windows Task Scheduler task "RTA Server" when the PC
# starts, as SYSTEM, before anyone signs in and without any window. It starts the app and starts it again
# whenever it stops unexpectedly (crash, killed process), waiting a little longer after each quick failure.
#
# Logs (folder logs\):
#   service-YYYY-MM.log  this supervisor's own lines plus the app's console output of earlier runs
#   rta-console.log      the app's console output for the run in progress (uvicorn messages, tracebacks)
#   system.log, error.log are still written by the app itself.
#
# Control it with RTA-Control.bat (status / start / stop / restart). A stop asked through RTA-Control
# leaves the file service\stop.flag so this script does not start the app again.
$ErrorActionPreference = 'Continue'
$Root = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $Root
$LogDir = Join-Path $Root 'logs'
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$StopFlag = Join-Path $PSScriptRoot 'stop.flag'
$Console = Join-Path $LogDir 'rta-console.log'
$Python = Join-Path $Root '.venv\Scripts\python.exe'

function Get-MonthLog { Join-Path $LogDir ('service-{0}.log' -f (Get-Date -Format 'yyyy-MM')) }

function Write-ServiceLog([string]$Message) {
    $line = '{0} [service] {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message
    Add-Content -LiteralPath (Get-MonthLog) -Value $line -Encoding UTF8
}

function Get-EnvValue([string]$Name, [string]$Default) {
    $file = Join-Path $Root '.env'
    if (-not (Test-Path -LiteralPath $file)) { return $Default }
    foreach ($line in Get-Content -LiteralPath $file) {
        if ($line -match ('^\s*' + [regex]::Escape($Name) + '\s*=\s*(.*?)\s*$')) { return $Matches[1] }
    }
    return $Default
}

function Save-ConsoleOutput {
    # Keep the previous run's console output inside the monthly log before the next run overwrites it.
    if (Test-Path -LiteralPath $Console) {
        $text = Get-Content -LiteralPath $Console -Raw -ErrorAction SilentlyContinue
        if ($text) { Add-Content -LiteralPath (Get-MonthLog) -Value ("----- app console output -----`r`n" + $text.TrimEnd()) -Encoding UTF8 }
        Remove-Item -LiteralPath $Console -Force -ErrorAction SilentlyContinue
    }
    foreach ($f in @("$Console.err")) {
        if (Test-Path -LiteralPath $f) {
            $text = Get-Content -LiteralPath $f -Raw -ErrorAction SilentlyContinue
            if ($text) { Add-Content -LiteralPath (Get-MonthLog) -Value ("----- app error output -----`r`n" + $text.TrimEnd()) -Encoding UTF8 }
            Remove-Item -LiteralPath $f -Force -ErrorAction SilentlyContinue
        }
    }
}

# Remove monthly service logs older than about a year.
Get-ChildItem -LiteralPath $LogDir -Filter 'service-*.log' -ErrorAction SilentlyContinue |
    Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-400) } | Remove-Item -Force -ErrorAction SilentlyContinue

# Only one supervisor at a time.
$mutex = New-Object System.Threading.Mutex($false, 'Global\RTA-Server-Supervisor')
if (-not $mutex.WaitOne(0)) { exit 0 }

$env:PYTHONUNBUFFERED = '1'
$env:PYTHONIOENCODING = 'utf-8'
$env:OPEN_BROWSER = 'false'
$delay = 5
Write-ServiceLog "Supervisor started (user $([Environment]::UserName), folder $Root)."
try {
    while ($true) {
        if (Test-Path -LiteralPath $StopFlag) { Write-ServiceLog 'Stop requested (service\stop.flag); not starting RTA.'; break }
        if (-not (Test-Path -LiteralPath $Python)) {
            Write-ServiceLog "ERROR: $Python not found. Run run.bat once to set up the app; retrying in 60 s."
            Start-Sleep -Seconds 60
            continue
        }
        $port = Get-EnvValue 'PORT' '8000'
        $bind = Get-EnvValue 'HOST' '0.0.0.0'
        Save-ConsoleOutput
        Write-ServiceLog "Starting RTA on ${bind}:$port"
        $started = Get-Date
        $proc = Start-Process -FilePath $Python -WorkingDirectory $Root -NoNewWindow -PassThru `
            -ArgumentList @('-m', 'uvicorn', 'app.main:app', '--host', $bind, '--port', $port, '--no-access-log') `
            -RedirectStandardOutput $Console -RedirectStandardError "$Console.err"
        $null = $proc.Handle          # keeps the exit code readable after the process ends (PowerShell quirk)
        $proc.WaitForExit()
        $code = $proc.ExitCode
        $ran = [int]((Get-Date) - $started).TotalSeconds
        Save-ConsoleOutput
        if (Test-Path -LiteralPath $StopFlag) { Write-ServiceLog "RTA stopped on request (exit code $code)."; break }
        if ($ran -ge 300) { $delay = 5 } else { $delay = [Math]::Min($delay * 2, 120) }
        Write-ServiceLog "RTA stopped unexpectedly (exit code $code after $ran s). Restarting in $delay s."
        Start-Sleep -Seconds $delay
    }
}
finally {
    Write-ServiceLog 'Supervisor exiting.'
    $mutex.ReleaseMutex()
}
