-- AI layer tables - MySQL 8

-- unusual daily moves found by src/ai_insights.py
CREATE TABLE IF NOT EXISTS fact_anomaly (
    fund_key           INT NOT NULL,
    date_key           INT NOT NULL,
    nav_date           DATE NOT NULL,
    daily_return       DECIMAL(14,8),
    cat_median_return  DECIMAL(14,8),     -- median move of the fund's category that day
    excess_return      DECIMAL(14,8),     -- fund move minus category move
    z_excess           DECIMAL(10,2),     -- robust z-score of excess vs the fund's own last 120 days
    severity           VARCHAR(10),       -- High / Medium
    explanation        VARCHAR(300),
    run_ts             DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (fund_key, date_key),
    INDEX ix_anom_date (nav_date)
);

-- plain-English note per flagged fund, written by an LLM from the numbers only
CREATE TABLE IF NOT EXISTS fund_ai_note (
    note_id         BIGINT AUTO_INCREMENT PRIMARY KEY,
    fund_key        INT NOT NULL,
    as_of_date      DATE NOT NULL,
    note_text       VARCHAR(2000) NOT NULL,
    source          VARCHAR(50) NOT NULL,      -- e.g. ollama:llama3.2, gemini:<model>, template
    prompt_version  VARCHAR(10) NOT NULL,
    facts_json      JSON,                      -- exactly what the model was given
    llm_note_rejected BOOLEAN NOT NULL,        -- LLM wrote one but it failed the checks -> template stored
    created_at      DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uq_note (fund_key, as_of_date)
);

CREATE OR REPLACE VIEW vw_ai_note_latest AS
SELECT n.fund_key, n.as_of_date, n.note_text, n.source
  FROM fund_ai_note n
 WHERE n.as_of_date = (SELECT MAX(as_of_date) FROM fund_ai_note);
