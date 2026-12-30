"""Anomaly flags + short plain-English notes for flagged funds.

    python src/ai_insights.py               detect anomalies, write notes
    python src/ai_insights.py --no-notes    anomalies only

1) Anomalies
   Every day, a fund's return minus its category's median return = "excess return".
   Most days that's small. I compare today's excess with the fund's own last 120 days
   using a robust z-score (median / MAD instead of mean / stdev, so one old crash doesn't
   hide the next one). |z| >= 4 -> anomaly, >= 6 -> High.
   Comparing against the category first matters: on a day the whole market falls 3%,
   every fund falls, and that's not news about any one fund.

2) Notes
   For each Red/Amber fund (and any fund with a recent anomaly) the numbers go to an LLM
   with a strict prompt: use only these numbers, 3-4 sentences, no buy/sell advice.
   The note is then checked: every % figure in it must match a fact we sent, and no
   advice words. If it fails, a template note is stored instead. So the model only
   writes the words - all numbers come from SQL.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import ROOT, get_conn, load_config, run_sql_file, setup_logging  # noqa: E402

PROMPT_VERSION = "v3"
ADVICE_WORDS = re.compile(r"\b(buy|sell|switch|exit|redeem|invest now|recommend\w*|should (?:hold|add))\b", re.I)

PROMPT = """You are writing a short internal note for a relationship manager at an Indian wealth firm.
Use ONLY the facts below. Do not add any number that is not in the facts. Write percentages exactly
as given (one decimal) and always with a % sign, like 4.7%. Don't copy the field names.
Write 3 to 4 plain sentences: what the flag is, how the fund compares with its category (include its
1-year return and the category median), and one line saying this is based on NAV history only.
{extra}Do not give buy, sell or switch advice. No headings, no bullet points.

Facts:
{facts}
"""


def build_prompt(facts):
    # only ask about unusual moves when there is one, otherwise the note says "no move is present"
    extra = "Also mention the latest of the recent_unusual_moves.\n" if facts.get("recent_unusual_moves") else ""
    return PROMPT.format(extra=extra, facts=json.dumps(facts, indent=1))


def q(conn, sql, args=None):
    with conn.cursor() as cur:
        cur.execute(sql, args)
        return pd.DataFrame(cur.fetchall(), columns=[c[0] for c in cur.description])


# ---------------------------------------------------------------- anomalies
def detect_anomalies(conn, cfg, log):
    a = cfg["ai"]
    days = a["lookback_days"] + a["report_days"] + 30
    df = q(conn, """SELECT f.fund_key, d.category_key, f.date_key, f.nav_date, f.daily_return
                      FROM fact_nav_daily f JOIN dim_fund d USING (fund_key)
                     WHERE d.is_active AND NOT d.is_risk_free_proxy AND f.daily_return IS NOT NULL
                       AND f.nav_date > (SELECT MAX(nav_date) FROM fact_nav_daily) - INTERVAL %s DAY""", (days * 2,))
    if df.empty:
        log.info("no data for anomaly check")
        return 0
    df["daily_return"] = df.daily_return.astype(float)
    df["nav_date"] = pd.to_datetime(df.nav_date)

    # category move that day (median, so one fund can't drag it)
    df["cat_median"] = df.groupby(["category_key", "nav_date"]).daily_return.transform("median")
    df["cat_n"] = df.groupby(["category_key", "nav_date"]).daily_return.transform("size")
    df["excess"] = df.daily_return - df.cat_median
    # single-fund categories: excess is always 0, fall back to the raw return
    df.loc[df.cat_n < 3, "excess"] = df.daily_return

    df = df.sort_values(["fund_key", "nav_date"])
    lb = a["lookback_days"]

    def robust_z(s):
        prev = s.shift(1)  # only past days, today must not define its own "normal"
        med = prev.rolling(lb, min_periods=60).median()
        mad = (prev - med).abs().rolling(lb, min_periods=60).median()
        return (s - med) / (1.4826 * mad.replace(0, np.nan))

    df["z"] = df.groupby("fund_key").excess.transform(robust_z)
    cutoff = df.nav_date.max() - pd.Timedelta(days=a["report_days"])
    hits = df[(df.nav_date > cutoff) & (df.z.abs() >= a["z_threshold"])].copy()
    hits["severity"] = np.where(hits.z.abs() >= 6, "High", "Medium")
    hits["explanation"] = hits.apply(
        lambda r: f"Fund moved {r.daily_return * 100:+.1f}% vs category {r.cat_median * 100:+.1f}%, "
                  f"{abs(r.z):.1f}x its usual gap", axis=1)

    rows = [(int(r.fund_key), int(r.date_key), r.nav_date.date(), r.daily_return, r.cat_median, r.excess,
             round(float(r.z), 2), r.severity, r.explanation) for r in hits.itertuples()]
    with conn.cursor() as cur:
        cur.execute("DELETE FROM fact_anomaly WHERE nav_date > %s", (cutoff.date(),))
        if rows:
            cur.executemany("""INSERT INTO fact_anomaly (fund_key, date_key, nav_date, daily_return, cat_median_return,
                                   excess_return, z_excess, severity, explanation)
                               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""", rows)
    conn.commit()
    log.info("anomalies in last %d days: %d (%d high)", a["report_days"], len(rows), int((hits.severity == "High").sum()))
    return len(rows)


# ---------------------------------------------------------------- notes
def pct(x):
    return None if x is None or pd.isna(x) else round(float(x) * 100, 1)


def txt(x, default="none"):
    # pandas turns SQL NULLs into NaN, which is truthy and not valid JSON
    return default if x is None or (isinstance(x, float) and pd.isna(x)) else str(x)


def build_facts(r, anomalies):
    f = {
        "fund": r.fund_short_name,
        "category": r.sub_category,
        "as_of": str(r.as_of_date),
        "alert_level": txt(r.alert_level),
        "alert_reason": txt(r.alert_reason),
        "1y_return_pct": pct(r.ret_1y),
        "category_median_1y_return_pct": pct(r.cat_median_ret_1y),
        "3y_cagr_pct": pct(r.cagr_3y),
        "category_median_3y_cagr_pct": pct(r.cat_median_cagr_3y),
        "1y_volatility_pct": pct(r.vol_1y),
        "category_median_volatility_pct": pct(r.cat_median_vol_1y),
        "1y_max_drawdown_pct": pct(r.max_drawdown_1y),
        "category_median_drawdown_pct": pct(r.cat_median_mdd_1y),
        "sharpe_1y": None if pd.isna(r.sharpe_1y) else round(float(r.sharpe_1y), 2),
        "quartile_in_category": None if pd.isna(r.ret_1y_quartile) else int(r.ret_1y_quartile),
    }
    if anomalies:
        f["recent_unusual_moves"] = anomalies
    return {k: v for k, v in f.items() if v is not None}


def template_note(f):
    parts = [f"{f['fund']} ({f['category']}) is flagged {f['alert_level']} as of {f['as_of']}: {f['alert_reason']}."]
    if "1y_return_pct" in f and "category_median_1y_return_pct" in f:
        parts.append(f"Its 1-year return is {f['1y_return_pct']}% against a category median of "
                     f"{f['category_median_1y_return_pct']}%.")
    if "1y_volatility_pct" in f and "category_median_volatility_pct" in f:
        parts.append(f"Volatility is {f['1y_volatility_pct']}% versus {f['category_median_volatility_pct']}% "
                     f"for the category.")
    if f.get("recent_unusual_moves"):
        m = f["recent_unusual_moves"][0]
        parts.append(f"On {m['date']} it moved {m['fund_move_pct']}% while its category moved {m['category_move_pct']}%.")
    parts.append("This is based on NAV history only.")
    return " ".join(parts)


def check_note(text, facts):
    """Every percentage and every decimal in the note must be one of the numbers we sent. No advice words."""
    if ADVICE_WORDS.search(text):
        return False, "advice wording"
    allowed = set()

    def collect(v):
        if isinstance(v, dict):
            for x in v.values():
                collect(x)
        elif isinstance(v, list):
            for x in v:
                collect(x)
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            allowed.update((round(abs(float(v)), 1), round(abs(float(v)), 2)))
        elif isinstance(v, str):   # the alert reason has some too, e.g. "volatility in top 25%"
            allowed.update(round(abs(float(x)), 1) for x in re.findall(r"(\d+(?:\.\d+)?)\s*%", v))
    collect(facts)
    # any decimal, plus whole numbers followed by %, percent or pct
    for num in re.findall(r"\d+\.\d+|\d+(?=\s*(?:%|per\s?cent\b|pct\b))", text, re.I):
        if float(num) not in allowed:
            return False, f"number {num} not in facts"
    return True, "ok"


def ask_gemini(a, prompt, tries=4):
    """One Gemini call. Waits and retries when the free tier says "too many requests" or Google is busy."""
    key = os.getenv("GEMINI_API_KEY")
    if not key:
        raise RuntimeError("GEMINI_API_KEY is not set")
    url = f"{a.get('gemini_url', 'https://generativelanguage.googleapis.com')}/v1beta/models/{a['gemini_model']}:generateContent"
    for attempt in range(1, tries + 1):
        r = requests.post(url, headers={"x-goog-api-key": key},
                          json={"contents": [{"parts": [{"text": prompt}]}]}, timeout=60)
        if r.status_code not in (429, 500, 502, 503, 504) or attempt == tries:
            break
        time.sleep(a.get("gemini_retry_seconds", 20) * attempt)   # 20s, 40s, 60s
    r.raise_for_status()
    parts = r.json()["candidates"][0]["content"]["parts"]
    text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
    if not text:
        raise ValueError("empty reply")
    return text


def ask_llm(cfg, prompt):
    a = cfg["ai"]
    if a["provider"] == "ollama":
        r = requests.post(f"{a['ollama_url']}/api/generate",
                          json={"model": a["ollama_model"], "prompt": prompt, "stream": False,
                                "options": {"temperature": 0.2}}, timeout=120)
        r.raise_for_status()
        return r.json()["response"].strip(), f"ollama:{a['ollama_model']}"
    if a["provider"] == "gemini":
        return ask_gemini(a, prompt), f"gemini:{a['gemini_model']}"
    return None, "template"


def write_notes(conn, cfg, log):
    snap = q(conn, """SELECT * FROM vw_risk_latest
                       WHERE alert_level IN ('Red', 'Amber')
                          OR fund_key IN (SELECT fund_key FROM fact_anomaly
                                           WHERE nav_date > (SELECT MAX(as_of_date) FROM fact_risk_snapshot) - INTERVAL 7 DAY)
                       ORDER BY FIELD(alert_level, 'Red', 'Amber', 'Green'), vol_1y DESC""")
    if snap.empty:
        log.info("nothing flagged, no notes to write")
        return
    snap = snap.head(cfg["ai"]["max_notes"])
    anom = q(conn, "SELECT fund_key, nav_date, daily_return, cat_median_return FROM fact_anomaly ORDER BY nav_date DESC")
    llm_down = cfg["ai"]["provider"] == "template"
    rows, used_llm, fell_back = [], 0, 0
    pause = cfg["ai"].get("gemini_pause_seconds", 5) if cfg["ai"]["provider"] == "gemini" else 0
    if not llm_down:
        log.info("writing %d notes with %s", len(snap), cfg["ai"]["provider"])
    for n, r in enumerate(snap.itertuples()):
        a = anom[anom.fund_key == r.fund_key].head(3)
        moves = [{"date": str(x.nav_date), "fund_move_pct": pct(x.daily_return),
                  "category_move_pct": pct(x.cat_median_return)} for x in a.itertuples()]
        facts = build_facts(r, moves)
        text, source, ok, rejected = None, "template", True, False
        if not llm_down:
            try:
                if n and pause:
                    time.sleep(pause)
                if n and n % 10 == 0:
                    log.info("  %d of %d done", n, len(snap))
                text, source = ask_llm(cfg, build_prompt(facts))
                ok, why = check_note(text, facts)
                if ok:
                    used_llm += 1
                else:
                    rejected = True
                    log.warning("note for %s failed check (%s), using template", r.fund_short_name, why)
            except (KeyError, IndexError, ValueError) as e:  # one odd reply, carry on with the next fund
                log.warning("unusable reply for %s (%r), using template", r.fund_short_name, e)
                ok = False
            except Exception as e:  # LLM not running / quota etc - don't fail the pipeline over it
                log.warning("LLM call failed (%s) - template notes for the rest of this run", e)
                llm_down, ok = True, False
            if not ok:
                fell_back += 1
        if not text or not ok:
            text, source = template_note(facts), "template"
        rows.append((int(r.fund_key), r.as_of_date, text[:2000], source, PROMPT_VERSION, json.dumps(facts), rejected))
    with conn.cursor() as cur:
        cur.executemany("""INSERT INTO fund_ai_note (fund_key, as_of_date, note_text, source, prompt_version,
                               facts_json, llm_note_rejected)
                           VALUES (%s, %s, %s, %s, %s, %s, %s) AS new
                           ON DUPLICATE KEY UPDATE note_text = new.note_text, source = new.source,
                               prompt_version = new.prompt_version, facts_json = new.facts_json,
                               llm_note_rejected = new.llm_note_rejected, created_at = NOW()""", rows)
    conn.commit()
    log.info("notes written: %d (%d from LLM, %d fell back to template)", len(rows), used_llm, fell_back)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-notes", action="store_true")
    args = ap.parse_args()
    cfg = load_config()
    if os.getenv("MF_AI_PROVIDER"):
        cfg["ai"]["provider"] = os.environ["MF_AI_PROVIDER"]
    if os.getenv("MF_OLLAMA_URL"):
        cfg["ai"]["ollama_url"] = os.environ["MF_OLLAMA_URL"]
    log = setup_logging(cfg, "ai_insights")
    conn = get_conn(cfg)
    run_sql_file(conn, ROOT / "sql" / "03_ai.sql")
    detect_anomalies(conn, cfg, log)
    if not args.no_notes:
        write_notes(conn, cfg, log)


if __name__ == "__main__":
    main()
