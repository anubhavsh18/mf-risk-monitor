# MF Risk Monitor

Daily risk monitoring for Indian mutual funds - which funds are taking more risk than their category, which are lagging, and what changed this week.

Built on live AMFI NAV data (via the mfapi.in REST API), loaded incrementally into MySQL, with risk metrics in SQL/pandas, an anomaly + notes layer, and a 3-page Power BI report.

Personal project. The "wealth firm" in the brief is made up; all fund data is real and public.

## What it does

- Screens every Direct-Growth scheme AMFI lists and keeps 12 equity/hybrid SEBI categories
- Pulls full NAV history once, then only new days (and back-fills if the job missed a day)
- Computes 1M-5Y returns, volatility, max drawdown, Sharpe, Sortino per fund, plus category medians and quartiles
- Flags funds that are riskier than their category, lagging, or not paid for their risk (Red / Amber / Green)
- Finds unusual daily moves (fund vs its category, robust z-score)
- Writes a short note per flagged fund with an LLM (Gemini, or Ollama locally) - numbers come from SQL, the note is checked against them before it's saved
- Power BI: executive summary, risk alerts, fund detail

## The report

**Executive summary** - how many funds are flagged, by category and fund house, and risk against return for every fund.

![Executive summary page](docs/images/executive_summary.png)

**Risk alerts** - the funds that need attention, and how the number of Red alerts has moved.

![Risk alerts page](docs/images/risk_alerts.png)

**Fund detail** - one fund over any period: NAV, volatility against its category, falls from peak, and its note.

![Fund detail page](docs/images/fund_detail.png)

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
Power BI (Import mode, read-only DB user)
```

Run it by hand with `src/run_all.py`. `scheduler/run_daily.bat` is there for Windows Task Scheduler.

## Stack

Python 3.12+ (requests, pandas, PyMySQL) · MySQL 8 · Power BI Desktop (DAX, Power Query) · Gemini API (Flash-Lite), Ollama as the local option

## Repo layout

```
config/config.toml        API, DB, universe and AI settings
sql/01_schema.sql         staging, star schema, ETL log tables, date dimension
sql/02_metrics.sql        snapshot procedure, category benchmarks, views for Power BI
sql/03_ai.sql             anomaly + notes tables
sql/04_users_and_rls.sql  DB users (etl / read-only bi), sample RM-to-fund-house mapping
src/mfapi_client.py       API client
src/ingest.py             full + incremental load
src/metrics.py            rolling metrics + snapshot refresh
src/ai_insights.py        anomaly detection, LLM notes with checks
src/run_all.py            runs the three steps in order, asks for the password and API key
powerbi/measures.dax      all DAX measures
powerbi/theme-formatted.json  report theme (theme.json is the first version)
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

After the first load, `python src\run_all.py` does the whole update in one go.

## Some decisions worth explaining

**Screen with `/latest`, not the name.** Fund names don't tell you the category ("Bluechip", "Top 100", "Emerging Equity"). The first pass drops Regular/IDCW/index/debt by name, then one small `/latest` call per scheme gives the real SEBI category from AMFI.

**Incremental with a weekday-gap check.** Daily runs call `/latest` per fund. If a weekday is missing between the stored watermark and the latest NAV, that fund's full history is pulled and only missing dates are inserted. The last 10 days are always re-compared, because AMFI occasionally corrects a NAV after publishing - those corrections are logged in `etl_dq_issue`.

**Medians in SQL, not DAX.** Category benchmarks are calculated in MySQL over all funds. If they were DAX measures, a filter on fund house (or RLS later on) would turn the "category median" into a median of only the visible funds.

**Risk-free NAV as its own table.** The liquid fund used as the risk-free rate is loaded as `Risk Free NAV`, related only to dates. Otherwise picking one fund would filter the liquid fund out and leave a blank Sharpe ratio.

**Payout options labelled as Growth.** Two schemes (119588, 119767) are called "Direct Plan - Growth" in the AMFI feed but are the payout option. Their NAV drops on every payout, which looks like a loss and raised false alerts, so they're excluded by code in `config.toml`.

**One definition of "bottom 25%".** Quartiles first used `NTILE(4)`, while the alert used the 25th percentile. In a category of 15 funds the two disagree on one fund, so a fund could be flagged as bottom 25% and still show Q3. Both now use the same percentile cutoffs.

**Window function performance in MySQL.** The running-peak `MAX() OVER` used for drawdown took 5.5s on test data with the default RANGE frame and 0.16s with `ROWS UNBOUNDED PRECEDING`. The 365-day rolling volatility was too slow as a MySQL RANGE window, so it moved to pandas.

**LLM writes words, not numbers.** The prompt only contains computed facts. After the reply comes back, every percentage and decimal in it has to match one of those facts and advice words ("buy", "sell", "switch"...) are rejected. Anything that fails, or an LLM that isn't running, falls back to a template note, so the pipeline never depends on the model.

## Tests

`tests/run_tests.sh` - 9 groups: full load, normal daily run, re-run (no duplicates), missed days back-fill, DQ flag on a big move, NAV correction, metrics (cross-checked against pandas), anomaly + note checks, LLM down fallback.

## Not done yet / next

- Row-level security, so an RM only sees the fund houses they cover (mapping table is ready, roles aren't set up)
- Incremental refresh on the NAV facts, once the report is published to the Power BI Service
- A pipeline health page (runs, DQ issues) and the daily schedule
- A second NAV source, for days when mfapi.in is late
- AUM and expense ratio (needs factsheet data, not in the NAV feed)
- Benchmark index returns instead of category median
- Move scheduling to a proper orchestrator (Airflow / ADF) and MySQL to a server
- Email the alert list to RMs (Power Automate)
