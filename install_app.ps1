$ErrorActionPreference = "Stop"

$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ProjectDir

$InstallDir = Join-Path $env:LOCALAPPDATA "Programs\LiteRecorder"
$AssetDir   = Join-Path $ProjectDir "assets"
$IconPath   = Join-Path $AssetDir "LiteRecorder.ico"
$StartMenu  = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\LiteRecorder.lnk"
$DesktopLnk = Join-Path ([Environment]::GetFolderPath("Desktop")) "LiteRecorder.lnk"

New-Item -ItemType Directory -Force -Path $AssetDir | Out-Null

# 1. Generate a crisp multi-size Windows .ico icon using Pillow (or fallback)
$IconPy = @"
from PIL import Image, ImageDraw
sizes = [(16,16), (24,24), (32,32), (48,48), (64,64), (128,128), (256,256)]
img = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
draw = ImageDraw.Draw(img)
draw.rounded_rectangle([12, 12, 244, 244], radius=56, fill="#151A26", outline="#242D40", width=8)
draw.ellipse([54, 54, 202, 202], outline="#334155", width=10)
draw.ellipse([78, 78, 178, 178], fill="#E11D48")
img.save(r"$IconPath", format="ICO", sizes=sizes)
"@
python -c $IconPy

# 2. Build standalone app via PyInstaller (--onedir for instant startup & zero temp extraction)
python -m PyInstaller `
    --noconfirm `
    --clean `
    --windowed `
    --onedir `
    --name "LiteRecorder" `
    --icon "$IconPath" `
    --collect-all customtkinter `
    --hidden-import pyaudiowpatch `
    --hidden-import pynput.keyboard._win32 `
    --hidden-import pynput.mouse._win32 `
    --exclude-module matplotlib `
    --exclude-module scipy `
    --exclude-module pandas `
    main.py

# 3. Install into %LOCALAPPDATA%\Programs\LiteRecorder
if (Test-Path $InstallDir) {
    Remove-Item -Recurse -Force $InstallDir
}
New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
Copy-Item -Recurse -Force (Join-Path $ProjectDir "dist\LiteRecorder\*") $InstallDir
Copy-Item -Force $IconPath (Join-Path $InstallDir "LiteRecorder.ico")

$ExePath = Join-Path $InstallDir "LiteRecorder.exe"

# 4. Create Uninstall helper
$UninstallScript = @"
`$ErrorActionPreference = 'SilentlyContinue'
Remove-Item -Force '$StartMenu'
Remove-Item -Force '$DesktopLnk'
Remove-Item -Path 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\LiteRecorder' -Recurse -Force
Remove-Item -Path '$InstallDir' -Recurse -Force
"@
$UninstallPath = Join-Path $InstallDir "uninstall.ps1"
Set-Content -Path $UninstallPath -Value $UninstallScript -Encoding UTF8

# 5. Create Start Menu & Desktop Shortcuts
$WshShell = New-Object -ComObject WScript.Shell
foreach ($lnkPath in @($StartMenu, $DesktopLnk)) {
    $shortcut = $WshShell.CreateShortcut($lnkPath)
    $shortcut.TargetPath = $ExePath
    $shortcut.WorkingDirectory = $InstallDir
    $shortcut.IconLocation = "$ExePath,0"
    $shortcut.Description = "LiteRecorder - Lightweight Screen & Audio Recorder"
    $shortcut.Save()
}

# 6. Register in Windows Installed Apps (per-user HKCU)
$RegPath = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\LiteRecorder"
New-Item -Path $RegPath -Force | Out-Null
Set-ItemProperty -Path $RegPath -Name "DisplayName" -Value "LiteRecorder"
Set-ItemProperty -Path $RegPath -Name "DisplayVersion" -Value "2.0.0"
Set-ItemProperty -Path $RegPath -Name "Publisher" -Value "Mithilesh R"
Set-ItemProperty -Path $RegPath -Name "DisplayIcon" -Value $ExePath
Set-ItemProperty -Path $RegPath -Name "InstallLocation" -Value $InstallDir
Set-ItemProperty -Path $RegPath -Name "UninstallString" -Value "powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$UninstallPath`""
Set-ItemProperty -Path $RegPath -Name "NoModify" -Value 1 -Type DWord
Set-ItemProperty -Path $RegPath -Name "NoRepair" -Value 1 -Type DWord

Write-Host "Installed LiteRecorder to: $InstallDir"
Write-Host "Start Menu shortcut: $StartMenu"
Write-Host "Desktop shortcut: $DesktopLnk"
