"""Recompute a few metrics in pandas and compare with what the SQL procedure stored."""
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from common import get_conn, load_config  # noqa: E402

conn = get_conn(load_config())


def df(sql):
    with conn.cursor() as cur:
        cur.execute(sql)
        return pd.DataFrame(cur.fetchall(), columns=[c[0] for c in cur.description])


snap = df("SELECT * FROM vw_risk_latest WHERE sub_category = 'Large Cap Fund'")
bad = 0
for _, s in snap.iterrows():
    f = df(f"SELECT nav_date, nav, daily_return FROM fact_nav_daily WHERE fund_key = {int(s.fund_key)} ORDER BY nav_date")
    f["nav_date"] = pd.to_datetime(f.nav_date)
    f[["nav", "daily_return"]] = f[["nav", "daily_return"]].astype(float)
    asof = pd.Timestamp(s.as_of_date)
    nav_on = lambda d: f[f.nav_date <= d].nav.iloc[-1]  # noqa: E731
    w = f[(f.nav_date > asof - pd.Timedelta(days=365)) & (f.nav_date <= asof)]
    mine = {
        "ret_1y": nav_on(asof) / nav_on(asof - pd.Timedelta(days=365)) - 1,
        "vol_1y": w.daily_return.std() * np.sqrt(252),
        "max_drawdown_1y": (w.nav / w.nav.cummax() - 1).min(),
    }
    for k, v in mine.items():
        if abs(float(s[k]) - v) > 1e-6:
            bad += 1
            print(f"{s.fund_short_name} {k}: sql={float(s[k]):.6f} pandas={v:.6f}")
# rolling table (pandas) should agree with the snapshot (SQL) on the as-of date
roll = df("""SELECT r.fund_key, r.rolling_1y_return, r.rolling_1y_vol FROM fact_nav_rolling r
              JOIN vw_risk_latest s ON s.fund_key = r.fund_key AND r.nav_date = s.as_of_date""")
m = roll.merge(snap[["fund_key", "ret_1y", "vol_1y"]], on="fund_key")
for _, r in m.iterrows():
    if abs(float(r.rolling_1y_return) - float(r.ret_1y)) > 1e-6 or abs(float(r.rolling_1y_vol) - float(r.vol_1y)) > 1e-6:
        bad += 1
        print("rolling vs snapshot mismatch for fund", r.fund_key)
if len(m) != len(snap):
    bad += 1
    print("rolling rows missing for as-of date")
# category median check
med = snap.ret_1y.astype(float).median()
if abs(float(snap.cat_median_ret_1y.iloc[0]) - med) > 1e-6:
    bad += 1
    print("category median mismatch", float(snap.cat_median_ret_1y.iloc[0]), med)
p25 = snap.ret_1y.astype(float).quantile(0.25)
if abs(float(snap.cat_p25_ret_1y.iloc[0]) - p25) > 1e-6:
    bad += 1
    print("p25 mismatch", float(snap.cat_p25_ret_1y.iloc[0]), p25)
print("metrics check:", "OK" if not bad else f"{bad} mismatches")
sys.exit(1 if bad else 0)
