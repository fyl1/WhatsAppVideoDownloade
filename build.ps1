param([string]$Python = "python")

$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

function Invoke-Checked {
    param([string]$Command, [string[]]$Arguments)
    & $Command @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Command failed with exit code $LASTEXITCODE."
    }
}

Invoke-Checked $Python @("-m", "venv", ".venv")
$VenvPython = Join-Path $PSScriptRoot ".venv/Scripts/python.exe"
Invoke-Checked $VenvPython @("-m", "pip", "install", "-r", "requirements.txt", "pyinstaller>=6.17,<7")
Invoke-Checked $VenvPython @("-m", "unittest", "discover", "-s", "tests", "-v")
$VersionResource = Join-Path $PSScriptRoot "build/version-info.txt"
Invoke-Checked $VenvPython @("-m", "wavd.version", $VersionResource)
Invoke-Checked $VenvPython @("-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--windowed",
    "--name", "WhatsAppVideoDownloader", "--add-data", "uia-profile.json:.",
    "--version-file", $VersionResource,
    "--hidden-import", "pywinauto.controls.uia_controls", "main.py")
Write-Host "EXE: $(Join-Path $PSScriptRoot 'dist/WhatsAppVideoDownloader.exe')"

