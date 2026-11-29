@echo off
setlocal
set "PROJ_DIR=%~dp0"
if "%PROJ_DIR:~-1%"=="\" set "PROJ_DIR=%PROJ_DIR:~0,-1%"

powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$proj = '%PROJ_DIR%';" ^
  "$venvPyw = Join-Path $proj '.venv\Scripts\pythonw.exe';" ^
  "if (Test-Path $venvPyw) { $pyw = $venvPyw } else { $cmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue; if (-not $cmd) { Write-Host '[ERROR] pythonw.exe not found in PATH. Please install Python 3.9+ first.' -ForegroundColor Red; exit 1 }; $pyw = $cmd.Source };" ^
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
  "Write-Host ('[OK] Desktop shortcut created: ' + $lnk) -ForegroundColor Green;" ^
  "Write-Host ('     Target: ' + $pyw) -ForegroundColor DarkGray;"

if errorlevel 1 (
  echo.
  pause
  exit /b 1
)
echo.
pause
