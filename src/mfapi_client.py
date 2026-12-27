"""Client for mfapi.in (AMFI NAV data as JSON).

Wraps requests with the stuff a scheduled job needs:
  - timeout on every call
  - retry with exponential backoff on timeouts / 429 / 5xx (2s, 4s, 8s, 16s)
  - small pause after each call - it's a free service, don't hammer it
  - every raw response saved gzipped under data/raw/<date>_run<id>/ so a run can be replayed
"""
from __future__ import annotations

import gzip
import json
import logging
import threading
import time
from datetime import datetime
from pathlib import Path

import requests

log = logging.getLogger(__name__)

RETRY_STATUS = {429, 500, 502, 503, 504}


class ApiError(RuntimeError):
    pass


class MfApiClient:
    def __init__(self, base_url: str, timeout: int = 30, max_retries: int = 4,
                 backoff: float = 2.0, pause: float = 0.2, raw_dir: Path | None = None):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries
        self.backoff = backoff
        self.pause = pause
        self.raw_dir = raw_dir
        self._local = threading.local()   # one requests.Session per thread
        self.calls = 0

    def _session(self) -> requests.Session:
        if not hasattr(self._local, "s"):
            s = requests.Session()
            s.headers.update({"User-Agent": "mf-risk-monitor/1.0", "Accept": "application/json"})
            self._local.s = s
        return self._local.s

    # ---------- low level ----------
    def _get(self, path: str, raw_name: str | None = None):
        url = f"{self.base_url}{path}"
        for attempt in range(self.max_retries + 1):
            try:
                resp = self._session().get(url, timeout=self.timeout)
                self.calls += 1
                if resp.status_code in RETRY_STATUS:
                    raise ApiError(f"HTTP {resp.status_code}")
                resp.raise_for_status()
                payload = resp.json()
                if raw_name and self.raw_dir:
                    self._archive(raw_name, payload)
                time.sleep(self.pause)
                return payload
            except (requests.Timeout, requests.ConnectionError, ApiError, ValueError) as exc:
                if attempt == self.max_retries:
                    raise ApiError(f"GET {url} failed after {attempt + 1} tries: {exc}") from exc
                wait = self.backoff * (2 ** attempt)
                log.warning("GET %s failed (%s), retry %d in %.0fs", url, exc, attempt + 1, wait)
                time.sleep(wait)

    def _archive(self, name: str, payload) -> None:
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        with gzip.open(self.raw_dir / f"{name}.json.gz", "wt", encoding="utf-8") as fh:
            json.dump(payload, fh)

    # ---------- endpoints ----------
    def list_schemes(self) -> list[dict]:
        """GET /mf -> [{"schemeCode": 119551, "schemeName": "..."}, ...]"""
        data = self._get("/mf", raw_name="scheme_list")
        if not isinstance(data, list):
            raise ApiError("Unexpected /mf response shape")
        return data

    def scheme_history(self, scheme_code: int) -> dict:
        """GET /mf/{code} -> {"meta": {...}, "data": [{"date": "dd-mm-yyyy", "nav": "123.45"}, ...], "status": "SUCCESS"}
        full history, newest first"""
        return self._check(self._get(f"/mf/{scheme_code}", raw_name=f"hist_{scheme_code}"), scheme_code)

    def scheme_latest(self, scheme_code: int) -> dict:
        """GET /mf/{code}/latest -> same shape, only the latest NAV (small, used for daily runs)"""
        return self._check(self._get(f"/mf/{scheme_code}/latest", raw_name=f"latest_{scheme_code}"), scheme_code)

    @staticmethod
    def _check(payload: dict, scheme_code: int) -> dict:
        if not isinstance(payload, dict) or payload.get("status") != "SUCCESS" or "meta" not in payload:
            raise ApiError(f"scheme {scheme_code}: unexpected response {str(payload)[:200]}")
        return payload


def parse_nav_rows(payload: dict) -> list[tuple]:
    """API data list -> [(date, nav)] oldest first. Drops bad dates and NAVs that are missing / <= 0."""
    rows, bad = {}, 0
    for item in payload.get("data", []):
        try:
            d = datetime.strptime(item["date"], "%d-%m-%Y").date()
            nav = float(item["nav"])
        except (KeyError, ValueError, TypeError):
            bad += 1
            continue
        if nav <= 0:
            bad += 1
            continue
        rows[d] = nav  # duplicate date -> keep one
    if bad:
        log.info("scheme %s: dropped %d bad NAV rows", payload.get("meta", {}).get("scheme_code"), bad)
    return sorted(rows.items())
