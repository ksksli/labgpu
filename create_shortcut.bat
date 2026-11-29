@echo off
setlocal
set "PROJ_DIR=%~dp0"
if "%PROJ_DIR:~-1%"=="\" set "PROJ_DIR=%PROJ_DIR:~0,-1%"
cd /d "%PROJ_DIR%"

echo ========================================
echo   LabGPU One-Click Setup
echo ========================================
echo.

where python >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Python not found in PATH. Please install Python 3.9+ first.
  echo.
  pause
  exit /b 1
)

if not exist "%PROJ_DIR%\.venv\Scripts\python.exe" (
  echo [1/3] Creating isolated virtual environment ^(.venv^)...
  python -m venv "%PROJ_DIR%\.venv"
  if errorlevel 1 (
    echo [ERROR] Failed to create .venv.
    pause
    exit /b 1
  )
) else (
  echo [1/3] Virtual environment ^(.venv^) already exists.
)

echo [2/3] Installing dependencies from requirements.txt...
"%PROJ_DIR%\.venv\Scripts\python.exe" -m pip install -q --upgrade pip >nul 2>nul
"%PROJ_DIR%\.venv\Scripts\python.exe" -m pip install -r "%PROJ_DIR%\requirements.txt" -i https://pypi.tuna.tsinghua.edu.cn/simple
if errorlevel 1 (
  echo [WARN] Mirror install failed, retrying with default PyPI...
  "%PROJ_DIR%\.venv\Scripts\python.exe" -m pip install -r "%PROJ_DIR%\requirements.txt"
  if errorlevel 1 (
    echo [ERROR] Failed to install dependencies.
    pause
    exit /b 1
  )
)

echo [3/3] Creating Desktop shortcut...
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$proj = '%PROJ_DIR%';" ^
  "$pyw = Join-Path $proj '.venv\Scripts\pythonw.exe';" ^
  "if (-not (Test-Path $pyw)) { $pyw = (Get-Command pythonw.exe).Source };" ^
  "$desktop = [Environment]::GetFolderPath('Desktop');" ^
  "$lnk = Join-Path $desktop 'LabGPU.lnk';" ^
  "$ico = Join-Path $proj 'assets\labgpu.ico';" ^
  "$wsh = New-Object -ComObject WScript.Shell;" ^
  "$sc = $wsh.CreateShortcut($lnk);" ^
  "$sc.TargetPath = $pyw;" ^
  "$sc.Arguments = '\"' + (Join-Path $proj 'main.py') + '\"';" ^
  "$sc.WorkingDirectory = $proj;" ^
  "if (Test-Path $ico) { $sc.IconLocation = $ico + ',0' };" ^
  "$sc.Description = 'LabGPU LAN GPU Sharing';" ^
  "$sc.Save();" ^
  "Write-Host ('[OK] Desktop shortcut created: ' + $lnk) -ForegroundColor Green;"

if errorlevel 1 (
  echo [ERROR] Failed to create desktop shortcut.
  pause
  exit /b 1
)

echo.
echo [DONE] Setup complete! Double-click "LabGPU" on your Desktop to launch.
echo.
pause
