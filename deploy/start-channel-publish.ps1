# Start the independent channel publishing bot without touching other services.
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$py = Join-Path $root 'bot\venv\Scripts\python.exe'
$botDirectory = Join-Path $root 'bot'
$script = Join-Path $botDirectory 'channel_publish_bot.py'
$log = Join-Path $env:LOCALAPPDATA 'Huisuo\logs'
$configured = [bool]$env:CHANNEL_PUBLISH_BOT_TOKEN -or [bool](Select-String `
    -Path (Join-Path $botDirectory '.env') -Pattern '^\s*CHANNEL_PUBLISH_BOT_TOKEN\s*=\s*\S+' `
    -Quiet -ErrorAction SilentlyContinue)
if (-not $configured) { throw 'Channel publishing bot token is not configured.' }
$running = @(Get-CimInstance Win32_Process | Where-Object {
    $_.ExecutablePath -eq $py -and $_.CommandLine -match '\bchannel_publish_bot\.py(?:["\s]|$)'
})
if ($running.Count -gt 0) {
    Write-Host "Channel publishing bot already running (PID $($running[0].ProcessId))."
    exit 0
}
New-Item -ItemType Directory -Path $log -Force | Out-Null
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
Start-Process -FilePath $py -ArgumentList "-u `"$script`"" -WorkingDirectory $botDirectory `
    -WindowStyle Hidden -RedirectStandardOutput (Join-Path $log 'channel-publish.out.log') `
    -RedirectStandardError (Join-Path $log 'channel-publish.err.log')
Start-Sleep -Seconds 3
$running = @(Get-CimInstance Win32_Process | Where-Object {
    $_.ExecutablePath -eq $py -and $_.CommandLine -match '\bchannel_publish_bot\.py(?:["\s]|$)'
})
if ($running.Count -eq 0) { throw "Channel publishing bot failed to start; check $log." }
Write-Host "Channel publishing bot started (PID $($running[0].ProcessId))."
