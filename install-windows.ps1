<#
  Installs pluto-resolver as a background task on Windows (starts at boot, restarts itself if it stops).

  Run once, in an ADMINISTRATOR PowerShell, from the folder that contains pluto_resolver.py:

      powershell -NoProfile -ExecutionPolicy Bypass -File .\install-windows.ps1

  Remove it again with:   .\install-windows.ps1 -Uninstall
  Needs Python 3.8+ installed for ALL users (python.org installer "Install for all users", or
  `winget install Python.Python.3.12 --scope machine`). The Microsoft Store Python does not work for a
  background task.
#>
param(
    [int]    $Port = 7878,
    [string] $PythonPath,
    [switch] $Uninstall
)

$ErrorActionPreference = 'Stop'
$TaskName = 'Pluto Resolver'
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) { Write-Host 'Please run this in an Administrator PowerShell.' -ForegroundColor Red; exit 1 }

if ($Uninstall) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "Removed the '$TaskName' task."
    exit 0
}

# --- find Python ------------------------------------------------------------------------------
if (-not $PythonPath) {
    $candidates = @()
    foreach ($name in 'pythonw.exe', 'python.exe') {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue
        if ($cmd) { $candidates += $cmd.Source }
    }
    $candidates += Get-ChildItem 'C:\Program Files\Python3*\pythonw.exe' -ErrorAction SilentlyContinue | ForEach-Object FullName
    $PythonPath = $candidates | Where-Object { $_ -and $_ -notmatch 'WindowsApps' } | Select-Object -First 1
}
if (-not $PythonPath -or -not (Test-Path $PythonPath)) {
    Write-Host 'Could not find a usable Python. Install it for all users first (see the top of this file).' -ForegroundColor Red
    exit 1
}
# use the windowless interpreter so no console window sits on the server
$pyw = Join-Path (Split-Path $PythonPath) 'pythonw.exe'
if (Test-Path $pyw) { $PythonPath = $pyw }

$Script = Join-Path $Here 'pluto_resolver.py'
if (-not (Test-Path $Script)) { Write-Host "pluto_resolver.py not found next to this script ($Here)" -ForegroundColor Red; exit 1 }
$State = Join-Path $Here 'state'
New-Item -ItemType Directory -Path $State -Force | Out-Null

# --- the task ---------------------------------------------------------------------------------
$action    = New-ScheduledTaskAction -Execute $PythonPath -Argument "`"$Script`" --state-dir `"$State`" serve --port $Port" -WorkingDirectory $Here
$trigger   = New-ScheduledTaskTrigger -AtStartup
$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
$settings  = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
              -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
              -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable -MultipleInstances IgnoreNew

Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings `
    -Description 'Local Pluto TV stream redirector for Jellyfin (pluto-resolver)' | Out-Null
Start-ScheduledTask -TaskName $TaskName

# --- check it came up -------------------------------------------------------------------------
$ok = $false
for ($i = 0; $i -lt 20 -and -not $ok; $i++) {
    Start-Sleep -Seconds 2
    try { $ok = ((Invoke-WebRequest "http://127.0.0.1:$Port/health" -UseBasicParsing -TimeoutSec 3).Content -eq 'ok') } catch { }
}
if ($ok) {
    Write-Host "Pluto Resolver is running on http://127.0.0.1:$Port  (status page: /status)" -ForegroundColor Green
    Write-Host "It starts by itself at boot and restarts itself if it ever stops."
} else {
    Write-Host "The task was created but did not answer on port $Port. Look at $State\resolver.log" -ForegroundColor Yellow
    exit 1
}
