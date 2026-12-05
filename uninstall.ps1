$ErrorActionPreference = "SilentlyContinue"
$InstallDir = Join-Path $env:LOCALAPPDATA "Programs\CodebaseMCP"

Get-Process -Name "CodebaseMCP", "codebase-mcp" -ErrorAction SilentlyContinue | Stop-Process -Force

$StartMenuDir = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\CodebaseMCP"
if (Test-Path $StartMenuDir) { Remove-Item $StartMenuDir -Recurse -Force }

$DesktopShortcut = Join-Path ([Environment]::GetFolderPath("Desktop")) "CodebaseMCP.lnk"
if (Test-Path $DesktopShortcut) { Remove-Item $DesktopShortcut -Force }

$RegKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\CodebaseMCP"
if (Test-Path $RegKey) { Remove-Item $RegKey -Force }

$UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
if ($UserPath) {
    $Clean = ($UserPath -split ";" | Where-Object { $_ -and ($_ -ne $InstallDir) }) -join ";"
    [Environment]::SetEnvironmentVariable("Path", $Clean, "User")
}

if (Test-Path $InstallDir) {
    Remove-Item $InstallDir -Recurse -Force
}

Write-Host "CodebaseMCP has been uninstalled."
