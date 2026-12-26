@echo off
cd /d "%~dp0"
echo ==========================================
echo   IKEA mini-program daily check-in
echo ==========================================
python ikea_checkin.py --verbose --auto
echo.
echo Exit code %ERRORLEVEL%  (0=success  2=already signed today  1=failed, see logs)
if "%1"=="" pause
