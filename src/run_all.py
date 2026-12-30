"""Ask for the database password, check it, then run the whole pipeline.

    python src/run_all.py                everything
    python src/run_all.py --notes-only   only the last step (anomalies and fund notes)

Steps: ingest.py -> metrics.py --rebuild-snapshots -> ai_insights.py. Stops at the first failure.
If config.toml says provider = "gemini" it also asks for the Gemini API key.
The password and key are only kept in memory for this run, they aren't saved anywhere.
"""
from __future__ import annotations

import argparse
import getpass
import os
import subprocess
import sys
from pathlib import Path

import pymysql
import requests

SRC = Path(__file__).resolve().parent
sys.path.insert(0, str(SRC))
from common import ROOT, get_conn, load_config  # noqa: E402

STEPS = [("1 of 3: load NAVs", ["ingest.py"]),
         ("2 of 3: recompute metrics", ["metrics.py", "--rebuild-snapshots"]),
         ("3 of 3: anomalies and notes", ["ai_insights.py"])]


def password_ok(cfg) -> bool:
    if not os.getenv("MF_DB_PASSWORD"):
        return False
    try:
        get_conn(cfg).close()
        return True
    except pymysql.err.OperationalError as e:
        if e.args[0] == 1045:      # access denied = wrong password, worth asking again
            print("  That password was not accepted.")
            return False
        raise


def gemini_key_ok(cfg) -> bool:
    """Look the model up with this key. Doesn't use any of the free note quota."""
    a = cfg["ai"]
    url = f"{a.get('gemini_url', 'https://generativelanguage.googleapis.com')}/v1beta/models/{a['gemini_model']}"
    try:
        code = requests.get(url, headers={"x-goog-api-key": os.environ["GEMINI_API_KEY"]}, timeout=30).status_code
    except (requests.RequestException, UnicodeError, ValueError):
        print("  Could not check the key (no connection, or odd characters in it).")
        return False
    if code == 200:
        return True
    if code == 404:
        print(f"  Google doesn't know the model '{a['gemini_model']}'. Check gemini_model in config.toml.")
    else:
        print(f"  Google did not accept that key (code {code}).")
    return False


def ask_gemini_key(cfg) -> None:
    if os.getenv("MF_AI_PROVIDER", cfg["ai"]["provider"]) != "gemini":
        return
    if os.getenv("GEMINI_API_KEY") and gemini_key_ok(cfg):
        print("Gemini key OK.")
        return
    for _ in range(5):
        print("\nPaste your Gemini API key and press Enter. Nothing will show while you paste."
              "\nOr just press Enter to skip it and use template notes.")
        os.environ["GEMINI_API_KEY"] = getpass.getpass("Gemini key: ").strip()
        if not os.environ["GEMINI_API_KEY"]:
            break
        if gemini_key_ok(cfg):
            print("Gemini key OK.")
            return
    print("Going on without Gemini: this run uses template notes.")
    os.environ["MF_AI_PROVIDER"] = "template"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--notes-only", action="store_true", help="only redo anomalies and fund notes")
    steps = STEPS[-1:] if ap.parse_args().notes_only else STEPS
    cfg = load_config()
    tries = 0
    while not password_ok(cfg):
        if tries == 5:
            print("Stopped after 5 tries. Nothing was changed.")
            return 1
        tries += 1
        print(f"\nType the {cfg['database']['user']} password and press Enter. Nothing will show while you type.")
        os.environ["MF_DB_PASSWORD"] = getpass.getpass("Password: ").strip()
        if not os.environ["MF_DB_PASSWORD"]:
            print("  Nothing was typed.")
    print("Password OK.")
    ask_gemini_key(cfg)
    for title, args in steps:
        print(f"\n=== Step {title} ===", flush=True)
        code = subprocess.run([sys.executable, str(SRC / args[0]), *args[1:]], cwd=ROOT).returncode
        if code:
            print(f"\nSTOPPED: {args[0]} failed. The error is just above.")
            return code
    print("\nALL DONE. Now click Refresh in Power BI.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
