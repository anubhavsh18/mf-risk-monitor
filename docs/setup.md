# Setup (Windows)

## Install

- Python 3.12+ (tick "Add python.exe to PATH")
- MySQL 8 - MySQL Installer for Windows, "Server only" + MySQL Workbench. Keep port 3306, note the root password
- MySQL Connector/NET (for Power BI)
- Power BI Desktop
- Git
- For the AI notes: a free Gemini API key from Google AI Studio. Or set `provider = "ollama"` in `config/config.toml`, install Ollama (ollama.com) and run `ollama pull llama3.2`. With neither, the notes use a fixed template

## Database

Open Workbench as root, edit the two passwords at the top of `sql/04_users_and_rls.sql`, run it. That creates the `mf_risk` database, the `mf_etl` (read/write) and `mf_bi` (read-only) users.

The tables get created by the Python scripts on the first run (they run `sql/01_schema.sql`, `02_metrics.sql`, `03_ai.sql`, all re-runnable).

## Password

Scripts read the DB password from an environment variable. Set it once for your Windows user (new terminals pick it up):

```bat
setx MF_DB_PASSWORD "the_mf_etl_password"
```

## Python

```bat
cd C:\Projects\mf-risk-monitor
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

## First load

```bat
python src\ingest.py --full --limit 20     :: quick test, 20 schemes
python src\ingest.py --full                :: real first load - takes a while, it's polite to the API
python src\metrics.py --full --backfill 36
python src\ai_insights.py
```

`ai_insights.py` reads the Gemini key from the `GEMINI_API_KEY` environment variable. Never put it in `config.toml`.

Check in Workbench:

```sql
USE mf_risk;
SELECT * FROM vw_etl_last_runs;
SELECT sub_category, COUNT(*) FROM dim_fund f JOIN dim_category c USING (category_key) GROUP BY 1;
SELECT COUNT(*), MIN(nav_date), MAX(nav_date) FROM fact_nav_daily;
SELECT fund_short_name, alert_level, alert_reason FROM vw_risk_latest WHERE alert_level <> 'Green';
```

## Later updates

```bat
python src\run_all.py                :: load new NAVs, recompute metrics, rewrite the notes
python src\run_all.py --notes-only   :: only the anomalies and notes
```

It asks for the database password and the Gemini key (hidden while typing) if they aren't set as environment variables, and doesn't save them. Then click Refresh in Power BI.

## Daily schedule (optional)

The scheduled job can't ask for anything, so set `MF_DB_PASSWORD` and `GEMINI_API_KEY` with `setx` first.

Task Scheduler -> Create Basic Task -> Daily 7:00 AM -> Start a program -> `scheduler\run_daily.bat`.
In Properties tick "Run whether user is logged on or not" and, under Settings, "Run task as soon as possible after a scheduled start is missed". If the laptop was off for a few days the next run back-fills the missed days by itself.

## Tests

`tests/run_tests.sh` (Git Bash) runs the whole pipeline against `tests/mock_api.py` (fake API, same JSON format, random-walk NAVs) and `tests/mock_llm.py`, in a separate `mf_risk_test` database. Needs an account that can create databases:

```bash
MF_DB_USER=root MF_DB_PASSWORD=... bash tests/run_tests.sh
```
