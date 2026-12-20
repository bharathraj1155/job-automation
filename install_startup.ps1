# Makes the job bot start whenever you log in to Windows (no admin rights needed):
# puts a small launcher in your Startup folder. Remove it with: install_startup.ps1 -Remove
param([switch]$Remove)
$startup = [Environment]::GetFolderPath("Startup")
$launcher = Join-Path $startup "JobBot.cmd"
if ($Remove) {
    Remove-Item $launcher -ErrorAction SilentlyContinue
    "Removed $launcher. The bot no longer starts at logon."
    return
}
$script = Join-Path (Split-Path -Parent $MyInvocation.MyCommand.Path) "run_all.ps1"
Set-Content -Path $launcher -Encoding ascii -Value "@echo off`r`nstart `"`" /min powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$script`""
"Installed $launcher. The bot now starts at every logon."
