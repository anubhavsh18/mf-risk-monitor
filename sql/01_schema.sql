-- mf_risk warehouse - MySQL 8
-- stg_*        landing tables, wiped every run
-- dim_*/fact_* star schema for Power BI
-- etl_*        run log, DQ log, screening results
-- Re-runnable. Run it inside the mf_risk database (Workbench: USE mf_risk; first).
-- ingest.py runs it automatically at the start of every load.

-- ---------- etl ----------
CREATE TABLE IF NOT EXISTS etl_load_run (
    run_id          BIGINT AUTO_INCREMENT PRIMARY KEY,
    run_type        VARCHAR(20) NOT NULL,       -- full / incremental
    started_at      DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at     DATETIME NULL,
    status          VARCHAR(20) NOT NULL DEFAULT 'running',   -- running / success / partial / failed
    api_calls       INT,
    schemes_ok      INT,
    schemes_failed  INT,
    rows_inserted   BIGINT,
    message         VARCHAR(1000),
    CHECK (run_type IN ('full', 'incremental')),
    CHECK (status IN ('running', 'success', 'partial', 'failed'))
);

CREATE TABLE IF NOT EXISTS etl_dq_issue (
    issue_id     BIGINT AUTO_INCREMENT PRIMARY KEY,
    run_id       BIGINT,
    scheme_code  INT,
    check_name   VARCHAR(50) NOT NULL,
    detail       VARCHAR(500),
    logged_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    INDEX ix_dq_run (run_id),
    CONSTRAINT fk_dq_run FOREIGN KEY (run_id) REFERENCES etl_load_run (run_id)
);

-- every scheme code we've checked once, so rejected ones aren't fetched again daily
CREATE TABLE IF NOT EXISTS etl_scheme_screen (
    scheme_code   INT PRIMARY KEY,
    scheme_name   VARCHAR(255),
    decision      VARCHAR(20) NOT NULL,       -- in_universe / rejected
    reason        VARCHAR(255),
    screened_at   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
);

-- ---------- staging ----------
CREATE TABLE IF NOT EXISTS stg_scheme_meta (
    scheme_code      INT PRIMARY KEY,
    scheme_name      VARCHAR(255),
    fund_house       VARCHAR(150),
    scheme_type      VARCHAR(100),
    scheme_category  VARCHAR(150),
    isin_growth      VARCHAR(20),
    isin_div_reinv   VARCHAR(20)
);

CREATE TABLE IF NOT EXISTS stg_nav (
    scheme_code  INT NOT NULL,
    nav_date     DATE NOT NULL,
    nav          DECIMAL(18,5) NOT NULL,
    PRIMARY KEY (scheme_code, nav_date)
);

-- ---------- dimensions ----------
CREATE TABLE IF NOT EXISTS dim_amc (
    amc_key   INT AUTO_INCREMENT PRIMARY KEY,
    amc_name  VARCHAR(150) NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS dim_category (
    category_key   INT AUTO_INCREMENT PRIMARY KEY,
    category_name  VARCHAR(150) NOT NULL UNIQUE,   -- as AMFI sends it: 'Equity Scheme - Mid Cap Fund'
    asset_class    VARCHAR(20) NOT NULL,           -- Equity / Hybrid / Debt
    sub_category   VARCHAR(100) NOT NULL,          -- 'Mid Cap Fund'
    risk_tier      TINYINT                         -- my own ordering for sorting/colours, 0 = liquid, 5 = small cap
);

CREATE TABLE IF NOT EXISTS dim_fund (
    fund_key           INT AUTO_INCREMENT PRIMARY KEY,
    scheme_code        INT NOT NULL UNIQUE,        -- AMFI code = business key
    scheme_name        VARCHAR(255) NOT NULL,
    fund_short_name    VARCHAR(255),               -- without "Direct Plan - Growth", fits on visuals
    amc_key            INT NOT NULL,
    category_key       INT NOT NULL,
    plan_type          VARCHAR(20),
    option_type        VARCHAR(20),
    isin_growth        VARCHAR(20),
    is_risk_free_proxy BOOLEAN NOT NULL DEFAULT FALSE,
    is_active          BOOLEAN NOT NULL DEFAULT TRUE,
    first_nav_date     DATE,
    last_nav_date      DATE,                       -- watermark for incremental loads
    updated_at         DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT fk_fund_amc FOREIGN KEY (amc_key) REFERENCES dim_amc (amc_key),
    CONSTRAINT fk_fund_cat FOREIGN KEY (category_key) REFERENCES dim_category (category_key)
);

-- dim_fund is SCD type 1, but renames / category moves get logged here first
-- (SEBI's 2018 recategorisation moved a lot of funds around)
CREATE TABLE IF NOT EXISTS dim_fund_change_log (
    change_id    BIGINT AUTO_INCREMENT PRIMARY KEY,
    scheme_code  INT NOT NULL,
    column_name  VARCHAR(50) NOT NULL,
    old_value    VARCHAR(255),
    new_value    VARCHAR(255),
    run_id       BIGINT,
    changed_at   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS dim_date (
    date_key        INT PRIMARY KEY,               -- yyyymmdd
    full_date       DATE NOT NULL UNIQUE,
    `year`          SMALLINT NOT NULL,
    month_no        TINYINT NOT NULL,
    month_name      CHAR(3) NOT NULL,
    `year_month`    CHAR(7) NOT NULL,              -- 2026-12
    quarter_no      TINYINT NOT NULL,
    day_of_week     TINYINT NOT NULL,              -- 1 = Mon
    day_name        CHAR(3) NOT NULL,
    is_weekend      BOOLEAN NOT NULL,
    fiscal_year     CHAR(9) NOT NULL,              -- Apr-Mar, 'FY2026-27'
    fiscal_quarter  VARCHAR(13) NOT NULL,          -- 'Q3 FY2026-27'
    fiscal_month_no TINYINT NOT NULL               -- Apr = 1
);

-- ---------- facts ----------
CREATE TABLE IF NOT EXISTS fact_nav_daily (
    fund_key      INT NOT NULL,
    date_key      INT NOT NULL,
    nav_date      DATE NOT NULL,                   -- real date column, needed for PBI incremental refresh
    nav           DECIMAL(18,5) NOT NULL,
    daily_return  DECIMAL(14,10),                  -- nav / prev nav - 1 (NULL on first day)
    load_run_id   BIGINT,
    PRIMARY KEY (fund_key, date_key),
    INDEX ix_fact_nav_date (nav_date),
    INDEX ix_fact_run (load_run_id),
    CONSTRAINT fk_nav_fund FOREIGN KEY (fund_key) REFERENCES dim_fund (fund_key),
    CONSTRAINT fk_nav_date FOREIGN KEY (date_key) REFERENCES dim_date (date_key)
);

-- ---------- dim_date fill, 1990-2035 ----------
SET SESSION cte_max_recursion_depth = 20000;

INSERT IGNORE INTO dim_date
WITH RECURSIVE d (dt) AS (
    SELECT DATE '1990-01-01'
    UNION ALL
    SELECT dt + INTERVAL 1 DAY FROM d WHERE dt < DATE '2035-12-31'
),
f AS (SELECT dt, IF(MONTH(dt) >= 4, YEAR(dt), YEAR(dt) - 1) AS fy FROM d)
SELECT DATE_FORMAT(dt, '%Y%m%d') + 0,
       dt,
       YEAR(dt),
       MONTH(dt),
       DATE_FORMAT(dt, '%b'),
       DATE_FORMAT(dt, '%Y-%m'),
       QUARTER(dt),
       WEEKDAY(dt) + 1,
       DATE_FORMAT(dt, '%a'),
       WEEKDAY(dt) >= 5,
       CONCAT('FY', fy, '-', LPAD(MOD(fy + 1, 100), 2, '0')),
       CONCAT('Q', FLOOR(MOD(MONTH(dt) + 8, 12) / 3) + 1, ' FY', fy, '-', LPAD(MOD(fy + 1, 100), 2, '0')),
       MOD(MONTH(dt) + 8, 12) + 1
FROM f;

-- ---------- RLS mapping ----------
-- which RM (Power BI login email) can see which AMCs. sample data only, see sql/04_sample_rls.sql
CREATE TABLE IF NOT EXISTS dim_rm_access (
    rm_email   VARCHAR(150) NOT NULL,
    rm_name    VARCHAR(100) NOT NULL,
    region     VARCHAR(50) NOT NULL,
    amc_key    INT NOT NULL,
    PRIMARY KEY (rm_email, amc_key),
    CONSTRAINT fk_rm_amc FOREIGN KEY (amc_key) REFERENCES dim_amc (amc_key)
);
