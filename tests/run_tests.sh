#!/usr/bin/env bash
# End-to-end test: offline mock API + a throwaway MySQL database (mf_risk_test).
# Needs MF_DB_USER / MF_DB_PASSWORD for an account that can create databases.
#   MF_DB_USER=root MF_DB_PASSWORD=xxx bash tests/run_tests.sh
set -euo pipefail
cd "$(dirname "$0")/.."
export MFAPI_BASE_URL=http://127.0.0.1:8765 NO_PROXY=127.0.0.1,localhost
export MF_DB_NAME=mf_risk_test MF_DB_HOST=${MF_DB_HOST:-127.0.0.1}
export MYSQL_PWD="$MF_DB_PASSWORD"
trap 'kill $(jobs -p) 2>/dev/null || true' EXIT   # never leave a mock server running
sql() { mysql -h "$MF_DB_HOST" -u "$MF_DB_USER" "$@"; }
q()   { sql -N -B "$MF_DB_NAME" -e "$1"; }
serve() { MOCK_END=$1 python3 tests/mock_api.py 8765 & MOCK_PID=$!; sleep 1; }
stop()  { kill $MOCK_PID; wait $MOCK_PID 2>/dev/null || true; }
fail()  { echo "FAIL: $1"; exit 1; }

sql -e "DROP DATABASE IF EXISTS $MF_DB_NAME; CREATE DATABASE $MF_DB_NAME"

echo "1. full load, data up to Fri 18 Dec"
serve 2026-12-18; python3 src/ingest.py --full >/dev/null 2>&1; stop
N=$(q "select count(*) from dim_fund")
[ "$N" = 20 ] || fail "expected 20 funds (19 equity/hybrid + liquid), got $N"
[ "$(q "select decision from etl_scheme_screen where scheme_code=900013")" = rejected ] || fail "debt fund should be rejected on category"
[ "$(q "select decision from etl_scheme_screen where scheme_code=900012")" = rejected ] || fail "stale fund should be rejected"
[ "$(q "select count(*) from etl_scheme_screen where scheme_code in (900014,900015)")" = 0 ] || fail "Regular / IDCW should be dropped on name"
[ "$(q "select max(nav_date) from fact_nav_daily")" = 2026-12-18 ] || fail "watermark"
[ "$(q "select count(*) from fact_nav_daily f join dim_fund d using(fund_key) where scheme_code=900005 and nav<=0")" = 0 ] || fail "bad NAV rows got in"
FULL_ROWS=$(q "select count(*) from fact_nav_daily")

echo "2. daily run Mon 21 Dec - weekend in between, only /latest needed"
serve 2026-12-21; python3 src/ingest.py >/dev/null 2>&1; stop
[ "$(q "select rows_inserted from etl_load_run order by run_id desc limit 1")" = "$N" ] || fail "expected one new row per fund"
[ "$(q "select api_calls from etl_load_run order by run_id desc limit 1")" = "$N" ] || fail "expected one small call per fund"

echo "3. same day again - nothing new, no duplicates"
serve 2026-12-21; python3 src/ingest.py >/dev/null 2>&1; stop
[ "$(q "select rows_inserted from etl_load_run order by run_id desc limit 1")" = 0 ] || fail "rerun wrote rows"

echo "4. Thu 24 Dec after two missed days - gap back-filled"
serve 2026-12-24; python3 src/ingest.py >/dev/null 2>&1; stop
[ "$(q "select rows_inserted from etl_load_run order by run_id desc limit 1")" = $((3 * N)) ] || fail "expected 3 days x every fund"
[ "$(q "select count(*) from fact_nav_daily")" = $((FULL_ROWS + 4 * N)) ] || fail "row count after gap"
[ "$(q "select count(*) from fact_nav_daily where daily_return is null")" = "$N" ] || fail "only first day per fund should have no return"

echo "5. big one-day fall goes to the DQ log"
[ "$(q "select count(*) from etl_dq_issue where check_name='large_daily_move'")" -ge 1 ] || fail "shock not flagged"

echo "6. NAV corrected after publishing - updated and logged"
q "update fact_nav_daily set nav = nav + 1 where nav_date = '2026-12-23' and fund_key = (select k from (select min(fund_key) k from dim_fund) t)"
q "update dim_fund set last_nav_date = '2026-12-21' where fund_key = (select k from (select min(fund_key) k from dim_fund) t)"
serve 2026-12-24; python3 src/ingest.py >/dev/null 2>&1; stop
[ "$(q "select count(*) from etl_dq_issue where check_name='nav_revised'")" = 1 ] || fail "revision not logged"

echo "7. metrics: snapshot, benchmarks, alerts"
python3 src/metrics.py --backfill 3 >/dev/null 2>&1
[ "$(q "select count(distinct as_of_date) from fact_risk_snapshot")" = 4 ] || fail "expected 3 month-ends + latest"
[ "$(q "select count(*) from vw_risk_latest")" = 19 ] || fail "every equity/hybrid fund needs a snapshot row"
[ "$(q "select count(*) from vw_risk_latest where vol_1y is null or ret_1y is null")" = 0 ] || fail "missing 1Y metrics"
[ "$(q "select count(*) from vw_risk_latest where sub_category='Large Cap Fund' and alert_level is not null")" = 11 ] || fail "all large caps should be rated"
[ "$(q "select coalesce(alert_level,'none') from vw_risk_latest where scheme_code=900007")" = none ] || fail "small cap has <4 peers, should not be rated"
python3 tests/check_metrics.py || fail "SQL metrics don't match pandas"
ROLL=$(q "select count(*) from fact_nav_rolling")
python3 src/metrics.py >/dev/null 2>&1   # incremental rolling refresh shouldn't change anything
[ "$(q "select count(*) from fact_nav_rolling")" = "$ROLL" ] || fail "incremental rolling refresh changed row count"
python3 tests/check_metrics.py >/dev/null || fail "metrics wrong after incremental rolling refresh"

echo "8. AI layer: anomaly found, notes written and checked"
python3 tests/mock_llm.py 11435 & LLM_PID=$!; sleep 1
MF_AI_PROVIDER=ollama MF_OLLAMA_URL=http://127.0.0.1:11435 python3 src/ai_insights.py >/dev/null 2>&1
kill $LLM_PID; wait $LLM_PID 2>/dev/null || true
[ "$(q "select severity from fact_anomaly a join dim_fund d using(fund_key) where scheme_code=900007 and nav_date='2026-12-22'")" = High ] || fail "the -25% day should be a High anomaly"
[ "$(q "select count(*) from fact_anomaly")" -le 5 ] || fail "too many anomalies on random-walk data"
FLAGGED=$(q "select count(*) from vw_risk_latest where alert_level in ('Red','Amber') or fund_key in (select fund_key from fact_anomaly)")
[ "$(q "select count(*) from fund_ai_note")" = "$FLAGGED" ] || fail "one note per flagged fund"
[ "$(q "select count(*) from fund_ai_note n join dim_fund d using(fund_key) where d.scheme_code=910008 and source='template' and llm_note_rejected")" = 1 ] || fail "made-up number should be rejected"
[ "$(q "select count(*) from fund_ai_note n join dim_fund d using(fund_key) where d.scheme_code=900002 and source='template' and llm_note_rejected")" = 1 ] || fail "advice wording should be rejected"
[ "$(q "select count(*) from fund_ai_note where source like 'ollama:%'")" -ge 1 ] || fail "good LLM notes should be kept"
echo "9. AI layer with no LLM running falls back to template notes"
MF_AI_PROVIDER=ollama MF_OLLAMA_URL=http://127.0.0.1:1 python3 src/ai_insights.py >/dev/null 2>&1
[ "$(q "select count(*) from fund_ai_note where source <> 'template'")" = 0 ] || fail "should fall back when LLM is down"

echo "ALL TESTS PASSED"
