@echo off
rem 관심종목 자동매매 실행 (미니PC용). 오류로 꺼지면 30초 뒤 자동 재시작합니다.
chcp 65001 >nul
set PYTHONUTF8=1
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (set PY=.venv\Scripts\python.exe) else (set PY=python)

:loop
echo [%date% %time%] 자동매매 시작
%PY% -m trader
if %errorlevel%==2 (
  echo 설정 오류로 종료합니다. .env / trade_config.json 을 확인하세요.
  pause
  exit /b 2
)
echo [%date% %time%] 프로그램 종료됨 - 30초 후 재시작 (멈추려면 이 창을 닫으세요)
timeout /t 30 /nobreak >nul
goto loop
