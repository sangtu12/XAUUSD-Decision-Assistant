<#
  Registers (or removes with -Uninstall) a Task Scheduler task that starts the
  watchdog (scripts\run_forever.ps1) hidden when the current user logs on.
  No administrator rights needed.

    powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1
    powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1 -Uninstall
    powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1 -StartNow
#>
param(
    [switch]$Uninstall,
    [switch]$StartNow
)

$TaskName = "XAUUSD Decision Assistant"
$Root = Split-Path -Parent $PSScriptRoot
$Script = Join-Path $PSScriptRoot "run_forever.ps1"

if ($Uninstall) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Output "Removed scheduled task '$TaskName'."
    exit 0
}

$user = "$env:USERDOMAIN\$env:USERNAME"
$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$Script`"" `
    -WorkingDirectory $Root
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Description "Starts PostgreSQL, MetaTrader 5 and the XAUUSD assistant API with a watchdog." `
    -Force | Out-Null
Write-Output "Registered scheduled task '$TaskName' (runs at logon of $user)."

if ($StartNow) {
    Start-ScheduledTask -TaskName $TaskName
    Write-Output "Task started."
}
