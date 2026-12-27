"""Config, DB connection, logging - shared by all the scripts."""
from __future__ import annotations

import logging
import os
import re
import tomllib
from pathlib import Path

import pymysql

ROOT = Path(__file__).resolve().parents[1]


def load_config() -> dict:
    with open(ROOT / "config" / "config.toml", "rb") as fh:
        cfg = tomllib.load(fh)
    # config.local.toml (git-ignored) overrides anything for my own machine
    local = ROOT / "config" / "config.local.toml"
    if local.exists():
        with open(local, "rb") as fh:
            for section, values in tomllib.load(fh).items():
                cfg.setdefault(section, {}).update(values)
    # env vars win - handy for the tests and the scheduler
    if os.getenv("MFAPI_BASE_URL"):
        cfg["api"]["base_url"] = os.environ["MFAPI_BASE_URL"]
    for key, env in (("host", "MF_DB_HOST"), ("port", "MF_DB_PORT"), ("dbname", "MF_DB_NAME"), ("user", "MF_DB_USER")):
        if os.getenv(env):
            cfg["database"][key] = os.environ[env]
    return cfg


def get_conn(cfg: dict):
    db = cfg["database"]
    # password only from the environment, never from a file in the repo
    pwd = os.getenv("MF_DB_PASSWORD")
    if pwd is None:
        raise SystemExit("Set MF_DB_PASSWORD first (see docs/setup.md)")
    return pymysql.connect(host=db["host"], port=int(db["port"]), user=db["user"], password=pwd,
                           database=db["dbname"], charset="utf8mb4", autocommit=False,
                           local_infile=False)


def setup_logging(cfg: dict, name: str) -> logging.Logger:
    log_dir = ROOT / cfg["storage"]["log_dir"]
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.StreamHandler(), logging.FileHandler(log_dir / f"{name}.log", encoding="utf-8")],
    )
    return logging.getLogger(name)


def split_sql(text: str) -> list[str]:
    """Split a .sql file into statements. Understands the DELIMITER lines that MySQL
    Workbench / the CLI use around stored procedures, so the same file runs everywhere."""
    stmts, buf, delim = [], [], ";"
    for line in text.splitlines():
        m = re.match(r"^\s*DELIMITER\s+(\S+)\s*$", line, re.I)
        if m:
            delim = m.group(1)
            continue
        buf.append(line)
        if line.rstrip().endswith(delim):
            stmt = "\n".join(buf).rstrip()[: -len(delim)].strip()
            if re.sub(r"--[^\n]*", "", stmt).strip():
                stmts.append(stmt)
            buf = []
    tail = "\n".join(buf).strip()
    if re.sub(r"--[^\n]*", "", tail).strip():
        stmts.append(tail)
    return stmts


def run_sql_file(conn, path: Path) -> None:
    with conn.cursor() as cur:
        for stmt in split_sql(path.read_text(encoding="utf-8")):
            cur.execute(stmt)
    conn.commit()
