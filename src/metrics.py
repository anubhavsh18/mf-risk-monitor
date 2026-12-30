"""Refresh the metric tables after the load.

    python src/metrics.py                 rolling metrics (new days only) + today's snapshot
    python src/metrics.py --full          recompute rolling metrics for all history
    python src/metrics.py --backfill 36   also month-end snapshots for the last 36 months,
                                          so the report can show how quartiles/alerts moved
    python src/metrics.py --rebuild-snapshots   recompute every snapshot already stored
                                          (needed after funds are added to or removed from the universe)

Rolling metrics are done in pandas, the snapshot in SQL (sp_refresh_snapshot).
I first wrote the rolling part as a MySQL window function with a 365-day RANGE frame,
but MySQL recalculates every frame from scratch, so it took ~75s on 50k test rows.
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import timedelta
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import ROOT, get_conn, load_config, run_sql_file, setup_logging  # noqa: E402

RECALC_DAYS = 10      # same as the ingest revision window - corrected NAVs flow through
BATCH = 5000


def q(cur, sql, args=None):
    cur.execute(sql, args)
    return pd.DataFrame(cur.fetchall(), columns=[c[0] for c in cur.description])


def rolling_for_fund(g: pd.DataFrame, peak_before: float) -> pd.DataFrame:
    """1Y window = (date - 365 days, date], same as the snapshot procedure."""
    d = g.nav_date.values.astype("datetime64[D]")
    nav = g.nav.values
    back = d - np.timedelta64(365, "D")
    # NAV on or before date-365 (point to point return, like a factsheet)
    i_start = np.searchsorted(d, back, side="right") - 1
    has_year = i_start >= 0
    ret = np.where(has_year, nav / nav[np.clip(i_start, 0, None)] - 1, np.nan)
    vol = (g.set_index("nav_date").daily_return.rolling("365D", closed="right").std().values * np.sqrt(252))
    vol = np.where(has_year, vol, np.nan)
    peak = np.maximum.accumulate(np.maximum(nav, peak_before if peak_before else 0))
    return pd.DataFrame({"fund_key": g.fund_key.values, "date_key": g.date_key.values, "nav_date": g.nav_date.values,
                         "rolling_1y_return": ret, "rolling_1y_vol": vol, "drawdown": nav / peak - 1})


def refresh_rolling(conn, log, full=False):
    cur = conn.cursor()
    cur.execute("SELECT MAX(nav_date) FROM fact_nav_rolling")
    last = cur.fetchone()[0]
    if full or last is None:
        write_from, calc_from = None, None
        df = q(cur, "SELECT fund_key, date_key, nav_date, nav, daily_return FROM fact_nav_daily")
        peaks = {}
    else:
        write_from = last - timedelta(days=RECALC_DAYS)
        calc_from = write_from - timedelta(days=400)   # enough history for a full 1Y window
        df = q(cur, """SELECT fund_key, date_key, nav_date, nav, daily_return FROM fact_nav_daily
                        WHERE nav_date > %s""", (calc_from,))
        peaks = dict(q(cur, """SELECT fund_key, MAX(nav) AS p FROM fact_nav_daily
                                WHERE nav_date <= %s GROUP BY fund_key""", (calc_from,)).values)
    if df.empty:
        return 0
    df["nav_date"] = pd.to_datetime(df.nav_date)
    df["nav"] = df.nav.astype(float)
    df["daily_return"] = df.daily_return.astype(float)
    df = df.sort_values(["fund_key", "nav_date"])
    out = pd.concat([rolling_for_fund(g, float(peaks.get(k) or 0)) for k, g in df.groupby("fund_key")])
    if write_from is not None:
        out = out[out.nav_date >= pd.Timestamp(write_from)]
        cur.execute("DELETE FROM fact_nav_rolling WHERE nav_date >= %s", (write_from,))
    else:
        cur.execute("TRUNCATE TABLE fact_nav_rolling")
    out = out.astype(object).where(out.notna(), None)
    rows = [(int(r[0]), int(r[1]), r[2].date(), r[3], r[4], r[5]) for r in out.itertuples(index=False)]
    for i in range(0, len(rows), BATCH):
        cur.executemany("""INSERT INTO fact_nav_rolling (fund_key, date_key, nav_date, rolling_1y_return,
                               rolling_1y_vol, drawdown) VALUES (%s, %s, %s, %s, %s, %s)""", rows[i:i + BATCH])
    conn.commit()
    return len(rows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--full", action="store_true", help="recompute rolling metrics for all history")
    ap.add_argument("--backfill", type=int, default=0, help="how many past month-ends to snapshot")
    ap.add_argument("--rebuild-snapshots", action="store_true", help="recompute every snapshot already stored")
    args = ap.parse_args()
    cfg = load_config()
    log = setup_logging(cfg, "metrics")
    conn = get_conn(cfg)
    run_sql_file(conn, ROOT / "sql" / "02_metrics.sql")
    cur = conn.cursor()

    t = time.time()
    n = refresh_rolling(conn, log, args.full)
    log.info("rolling metrics: %d rows written in %.1fs", n, time.time() - t)

    if args.backfill:
        # last trading day of each month, skipping the current month
        cur.execute("""SELECT MAX(f.nav_date) FROM fact_nav_daily f JOIN dim_fund d USING (fund_key)
                        WHERE NOT d.is_risk_free_proxy
                        GROUP BY YEAR(f.nav_date), MONTH(f.nav_date)
                        ORDER BY 1 DESC LIMIT %s OFFSET 1""", (args.backfill,))
        for (d,) in sorted(cur.fetchall()):
            cur.execute("CALL sp_refresh_snapshot(%s)", (d,))
            conn.commit()
        log.info("back-filled %d month-end snapshots", args.backfill)

    if args.rebuild_snapshots:
        cur.execute("SELECT DISTINCT as_of_date FROM fact_risk_snapshot ORDER BY as_of_date")
        dates = [r[0] for r in cur.fetchall()]
        for d in dates:
            cur.execute("CALL sp_refresh_snapshot(%s)", (d,))
            conn.commit()
        log.info("rebuilt %d stored snapshots", len(dates))

    t = time.time()
    cur.execute("CALL sp_refresh_snapshot(NULL)")
    conn.commit()
    cur.execute("""SELECT as_of_date, COUNT(*), SUM(alert_level = 'Red'), SUM(alert_level = 'Amber')
                     FROM vw_risk_latest GROUP BY as_of_date""")
    row = cur.fetchone()
    if row:
        log.info("snapshot %s: %d funds, %d red / %d amber (%.1fs)", row[0], row[1], row[2] or 0, row[3] or 0, time.time() - t)


if __name__ == "__main__":
    main()
