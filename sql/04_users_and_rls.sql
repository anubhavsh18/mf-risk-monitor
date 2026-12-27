-- one-time setup, run as root in MySQL Workbench
-- two accounts: mf_etl for the Python jobs, mf_bi (read only) for Power BI.
-- change both passwords before running.

CREATE DATABASE IF NOT EXISTS mf_risk CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;

CREATE USER IF NOT EXISTS 'mf_etl'@'localhost' IDENTIFIED BY 'change_me_etl';
GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, DROP, ALTER, INDEX, REFERENCES,
      CREATE VIEW, CREATE ROUTINE, ALTER ROUTINE, EXECUTE, CREATE TEMPORARY TABLES
   ON mf_risk.* TO 'mf_etl'@'localhost';

CREATE USER IF NOT EXISTS 'mf_bi'@'localhost' IDENTIFIED BY 'change_me_bi';
GRANT SELECT, SHOW VIEW ON mf_risk.* TO 'mf_bi'@'localhost';

-- the ETL user creates functions; with binary logging on (MySQL 8 default) this is needed once
SET PERSIST log_bin_trust_function_creators = 1;

-- ---------- sample RLS mapping (run after the first full load) ----------
-- three made-up RMs, each covering a few AMCs. use your own test emails.
-- USE mf_risk;
-- INSERT IGNORE INTO dim_rm_access (rm_email, rm_name, region, amc_key)
-- SELECT 'rm.north@yourtestdomain.com', 'RM North', 'North', amc_key FROM dim_amc WHERE amc_key % 3 = 0
-- UNION ALL
-- SELECT 'rm.west@yourtestdomain.com',  'RM West',  'West',  amc_key FROM dim_amc WHERE amc_key % 3 = 1
-- UNION ALL
-- SELECT 'rm.south@yourtestdomain.com', 'RM South', 'South', amc_key FROM dim_amc WHERE amc_key % 3 = 2;
