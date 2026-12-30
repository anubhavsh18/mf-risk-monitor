# Power BI build notes

The .pbix isn't in the repo (it holds the data).
Measures: `powerbi/measures.dax`. Theme: `powerbi/theme-formatted.json`.

Sections 1-4 are what's built. Sections 5-7 are the plan for publishing it and aren't set up yet.

## 1. Connect

Power BI's MySQL connector needs **MySQL Connector/NET** on the machine (dev.mysql.com/downloads/connector/net). Install it, restart Power BI Desktop.

Get data -> MySQL database -> server `localhost`, database `mf_risk` -> **Import**.
Sign in with the read-only account **mf_bi** (Database tab), not root or mf_etl.

Tables to load:

| Load this | Rename to | Notes |
|---|---|---|
| dim_date | dim_date | Mark as date table on `full_date` |
| dim_fund | dim_fund | merge in AMC + category names (step 2) |
| dim_amc, dim_category | - | only used for the merge, then *Enable load* off |
| fact_nav_daily | fact_nav_daily | |
| fact_nav_rolling | fact_nav_rolling | |
| fact_risk_snapshot | fact_risk_snapshot | |
| fact_anomaly | fact_anomaly | |
| vw_ai_note_latest | AI Notes | |
| vw_risk_free_nav | Risk Free NAV | related to dim_date only |
| vw_etl_last_runs | Pipeline | not related to anything |
| dim_rm_access | dim_rm_access | for RLS, not related to anything, hide it |

## 2. Power Query

**dim_fund** - Merge Queries with dim_amc on `amc_key` (left outer), expand `amc_name`. Same with dim_category on `category_key`, expand `sub_category`, `asset_class`, `risk_tier`. Now the model is a clean star: one fund dimension instead of a snowflake.

**fact tables** - remove `load_run_id` (not needed in the report). Check `nav`, `daily_return` etc. are Decimal Number and dates are Date.

Keep the steps that filter/remove columns near the top so they fold back to MySQL (right-click a step -> View Native Query; if it's clickable, the step runs in MySQL).

## 3. Model

Relationships (all single direction, one-to-many):

- dim_date[date_key] -> fact_nav_daily, fact_nav_rolling, fact_anomaly, Risk Free NAV (on date_key), fact_risk_snapshot (on **as_of_date_key**)
- dim_fund[fund_key] -> fact_nav_daily, fact_nav_rolling, fact_risk_snapshot, fact_anomaly, AI Notes

Don't relate fact_risk_snapshot[category_key] - the category comes through dim_fund, a second path would make the model ambiguous.

Hide all key columns. Sort `dim_date[month_name]` by `month_no`, `dim_fund[sub_category]` by `risk_tier`.

Create the `_Measures` table and paste the measures from `measures.dax`. Format: returns/vol/drawdown as % with 1 decimal, Sharpe with 2 decimals.

## 4. Pages

Apply the theme first: View -> Themes -> Browse for themes -> `theme-formatted.json`.

**Page 1 - Executive summary**
- Cards: Funds Tracked, Red Alerts, Amber Alerts, % Funds on Alert, Snapshot Date, Last Load Status
- Table by category: Funds Tracked, Category Median 1Y Return, Category Median Volatility, Red Alerts, Amber Alerts
- Scatter: X = Fund 1Y Volatility, Y = Fund 1Y Return, one dot per fund, legend = `fact_risk_snapshot[alert_level]`. This one chart answers "who's taking more risk for less return".
- Bar: Red + Amber alerts by fund house
- Slicers: asset class, category

**Page 2 - Risk alerts**
- Cards: Red Alerts, Amber Alerts, Red Alerts Change, % Funds on Alert, High Severity Anomalies
- Bar: Red + Amber alerts by category. Line: Red Alerts by `fact_risk_snapshot[as_of_date]`
- Table: fund, scheme code, Alert Level, Fund 1Y Return, Fund 1Y Volatility, 1Y Return vs Category, Fund Sharpe 1Y. Visual filter: Alert Level is Red or Amber. Font colour on Alert Level = field value Alert Colour
- Fund Note for the fund selected in the table
- Slicers: category, fund house

**Page 3 - Fund detail**
- Slicers: fund (single select) and date range on `dim_date[full_date]`
- Cards: Alert Level, Period Return Annualised, Period Volatility, Period Sharpe, Period Max Drawdown (the last four react to the dates)
- Lines: NAV over time, Rolling 1Y Volatility vs Category Rolling Vol (visible funds), Drawdown
- Table: 1Y return and volatility vs the category median, and the return quartile
- Fund Note

## 5. Incremental refresh (planned)

On **fact_nav_daily** and **fact_nav_rolling**:

1. Home -> Manage parameters -> New: `RangeStart` and `RangeEnd`, type Date/Time, any values (e.g. 01-01-2024 and 01-02-2024).
2. In each table add a filter step:
   ```
   = Table.SelectRows(#"Changed Type", each [nav_date] >= Date.From(RangeStart) and [nav_date] < Date.From(RangeEnd))
   ```
3. Close & apply. Right-click the table in Data view -> Incremental refresh:
   - Archive data starting **15 years** before refresh date
   - Incrementally refresh data starting **10 days** before refresh date (matches the 10-day NAV correction window in the loader)
4. Policy only takes effect once published to the Power BI Service. Desktop just loads the RangeStart-RangeEnd slice.

Check the filter step folds (View Native Query). If it doesn't, incremental refresh still works but each partition reads the whole table first, so it's slower.

## 6. Row-level security (planned)

Modeling -> Manage roles:

- **RM** - table `dim_fund`, DAX filter:
  ```
  [amc_key] IN
      CALCULATETABLE (
          VALUES ( dim_rm_access[amc_key] ),
          dim_rm_access[rm_email] = USERPRINCIPALNAME ()
      )
  ```
- **Research** - no filter (sees everything)

The filter on dim_fund flows to every fact table through the relationships. dim_rm_access is deliberately not related to anything, so there's no bi-directional filter to worry about.

Test: Modeling -> View as -> tick RM + Other user -> type one of the sample emails from `sql/04_users_and_rls.sql`. You should only see that RM's fund houses. Sharpe still works because the risk-free NAV isn't behind the AMC filter, and the category medians still match the Research view because they come from MySQL.

## 7. Publishing (planned)

Publishing needs a Power BI Pro or Premium Per User licence (a work/school account; Microsoft has offered free trials). Because MySQL is on the laptop, scheduled refresh in the Service needs the **on-premises data gateway (personal mode)** on the same machine, with Connector/NET installed. Schedule refresh for 8:00 AM, after the 7:00 AM load. Then assign users to the RM role in the dataset's Security settings.

Without a licence, everything up to step 6 still works in Desktop, which is enough for a demo and screenshots.
