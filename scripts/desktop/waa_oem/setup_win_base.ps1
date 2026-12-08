# Unattended Windows 11 base-layer provisioning for DynBench (win-base).
# Executed once by dockurr/windows via C:\OEM\install.bat at first logon.
# Installs Python 3.10 + WAA guest verifier server (:5000) + free WAA desktop tools,
# registers the DynBenchServer logon task, disables sleep/updates, and powers off cleanly.
$ErrorActionPreference = "Continue"

$DynRoot = "C:\dynbench"
$ServerDir = "$DynRoot\server"
$OemDir = "C:\OEM"
$InstallersDir = "$OemDir\installers"
$ShareDir = "\\host.lan\Data"
$LogFile = "$DynRoot\setup_ps.log"

New-Item -ItemType Directory -Force -Path $DynRoot | Out-Null

function Write-Log {
    param([string]$Message)
    $stamp = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
    $line = "[$stamp] $Message"
    Write-Output $line
    Add-Content -Path $LogFile -Value $line -ErrorAction SilentlyContinue
    if (Test-Path $ShareDir) {
        Add-Content -Path "$ShareDir\setup_ps.log" -Value $line -ErrorAction SilentlyContinue
    }
}

function Fail-Build {
    param([string]$Reason)
    Write-Log "FATAL: $Reason"
    Set-Content -Path "$DynRoot\install-failed.txt" -Value $Reason -ErrorAction SilentlyContinue
    if (Test-Path $ShareDir) {
        Set-Content -Path "$ShareDir\install-failed.txt" -Value $Reason -ErrorAction SilentlyContinue
    }
    Start-Process -FilePath "shutdown.exe" -ArgumentList "/s", "/t", "10", "/f" -NoNewWindow
    exit 1
}

function Add-MachinePath {
    param([string]$Dir)
    if (-not (Test-Path $Dir)) { return }
    $cur = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $parts = @()
    if ($cur) { $parts = $cur -split ";" }
    if ($parts -notcontains $Dir) {
        [Environment]::SetEnvironmentVariable("Path", ($cur.TrimEnd(";") + ";" + $Dir), "Machine")
    }
    if (($env:Path -split ";") -notcontains $Dir) {
        $env:Path = $env:Path.TrimEnd(";") + ";" + $Dir
    }
}

Write-Log "=== DynBench win-base provisioning start (user=$env:USERNAME) ==="

# 1. Stage WAA guest verifier server and launcher script.
if (-not (Test-Path "$OemDir\server\main.py")) {
    Fail-Build "Missing $OemDir\server\main.py"
}
if (Test-Path $ServerDir) {
    Remove-Item -Recurse -Force $ServerDir
}
Copy-Item -Recurse -Force "$OemDir\server" $ServerDir
Copy-Item -Force "$OemDir\start-server.cmd" "$DynRoot\start-server.cmd"
Write-Log "Copied WAA guest server to $ServerDir"

# 2. Install Visual C++ Redistributable (x64, provides mfc140u.dll for pywin32/win32ui) + Python 3.10.11.
$VcRedist = "$InstallersDir\vc_redist.x64.exe"
if (-not (Test-Path $VcRedist)) {
    Write-Log "Downloading Visual C++ Redistributable x64..."
    New-Item -ItemType Directory -Force -Path $InstallersDir | Out-Null
    Invoke-WebRequest -UseBasicParsing -Uri "https://aka.ms/vs/17/release/vc_redist.x64.exe" -OutFile $VcRedist
}
if (Test-Path $VcRedist) {
    Write-Log "Installing Visual C++ Redistributable x64 silently..."
    $p = Start-Process -FilePath $VcRedist -ArgumentList "/install", "/quiet", "/norestart" -Wait -PassThru
    Write-Log "vc_redist.x64 exit code: $($p.ExitCode)"
}

$PythonExe = "C:\Program Files\Python310\python.exe"
$PyInstaller = "$InstallersDir\python-3.10.11-amd64.exe"
if (-not (Test-Path $PythonExe)) {
    if (-not (Test-Path $PyInstaller)) {
        Write-Log "Downloading Python 3.10.11 installer..."
        New-Item -ItemType Directory -Force -Path $InstallersDir | Out-Null
        Invoke-WebRequest -UseBasicParsing -Uri "https://www.python.org/ftp/python/3.10.11/python-3.10.11-amd64.exe" -OutFile $PyInstaller
    }
    Write-Log "Installing Python 3.10.11 silently..."
    $p = Start-Process -FilePath $PyInstaller -ArgumentList "/quiet", "InstallAllUsers=1", "PrependPath=1", "Include_test=0", 'TargetDir="C:\Program Files\Python310"' -Wait -PassThru
    Write-Log "Python installer exit code: $($p.ExitCode)"
}
if (-not (Test-Path $PythonExe)) {
    Fail-Build "Python 3.10.11 executable missing at $PythonExe"
}
Add-MachinePath "C:\Program Files\Python310"
Add-MachinePath "C:\Program Files\Python310\Scripts"
$pyVer = & $PythonExe --version 2>&1
Write-Log "Python ready: $pyVer"

# 3. Install WAA guest server Python dependencies (with retries).
$ReqFile = "$ServerDir\requirements.txt"
$pipOk = $false
for ($attempt = 1; $attempt -le 3; $attempt++) {
    Write-Log "Installing WAA server Python dependencies (attempt $attempt/3)..."
    & $PythonExe -m pip install --no-cache-dir --upgrade pip wheel 2>&1 | ForEach-Object { Write-Log "  pip: $_" }
    # Pin pywin32==308 because pywin32>=310 dropped bundled pythonwin/mfc140u.dll required by pywinauto/win32ui.
    & $PythonExe -m pip install --no-cache-dir "pywin32==308" pywinauto 2>&1 | ForEach-Object { Write-Log "  pip: $_" }
    if (Test-Path "C:\Program Files\Python310\Scripts\pywin32_postinstall.py") {
        & $PythonExe "C:\Program Files\Python310\Scripts\pywin32_postinstall.py" -install 2>&1 | ForEach-Object { Write-Log "  pywin32_postinstall: $_" }
    }
    foreach ($dllDir in @("C:\Program Files\Python310\Lib\site-packages\pywin32_system32", "C:\Program Files\Python310\Lib\site-packages\pythonwin")) {
        if (Test-Path $dllDir) {
            Copy-Item -Force "$dllDir\*.dll" "C:\Program Files\Python310\" -ErrorAction SilentlyContinue
        }
    }
    & $PythonExe -m pip install --no-cache-dir -r $ReqFile 2>&1 | ForEach-Object { Write-Log "  pip: $_" }
    $check = & $PythonExe -c "import flask, pyautogui, pywinauto, PIL, Xlib, send2trash, pygetwindow, screeninfo, pygame, lxml, numpy, requests; print('IMPORTS_OK')" 2>&1
    Write-Log "Import check: $check"
    if ($LASTEXITCODE -eq 0 -and ($check -match "IMPORTS_OK")) {
        $pipOk = $true
        break
    }
    Start-Sleep -Seconds 10
}
if (-not $pipOk) {
    Fail-Build "Failed to install WAA guest server Python dependencies"
}

# 4. Install free WAA desktop tools staged under C:\OEM\installers (best-effort, logged).
$InstalledTools = @("python-3.10.11")

$CaddySrc = "$InstallersDir\caddy_windows_amd64.exe"
if (Test-Path $CaddySrc) {
    Copy-Item -Force $CaddySrc "$DynRoot\caddy.exe"
    Add-MachinePath $DynRoot
    $InstalledTools += "caddy"
    Write-Log "Installed Caddy at $DynRoot\caddy.exe"
}

$SevenZipSrc = "$InstallersDir\7z2408-x64.exe"
if (Test-Path $SevenZipSrc) {
    Write-Log "Installing 7-Zip..."
    $p = Start-Process -FilePath $SevenZipSrc -ArgumentList "/S" -Wait -PassThru
    Write-Log "7-Zip exit code: $($p.ExitCode)"
    Add-MachinePath "C:\Program Files\7-Zip"
    if ($p.ExitCode -eq 0) { $InstalledTools += "7zip" }
}

$VlcSrc = "$InstallersDir\vlc-3.0.21-win64.exe"
if (Test-Path $VlcSrc) {
    Write-Log "Installing VLC 3.0.21..."
    $p = Start-Process -FilePath $VlcSrc -ArgumentList "/S" -Wait -PassThru
    Write-Log "VLC exit code: $($p.ExitCode)"
    Add-MachinePath "C:\Program Files\VideoLAN\VLC"
    if ($p.ExitCode -eq 0) { $InstalledTools += "vlc-3.0.21" }
}

$LoItem = Get-ChildItem -Path $InstallersDir -Filter "LibreOffice*_Win_x86-64.msi" -ErrorAction SilentlyContinue | Select-Object -First 1
if ($LoItem) {
    $LoSrc = $LoItem.FullName
    Write-Log "Installing LibreOffice ($($LoItem.Name))..."
    $p = Start-Process -FilePath "msiexec.exe" -ArgumentList "/i", "`"$LoSrc`"", "/qn", "/norestart" -Wait -PassThru
    Write-Log "LibreOffice exit code: $($p.ExitCode)"
    Add-MachinePath "C:\Program Files\LibreOffice\program"
    if ($p.ExitCode -eq 0 -or $p.ExitCode -eq 3010) { $InstalledTools += "libreoffice" }
}

$VsCodeSrc = "$InstallersDir\VSCodeUserSetup-x64.exe"
if (Test-Path $VsCodeSrc) {
    Write-Log "Installing VS Code..."
    $p = Start-Process -FilePath $VsCodeSrc -ArgumentList "/VERYSILENT", "/NORESTART", "/MERGETASKS=!runcode,addcontextmenufiles,addcontextmenufolders,addtopath" -Wait -PassThru
    Write-Log "VS Code exit code: $($p.ExitCode)"
    Add-MachinePath "C:\Users\$env:USERNAME\AppData\Local\Programs\Microsoft VS Code\bin"
    if ($p.ExitCode -eq 0) { $InstalledTools += "vscode" }
}

$ChromeSrc = "$InstallersDir\chrome_installer.exe"
if (Test-Path $ChromeSrc) {
    Write-Log "Installing Google Chrome..."
    $p = Start-Process -FilePath $ChromeSrc -ArgumentList "/silent", "/install" -Wait -PassThru
    Write-Log "Chrome exit code: $($p.ExitCode)"
    Add-MachinePath "C:\Program Files\Google\Chrome\Application"
    if ($p.ExitCode -eq 0) { $InstalledTools += "chrome" }
}

# 5. Open Windows Firewall inbound ports for guest verifier (:5000) and CDP proxy (:9222).
foreach ($rule in @(
    @{ Name = "DynBenchServer-5000"; Port = 5000 },
    @{ Name = "DynBenchCaddy-9222"; Port = 9222 }
)) {
    if (-not (Get-NetFirewallRule -DisplayName $rule.Name -ErrorAction SilentlyContinue)) {
        New-NetFirewallRule -DisplayName $rule.Name -Direction Inbound -Protocol TCP -LocalPort $rule.Port -Action Allow -Profile Any | Out-Null
        Write-Log "Added firewall allow rule $($rule.Name) (TCP $($rule.Port))"
    }
}

# 6. Register scheduled task 'DynBenchServer' (name required by WinDesktopRecipe).
$TaskName = "DynBenchServer"
if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
}
$Action = New-ScheduledTaskAction -Execute "cmd.exe" -Argument "/c C:\dynbench\start-server.cmd"
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User "Docker"
$Principal = New-ScheduledTaskPrincipal -UserId "Docker" -LogonType Interactive -RunLevel Highest
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Days 0) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Principal $Principal -Settings $Settings | Out-Null
$taskInfo = schtasks /query /tn $TaskName /v /fo LIST 2>&1
if ($LASTEXITCODE -ne 0) {
    Fail-Build "Scheduled task $TaskName verification failed"
}
Write-Log "Registered scheduled task $TaskName"

# 7. Disable sleep, hibernate, screensaver, lock screen, and Windows Update.
powercfg -change -monitor-timeout-ac 0 | Out-Null
powercfg -change -standby-timeout-ac 0 | Out-Null
powercfg -change -hibernate-timeout-ac 0 | Out-Null
powercfg -hibernate off | Out-Null
reg add "HKCU\Control Panel\Desktop" /v ScreenSaveActive /t REG_SZ /d 0 /f | Out-Null
reg add "HKLM\SOFTWARE\Policies\Microsoft\Windows\Personalization" /v NoLockScreen /t REG_DWORD /d 1 /f | Out-Null
Set-Service -Name wuauserv -StartupType Disabled -ErrorAction SilentlyContinue
Stop-Service -Name wuauserv -Force -ErrorAction SilentlyContinue
Write-Log "Disabled power timeouts, screensaver, lock screen, and Windows Update"

# 8. Clean user Documents and Downloads so win-base starts clean.
Get-ChildItem -Path "C:\Users\Docker\Documents" -Force -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -ne "desktop.ini" } |
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
Get-ChildItem -Path "C:\Users\Docker\Downloads" -Force -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -ne "desktop.ini" } |
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

# 9. Write base-ready marker and power off cleanly so data.qcow2 is flushed.
$ReadyInfo = @(
    "status=ready"
    "timestamp_utc=$((Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ'))"
    "python=$pyVer"
    "tools=$($InstalledTools -join ',')"
) -join "`n"
Set-Content -Path "$DynRoot\base-ready.txt" -Value $ReadyInfo
if (Test-Path $ShareDir) {
    Set-Content -Path "$ShareDir\base-ready.txt" -Value $ReadyInfo -ErrorAction SilentlyContinue
}
Write-Log "=== DynBench win-base provisioning complete ($($InstalledTools -join ', ')); shutting down ==="
Start-Process -FilePath "shutdown.exe" -ArgumentList "/s", "/t", "10", "/f" -NoNewWindow
exit 0
