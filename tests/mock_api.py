"""Offline stand-in for mfapi.in, for testing the pipeline without internet.

It answers the same three endpoints with the same JSON shape as the real API
(checked against live responses on 27 Dec 2026). NAVs are synthetic random walks,
so numbers from a mock run are NOT real fund data.

  python tests/mock_api.py 8765            serve with data up to today
  MOCK_END=2026-12-20 python tests/mock_api.py 8765   pretend the latest NAV is on that date
"""
import json
import os
import random
import sys
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

END = date.fromisoformat(os.getenv("MOCK_END", date.today().isoformat()))

SCHEMES = [  # code, name, fund house, category, annual vol, start, stale
    (900001, "Alpha Bluechip Fund - Direct Plan - Growth", "Alpha Mutual Fund", "Equity Scheme - Large Cap Fund", 0.14, "2015-01-01", False),
    (900002, "Beta Large Cap Fund - Direct Plan - Growth", "Beta Mutual Fund", "Equity Scheme - Large Cap Fund", 0.22, "2016-06-01", False),
    (900003, "Gamma Large Cap Fund - Direct Plan - Growth", "Gamma Mutual Fund", "Equity Scheme - Large Cap Fund", 0.15, "2018-03-01", False),
    (900004, "Alpha Midcap Fund - Direct Plan - Growth", "Alpha Mutual Fund", "Equity Scheme - Mid Cap Fund", 0.20, "2014-01-01", False),
    (900005, "Beta Mid Cap Fund - Direct Plan - Growth", "Beta Mutual Fund", "Equity Scheme - Mid Cap Fund", 0.19, "2017-01-01", False),
    (900006, "Gamma Small Cap Fund - Direct Plan - Growth Option", "Gamma Mutual Fund", "Equity Scheme - Small Cap Fund", 0.25, "2019-01-01", False),
    (900007, "Delta Small Cap Fund - Direct Plan - Growth", "Delta Mutual Fund", "Equity Scheme - Small Cap Fund", 0.27, "2020-01-01", False),
    (900008, "Delta Flexi Cap Fund - Direct Plan - Growth", "Delta Mutual Fund", "Equity Scheme - Flexi Cap Fund", 0.16, "2015-01-01", False),
    (900009, "Alpha Flexi Cap Fund - Direct Plan - Growth", "Alpha Mutual Fund", "Equity Scheme - Flexi Cap Fund", 0.17, "2021-01-01", False),
    (900010, "Beta ELSS Tax Saver Fund - Direct Plan - Growth", "Beta Mutual Fund", "Equity Scheme - ELSS", 0.17, "2013-01-01", False),
    (900011, "Gamma Balanced Advantage Fund - Direct Plan - Growth", "Gamma Mutual Fund", "Hybrid Scheme - Dynamic Asset Allocation or Balanced Advantage", 0.08, "2018-01-01", False),
    (900012, "Old Value Fund - Direct Plan - Growth", "Delta Mutual Fund", "Equity Scheme - Value Fund", 0.18, "2013-01-01", True),
    (900013, "Alpha Steady Value Fund - Direct Plan - Growth", "Alpha Mutual Fund", "Income/Debt Oriented Schemes - Corporate Bond Fund", 0.02, "2013-01-01", False),
    (900014, "Alpha Bluechip Fund - Regular Plan - Growth", "Alpha Mutual Fund", "Equity Scheme - Large Cap Fund", 0.14, "2015-01-01", False),
    (900015, "Beta Large Cap Fund - Direct Plan - IDCW", "Beta Mutual Fund", "Equity Scheme - Large Cap Fund", 0.22, "2016-06-01", False),
    (119568, "Aditya Birla Sun Life Liquid Fund - Direct Plan - GROWTH", "Aditya Birla Sun Life Mutual Fund", "Income/Debt Oriented Schemes - Liquid Fund", 0.003, "2013-01-01", False),
]

# eight more large cap funds, so the category has enough peers for benchmarks and alerts
SCHEMES += [(910000 + i, f"Fund House {i} Large Cap Fund - Direct Plan - Growth", f"Fund House {i} Mutual Fund",
             "Equity Scheme - Large Cap Fund", 0.12 + 0.015 * i, "2014-01-01", False) for i in range(1, 9)]


def history(code, vol, start, stale):
    rnd = random.Random(code)
    d, nav, rows = date.fromisoformat(start), 10.0, []
    end = END - timedelta(days=120) if stale else END
    drift = 0.065 if code == 119568 else rnd.uniform(0.06, 0.16)
    while d <= end:
        if d.weekday() < 5:
            nav *= 1 + drift / 252 + rnd.gauss(0, vol / 252 ** 0.5)
            if code == 900007 and d == date(2026, 12, 22):
                nav *= 0.75  # a fund-specific shock for the anomaly test
            rows.append({"date": d.strftime("%d-%m-%Y"), "nav": f"{nav:.5f}"})
        d += timedelta(days=1)
    if code == 900005:
        rows.insert(5, {"date": "31-02-2020", "nav": "12.3"})  # bad date
        rows.insert(9, {"date": rows[9]["date"], "nav": "0.00000"})  # zero NAV
    return list(reversed(rows))  # API returns newest first


def payload(code, latest=False):
    s = next((x for x in SCHEMES if x[0] == code), None)
    if not s:
        return None
    data = history(code, s[4], s[5], s[6])
    return {"meta": {"fund_house": s[2], "scheme_type": "Open Ended Schemes", "scheme_category": s[3],
                     "scheme_code": code, "scheme_name": s[1], "isin_growth": f"INFMOCK{code}", "isin_div_reinvestment": None},
            "data": data[:1] if latest else data, "status": "SUCCESS"}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        parts = [p for p in self.path.split("?")[0].split("/") if p]
        body, code = None, 200
        if parts == ["mf"]:
            body = [{"schemeCode": s[0], "schemeName": s[1]} for s in SCHEMES]
        elif len(parts) in (2, 3) and parts[0] == "mf" and parts[1].isdigit():
            body = payload(int(parts[1]), latest=len(parts) == 3 and parts[2] == "latest")
        if body is None:
            code, body = 404, {"status": "ERROR"}
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1]) if len(sys.argv) > 1 else 8765), Handler).serve_forever()
