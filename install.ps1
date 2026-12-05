param(
    [switch]$NoDesktopShortcut,
    [switch]$NoClaudeConfig,
    [switch]$Launch
)

$ErrorActionPreference = "Stop"
$RepoDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$InstallDir = Join-Path $env:LOCALAPPDATA "Programs\CodebaseMCP"
$DistDir = Join-Path $RepoDir "dist\CodebaseMCP"

if (-not (Test-Path (Join-Path $DistDir "CodebaseMCP.exe"))) {
    Write-Host "Building CodebaseMCP desktop bundle..."
    python (Join-Path $RepoDir "build.py") --skip-tests
    if ($LASTEXITCODE -ne 0) { throw "Build failed." }
}

Write-Host "Installing CodebaseMCP to $InstallDir ..."
New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
Copy-Item -Path (Join-Path $DistDir "*") -Destination $InstallDir -Recurse -Force
Copy-Item -Path (Join-Path $RepoDir "uninstall.ps1") -Destination $InstallDir -Force
if (Test-Path (Join-Path $RepoDir "assets\icon.ico")) {
    Copy-Item -Path (Join-Path $RepoDir "assets\icon.ico") -Destination (Join-Path $InstallDir "icon.ico") -Force
}

$GuiExe = Join-Path $InstallDir "CodebaseMCP.exe"
$CliExe = Join-Path $InstallDir "codebase-mcp.exe"
$IconPath = if (Test-Path (Join-Path $InstallDir "icon.ico")) { Join-Path $InstallDir "icon.ico" } else { $GuiExe }

# Add to User PATH
$UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
if ([string]::IsNullOrEmpty($UserPath)) { $UserPath = "" }
$Parts = $UserPath -split ";" | Where-Object { $_ -ne "" }
if ($Parts -notcontains $InstallDir) {
    $NewPath = (($Parts + $InstallDir) -join ";")
    [Environment]::SetEnvironmentVariable("Path", $NewPath, "User")
    Write-Host "Added $InstallDir to User PATH."
}

# Create Start Menu & Desktop shortcuts
$Wsh = New-Object -ComObject WScript.Shell
$StartMenuDir = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\CodebaseMCP"
New-Item -ItemType Directory -Force -Path $StartMenuDir | Out-Null

$ScStart = $Wsh.CreateShortcut((Join-Path $StartMenuDir "CodebaseMCP.lnk"))
$ScStart.TargetPath = $GuiExe
$ScStart.WorkingDirectory = $InstallDir
$ScStart.IconLocation = $IconPath
$ScStart.Description = "CodebaseMCP Local Coding Agent & Web IDE"
$ScStart.Save()

$ScUninst = $Wsh.CreateShortcut((Join-Path $StartMenuDir "Uninstall CodebaseMCP.lnk"))
$ScUninst.TargetPath = "powershell.exe"
$ScUninst.Arguments = "-ExecutionPolicy Bypass -File `"$InstallDir\uninstall.ps1`""
$ScUninst.WorkingDirectory = $InstallDir
$ScUninst.IconLocation = $IconPath
$ScUninst.Save()

if (-not $NoDesktopShortcut) {
    $DesktopDir = [Environment]::GetFolderPath("Desktop")
    if ($DesktopDir) {
        $ScDesk = $Wsh.CreateShortcut((Join-Path $DesktopDir "CodebaseMCP.lnk"))
        $ScDesk.TargetPath = $GuiExe
        $ScDesk.WorkingDirectory = $InstallDir
        $ScDesk.IconLocation = $IconPath
        $ScDesk.Description = "CodebaseMCP Local Coding Agent & Web IDE"
        $ScDesk.Save()
    }
}

# Register Windows Installed Apps (Add/Remove Programs) entry
$RegKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\CodebaseMCP"
New-Item -Path $RegKey -Force | Out-Null
Set-ItemProperty -Path $RegKey -Name "DisplayName" -Value "Claude Desktop Coder MCP (CodebaseMCP)"
Set-ItemProperty -Path $RegKey -Name "DisplayVersion" -Value "1.0.1"
Set-ItemProperty -Path $RegKey -Name "Publisher" -Value "Mars-Shamim"
Set-ItemProperty -Path $RegKey -Name "InstallLocation" -Value $InstallDir
Set-ItemProperty -Path $RegKey -Name "DisplayIcon" -Value $IconPath
Set-ItemProperty -Path $RegKey -Name "UninstallString" -Value "powershell.exe -ExecutionPolicy Bypass -File `"$InstallDir\uninstall.ps1`""
Set-ItemProperty -Path $RegKey -Name "NoModify" -Value 1 -Type DWord
Set-ItemProperty -Path $RegKey -Name "NoRepair" -Value 1 -Type DWord

# Register in Claude Desktop pointing to the installed codebase-mcp.exe
if (-not $NoClaudeConfig) {
    & $CliExe --install-claude
}

Write-Host "`nCodebaseMCP installed successfully!"
Write-Host "  App    : $GuiExe"
Write-Host "  CLI    : $CliExe"

if ($Launch) {
    Start-Process -FilePath $GuiExe
}
