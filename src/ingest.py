"""Pull mutual fund NAVs from mfapi.in and load them into MySQL.

    python src/ingest.py --full            first run: screen all schemes, load full history
    python src/ingest.py                   daily run (this is what Task Scheduler calls)
    python src/ingest.py --full --limit 20 quick test with 20 schemes

Daily run logic:
  - call /mf/{code}/latest for every active fund (small response)
  - if only that one day is new -> load it
  - if a weekday got skipped since our last NAV (job didn't run / API was down)
    -> pull full history for that fund and load whatever is missing
  - Mondays (or --discover): check the scheme list for new launches
  - whenever full history is pulled, the last 10 days are compared again so
    NAVs that AMFI corrected later get picked up (logged as nav_revised)
"""
from __future__ import annotations

import argparse
import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import ROOT, get_conn, load_config, run_sql_file, setup_logging  # noqa: E402
from mfapi_client import MfApiClient, parse_nav_rows  # noqa: E402

# my own risk ordering for sort/colour in the report - NOT the SEBI riskometer
RISK_TIER = {
    "Liquid Fund": 0,
    "Dynamic Asset Allocation or Balanced Advantage": 1,
    "Aggressive Hybrid Fund": 2, "Large Cap Fund": 2,
    "Large & Mid Cap Fund": 3, "Multi Cap Fund": 3, "Flexi Cap Fund": 3, "Focused Fund": 3,
    "Value Fund": 3, "Contra Fund": 3, "ELSS": 3,
    "Mid Cap Fund": 4, "Small Cap Fund": 5,
}
REVISION_WINDOW_DAYS = 10
BATCH = 5000
DATE_KEY = "YEAR({c}) * 10000 + MONTH({c}) * 100 + DAY({c})"
# tables with a fund_key, children first so dim_fund can be deleted last
FUND_TABLES = ("fund_ai_note", "fact_anomaly", "fact_risk_snapshot", "fact_nav_rolling", "fact_nav_daily")


def short_name(name: str) -> str:
    # "HDFC Mid-Cap Opportunities Fund - Direct Plan - Growth Option" -> "HDFC Mid-Cap Opportunities Fund"
    parts = [p.strip() for p in re.split(r"\s+-\s+", name)]
    keep = [p for p in parts if not re.search(r"direct|growth|regular|plan|option", p, re.I)]
    return " - ".join(keep) if keep else name


def split_category(cat: str) -> tuple[str, str]:
    head, _, sub = cat.partition(" - ")
    if head.startswith("Equity"):
        asset = "Equity"
    elif head.startswith("Hybrid"):
        asset = "Hybrid"
    elif "Debt" in head:
        asset = "Debt"
    else:
        asset = head
    return asset, (sub or cat).strip()


def weekday_skipped(last: date, latest: date) -> bool:
    # any Mon-Fri strictly between our last NAV and the API's latest NAV?
    d = last + timedelta(days=1)
    while d < latest:
        if d.weekday() < 5:
            return True
        d += timedelta(days=1)
    return False


def name_prefilter(schemes: list[dict], ucfg: dict) -> list[dict]:
    # cheap first pass on the name only. category check happens later on the API's meta
    skip = set(ucfg.get("exclude_scheme_codes", []))
    out = []
    for s in schemes:
        if int(s.get("schemeCode") or 0) in skip:
            continue
        n = str(s.get("schemeName", "")).lower()
        if ucfg["plan"].lower() not in n or ucfg["option"].lower() not in n:
            continue
        if any(x in n for x in ucfg["exclude_keywords"]):
            continue
        out.append(s)
    return out


class Loader:
    def __init__(self, cfg, conn, log, run_type, limit=0):
        self.cfg, self.conn, self.log, self.limit = cfg, conn, log, limit
        self.today = date.today()
        with conn.cursor() as cur:
            cur.execute("INSERT INTO etl_load_run (run_type) VALUES (%s)", (run_type,))
            self.run_id = cur.lastrowid
        conn.commit()
        a = cfg["api"]
        raw_dir = ROOT / cfg["storage"]["raw_dir"] / f"{self.today:%Y-%m-%d}_run{self.run_id}"
        self.api = MfApiClient(a["base_url"], a["timeout_seconds"], a["max_retries"],
                               a["backoff_seconds"], a["pause_seconds"], raw_dir)
        self.meta, self.navs, self.failed, self.dq = {}, [], [], []

    def remove_excluded(self):
        # schemes added to exclude_scheme_codes after they were loaded: take them out of the warehouse.
        # run metrics.py --rebuild-snapshots afterwards, because category medians change too
        rf = self.cfg["risk_free"]["scheme_code"]
        codes = [c for c in self.cfg["universe"].get("exclude_scheme_codes", []) if c != rf]
        if not codes:
            return 0
        marks = ", ".join(["%s"] * len(codes))
        with self.conn.cursor() as cur:
            cur.execute(f"SELECT fund_key, scheme_code, scheme_name FROM dim_fund WHERE scheme_code IN ({marks})", codes)
            found = cur.fetchall()
            if found:
                keys = [r[0] for r in found]
                kmarks = ", ".join(["%s"] * len(keys))
                cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = DATABASE()")
                existing = {r[0] for r in cur.fetchall()}
                for t in FUND_TABLES:
                    if t in existing:
                        cur.execute(f"DELETE FROM {t} WHERE fund_key IN ({kmarks})", keys)
                cur.execute(f"DELETE FROM dim_fund WHERE fund_key IN ({kmarks})", keys)
                cur.execute(f"""UPDATE etl_scheme_screen SET decision = 'rejected', reason = 'excluded in config'
                                 WHERE scheme_code IN ({marks})""", codes)
        self.conn.commit()
        for _, code, name in found:
            self.dq.append((code, "excluded_scheme", f"removed from warehouse: {name}"[:500]))
            self.log.info("removed excluded scheme %s (%s)", code, name)
        return len(found)

    # ---------- extract ----------
    def fetch_many(self, codes, fn):
        out = {}
        with ThreadPoolExecutor(max_workers=self.cfg["api"]["max_workers"]) as pool:
            futures = {pool.submit(fn, c): c for c in codes}
            for i, fut in enumerate(as_completed(futures), 1):
                code = futures[fut]
                try:
                    out[code] = fut.result()
                except Exception as e:  # one bad scheme shouldn't kill the run
                    self.failed.append(code)
                    self.dq.append((code, "api_error", str(e)[:500]))
                if i % 100 == 0:
                    self.log.info("  %d / %d done", i, len(codes))
        return out

    def screen(self, payload):
        m = payload["meta"]
        if m.get("scheme_category") not in self.cfg["universe"]["categories"]:
            return False, f"category {m.get('scheme_category')}"
        rows = parse_nav_rows(payload)
        if not rows:
            return False, "no NAV rows"
        age = (self.today - rows[-1][0]).days
        if age > self.cfg["universe"]["stale_after_days"]:
            return False, f"last NAV {age} days old"
        return True, "ok"

    def discover(self, full):
        schemes = self.api.list_schemes()
        cands = name_prefilter(schemes, self.cfg["universe"])
        with self.conn.cursor() as cur:
            cur.execute("SELECT scheme_code FROM etl_scheme_screen")
            seen = {r[0] for r in cur.fetchall()}
        rf = self.cfg["risk_free"]["scheme_code"]
        todo = [int(s["schemeCode"]) for s in cands if full or int(s["schemeCode"]) not in seen]
        if self.limit:
            todo = todo[: self.limit]
        if rf not in todo and (full or rf not in seen):
            todo.append(rf)
        self.log.info("scheme list: %d total, %d direct-growth after name filter, %d to screen",
                      len(schemes), len(cands), len(todo))

        # 1) screen with /latest - tiny response but has the category in meta
        latest = self.fetch_many(todo, self.api.scheme_latest)
        screened, keep = [], []
        for code, p in latest.items():
            ok, why = (True, "risk-free proxy") if code == rf else self.screen(p)
            screened.append((code, p["meta"].get("scheme_name"), "in_universe" if ok else "rejected", why))
            if ok:
                keep.append(code)
        self.log.info("screened %d, keeping %d - pulling full history", len(screened), len(keep))

        # 2) full history only for the ones we keep
        for code, p in self.fetch_many(keep, self.api.scheme_history).items():
            self.stage(code, p, since=None)

        if screened:
            with self.conn.cursor() as cur:
                cur.executemany(
                    """INSERT INTO etl_scheme_screen (scheme_code, scheme_name, decision, reason)
                       VALUES (%s, %s, %s, %s) AS new
                       ON DUPLICATE KEY UPDATE scheme_name = new.scheme_name, decision = new.decision,
                                               reason = new.reason""", screened)
            self.conn.commit()

    def daily(self):
        with self.conn.cursor() as cur:
            cur.execute("SELECT scheme_code, last_nav_date FROM dim_fund WHERE is_active")
            held = dict(cur.fetchall())
        if not held:
            raise SystemExit("warehouse is empty - run with --full first")
        latest = self.fetch_many(list(held), self.api.scheme_latest)
        gaps = []
        for code, p in latest.items():
            rows = parse_nav_rows(p)
            if not rows:
                continue
            last, newest = held[code], rows[-1][0]
            if last is None or newest <= last:
                continue  # nothing new (holiday / AMFI hasn't published yet)
            if weekday_skipped(last, newest):
                gaps.append(code)
            else:
                self.stage(code, p, since=last)
        if gaps:
            self.log.info("%d funds have a missed weekday, back-filling from full history", len(gaps))
            for code, p in self.fetch_many(gaps, self.api.scheme_history).items():
                self.stage(code, p, since=held[code] - timedelta(days=REVISION_WINDOW_DAYS))

    # ---------- transform ----------
    def stage(self, code, payload, since):
        m = payload["meta"]
        self.meta[code] = (code, m.get("scheme_name"), m.get("fund_house"), m.get("scheme_type"),
                           m.get("scheme_category"), m.get("isin_growth"), m.get("isin_div_reinvestment"))
        for d, nav in parse_nav_rows(payload):
            if since is None or d > since:
                self.navs.append((code, d, nav))

    # ---------- load ----------
    def load(self):
        rid = self.run_id
        rf = self.cfg["risk_free"]["scheme_code"]
        cur = self.conn.cursor()
        cur.execute("TRUNCATE TABLE stg_scheme_meta")
        cur.execute("TRUNCATE TABLE stg_nav")
        if self.meta:
            cur.executemany("INSERT INTO stg_scheme_meta VALUES (%s, %s, %s, %s, %s, %s, %s)", list(self.meta.values()))
        for i in range(0, len(self.navs), BATCH):
            cur.executemany("INSERT IGNORE INTO stg_nav VALUES (%s, %s, %s)", self.navs[i:i + BATCH])

        # dims
        cur.execute("""INSERT IGNORE INTO dim_amc (amc_name)
                       SELECT DISTINCT fund_house FROM stg_scheme_meta WHERE fund_house IS NOT NULL""")
        cur.execute("SELECT DISTINCT scheme_category FROM stg_scheme_meta WHERE scheme_category IS NOT NULL")
        cats = []
        for (c,) in cur.fetchall():
            asset, sub = split_category(c)
            cats.append((c, asset, sub, RISK_TIER.get(sub)))
        if cats:
            cur.executemany("""INSERT IGNORE INTO dim_category (category_name, asset_class, sub_category, risk_tier)
                               VALUES (%s, %s, %s, %s)""", cats)

        # log renames / category moves before overwriting them
        cur.execute("""INSERT INTO dim_fund_change_log (scheme_code, column_name, old_value, new_value, run_id)
            SELECT f.scheme_code, 'scheme_name', f.scheme_name, s.scheme_name, %s
              FROM dim_fund f JOIN stg_scheme_meta s USING (scheme_code)
             WHERE f.scheme_name <> s.scheme_name
            UNION ALL
            SELECT f.scheme_code, 'category', oc.category_name, s.scheme_category, %s
              FROM dim_fund f JOIN stg_scheme_meta s USING (scheme_code)
              JOIN dim_category oc ON oc.category_key = f.category_key
             WHERE oc.category_name <> s.scheme_category""", (rid, rid))

        cur.execute("""SELECT s.scheme_code, s.scheme_name, a.amc_key, c.category_key, s.isin_growth
                         FROM stg_scheme_meta s
                         JOIN dim_amc a ON a.amc_name = s.fund_house
                         JOIN dim_category c ON c.category_name = s.scheme_category""")
        u = self.cfg["universe"]
        funds = [(code, name, short_name(name), amc, cat, u["plan"], u["option"], isin, code == rf)
                 for code, name, amc, cat, isin in cur.fetchall()]
        if funds:
            cur.executemany("""INSERT INTO dim_fund (scheme_code, scheme_name, fund_short_name, amc_key, category_key,
                                   plan_type, option_type, isin_growth, is_risk_free_proxy)
                               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) AS new
                               ON DUPLICATE KEY UPDATE scheme_name = new.scheme_name, fund_short_name = new.fund_short_name,
                                   amc_key = new.amc_key, category_key = new.category_key,
                                   isin_growth = new.isin_growth, is_risk_free_proxy = new.is_risk_free_proxy""", funds)

        # AMFI sometimes corrects a NAV after publishing - log it, then take the new value
        cur.execute("""INSERT INTO etl_dq_issue (run_id, scheme_code, check_name, detail)
            SELECT %s, s.scheme_code, 'nav_revised', CONCAT(s.nav_date, ': ', f.nav, ' -> ', s.nav)
              FROM stg_nav s JOIN dim_fund d USING (scheme_code)
              JOIN fact_nav_daily f ON f.fund_key = d.fund_key AND f.nav_date = s.nav_date
             WHERE f.nav <> s.nav""", (rid,))

        cur.execute(f"""INSERT INTO fact_nav_daily (fund_key, date_key, nav_date, nav, load_run_id)
            SELECT * FROM (
                SELECT d.fund_key, {DATE_KEY.format(c='s.nav_date')} AS dk, s.nav_date AS nd,
                       s.nav AS new_nav, %s AS rid
                  FROM stg_nav s JOIN dim_fund d USING (scheme_code)) AS src
            ON DUPLICATE KEY UPDATE
                load_run_id = IF(fact_nav_daily.nav <> src.new_nav, src.rid, fact_nav_daily.load_run_id),
                nav = src.new_nav""", (rid,))
        cur.execute("SELECT COUNT(*) FROM fact_nav_daily WHERE load_run_id = %s", (rid,))
        written = cur.fetchone()[0]

        # daily return vs previous available NAV, only for funds touched in this run
        cur.execute("""UPDATE fact_nav_daily f
            JOIN (SELECT fund_key, date_key,
                         ROUND(CAST(nav AS DOUBLE) / NULLIF(LAG(nav) OVER (PARTITION BY fund_key ORDER BY date_key), 0) - 1, 10) AS ret
                    FROM fact_nav_daily
                   WHERE fund_key IN (SELECT DISTINCT fund_key FROM fact_nav_daily WHERE load_run_id = %s)) r
              ON r.fund_key = f.fund_key AND r.date_key = f.date_key
             SET f.daily_return = r.ret
           WHERE NOT (f.daily_return <=> r.ret)""", (rid,))

        # DQ: >20% in one day is very unusual for a diversified fund, worth a look
        cur.execute("""INSERT INTO etl_dq_issue (run_id, scheme_code, check_name, detail)
            SELECT %s, d.scheme_code, 'large_daily_move', CONCAT(f.nav_date, ': ', ROUND(f.daily_return * 100, 2), ' pct')
              FROM fact_nav_daily f JOIN dim_fund d USING (fund_key)
             WHERE f.load_run_id = %s AND ABS(f.daily_return) > 0.20""", (rid, rid))

        cur.execute("""UPDATE dim_fund d
            JOIN (SELECT fund_key, MIN(nav_date) first_d, MAX(nav_date) last_d FROM fact_nav_daily GROUP BY fund_key) x
              ON x.fund_key = d.fund_key
             SET d.first_nav_date = x.first_d, d.last_nav_date = x.last_d,
                 d.is_active = (x.last_d >= CURRENT_DATE - INTERVAL %s DAY)""", (self.cfg["universe"]["stale_after_days"],))

        if self.dq:
            cur.executemany("INSERT INTO etl_dq_issue (run_id, scheme_code, check_name, detail) VALUES (%s, %s, %s, %s)",
                            [(rid, *x) for x in self.dq])
        self.conn.commit()
        return written

    def finish(self, written, status, msg=""):
        with self.conn.cursor() as cur:
            cur.execute("""UPDATE etl_load_run SET finished_at = NOW(), status = %s, api_calls = %s, schemes_ok = %s,
                               schemes_failed = %s, rows_inserted = %s, message = %s WHERE run_id = %s""",
                        (status, self.api.calls, len(self.meta), len(self.failed), written, msg[:1000], self.run_id))
        self.conn.commit()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--full", action="store_true", help="screen the whole scheme list, load full history")
    ap.add_argument("--discover", action="store_true", help="daily run + look for new schemes")
    ap.add_argument("--limit", type=int, default=0, help="only screen N schemes (testing)")
    args = ap.parse_args()

    cfg = load_config()
    log = setup_logging(cfg, "ingest")
    conn = get_conn(cfg)
    run_sql_file(conn, ROOT / "sql" / "01_schema.sql")
    ld = Loader(cfg, conn, log, "full" if args.full else "incremental", args.limit)
    t0 = datetime.now()
    try:
        ld.remove_excluded()
        if args.full:
            ld.discover(full=True)
        else:
            ld.daily()
            if args.discover or ld.today.weekday() == 0:
                ld.discover(full=False)
        written = ld.load()
        status = "partial" if ld.failed else "success"
        ld.finish(written, status, f"failed: {ld.failed[:50]}" if ld.failed else "")
        log.info("run %d %s in %ds - %d api calls, %d schemes, %d nav rows written, %d failed",
                 ld.run_id, status, (datetime.now() - t0).seconds, ld.api.calls, len(ld.meta), written, len(ld.failed))
    except (Exception, SystemExit) as e:
        conn.rollback()
        ld.finish(0, "failed", str(e))
        log.error("run %d failed: %s", ld.run_id, e)
        raise


if __name__ == "__main__":
    main()
