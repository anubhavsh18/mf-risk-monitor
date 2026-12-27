# MF Risk Monitor

Daily risk monitoring for Indian mutual funds - which funds are taking more risk than their category, which are lagging, and what changed this week.

Built on live AMFI NAV data (via the mfapi.in REST API), loaded incrementally into MySQL, with risk metrics in SQL/pandas, an anomaly + notes layer, and a Power BI report with incremental refresh and row-level security.

Personal project. The "wealth firm" in the brief is made up; all fund data is real and public.

## What it does

- Screens every Direct-Growth scheme AMFI lists and keeps 12 equity/hybrid SEBI categories
- Pulls full NAV history once, then only new days (and back-fills if the job missed a day)
- Computes 1M-5Y returns, volatility, max drawdown, Sharpe, Sortino per fund, plus category medians and quartiles
- Flags funds that are riskier than their category, lagging, or not paid for their risk (Red / Amber / Green)
- Finds unusual daily moves (fund vs its category, robust z-score)
- Writes a short note per flagged fund with a local LLM (Ollama) - numbers come from SQL, the note is checked against them before it's saved
- Power BI: executive summary, fund deep-dive, risk alerts, pipeline health

## Architecture

```
mfapi.in (AMFI NAVs)
   |  src/ingest.py  - retries/backoff, rate limit, raw JSON archived per run
   v
MySQL  mf_risk
   stg_*      landing
   dim_fund, dim_amc, dim_category, dim_date (Indian FY)
   fact_nav_daily                         <- watermark per fund, idempotent upserts
   |  src/metrics.py  - fact_nav_rolling (pandas), sp_refresh_snapshot (SQL)
   |  src/ai_insights.py - fact_anomaly, fund_ai_note
   v
Power BI (Import, incremental refresh on NAV facts, RLS by fund house)
```

Runs every morning at 7 AM from Windows Task Scheduler (`scheduler/run_daily.bat`).

## Stack

Python 3.12 (requests, pandas, PyMySQL) · MySQL 8 · Power BI Desktop (DAX, Power Query) · Ollama (llama3.2) · Windows Task Scheduler

## Repo layout

```
config/config.toml        API, DB, universe and AI settings
sql/01_schema.sql         staging, star schema, ETL log tables, date dimension
sql/02_metrics.sql        snapshot procedure, category benchmarks, views for Power BI
sql/03_ai.sql             anomaly + notes tables
sql/04_users_and_rls.sql  DB users (etl / read-only bi), sample RLS mapping
src/mfapi_client.py       API client
src/ingest.py             full + incremental load
src/metrics.py            rolling metrics + snapshot refresh
src/ai_insights.py        anomaly detection, LLM notes with checks
powerbi/measures.dax      all DAX measures
powerbi/theme.json        report theme
docs/                     business brief, setup, Power BI build notes
tests/                    mock API + mock LLM, end-to-end test script
```

## Running it

See [docs/setup.md](docs/setup.md). Short version:

```bat
pip install -r requirements.txt
setx MF_DB_PASSWORD "..."
python src\ingest.py --full
python src\metrics.py --full --backfill 36
python src\ai_insights.py
```

## Some decisions worth explaining

**Screen with `/latest`, not the name.** Fund names don't tell you the category ("Bluechip", "Top 100", "Emerging Equity"). The first pass drops Regular/IDCW/index/debt by name, then one small `/latest` call per scheme gives the real SEBI category from AMFI.

**Incremental with a weekday-gap check.** Daily runs call `/latest` per fund. If a weekday is missing between the stored watermark and the latest NAV, that fund's full history is pulled and only missing dates are inserted. The last 10 days are always re-compared, because AMFI occasionally corrects a NAV after publishing - those corrections are logged in `etl_dq_issue`.

**Medians in SQL, not DAX.** Category benchmarks are calculated in MySQL over all funds. If they were DAX measures, RLS would make each RM's "category median" a median of only their own funds.

**Risk-free NAV as its own table.** The liquid fund used as the risk-free rate is loaded as `Risk Free NAV`, related only to dates. Otherwise an RM who doesn't cover that fund house would get a blank Sharpe ratio.

**Window function performance in MySQL.** The running-peak `MAX() OVER` used for drawdown took 5.5s on test data with the default RANGE frame and 0.16s with `ROWS UNBOUNDED PRECEDING`. The 365-day rolling volatility was too slow as a MySQL RANGE window, so it moved to pandas.

**LLM writes words, not numbers.** The prompt only contains computed facts. After the reply comes back, every percentage in it has to match one of those facts and advice words ("buy", "sell", "switch"...) are rejected. Anything that fails, or an LLM that isn't running, falls back to a template note, so the pipeline never depends on the model.

## Tests

`tests/run_tests.sh` - 9 groups: full load, normal daily run, re-run (no duplicates), missed days back-fill, DQ flag on a big move, NAV correction, metrics (cross-checked against pandas), anomaly + note checks, LLM down fallback.

## Not done yet / next

- AUM and expense ratio (needs factsheet data, not in the NAV feed)
- Benchmark index returns instead of category median
- Move scheduling to a proper orchestrator (Airflow / ADF) and MySQL to a server
- Email the alert list to RMs (Power Automate)
