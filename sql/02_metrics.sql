-- risk / return metrics - MySQL 8
--   fact_nav_rolling    fund x day: rolling 1Y return, rolling 1Y vol, drawdown from peak
--   fact_risk_snapshot  fund x as-of date: returns, risk, Sharpe/Sortino, category benchmarks, flags
-- fact_nav_rolling is filled by metrics.py (pandas) - MySQL's RANGE-frame window functions took
-- over a minute for 50k rows in testing, pandas does a million rows in seconds.
-- snapshot: CALL sp_refresh_snapshot(NULL);   (metrics.py calls it after the rolling step)
--
-- conventions (same as fund factsheets):
--   returns <= 1Y are absolute, 3Y/5Y are CAGR
--   volatility = stdev of daily returns * sqrt(252)
--   risk-free = return of a liquid fund over the same period
--   category benchmark = median of the funds in that SEBI category on that date
--   (MySQL has no PERCENTILE_CONT, so medians/quartiles are worked out with ROW_NUMBER below)

CREATE TABLE IF NOT EXISTS fact_nav_rolling (
    fund_key           INT NOT NULL,
    date_key           INT NOT NULL,
    nav_date           DATE NOT NULL,
    rolling_1y_return  DECIMAL(14,8),
    rolling_1y_vol     DECIMAL(14,8),
    drawdown           DECIMAL(14,8),              -- vs highest NAV so far, 0 = new high
    PRIMARY KEY (fund_key, date_key),
    INDEX ix_roll_date (nav_date)
);

CREATE TABLE IF NOT EXISTS fact_risk_snapshot (
    as_of_date_key   INT NOT NULL,
    as_of_date       DATE NOT NULL,
    fund_key         INT NOT NULL,
    category_key     INT NOT NULL,
    nav              DECIMAL(18,5),
    ret_1m DECIMAL(14,8), ret_3m DECIMAL(14,8), ret_6m DECIMAL(14,8), ret_1y DECIMAL(14,8),
    cagr_3y DECIMAL(14,8), cagr_5y DECIMAL(14,8),
    vol_1y DECIMAL(14,8), vol_3y DECIMAL(14,8), downside_dev_1y DECIMAL(14,8),
    max_drawdown_1y DECIMAL(14,8), max_drawdown_3y DECIMAL(14,8), worst_day_1y DECIMAL(14,8),
    sharpe_1y DECIMAL(12,4), sharpe_3y DECIMAL(12,4), sortino_1y DECIMAL(12,4),
    rf_1y DECIMAL(14,8), rf_3y DECIMAL(14,8),
    cat_fund_count       INT,
    cat_median_ret_1y    DECIMAL(14,8), cat_p25_ret_1y DECIMAL(14,8),
    cat_median_cagr_3y   DECIMAL(14,8),
    cat_median_vol_1y    DECIMAL(14,8), cat_p75_vol_1y DECIMAL(14,8),
    cat_median_mdd_1y    DECIMAL(14,8),
    cat_median_sharpe_1y DECIMAL(12,4),
    ret_1y_quartile      TINYINT,                  -- 1 = top 25% of category
    ret_1y_pct_rank      DECIMAL(6,4),             -- 1 = best in category
    flag_risk_drift      BOOLEAN,                  -- vol above cat 75th pct AND deeper 1Y drawdown than cat median
    flag_laggard         BOOLEAN,                  -- 1Y return bottom quartile AND 3Y CAGR below cat median
    flag_unrewarded_risk BOOLEAN,                  -- above-median vol but below-median Sharpe
    alert_level          VARCHAR(10),              -- Red / Amber / Green
    alert_reason         VARCHAR(400),
    PRIMARY KEY (as_of_date_key, fund_key),
    INDEX ix_snap_date (as_of_date)
);

-- NAV on a date, or the last one before it (no NAV on holidays)
DROP FUNCTION IF EXISTS fn_nav_on;
DELIMITER $$
CREATE FUNCTION fn_nav_on(p_fund INT, p_date DATE) RETURNS DECIMAL(18,5)
READS SQL DATA
BEGIN
    RETURN (SELECT nav FROM fact_nav_daily
             WHERE fund_key = p_fund AND date_key <= YEAR(p_date) * 10000 + MONTH(p_date) * 100 + DAY(p_date)
             ORDER BY date_key DESC LIMIT 1);
END$$
DELIMITER ;

-- ---------- point-in-time snapshot ----------
DROP PROCEDURE IF EXISTS sp_refresh_snapshot;
DELIMITER $$
CREATE PROCEDURE sp_refresh_snapshot(IN p_as_of DATE)
BEGIN
    DECLARE v_as_of DATE;
    DECLARE v_rf INT;
    DECLARE v_rf1y DOUBLE;
    DECLARE v_rf3y DOUBLE;
    DECLARE v_rf_daily DOUBLE;

    -- as-of = latest equity/hybrid NAV date (liquid funds publish on weekends too, so skip them)
    SELECT COALESCE(p_as_of, MAX(f.nav_date)) INTO v_as_of
      FROM fact_nav_daily f JOIN dim_fund d USING (fund_key) WHERE NOT d.is_risk_free_proxy;
    SELECT fund_key INTO v_rf FROM dim_fund WHERE is_risk_free_proxy LIMIT 1;
    SET v_rf1y = fn_nav_on(v_rf, v_as_of) / NULLIF(fn_nav_on(v_rf, v_as_of - INTERVAL 365 DAY), 0) - 1;
    SET v_rf3y = POW(fn_nav_on(v_rf, v_as_of) / NULLIF(fn_nav_on(v_rf, v_as_of - INTERVAL 1095 DAY), 0), 1 / 3) - 1;
    SET v_rf_daily = POW(1 + COALESCE(v_rf1y, 0), 1 / 252) - 1;

    DELETE FROM fact_risk_snapshot WHERE as_of_date = v_as_of;

    INSERT INTO fact_risk_snapshot (
        as_of_date_key, as_of_date, fund_key, category_key, nav,
        ret_1m, ret_3m, ret_6m, ret_1y, cagr_3y, cagr_5y,
        vol_1y, vol_3y, downside_dev_1y, max_drawdown_1y, max_drawdown_3y, worst_day_1y,
        sharpe_1y, sharpe_3y, sortino_1y, rf_1y, rf_3y)
    WITH funds AS (
        -- skip funds with no NAV in the week before as-of (closed / merged)
        -- no function calls in here: this CTE gets joined to every daily row below
        SELECT d.fund_key, d.category_key, d.first_nav_date
          FROM dim_fund d
         WHERE NOT d.is_risk_free_proxy AND d.first_nav_date <= v_as_of
           AND EXISTS (SELECT 1 FROM fact_nav_daily f WHERE f.fund_key = d.fund_key
                          AND f.nav_date BETWEEN v_as_of - INTERVAL 7 DAY AND v_as_of)
    ),
    nav_now AS (
        SELECT fu.*, fn_nav_on(fu.fund_key, v_as_of) AS nav FROM funds fu
    ),
    pts AS (
        SELECT fu.*,
               fu.nav / NULLIF(fn_nav_on(fund_key, v_as_of - INTERVAL 30 DAY), 0) - 1  AS ret_1m,
               fu.nav / NULLIF(fn_nav_on(fund_key, v_as_of - INTERVAL 91 DAY), 0) - 1  AS ret_3m,
               fu.nav / NULLIF(fn_nav_on(fund_key, v_as_of - INTERVAL 182 DAY), 0) - 1 AS ret_6m,
               CASE WHEN first_nav_date <= v_as_of - INTERVAL 365 DAY
                    THEN fu.nav / fn_nav_on(fund_key, v_as_of - INTERVAL 365 DAY) - 1 END AS ret_1y,
               CASE WHEN first_nav_date <= v_as_of - INTERVAL 1095 DAY
                    THEN POW(fu.nav / fn_nav_on(fund_key, v_as_of - INTERVAL 1095 DAY), 1 / 3) - 1 END AS cagr_3y,
               CASE WHEN first_nav_date <= v_as_of - INTERVAL 1826 DAY
                    THEN POW(fu.nav / fn_nav_on(fund_key, v_as_of - INTERVAL 1826 DAY), 1 / 5) - 1 END AS cagr_5y
          FROM nav_now fu
    ),
    win AS (
        SELECT f.fund_key, f.nav_date, f.daily_return,
               (f.nav_date > v_as_of - INTERVAL 365 DAY) AS in_1y,
               -- running peak restarts at the start of the 1Y window, so the 1Y drawdown only looks inside it.
               -- ROWS frame on purpose: with the default RANGE frame MySQL re-scans the whole frame for
               -- every row (MAX can't be undone). On test data that was 5.5s vs 0.16s.
               f.nav / MAX(f.nav) OVER (PARTITION BY f.fund_key, (f.nav_date > v_as_of - INTERVAL 365 DAY) ORDER BY f.nav_date ROWS UNBOUNDED PRECEDING) - 1 AS dd_part,
               f.nav / MAX(f.nav) OVER (PARTITION BY f.fund_key ORDER BY f.nav_date ROWS UNBOUNDED PRECEDING) - 1 AS dd_3y
          FROM fact_nav_daily f JOIN funds USING (fund_key)
         WHERE f.nav_date > v_as_of - INTERVAL 1095 DAY AND f.nav_date <= v_as_of
    ),
    risk AS (
        SELECT fund_key,
               STDDEV_SAMP(CASE WHEN in_1y THEN daily_return END) * SQRT(252) AS vol_1y,
               STDDEV_SAMP(daily_return) * SQRT(252) AS vol_3y,
               SQRT(AVG(CASE WHEN in_1y THEN POW(LEAST(daily_return - v_rf_daily, 0), 2) END)) * SQRT(252) AS dd_dev_1y,
               MIN(CASE WHEN in_1y THEN dd_part END) AS mdd_1y,
               MIN(dd_3y) AS mdd_3y,
               MIN(CASE WHEN in_1y THEN daily_return END) AS worst_1y
          FROM win GROUP BY fund_key
    )
    SELECT YEAR(v_as_of) * 10000 + MONTH(v_as_of) * 100 + DAY(v_as_of), v_as_of, p.fund_key, p.category_key, p.nav,
           p.ret_1m, p.ret_3m, p.ret_6m, p.ret_1y, p.cagr_3y, p.cagr_5y,
           r.vol_1y,
           CASE WHEN p.cagr_3y IS NOT NULL THEN r.vol_3y END,
           r.dd_dev_1y,
           CASE WHEN p.ret_1y IS NOT NULL THEN r.mdd_1y END,
           CASE WHEN p.cagr_3y IS NOT NULL THEN r.mdd_3y END,
           r.worst_1y,
           (p.ret_1y - v_rf1y) / NULLIF(r.vol_1y, 0),
           CASE WHEN p.cagr_3y IS NOT NULL THEN (p.cagr_3y - v_rf3y) / NULLIF(r.vol_3y, 0) END,
           (p.ret_1y - v_rf1y) / NULLIF(r.dd_dev_1y, 0),
           v_rf1y, v_rf3y
      FROM pts p JOIN risk r USING (fund_key);

    -- ---- category medians / quartiles ----
    -- unpivot metrics to long format, rank within category, then interpolate
    -- (same maths as PERCENTILE_CONT: position = 1 + p * (n - 1))
    DROP TEMPORARY TABLE IF EXISTS tmp_long;
    CREATE TEMPORARY TABLE tmp_long AS
    SELECT category_key, metric, val,
           ROW_NUMBER() OVER (PARTITION BY category_key, metric ORDER BY val) AS rn,
           COUNT(*)     OVER (PARTITION BY category_key, metric) AS n
      FROM (SELECT category_key, 'ret_1y' AS metric, ret_1y AS val FROM fact_risk_snapshot WHERE as_of_date = v_as_of AND ret_1y IS NOT NULL
            UNION ALL SELECT category_key, 'cagr_3y', cagr_3y FROM fact_risk_snapshot WHERE as_of_date = v_as_of AND ret_1y IS NOT NULL AND cagr_3y IS NOT NULL
            UNION ALL SELECT category_key, 'vol_1y', vol_1y FROM fact_risk_snapshot WHERE as_of_date = v_as_of AND ret_1y IS NOT NULL
            UNION ALL SELECT category_key, 'mdd_1y', max_drawdown_1y FROM fact_risk_snapshot WHERE as_of_date = v_as_of AND ret_1y IS NOT NULL
            UNION ALL SELECT category_key, 'sharpe_1y', sharpe_1y FROM fact_risk_snapshot WHERE as_of_date = v_as_of AND ret_1y IS NOT NULL) u;

    DROP TEMPORARY TABLE IF EXISTS tmp_bench;
    CREATE TEMPORARY TABLE tmp_bench AS
    SELECT category_key,
           MAX(CASE WHEN metric = 'ret_1y' THEN n END)                    AS n,
           MAX(CASE WHEN metric = 'ret_1y'    AND p = 0.50 THEN v END)    AS med_ret,
           MAX(CASE WHEN metric = 'ret_1y'    AND p = 0.25 THEN v END)    AS p25_ret,
           MAX(CASE WHEN metric = 'ret_1y'    AND p = 0.75 THEN v END)    AS p75_ret,
           MAX(CASE WHEN metric = 'cagr_3y'   AND p = 0.50 THEN v END)    AS med_cagr3,
           MAX(CASE WHEN metric = 'vol_1y'    AND p = 0.50 THEN v END)    AS med_vol,
           MAX(CASE WHEN metric = 'vol_1y'    AND p = 0.75 THEN v END)    AS p75_vol,
           MAX(CASE WHEN metric = 'mdd_1y'    AND p = 0.50 THEN v END)    AS med_mdd,
           MAX(CASE WHEN metric = 'sharpe_1y' AND p = 0.50 THEN v END)    AS med_sharpe
      FROM (SELECT l.category_key, q.metric, q.p, MAX(l.n) AS n,
                   MIN(l.val) + (1 + q.p * (MAX(l.n) - 1) - FLOOR(1 + q.p * (MAX(l.n) - 1))) * (MAX(l.val) - MIN(l.val)) AS v
              FROM tmp_long l
              JOIN (SELECT 'ret_1y' AS metric, 0.50 AS p UNION ALL SELECT 'ret_1y', 0.25 UNION ALL SELECT 'ret_1y', 0.75
                    UNION ALL SELECT 'cagr_3y', 0.50 UNION ALL SELECT 'vol_1y', 0.50 UNION ALL SELECT 'vol_1y', 0.75
                    UNION ALL SELECT 'mdd_1y', 0.50 UNION ALL SELECT 'sharpe_1y', 0.50) q
                ON q.metric = l.metric
               AND l.rn IN (FLOOR(1 + q.p * (l.n - 1)), CEIL(1 + q.p * (l.n - 1)))
             GROUP BY l.category_key, q.metric, q.p) pct
     GROUP BY category_key;

    DROP TEMPORARY TABLE IF EXISTS tmp_rank;
    CREATE TEMPORARY TABLE tmp_rank AS
    SELECT fund_key,
           PERCENT_RANK() OVER (PARTITION BY category_key ORDER BY ret_1y) AS pr
      FROM fact_risk_snapshot WHERE as_of_date = v_as_of AND ret_1y IS NOT NULL;

    UPDATE fact_risk_snapshot s
      JOIN tmp_bench b ON b.category_key = s.category_key
      JOIN tmp_rank  r ON r.fund_key = s.fund_key
       SET s.cat_fund_count = b.n,
           s.cat_median_ret_1y = b.med_ret, s.cat_p25_ret_1y = b.p25_ret, s.cat_median_cagr_3y = b.med_cagr3,
           s.cat_median_vol_1y = b.med_vol, s.cat_p75_vol_1y = b.p75_vol, s.cat_median_mdd_1y = b.med_mdd,
           s.cat_median_sharpe_1y = b.med_sharpe,
           -- same cutoffs as flag_laggard, so "bottom 25%" and Q4 always agree.
           -- NTILE(4) didn't: with 15 funds it puts only 3 in the last group, but 4 are below the 25% cutoff
           s.ret_1y_quartile = CASE WHEN s.ret_1y > b.p75_ret  THEN 1
                                    WHEN s.ret_1y >= b.med_ret THEN 2
                                    WHEN s.ret_1y >= b.p25_ret THEN 3
                                    WHEN s.ret_1y IS NOT NULL  THEN 4 END,
           s.ret_1y_pct_rank = r.pr,
           s.flag_risk_drift = (s.vol_1y > b.p75_vol AND s.max_drawdown_1y < b.med_mdd),
           s.flag_laggard = (s.ret_1y < b.p25_ret AND COALESCE(s.cagr_3y < b.med_cagr3, TRUE)),
           s.flag_unrewarded_risk = (s.vol_1y > b.med_vol AND s.sharpe_1y < b.med_sharpe)
     WHERE s.as_of_date = v_as_of
       AND b.n >= 4;   -- need at least 4 peers for a fair benchmark

    UPDATE fact_risk_snapshot SET
           alert_level = CASE
               WHEN flag_risk_drift AND (flag_laggard OR flag_unrewarded_risk) THEN 'Red'
               WHEN flag_risk_drift OR flag_laggard OR flag_unrewarded_risk THEN 'Amber'
               WHEN ret_1y_quartile IS NOT NULL THEN 'Green' END,
           alert_reason = NULLIF(CONCAT_WS('; ',
               CASE WHEN flag_risk_drift THEN 'Riskier than category: volatility in top 25% and deeper 1Y fall than median' END,
               CASE WHEN flag_laggard THEN CONCAT('Lagging category: 1Y return in bottom 25%',
                    IF(cagr_3y IS NOT NULL, ' and 3Y CAGR below median', '')) END,
               CASE WHEN flag_unrewarded_risk THEN 'Risk not rewarded: above-median volatility, below-median Sharpe' END), '')
     WHERE as_of_date = v_as_of;

    DROP TEMPORARY TABLE IF EXISTS tmp_long;
    DROP TEMPORARY TABLE IF EXISTS tmp_bench;
    DROP TEMPORARY TABLE IF EXISTS tmp_rank;
END$$
DELIMITER ;

-- ---------- views for Power BI ----------
CREATE OR REPLACE VIEW vw_risk_latest AS
SELECT s.*, d.fund_short_name, d.scheme_code, a.amc_name, c.sub_category, c.asset_class, c.risk_tier
  FROM fact_risk_snapshot s
  JOIN dim_fund d     ON d.fund_key = s.fund_key
  JOIN dim_amc a      ON a.amc_key = d.amc_key
  JOIN dim_category c ON c.category_key = s.category_key
 WHERE s.as_of_date = (SELECT MAX(as_of_date) FROM fact_risk_snapshot);

CREATE OR REPLACE VIEW vw_category_scorecard AS
SELECT sub_category, risk_tier, COUNT(*) AS funds,
       ROUND(AVG(cat_median_ret_1y) * 100, 2)  AS median_1y_return_pct,
       ROUND(AVG(cat_median_vol_1y) * 100, 2)  AS median_volatility_pct,
       ROUND(AVG(cat_median_sharpe_1y), 2)     AS median_sharpe,
       SUM(alert_level = 'Red')   AS red_alerts,
       SUM(alert_level = 'Amber') AS amber_alerts
  FROM vw_risk_latest GROUP BY sub_category, risk_tier;

-- risk-free NAVs as a separate table in the model, joined to dim_date only.
-- otherwise RLS on AMC would hide the liquid fund for some RMs and blank out their Sharpe
CREATE OR REPLACE VIEW vw_risk_free_nav AS
SELECT f.date_key, f.nav_date, f.nav
  FROM fact_nav_daily f JOIN dim_fund d ON d.fund_key = f.fund_key
 WHERE d.is_risk_free_proxy;

CREATE OR REPLACE VIEW vw_etl_last_runs AS
SELECT r.run_id, r.run_type, r.started_at, r.finished_at, r.status, r.api_calls, r.schemes_ok,
       r.schemes_failed, r.rows_inserted,
       (SELECT COUNT(*) FROM etl_dq_issue i WHERE i.run_id = r.run_id) AS dq_issues
  FROM etl_load_run r
 ORDER BY r.run_id DESC LIMIT 30;
