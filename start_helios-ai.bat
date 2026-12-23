@echo off
setlocal EnableExtensions EnableDelayedExpansion

title Helios-Ai - Launcher
cd /d "%~dp0"

color 0E

echo ==========================================================================
echo  ^| ^|  ^| ^| ____ ^| ^|     ^| ^|  ___  ^| ^|___
echo  ^| ^|__^| ^|^|  __^| ^|     ^| ^| / _ \ ^|  _  \
echo  ^|  __  ^|^| ^|__  ^| ^|___  ^| ^|^| (_) ^|^| ^| ^| ^|
echo  ^|_^|  ^|_^|^|____^| ^|_____^| ^|_^| \___/ ^|_^| ^|_^|
echo                       HELIOS-AI
echo          AUTONOMOUS SELF-EVOLUTION COGNITIVE ENGINE
echo    [Skill Forge // Crucible Sandbox // 180 FPS HoloCore]
echo ==========================================================================
echo.
echo Launching automated bootstrap sequence...

powershell.exe -ExecutionPolicy Bypass -File "%~dp0bootstrap.ps1"

if %errorlevel% neq 0 (
  echo ERROR: Bootstrap failed.
  pause
  exit /b %errorlevel%
)
exit /b 0
