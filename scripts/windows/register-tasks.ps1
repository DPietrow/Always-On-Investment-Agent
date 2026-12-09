<#
.SYNOPSIS
  Registers the agent's scheduled tasks (P5.6) and the one-off wake test (P5.8). Owner-run (H16).

.DESCRIPTION
  * Default: exports the task XML (agent tasks export), shows what will be registered, asks for
    the Windows password ONCE (needed for "run whether logged on or not"; passed straight to
    Task Scheduler, never stored or logged) and registers every task under \InvestmentAgent\.
    Re-running replaces the tasks (idempotent).
  * -WhatIf     : list the tasks only; change nothing.
  * -WakeTest N : register a one-off task N minutes from now that wakes the PC and posts a line
                  to #log (agent ping). Put the PC to sleep, then check #log.
  * -Remove     : unregister every task under \InvestmentAgent\.

  Wake timers must be allowed in the power plan ("Allow wake timers"); the script checks and
  tells you, but doesn't change power settings itself.

.EXAMPLE
  pwsh -File scripts\windows\register-tasks.ps1 -WhatIf
  pwsh -File scripts\windows\register-tasks.ps1
  pwsh -File scripts\windows\register-tasks.ps1 -WakeTest 5
#>
[CmdletBinding()]
param(
    [switch]$WhatIf,
    [int]$WakeTest = 0,
    [switch]$Remove
)
$ErrorActionPreference = 'Stop'
$Repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$Agent = Join-Path $Repo '.venv\Scripts\agent.exe'
$Folder = '\InvestmentAgent\'
$Out = Join-Path $env:USERPROFILE '.investment-agent\tasks'
$User = "$env:USERDOMAIN\$env:USERNAME"

if (-not (Test-Path $Agent)) { throw "agent.exe not found at $Agent. Run 'uv sync' in $Repo first." }

# Registering tasks that run while logged off needs an elevated window (the tasks themselves
# run with LeastPrivilege). Fail early with the fix instead of "Access is denied" halfway.
$elevated = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $elevated -and -not $WhatIf) {
    throw 'Run this from an elevated PowerShell: Start > type PowerShell > right-click > Run as administrator. (The tasks still run without admin rights.)'
}

if ($Remove) {
    $tasks = Get-ScheduledTask -TaskPath $Folder -ErrorAction SilentlyContinue
    foreach ($t in $tasks) { Unregister-ScheduledTask -TaskName $t.TaskName -TaskPath $Folder -Confirm:$false }
    Write-Host "Removed $(@($tasks).Count) task(s) from $Folder"
    return
}

function Get-OwnerPassword {
    $cred = Get-Credential -UserName $User -Message 'Windows password for the scheduled tasks (run whether logged on or not)'
    if (-not $cred) { throw 'No credential given.' }
    return $cred.GetNetworkCredential().Password
}

function Test-WakeTimers {
    $q = powercfg /q SCHEME_CURRENT SUB_SLEEP RTCWAKE 2>$null
    $ac = ($q | Select-String 'Current AC Power Setting Index:\s*0x([0-9a-f]+)').Matches.Groups[1].Value
    if ($ac -eq '00000000') {
        Write-Warning 'Wake timers are DISABLED on AC power. Enable them: Control Panel > Power Options > Change plan settings > Change advanced power settings > Sleep > Allow wake timers = Enable (or run: powercfg /setacvalueindex SCHEME_CURRENT SUB_SLEEP RTCWAKE 1; powercfg /setactive SCHEME_CURRENT).'
        return $false
    }
    Write-Host 'Wake timers: allowed on AC power.'
    return $true
}

if ($WakeTest -gt 0) {
    Test-WakeTimers | Out-Null
    $at = (Get-Date).AddMinutes($WakeTest)
    $action = New-ScheduledTaskAction -Execute $Agent -Argument 'ping --note wake-test' -WorkingDirectory $Repo
    $trigger = New-ScheduledTaskTrigger -Once -At $at
    $settings = New-ScheduledTaskSettingsSet -WakeToRun -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
    if ($WhatIf) { Write-Host "Would register ${Folder}wake-test at $at"; return }
    $pw = Get-OwnerPassword
    Register-ScheduledTask -TaskName 'wake-test' -TaskPath $Folder -Action $action -Trigger $trigger -Settings $settings -User $User -Password $pw -RunLevel Limited -Force | Out-Null
    $pw = $null
    Write-Host "Registered ${Folder}wake-test for $($at.ToString('HH:mm')). Put the PC to sleep now (Start > Power > Sleep); after it runs, #log shows 'wake-test: this PC ran a task at ...'."
    return
}

& $Agent tasks export --out $Out
if ($LASTEXITCODE -ne 0) { throw 'agent tasks export failed (see above).' }
$files = Get-ChildItem $Out -Filter '*.xml' | Sort-Object Name
Write-Host "`nTasks to register under $Folder as ${User}:"
& $Agent tasks list
if ($WhatIf) { Write-Host "`n-WhatIf: nothing registered."; return }

Test-WakeTimers | Out-Null
$pw = Get-OwnerPassword
$done = 0
foreach ($f in $files) {
    $name = [IO.Path]::GetFileNameWithoutExtension($f.Name)
    $xml = (Get-Content $f.FullName -Raw -Encoding Unicode).Replace('__OWNER__', $User)
    Register-ScheduledTask -Xml $xml -TaskName $name -TaskPath $Folder -User $User -Password $pw -Force | Out-Null
    $done++
}
$pw = $null
Write-Host "`nRegistered $done task(s) under $Folder. Check: Task Scheduler > Task Scheduler Library > InvestmentAgent."
Write-Host 'The bot task starts at the next logon/boot; to start it now: Start-ScheduledTask -TaskPath \InvestmentAgent\ -TaskName bot'
Write-Host 'The ollama task starts the Ollama server at boot (before anyone logs on); the Ollama app at logon finds it running.'
