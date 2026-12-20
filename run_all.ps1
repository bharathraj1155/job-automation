# Starts the job bot for every site, unattended. Run at logon from the Windows Startup folder
# (see install_startup.ps1). One loop takes the sites in turn for up to 30 days, one site (one
# Brave window) at a time, with a pause between sites; running five loops at once made this
# 8 GB laptop page and its screen flicker. Not started twice. Log: data\logs\all-<date>.log
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root
$env:JOBBOT_UNATTENDED = "1"   # never wait for a person: CAPTCHAs/OTPs are skipped and retried later
$env:JOBBOT_TRACE = "1"
$python = Join-Path $root ".venv\Scripts\python.exe"
$logs = Join-Path $root "data\logs"
New-Item -ItemType Directory -Force $logs | Out-Null

# Sites in turn: naukri, linkedin, foundit, indeed, company (the order in jobbot/runner.py).
# A cycle takes 10-20 minutes (company pages up to 45), so with a 10-20 minute pause between
# sites each site comes round about every 2-3 hours; the daily limits in rules.yaml still apply.
$log = Join-Path $logs ("all-{0}.log" -f (Get-Date -Format "yyyy-MM-dd"))
Start-Process -FilePath $python -WindowStyle Hidden `
    -ArgumentList "-m", "jobbot", "loop", "all", "--hours", "720", "--min-wait", "10", "--max-wait", "20" `
    -RedirectStandardOutput $log -RedirectStandardError "$log.err"
