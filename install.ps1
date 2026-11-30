<#
.SYNOPSIS
    Автоустановщик Stellaris Mini Mod Manager из GitHub в одну команду PowerShell.
.EXAMPLE
    irm https://raw.githubusercontent.com/Okimar/stellaris-mini-mod-manager/main/install.ps1 | iex
#>

[CmdletBinding()]
param(
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA "StellarisMiniModManager"),
    [string]$RepoUrl = "https://github.com/Okimar/stellaris-mini-mod-manager.git",
    [string]$ZipUrl = "https://github.com/Okimar/stellaris-mini-mod-manager/archive/refs/heads/main.zip",
    [switch]$NoLaunch
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

Write-Host ""
Write-Host "=== Stellaris Mini Mod Manager — установка ===" -ForegroundColor Cyan
Write-Host "Папка установки: $InstallDir" -ForegroundColor Gray

function Refresh-SessionPath {
    $machinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
    $env:Path = ($machinePath, $userPath | Where-Object { $_ }) -join ";"
}

function Find-Python3 {
    $candidates = @(
        @{ Exe = "py"; Prefix = @("-3") },
        @{ Exe = "python"; Prefix = @() },
        @{ Exe = "python3"; Prefix = @() }
    )
    foreach ($c in $candidates) {
        $cmd = Get-Command $c.Exe -ErrorAction SilentlyContinue
        if ($cmd) {
            try {
                $verOut = & $c.Exe @($c.Prefix + @("-c", "import sys, tkinter; print(f'{sys.version_info[0]}.{sys.version_info[1]}')")) 2>$null
                if ($LASTEXITCODE -eq 0 -and $verOut) {
                    $parts = ($verOut.Trim() -split "\.")
                    if ([int]$parts[0] -ge 3 -and [int]$parts[1] -ge 10) {
                        return $c
                    }
                }
            } catch {}
        }
    }
    return $null
}

$py = Find-Python3
if (-not $py) {
    Write-Host "[1/5] Python 3.10+ (с tkinter) не найден. Пробуем установить через winget..." -ForegroundColor Yellow
    $winget = Get-Command winget -ErrorAction SilentlyContinue
    if ($winget) {
        winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements
        Refresh-SessionPath
        $py = Find-Python3
    }
    if (-not $py) {
        throw "Не удалось найти Python 3.10+ с tkinter. Установите Python 3.12 с https://www.python.org/downloads/windows/ (отметьте Add python.exe to PATH и tcl/tk) и повторите команду."
    }
} else {
    Write-Host "[1/5] Найден Python ($($py.Exe))" -ForegroundColor Green
}

Write-Host "[2/5] Скачивание / обновление файлов с GitHub..." -ForegroundColor Cyan
New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null

$gitCmd = Get-Command git -ErrorAction SilentlyContinue
$gitDir = Join-Path $InstallDir ".git"
$usedGit = $false

if ($gitCmd) {
    try {
        if (Test-Path $gitDir) {
            Push-Location $InstallDir
            try {
                git pull --ff-only origin main
                $usedGit = ($LASTEXITCODE -eq 0)
            } finally {
                Pop-Location
            }
        } elseif ((Get-ChildItem -Force $InstallDir | Measure-Object).Count -eq 0) {
            git clone --depth 1 $RepoUrl $InstallDir
            $usedGit = ($LASTEXITCODE -eq 0)
        }
    } catch {
        $usedGit = $false
    }
}

if (-not $usedGit) {
    $tmpZip = Join-Path $env:TEMP "smm_main_$([guid]::NewGuid().ToString('N')).zip"
    $tmpExtract = Join-Path $env:TEMP "smm_extract_$([guid]::NewGuid().ToString('N'))"
    try {
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        Invoke-WebRequest -Uri $ZipUrl -OutFile $tmpZip -UseBasicParsing
        Expand-Archive -Path $tmpZip -DestinationPath $tmpExtract -Force
        $extractedRoot = Get-ChildItem -Directory $tmpExtract | Select-Object -First 1
        if (-not $extractedRoot) {
            throw "Архив GitHub пустой."
        }
        Get-ChildItem -Force $extractedRoot.FullName | ForEach-Object {
            if ($_.Name -eq "config.json" -and (Test-Path (Join-Path $InstallDir "config.json"))) {
                return
            }
            $dst = Join-Path $InstallDir $_.Name
            Copy-Item -Path $_.FullName -Destination $dst -Recurse -Force
        }
    } finally {
        Remove-Item -Force -ErrorAction SilentlyContinue $tmpZip
        Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $tmpExtract
    }
}

Write-Host "[3/5] Установка Python-зависимостей..." -ForegroundColor Cyan
$reqFile = Join-Path $InstallDir "requirements.txt"
if (Test-Path $reqFile) {
    & $py.Exe @($py.Prefix + @("-m", "pip", "install", "--disable-pip-version-check", "--upgrade", "-r", $reqFile))
    if ($LASTEXITCODE -ne 0) {
        Write-Warning "Часть необязательных пакетов не установилась, пробуем продолжить..."
    }
}

Write-Host "[4/5] Инициализация расширений и воркера..." -ForegroundColor Cyan
Push-Location $InstallDir
try {
    & $py.Exe @($py.Prefix + @("smm_hybrid_v2.py", "--setup"))
} finally {
    Pop-Location
}

Write-Host "[5/5] Создание ярлыка на Рабочем столе..." -ForegroundColor Cyan
try {
    $desktop = [Environment]::GetFolderPath("Desktop")
    $batPath = Join-Path $InstallDir "Запуск.bat"
    if ($desktop -and (Test-Path $batPath)) {
        $lnkPath = Join-Path $desktop "Stellaris Mini Mod Manager.lnk"
        $wsh = New-Object -ComObject WScript.Shell
        $sc = $wsh.CreateShortcut($lnkPath)
        $sc.TargetPath = $batPath
        $sc.WorkingDirectory = $InstallDir
        $sc.Description = "Stellaris Mini Mod Manager (Hybrid v2.2)"
        $sc.Save()
        Write-Host "Ярлык создан: $lnkPath" -ForegroundColor Green
    }
} catch {
    Write-Warning "Не удалось создать ярлык на рабочем столе: $_"
}

Write-Host ""
Write-Host "Готово! Установка завершена в: $InstallDir" -ForegroundColor Green
Write-Host "Ручная капча: во время загрузки нажмите '🖥 Капчи' (или Win+Ctrl+->) и пройдите проверку в окне воркера." -ForegroundColor Gray

if (-not $NoLaunch) {
    $batPath = Join-Path $InstallDir "Запуск.bat"
    if (Test-Path $batPath) {
        $shouldLaunch = $true
        try {
            if (-not [Console]::IsInputRedirected) {
                $ans = Read-Host "Запустить Stellaris Mini Mod Manager сейчас? [Y/n]"
                if ($ans -and $ans.Trim().ToLower() -notin @("y", "yes", "д", "да")) {
                    $shouldLaunch = $false
                }
            }
        } catch {}
        if ($shouldLaunch) {
            Start-Process -FilePath $batPath -WorkingDirectory $InstallDir
        }
    }
}
