<#
  XAUUSD Decision Assistant - watchdog launcher (Windows PowerShell 5.1+).

  1. Starts portable PostgreSQL (if stopped) and the MetaTrader 5 terminal (if not running).
  2. Starts the Cloudflare tunnel launcher once (when cloudflared is installed).
  3. Runs the API server and keeps it alive:
       - restarts it when the process exits,
       - kills and restarts it when /api/health fails 4 times in a row
         (no answer, or 503 = monitoring loop stalled for 2 minutes).
  Logs: logs\watchdog.log and logs\server-YYYYMMDD.log / .err.log

  Run by the "XAUUSD Decision Assistant" scheduled task (scripts\install_autostart.ps1)
  or by hand:  powershell -ExecutionPolicy Bypass -File scripts\run_forever.ps1
#>
param(
    [int]$Port = 8000,
    [string]$BindHost = "0.0.0.0",
    [int]$CheckEverySec = 30,
    [int]$FailuresBeforeRestart = 4,
    [int]$StartupGraceSec = 120
)

$ErrorActionPreference = "Continue"
# A console close / Ctrl+C must not end the watchdog
try { [Console]::TreatControlCAsInput = $true } catch { }
trap {
    try { Add-Content -Path (Join-Path (Split-Path -Parent $PSScriptRoot) "logs\watchdog.log") `
        -Value ("{0}  ERROR: {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $_) -Encoding UTF8 } catch { }
    continue
}
$Root = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $Root ".venv\Scripts\python.exe"
$LogDir = Join-Path $Root "logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$WatchLog = Join-Path $LogDir "watchdog.log"

function Write-Log([string]$msg) {
    $line = "{0}  {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $msg
    Add-Content -Path $WatchLog -Value $line -Encoding UTF8
}

# One watchdog at a time
$mutex = New-Object System.Threading.Mutex($false, "Global\XAUUSD_Decision_Assistant_Watchdog")
if (-not $mutex.WaitOne(0)) {
    Write-Log "Another watchdog is already running; exiting."
    exit 0
}

function Get-EnvValue([string]$name) {
    $envFile = Join-Path $Root ".env"
    if (-not (Test-Path $envFile)) { return $null }
    foreach ($line in Get-Content $envFile) {
        if ($line -match "^\s*$name\s*=\s*(.+?)\s*$") { return $Matches[1].Trim('"').Trim("'") }
    }
    return $null
}

function Start-Postgres {
    $pgCtl = Join-Path $env:LOCALAPPDATA "pgsql\bin\pg_ctl.exe"
    $pgData = Join-Path $env:LOCALAPPDATA "pgsql\data"
    if (-not (Test-Path $pgCtl)) { Write-Log "pg_ctl not found; assuming PostgreSQL runs as a service."; return }
    $st = Start-Process -FilePath $pgCtl -ArgumentList @("status", "-D", "`"$pgData`"") `
        -WindowStyle Hidden -PassThru -Wait
    if ($st.ExitCode -eq 0) { return }
    Write-Log "Starting PostgreSQL..."
    # Own process + hidden console: postgres must not inherit this script's
    # console or output handles (that hung the script and tied postgres'
    # lifetime to the watchdog's console).
    $pgLog = Join-Path $env:LOCALAPPDATA "pgsql\pg.log"
    $p = Start-Process -FilePath $pgCtl `
        -ArgumentList @("start", "-D", "`"$pgData`"", "-l", "`"$pgLog`"") -WindowStyle Hidden -PassThru
    $null = $p.Handle
    if (-not $p.WaitForExit(90000)) { Write-Log "pg_ctl start still running after 90 s" }
    for ($k = 0; $k -lt 30; $k++) {
        $st = Start-Process -FilePath $pgCtl -ArgumentList @("status", "-D", "`"$pgData`"") `
            -WindowStyle Hidden -PassThru -Wait
        if ($st.ExitCode -eq 0) { Write-Log "PostgreSQL is running."; return }
        Start-Sleep -Seconds 2
    }
    Write-Log "PostgreSQL did not come up; see $pgLog"
}

function Start-MT5 {
    if (Get-Process -Name "terminal64" -ErrorAction SilentlyContinue) { return }
    $mt5 = Get-EnvValue "MT5_PATH"
    if (-not $mt5) { $mt5 = "C:\Program Files\MetaTrader 5\terminal64.exe" }
    if (Test-Path $mt5) {
        Write-Log "Starting MetaTrader 5: $mt5"
        Start-Process -FilePath $mt5 | Out-Null
        Start-Sleep -Seconds 20
    } else {
        Write-Log "MetaTrader 5 not found at $mt5"
    }
}

function Test-Health {
    try {
        $r = Invoke-WebRequest -Uri "http://127.0.0.1:$Port/api/health" -UseBasicParsing -TimeoutSec 15
        return ($r.StatusCode -eq 200)
    } catch {
        return $false
    }
}

function Stop-Tree([int]$procId) {
    & taskkill.exe /PID $procId /T /F *> $null
}

function Start-Server {
    $stamp = Get-Date -Format "yyyyMMdd"
    $out = Join-Path $LogDir "server-$stamp.log"
    $err = Join-Path $LogDir "server-$stamp.err.log"
    $srvArgs = @("-m", "uvicorn", "api.main:app", "--host", $BindHost, "--port", "$Port")
    $p = Start-Process -FilePath $Python -ArgumentList $srvArgs -WorkingDirectory $Root `
        -RedirectStandardOutput $out -RedirectStandardError $err -WindowStyle Hidden -PassThru
    $null = $p.Handle  # keep a handle so ExitCode is readable after the process ends
    Write-Log ("Server started (pid {0})" -f $p.Id)
    return $p
}

Write-Log "=== Watchdog starting ==="
Start-Postgres
Start-MT5

$tunnel = Join-Path $Root "services\tunnel_launcher.py"
$cloudflared = Join-Path $env:USERPROFILE "cloudflared.exe"
if ((Test-Path $tunnel) -and (Test-Path $cloudflared)) {
    Start-Process -FilePath $Python -ArgumentList @($tunnel) -WorkingDirectory $Root -WindowStyle Hidden | Out-Null
    Write-Log "Tunnel launcher started."
}

$backoff = 10
while ($true) {
    # Someone else (e.g. a manual run) already serves the port: just watch it.
    if (Test-Health) {
        Write-Log "Port $Port already serves a healthy app not started by this watchdog; checking again in 60 s."
        Start-Sleep -Seconds 60
        continue
    }

    Start-Postgres
    Start-MT5
    $proc = Start-Server
    $started = Get-Date
    $failures = 0
    while (-not $proc.HasExited) {
        Start-Sleep -Seconds $CheckEverySec
        if (((Get-Date) - $started).TotalSeconds -lt $StartupGraceSec) { continue }
        if (Test-Health) {
            $failures = 0
            $backoff = 10
        } else {
            $failures++
            Write-Log ("Health check failed ({0}/{1})" -f $failures, $FailuresBeforeRestart)
            if ($failures -ge $FailuresBeforeRestart) {
                Write-Log ("Server unhealthy; killing pid {0}" -f $proc.Id)
                Stop-Tree $proc.Id
                break
            }
        }
    }
    if ($proc.HasExited) { Write-Log ("Server exited with code {0}" -f $proc.ExitCode) }
    Write-Log "Restarting in $backoff s..."
    Start-Sleep -Seconds $backoff
    $backoff = [Math]::Min($backoff * 2, 300)
}
