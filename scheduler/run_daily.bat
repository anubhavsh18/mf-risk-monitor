@echo off
REM daily job - Task Scheduler runs this at 7:00 AM
REM password comes from the MF_DB_PASSWORD user environment variable (setx, see docs/setup.md)
cd /d "%~dp0.."
call .venv\Scripts\activate.bat
if not exist data\logs mkdir data\logs
echo ===== %date% %time% >> data\logs\scheduler.log
python src\ingest.py >> data\logs\scheduler.log 2>&1
if errorlevel 1 (
  echo ingest FAILED, skipping metrics >> data\logs\scheduler.log
  exit /b 1
)
python src\metrics.py >> data\logs\scheduler.log 2>&1
python src\ai_insights.py >> data\logs\scheduler.log 2>&1
