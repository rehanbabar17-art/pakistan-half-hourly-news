#!/usr/bin/env python3
"""
MCB / iSave MUFAP Daily NAV Watcher Module -> ntfy.sh

Scrapes https://www.mufap.com.pk/Industry/IndustryStatDaily?tab=1 (with MUFAP
tab=3 and Behtari MUFAP-synced fallbacks) after 6:00 PM PKT on weekdays
(skipping Saturday and Sunday, and stopping for the day once all 5 funds are
updated for today's PKT date).

Tracked MCB / iSave mutual funds:
  1. Islamic Income Fund            (Alhamra Islamic Income Fund)
  2. Islamic Stock Fund             (Alhamra Islamic Stock Fund)
  3. Daily Dividend Fund            (Alhamra Daily Dividend Fund)
  4. Cash Management Optimizer Fund (Alhamra Cash Management Optimizer)
  5. ISLAMIC ENERGY FUND            (Alhamra Islamic Energy Fund)

Whenever a tracked fund publishes a Validity Date matching today's date in
Pakistan Standard Time (PKT, UTC+5), sends an ntfy notification to
`isave-funds-mcb-38keg3pdqgddr37ijhtt7jyn` (overridable via `MUFAP_NTFY_TOPIC`)
and records it in `seen_mufap_nav.json` + syncs against 72h ntfy topic history.

Usage:
    MUFAP_NTFY_TOPIC=isave-funds-mcb-38keg3pdqgddr37ijhtt7jyn python3 scripts/fetch_mufap_nav.py
"""

from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import random
import re
import shutil
import subprocess
import sys
import time
from typing import Any
import urllib.error
import urllib.request

try:
    import requests  # type: ignore
except ImportError:  # pragma: no cover - stdlib fallback when requests isn't installed
    requests = None

try:
    from curl_cffi import requests as cf_requests  # type: ignore
except ImportError:  # pragma: no cover - optional fallback during offline unit tests
    cf_requests = None


# ─── Configuration ────────────────────────────────────────────────────────────

MUFAP_URL = (
    os.getenv("MUFAP_URL")
    or "https://www.mufap.com.pk/Industry/IndustryStatDaily?tab=1"
).strip()
MUFAP_FALLBACK_URL = (
    os.getenv("MUFAP_FALLBACK_URL")
    or "https://www.mufap.com.pk/Industry/IndustryStatDaily?tab=3"
).strip()
MCB_FUND_PRICES_URL = (
    os.getenv("MCB_FUND_PRICES_URL")
    or "https://www.mcbfunds.com/fund-prices/"
).strip()
HBL_FUND_PRICES_URL = (
    os.getenv("HBL_FUND_PRICES_URL")
    or "https://www.hblasset.com/fund-prices/"
).strip()
DEFAULT_MUFAP_NTFY_TOPIC = "isave-funds-mcb-38keg3pdqgddr37ijhtt7jyn"
MUFAP_NTFY_TOPIC = (os.getenv("MUFAP_NTFY_TOPIC") or DEFAULT_MUFAP_NTFY_TOPIC).strip()
NTFY_SERVER = (os.getenv("NTFY_SERVER") or "https://ntfy.sh").strip().rstrip("/")
STATE_FILE = Path(__file__).resolve().parent.parent / "seen_mufap_nav.json"
TRACKED_FUNDS_FILE = Path(
    (os.getenv("MUFAP_TRACKED_FUNDS_FILE") or "").strip()
    or str(Path(__file__).resolve().parent.parent / "tracked_funds.json")
)
TRACKED_FUNDS_URL = (os.getenv("MUFAP_TRACKED_FUNDS_URL") or "").strip()

PKT = timezone(timedelta(hours=5))
MIN_CHECK_HOUR_PKT = 18  # 6:00 PM PKT
WEEKEND_WEEKDAYS = (5, 6)  # Saturday (5) and Sunday (6)

SEEN_RETENTION_DAYS = 14
NTFY_SYNC_HOURS = 72
FETCH_ATTEMPTS = max(1, int(os.getenv("MUFAP_FETCH_ATTEMPTS") or "2"))
FETCH_TIMEOUT = max(4, int(os.getenv("MUFAP_FETCH_TIMEOUT") or "8"))
BEHTARI_BASE_URL = (
    os.getenv("MUFAP_BEHTARI_BASE_URL") or "https://behtari.com/mutual-funds"
).strip().rstrip("/")
DEFAULT_CC_MONITOR_DISPATCH_URL = (
    "https://api.github.com/repos/rehanbabar17-art/cc-statement-monitor/"
    "actions/workflows/statement-monitor.yml/dispatches"
)
CC_MONITOR_DISPATCH_URL = (
    os.getenv("CC_MONITOR_DISPATCH_URL") or DEFAULT_CC_MONITOR_DISPATCH_URL
).strip()
CC_MONITOR_DISPATCH_REF = (os.getenv("CC_MONITOR_DISPATCH_REF") or "main").strip()
CC_MONITOR_DISPATCH_TOKEN = (os.getenv("CC_MONITOR_DISPATCH_TOKEN") or "").strip()
CC_MONITOR_STATE_PREFIX = "__cc_monitor_dispatched__"


# ─── Target MCB / iSave Funds ─────────────────────────────────────────────────

DEFAULT_TARGET_FUNDS: list[dict[str, Any]] = [
    {
        "key": "islamic_income",
        "user_label": "Islamic Income Fund",
        "canonical_name": "Alhamra Islamic Income Fund",
        "fund_id": "12737",
        "behtari_slug": "alhamra-islamic-income-fund",
        "amc_filter": "mcb",
        "aliases": (
            "alhamra islamic income fund",
            "alhamra islamic income",
            "mcb islamic income fund",
        ),
    },
    {
        "key": "islamic_stock",
        "user_label": "Islamic Stock Fund",
        "canonical_name": "Alhamra Islamic Stock Fund",
        "fund_id": "12733",
        "behtari_slug": "alhamra-islamic-stock-fund",
        "amc_filter": "mcb",
        "aliases": (
            "alhamra islamic stock fund",
            "alhamra islamic stock",
            "mcb islamic stock fund",
        ),
    },
    {
        "key": "daily_dividend",
        "user_label": "Daily Dividend Fund",
        "canonical_name": "Alhamra Daily Dividend Fund",
        "fund_id": "12743",
        "behtari_slug": "alhamra-daily-dividend-fund",
        "amc_filter": "mcb",
        "aliases": (
            "alhamra daily dividend fund",
            "alhamra daily dividend",
            "mcb daily dividend fund",
        ),
    },
    {
        "key": "cash_management_optimizer",
        "user_label": "Cash Management Optimizer Fund",
        "canonical_name": "Alhamra Cash Management Optimizer",
        "fund_id": "",
        "behtari_slug": "alhamra-cash-management-optimizer",
        "amc_filter": "mcb",
        "aliases": (
            "alhamra cash management optimizer",
            "alhamra cash management optimizer fund",
        ),
    },
    {
        "key": "islamic_energy",
        "user_label": "ISLAMIC ENERGY FUND",
        "canonical_name": "Alhamra Islamic Energy Fund",
        "fund_id": "15173",
        "behtari_slug": "alhamra-islamic-energy-fund",
        "amc_filter": "mcb",
        "fund_type": "mutual",
        "aliases": (
            "alhamra islamic energy fund",
            "alhamra islamic energy",
            "mcb islamic energy fund",
        ),
    },
    {
        "key": "hbl_ipf_esf",
        "user_label": "HBL IPF-EQUITY SUB FUND (HBLIPF-ESF)",
        "canonical_name": "HBL Islamic Pension Fund - Equity Sub-Fund",
        "fund_id": "",
        "behtari_slug": "hbl-islamic-pension-fund-equity-sub-fund",
        "amc_filter": "hbl",
        "fund_type": "pension",
        "aliases": (
            "hbl islamic pension fund equity sub fund",
            "hbl ipf equity sub fund",
            "hblipf esf",
            "hbl ipf esf",
        ),
    },
    {
        "key": "hbl_ipf_dsf",
        "user_label": "HBL IPF-DEBT SUB FUND (HBLIPF-DSF)",
        "canonical_name": "HBL Islamic Pension Fund - Debt Sub-Fund",
        "fund_id": "",
        "behtari_slug": "hbl-islamic-pension-fund-debt-sub-fund",
        "amc_filter": "hbl",
        "fund_type": "pension",
        "aliases": (
            "hbl islamic pension fund debt sub fund",
            "hbl ipf debt sub fund",
            "hblipf dsf",
            "hbl ipf dsf",
        ),
    },
    {
        "key": "hbl_ipf_mmsf",
        "user_label": "HBL IPF-MONEY MARKET SUB FUND (HBLIPF-MMSF)",
        "canonical_name": "HBL Islamic Pension Fund - Money Market Sub-Fund",
        "fund_id": "",
        "behtari_slug": "hbl-islamic-pension-fund-money-market-sub-fund",
        "amc_filter": "hbl",
        "fund_type": "pension",
        "aliases": (
            "hbl islamic pension fund money market sub fund",
            "hbl ipf money market sub fund",
            "hblipf mmsf",
            "hbl ipf mmsf",
        ),
    },
]


def _normalize_fund_name(name: str) -> str:
    clean = (name or "").strip().lower()
    # Strip optional ticker codes in parentheses such as "(ALHIIF)" while
    # preserving meaningful multi-word plan names such as "(Dividend Strategy Plan)".
    clean = re.sub(r"\([a-z0-9]{2,10}\)", " ", clean)
    clean = re.sub(r"[^a-z0-9]+", " ", clean)
    return " ".join(clean.split())


def _slugify_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (text or "").strip().lower()).strip("_") or "custom_fund"


def _slugify_behtari(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").strip().lower()).strip("-")


def _normalize_target_fund(raw: dict[str, Any]) -> dict[str, Any]:
    canonical_name = str(raw.get("canonical_name") or raw.get("canonicalName") or "").strip()
    user_label = str(raw.get("user_label") or raw.get("userLabel") or canonical_name).strip()
    key = str(raw.get("key") or _slugify_key(canonical_name)).strip()
    fund_id = str(raw.get("fund_id") or raw.get("fundId") or "").strip()
    behtari_slug = str(
        raw.get("behtari_slug") or raw.get("behtariSlug") or _slugify_behtari(canonical_name)
    ).strip()
    amc_filter = str(raw.get("amc_filter") or raw.get("amcFilter") or "").strip().lower()

    raw_aliases = raw.get("aliases") or []
    alias_list: list[str] = []
    norm_canon = _normalize_fund_name(canonical_name)
    if norm_canon:
        alias_list.append(norm_canon)
    for item in raw_aliases:
        norm_a = _normalize_fund_name(str(item))
        if norm_a and norm_a not in alias_list:
            alias_list.append(norm_a)

    return {
        "key": key,
        "user_label": user_label,
        "canonical_name": canonical_name,
        "fund_id": fund_id,
        "behtari_slug": behtari_slug,
        "amc_filter": amc_filter,
        "aliases": tuple(alias_list),
    }


TARGET_FUNDS: list[dict[str, Any]] = [
    _normalize_target_fund(item) for item in DEFAULT_TARGET_FUNDS
]
_TARGET_BY_KEY: dict[str, dict[str, Any]] = {}
_TARGET_BY_FUND_ID: dict[str, dict[str, Any]] = {}


def set_target_funds(funds: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Replace active module-level TARGET_FUNDS lookup tables cleanly."""
    global TARGET_FUNDS, _TARGET_BY_KEY, _TARGET_BY_FUND_ID
    normalized = [
        _normalize_target_fund(item)
        for item in funds
        if isinstance(item, dict) and (item.get("canonical_name") or item.get("canonicalName"))
    ]
    TARGET_FUNDS = normalized
    _TARGET_BY_KEY = {item["key"]: item for item in TARGET_FUNDS}
    _TARGET_BY_FUND_ID = {
        item["fund_id"]: item for item in TARGET_FUNDS if item.get("fund_id")
    }
    return TARGET_FUNDS


def _load_tracked_funds_from_disk(funds_file: Path = TRACKED_FUNDS_FILE) -> list[dict[str, Any]]:
    if funds_file.exists():
        try:
            data = json.loads(funds_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("funds"), list):
                data = data["funds"]
            if isinstance(data, list) and data:
                return [_normalize_target_fund(item) for item in data if isinstance(item, dict)]
        except Exception as exc:
            print(f"  ⚠  Failed reading {funds_file}: {exc}", file=sys.stderr)
    return [_normalize_target_fund(item) for item in DEFAULT_TARGET_FUNDS]


def load_tracked_funds(
    funds_file: Path = TRACKED_FUNDS_FILE,
    remote_url: str = TRACKED_FUNDS_URL,
) -> list[dict[str, Any]]:
    """Load tracked funds from remote URL (if configured), tracked_funds.json, or defaults."""
    if remote_url and os.getenv("MUFAP_TEST_MODE") != "1":
        try:
            status_code, body = _http_get_text(remote_url, timeout=(4, 8))
            if status_code == 200:
                payload = json.loads(body)
                items = payload.get("funds") if isinstance(payload, dict) else payload
                if isinstance(items, list) and items:
                    return set_target_funds(items)
        except Exception as exc:
            print(f"  ⚠  Remote tracked funds fetch failed ({exc}); using local config.", file=sys.stderr)
    return set_target_funds(_load_tracked_funds_from_disk(funds_file))


def save_tracked_funds(
    funds: list[dict[str, Any]],
    funds_file: Path = TRACKED_FUNDS_FILE,
) -> list[dict[str, Any]]:
    """Persist tracked funds to JSON and refresh active TARGET_FUNDS."""
    normalized = set_target_funds(funds)
    serializable = [
        {
            "key": item["key"],
            "user_label": item["user_label"],
            "canonical_name": item["canonical_name"],
            "fund_id": item["fund_id"],
            "behtari_slug": item["behtari_slug"],
            "amc_filter": item.get("amc_filter", ""),
            "aliases": list(item["aliases"]),
        }
        for item in normalized
    ]
    funds_file.write_text(json.dumps(serializable, indent=2) + "\n", encoding="utf-8")
    return normalized


def _find_fund_index(funds: list[dict[str, Any]], identifier: str) -> int:
    ident_raw = (identifier or "").strip().lower()
    ident_norm = _normalize_fund_name(identifier)
    for idx, fund in enumerate(funds):
        if (
            fund["key"].lower() == ident_raw
            or fund["canonical_name"].lower() == ident_raw
            or fund["user_label"].lower() == ident_raw
            or (ident_norm and ident_norm in fund["aliases"])
        ):
            return idx
    return -1


def add_tracked_fund(
    canonical_name: str,
    *,
    user_label: str = "",
    fund_id: str = "",
    behtari_slug: str = "",
    amc_filter: str = "",
    aliases: list[str] | tuple[str, ...] | None = None,
    funds_file: Path = TRACKED_FUNDS_FILE,
) -> dict[str, Any]:
    clean_name = canonical_name.strip()
    if not clean_name:
        raise ValueError("Fund name cannot be empty.")

    funds = _load_tracked_funds_from_disk(funds_file)
    if _find_fund_index(funds, clean_name) >= 0:
        raise ValueError(f"Fund '{clean_name}' is already tracked.")

    base_key = _slugify_key(clean_name)
    key = base_key
    suffix = 2
    existing_keys = {f["key"] for f in funds}
    while key in existing_keys:
        key = f"{base_key}_{suffix}"
        suffix += 1

    new_fund = _normalize_target_fund(
        {
            "key": key,
            "user_label": (user_label or clean_name).strip(),
            "canonical_name": clean_name,
            "fund_id": fund_id.strip(),
            "behtari_slug": behtari_slug.strip() or _slugify_behtari(clean_name),
            "amc_filter": amc_filter.strip().lower(),
            "aliases": list(aliases) if aliases else [_normalize_fund_name(clean_name)],
        }
    )
    funds.append(new_fund)
    save_tracked_funds(funds, funds_file=funds_file)
    return new_fund


def update_tracked_fund(
    identifier: str,
    *,
    canonical_name: str | None = None,
    user_label: str | None = None,
    fund_id: str | None = None,
    behtari_slug: str | None = None,
    amc_filter: str | None = None,
    aliases: list[str] | tuple[str, ...] | None = None,
    funds_file: Path = TRACKED_FUNDS_FILE,
) -> dict[str, Any]:
    funds = _load_tracked_funds_from_disk(funds_file)
    idx = _find_fund_index(funds, identifier)
    if idx < 0:
        raise KeyError(f"Tracked fund '{identifier}' not found.")

    current = dict(funds[idx])
    old_norm = _normalize_fund_name(current["canonical_name"])
    if canonical_name is not None and canonical_name.strip():
        new_canon = canonical_name.strip()
        current["canonical_name"] = new_canon
        if not behtari_slug and current.get("behtari_slug") == _slugify_behtari(
            funds[idx]["canonical_name"]
        ):
            current["behtari_slug"] = _slugify_behtari(new_canon)
        if aliases is None:
            filtered_aliases = [a for a in current.get("aliases", ()) if a != old_norm]
            current["aliases"] = [_normalize_fund_name(new_canon), *filtered_aliases]
    if user_label is not None and user_label.strip():
        current["user_label"] = user_label.strip()
    if fund_id is not None:
        current["fund_id"] = fund_id.strip()
    if behtari_slug is not None and behtari_slug.strip():
        current["behtari_slug"] = behtari_slug.strip()
    if amc_filter is not None:
        current["amc_filter"] = amc_filter.strip().lower()
    if aliases is not None:
        current["aliases"] = list(aliases)

    updated = _normalize_target_fund(current)
    funds[idx] = updated
    save_tracked_funds(funds, funds_file=funds_file)
    return updated


def delete_tracked_fund(
    identifier: str,
    funds_file: Path = TRACKED_FUNDS_FILE,
) -> dict[str, Any]:
    funds = _load_tracked_funds_from_disk(funds_file)
    idx = _find_fund_index(funds, identifier)
    if idx < 0:
        raise KeyError(f"Tracked fund '{identifier}' not found.")
    removed = funds.pop(idx)
    save_tracked_funds(funds, funds_file=funds_file)
    return removed


set_target_funds(_load_tracked_funds_from_disk(TRACKED_FUNDS_FILE))


def match_target_fund(
    fund_name: str,
    amc: str = "",
    fund_id: str = "",
    target_funds: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Match a MUFAP table row against tracked funds, honoring per-fund AMC constraints."""
    funds = target_funds if target_funds is not None else TARGET_FUNDS
    norm_name = _normalize_fund_name(fund_name)
    amc_lower = (amc or "").strip().lower()

    def _amc_allowed(target: dict[str, Any]) -> bool:
        req_amc = (target.get("amc_filter") or "").strip().lower()
        if not req_amc or not amc_lower:
            return True
        if req_amc in amc_lower:
            return True
        if req_amc == "mcb" and norm_name.startswith(("alhamra ", "mcb ")):
            return True
        return False

    clean_id = (fund_id or "").strip()
    if clean_id:
        for candidate in funds:
            if candidate.get("fund_id") == clean_id and _amc_allowed(candidate):
                if not norm_name or norm_name in candidate["aliases"]:
                    return candidate

    if not norm_name:
        return None

    for target in funds:
        if norm_name in target["aliases"] and _amc_allowed(target):
            return target
    return None


# ─── Date & Number Parsing ────────────────────────────────────────────────────

_MONTH_DATE_FORMATS = (
    "%b %d, %Y",
    "%B %d, %Y",
    "%b %d %Y",
    "%B %d %Y",
    "%d-%b-%Y",
    "%d %b %Y",
    "%d-%B-%Y",
    "%d %B %Y",
    "%Y-%m-%d",
    "%d/%m/%Y",
    "%d-%m-%Y",
    "%m/%d/%Y",
)


def parse_mufap_date(raw: str) -> date | None:
    """Parse MUFAP's date strings (e.g. 'Dec 16, 2026', '16-Dec-2026', '2026-12-16')."""
    text = " ".join((raw or "").replace("\xa0", " ").split()).strip()
    if not text:
        return None
    # Strip optional time portion if present (e.g. "Dec 16, 2026 00:00:00")
    text_date_only = re.sub(r"\s+\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AP]M)?$", "", text, flags=re.I)

    for candidate in (text_date_only, text):
        for fmt in _MONTH_DATE_FORMATS:
            try:
                return datetime.strptime(candidate, fmt).date()
            except ValueError:
                continue
    return None


def parse_float(raw: str) -> float | None:
    text = (raw or "").replace(",", "").replace("Rs.", "").replace("PKR", "").strip()
    if not text or text in ("-", "--", "N/A", "NA"):
        return None
    m = re.search(r"-?\d+(?:\.\d+)?", text)
    if not m:
        return None
    try:
        return float(m.group(0))
    except ValueError:
        return None


def format_nav_value(nav: float, raw_text: str = "") -> str:
    """Preserve MUFAP's 4-decimal precision cleanly when formatting NAV/prices."""
    cleaned = (raw_text or "").replace(",", "").strip()
    if re.fullmatch(r"\d+(?:\.\d+)?", cleaned):
        if "." in cleaned:
            frac_len = len(cleaned.split(".", 1)[1])
            return f"{nav:,.{max(2, min(4, frac_len))}f}"
    return f"{nav:,.4f}"


# ─── HTML Table Extraction ────────────────────────────────────────────────────

class _MufapTableParser(HTMLParser):
    """Lightweight stdlib HTML table parser capturing cell text, <th> headers, and FundDetail links."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._tables: list[dict[str, Any]] = []
        self._cur_table: dict[str, Any] | None = None
        self._in_thead = False
        self._cur_row_cells: list[dict[str, Any]] | None = None
        self._cur_row_is_header = False
        self._cur_row_class = ""
        self._cur_cell_parts: list[str] | None = None
        self._cur_cell_is_th = False
        self._cur_cell_fund_id = ""
        self._cur_cell_link_text = ""
        self._in_fund_link = False
        self._fund_link_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}

        if tag == "table":
            self._cur_table = {"headers": [], "rows": []}
        elif self._cur_table is None:
            return
        elif tag == "thead":
            self._in_thead = True
        elif tag == "tr":
            self._cur_row_cells = []
            self._cur_row_is_header = self._in_thead
            self._cur_row_class = attr_map.get("class", "")
        elif tag in ("th", "td") and self._cur_row_cells is not None:
            self._cur_cell_parts = []
            self._cur_cell_is_th = tag == "th"
            if tag == "th":
                self._cur_row_is_header = True
            self._cur_cell_fund_id = ""
            self._cur_cell_link_text = ""
        elif tag == "a" and self._cur_cell_parts is not None:
            href = attr_map.get("href", "")
            m = re.search(r"FundDetail\?FundID=(\d+)", href, re.IGNORECASE)
            if m:
                self._cur_cell_fund_id = m.group(1)
                self._in_fund_link = True
                self._fund_link_parts = []

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if self._cur_table is None:
            return
        if tag == "a" and self._in_fund_link:
            self._in_fund_link = False
            self._cur_cell_link_text = " ".join("".join(self._fund_link_parts).split())
        elif tag in ("th", "td") and self._cur_cell_parts is not None and self._cur_row_cells is not None:
            text = " ".join("".join(self._cur_cell_parts).split())
            self._cur_row_cells.append(
                {
                    "text": text,
                    "is_th": self._cur_cell_is_th,
                    "fund_id": self._cur_cell_fund_id,
                    "link_text": self._cur_cell_link_text,
                }
            )
            self._cur_cell_parts = None
        elif tag == "tr" and self._cur_row_cells is not None:
            if self._cur_row_cells:
                if self._cur_row_is_header and all(c["is_th"] for c in self._cur_row_cells):
                    self._cur_table["headers"].append([c["text"] for c in self._cur_row_cells])
                else:
                    self._cur_table["rows"].append(
                        {
                            "row_class": self._cur_row_class,
                            "cells": self._cur_row_cells,
                        }
                    )
            self._cur_row_cells = None
            self._cur_row_is_header = False
            self._cur_row_class = ""
        elif tag == "thead":
            self._in_thead = False
        elif tag == "table":
            if self._cur_table["rows"]:
                self._tables.append(self._cur_table)
            self._cur_table = None

    def handle_data(self, data: str) -> None:
        if self._cur_cell_parts is not None:
            self._cur_cell_parts.append(data)
        if self._in_fund_link:
            self._fund_link_parts.append(data)

    @property
    def tables(self) -> list[dict[str, Any]]:
        return self._tables


def _map_header_indices(header_rows: list[list[str]]) -> dict[str, int]:
    """Map semantic MUFAP column roles from the table's <thead> header row(s)."""
    if not header_rows:
        return {}

    # Pick the header row that has the most columns / descriptive fund column names
    best = max(header_rows, key=lambda r: (any("fund" in c.lower() for c in r), len(r)))
    col_map: dict[str, int] = {}

    for idx, raw_hdr in enumerate(best):
        hdr = " ".join(raw_hdr.lower().split())
        if not hdr:
            continue
        if "amc" in hdr or "asset management" in hdr:
            col_map.setdefault("amc", idx)
        elif "fund" in hdr and "sector" not in hdr and "category" not in hdr:
            col_map.setdefault("fund", idx)
        elif "category" in hdr:
            col_map.setdefault("category", idx)
        elif "validity" in hdr or "nav date" in hdr or "applicable" in hdr or (
            "date" in hdr and "inception" not in hdr
        ):
            col_map.setdefault("validity_date", idx)
        elif hdr in ("nav", "nav (rs.)", "nav (pkr)") or (
            "nav" in hdr and "ex-nav" not in hdr and "date" not in hdr
        ):
            col_map.setdefault("nav", idx)
        elif "offer" in hdr or "sale" in hdr:
            col_map.setdefault("offer_price", idx)
        elif "repurchase" in hdr or "redemption" in hdr:
            col_map.setdefault("repurchase_price", idx)
        elif hdr in ("ytd", "ytd %", "ytd (%)"):
            col_map.setdefault("ytd", idx)
        elif hdr in ("mtd", "mtd %", "mtd (%)"):
            col_map.setdefault("mtd", idx)
        elif hdr in ("1 day", "1 day %", "1 day (%)", "1d"):
            col_map.setdefault("one_day", idx)

    return col_map


def parse_mufap_html(
    html: str,
    default_amc: str = "",
    source_label: str = "",
    source_url: str = "",
) -> list[dict[str, Any]]:
    """
    Parse MUFAP IndustryStatDaily or AMC Fund Prices HTML into normalized fund NAV row dicts.
    Works across MUFAP tab=1/tab=3 as well as HBL and MCB official fund-prices tables
    by resolving <thead>/<th> headers dynamically and falling back to cell heuristics.
    """
    if not html:
        return []

    parser = _MufapTableParser()
    parser.feed(html)
    parser.close()

    records: list[dict[str, Any]] = []
    for table in parser.tables:
        col_map = _map_header_indices(table["headers"])
        for row in table["rows"]:
            cells = row["cells"]
            texts = [c["text"] for c in cells]

            # Skip nested layout or empty rows
            if len(cells) < 4:
                continue

            fund_id = ""
            link_name = ""
            for c in cells:
                if c["fund_id"]:
                    fund_id = c["fund_id"]
                    if c["link_text"]:
                        link_name = c["link_text"]
                    break

            def _cell(role: str) -> str:
                idx = col_map.get(role)
                if idx is not None and 0 <= idx < len(texts):
                    return texts[idx]
                return ""

            fund_name = link_name or _cell("fund")
            if not fund_name:
                continue

            amc = _cell("amc") or default_amc
            category = _cell("category")
            offer_raw = _cell("offer_price")
            repurchase_raw = _cell("repurchase_price")
            nav_raw = _cell("nav") or repurchase_raw

            validity_raw = _cell("validity_date")
            validity_dt = parse_mufap_date(validity_raw)

            # Heuristic date fallback if headers were missing/unmatched:
            # take the latest non-inception valid date found in the row's cells.
            if validity_dt is None:
                found_dates: list[tuple[date, str]] = []
                for idx, txt in enumerate(texts):
                    if col_map.get("fund") == idx:
                        continue
                    parsed = parse_mufap_date(txt)
                    if parsed is not None:
                        found_dates.append((parsed, txt))
                if found_dates:
                    # Validity date is always >= Inception date
                    validity_dt, validity_raw = max(found_dates, key=lambda pair: pair[0])

            nav_val = parse_float(nav_raw)
            offer_val = parse_float(offer_raw)
            repurchase_val = parse_float(repurchase_raw)

            if nav_val is None or nav_val <= 0:
                continue

            records.append(
                {
                    "fund_id": fund_id,
                    "fund_name": fund_name,
                    "amc": amc,
                    "category": category,
                    "nav": nav_val,
                    "nav_raw": nav_raw,
                    "offer_price": offer_val,
                    "offer_raw": offer_raw,
                    "repurchase_price": repurchase_val,
                    "repurchase_raw": repurchase_raw,
                    "ytd": _cell("ytd"),
                    "mtd": _cell("mtd"),
                    "one_day": _cell("one_day"),
                    "validity_date": validity_dt,
                    "validity_raw": validity_raw,
                    "source_label": source_label,
                    "source_url": source_url,
                }
            )

    return records


# ─── MUFAP Fetcher (Cloudflare TLS Fingerprint Bypass) ────────────────────────

def _looks_like_valid_mufap_html(html: str) -> bool:
    if not html or len(html) < 500:
        return False
    lower = html.lower()
    if "cf-mitigated" in lower or "just a moment..." in lower or "challenge-platform" in lower:
        return False
    return (
        "funddetail?fundid=" in lower
        or "fund-block" in lower
        or "<table" in lower
        or "alhamra" in lower
        or "hbl islamic pension" in lower
    )


def _fetch_via_curl_cffi(url: str) -> str:
    if cf_requests is None:
        raise RuntimeError("curl_cffi is not installed")

    # Firefox impersonation is essential against Cloudflare on datacenter IPs;
    # keep Safari as an alternate fingerprint if Firefox encounters transient 403s.
    profiles = ["firefox133", "firefox", "firefox135", "safari18_0", "firefox133", "firefox"]
    last_err = "unknown error"

    for attempt in range(1, FETCH_ATTEMPTS + 1):
        if attempt > 1:
            time.sleep(min(2.0, attempt * 1.0))
        impersonate = profiles[(attempt - 1) % len(profiles)]
        try:
            resp = cf_requests.get(
                url,
                impersonate=impersonate,
                timeout=FETCH_TIMEOUT,
                headers={
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "en-US,en;q=0.9",
                    "Cache-Control": "no-cache",
                },
            )
            if resp.status_code == 200 and _looks_like_valid_mufap_html(resp.text):
                print(
                    f"  ✔ Fetched {url} via curl_cffi ({impersonate}) on attempt {attempt}/{FETCH_ATTEMPTS}"
                )
                return resp.text
            last_err = f"HTTP {resp.status_code} ({impersonate})"
            print(f"  ▸ Attempt {attempt}/{FETCH_ATTEMPTS} via {impersonate}: {last_err}")
        except Exception as exc:
            last_err = f"{impersonate}: {exc}"
            print(f"  ▸ Attempt {attempt}/{FETCH_ATTEMPTS} failed: {last_err}")

    raise RuntimeError(f"curl_cffi blocked on all {FETCH_ATTEMPTS} attempts ({last_err})")


def _fetch_via_got_scraping(url: str) -> str:
    """Optional Node `got-scraping` Firefox TLS fallback when available on runner."""
    node_bin = shutil.which("node")
    if not node_bin:
        raise RuntimeError("node binary not found for got-scraping fallback")

    helper_dir = (os.getenv("MUFAP_GOT_SCRAPING_DIR") or "/tmp/mufap_node").strip()
    mod_path = Path(helper_dir) / "node_modules" / "got-scraping" / "dist" / "index.js"
    if not mod_path.exists():
        raise RuntimeError(f"got-scraping not installed at {mod_path}")

    js = f"""
import {{ gotScraping }} from {json.dumps(str(mod_path))};
const url = {json.dumps(url)};
const maxAttempts = {FETCH_ATTEMPTS};
let lastStatus = 0;
for (let i = 1; i <= maxAttempts; i++) {{
  if (i > 1) await new Promise(r => setTimeout(r, Math.min(2000, i * 1000)));
  try {{
    const res = await gotScraping({{
      url,
      timeout: {{ request: {FETCH_TIMEOUT * 1000} }},
      retry: {{ limit: 0 }},
      headerGeneratorOptions: {{
        browsers: ['firefox'],
        devices: ['desktop'],
        operatingSystems: ['macos', 'windows'],
        locales: ['en-US'],
      }},
    }});
    lastStatus = res.statusCode;
    const body = res.body || '';
    if (res.statusCode === 200 && (body.includes('FundDetail') || body.includes('fund-block'))) {{
      process.stdout.write(body);
      process.exit(0);
    }}
  }} catch (err) {{
    console.error('got-scraping attempt ' + i + ' error:', err.message || err);
  }}
}}
console.error('got-scraping blocked with status ' + lastStatus);
process.exit(2);
"""
    proc = subprocess.run(
        [node_bin, "--input-type=module", "-e", js],
        capture_output=True,
        text=True,
        timeout=FETCH_ATTEMPTS * 20,
    )
    if proc.returncode == 0 and _looks_like_valid_mufap_html(proc.stdout):
        print(f"  ✔ Fetched {url} via got-scraping fallback")
        return proc.stdout
    raise RuntimeError(proc.stderr.strip() or f"got-scraping exited {proc.returncode}")


def _http_get_text(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: int | tuple[int, int] = 15,
) -> tuple[int, str]:
    if requests is not None:
        resp = requests.get(url, headers=headers, timeout=timeout)
        return resp.status_code, resp.text
    t_val = timeout[1] if isinstance(timeout, tuple) else timeout
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=t_val) as r:
            return r.status, r.read().decode("utf-8", errors="ignore")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="ignore") if exc.fp else ""
        return exc.code, body


def _http_post_bytes(
    url: str,
    data: bytes,
    headers: dict[str, str] | None = None,
    timeout: int = 15,
) -> int:
    if requests is not None:
        resp = requests.post(url, data=data, headers=headers, timeout=timeout)
        return resp.status_code
    req = urllib.request.Request(url, data=data, headers=headers or {}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status
    except urllib.error.HTTPError as exc:
        return exc.code


def fetch_mufap_html(url: str = MUFAP_URL) -> str:
    """Fetch MUFAP IndustryStatDaily HTML with Cloudflare-resilient strategies."""
    local_file = (os.getenv("MUFAP_HTML_FILE") or "").strip()
    if local_file:
        return Path(local_file).read_text(encoding="utf-8", errors="ignore")

    errors: list[str] = []

    if cf_requests is not None:
        try:
            return _fetch_via_curl_cffi(url)
        except Exception as exc:
            errors.append(str(exc))

    try:
        return _fetch_via_got_scraping(url)
    except Exception as exc:
        errors.append(str(exc))

    # Plain HTTP fallback (mostly useful when mocked in tests or unchallenged networks)
    try:
        status, body = _http_get_text(
            url,
            timeout=(5, FETCH_TIMEOUT),
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) "
                    "Gecko/20100101 Firefox/133.0"
                ),
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
        if status == 200 and _looks_like_valid_mufap_html(body):
            return body
        errors.append(f"http HTTP {status}")
    except Exception as exc:
        errors.append(f"http: {exc}")

    raise RuntimeError(" ; ".join(errors))


def _format_pct_fraction(val: Any) -> str:
    if isinstance(val, (int, float)):
        return f"{float(val) * 100.0:.2f}%"
    return ""


def parse_behtari_fund_html(html: str, target: dict[str, Any]) -> dict[str, Any] | None:
    """Extract MUFAP-synced NAV JSON payload embedded in a Behtari fund page."""
    if not html:
        return None
    normalized = html.replace('\\"', '"')
    for m in re.finditer(r'"(?:initialFund|fund)":(\{"id":)', normalized):
        try:
            obj, _ = json.JSONDecoder().raw_decode(normalized[m.start(1) :])
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        nav_raw_val = obj.get("nav")
        nav_dt_raw = str(obj.get("nav_dt") or "").strip()
        if not isinstance(nav_raw_val, (int, float)) or not nav_dt_raw:
            continue
        validity_dt = parse_mufap_date(nav_dt_raw)
        if validity_dt is None:
            continue
        nav_val = float(nav_raw_val)
        if nav_val <= 0:
            continue
        ret = obj.get("ret") if isinstance(obj.get("ret"), dict) else {}
        amc_obj = obj.get("amc") if isinstance(obj.get("amc"), dict) else {}
        amc_name = str(
            amc_obj.get("name")
            or (
                "HBL Asset Management Limited"
                if target.get("amc_filter") == "hbl"
                else "MCB Investment Management Limited"
                if target.get("amc_filter") == "mcb"
                else ""
            )
        )
        return {
            "fund_id": target.get("fund_id", ""),
            "fund_name": str(obj.get("name") or target["canonical_name"]),
            "amc": amc_name,
            "category": str(obj.get("type") or ""),
            "nav": nav_val,
            "nav_raw": f"{nav_val:.4f}",
            "offer_price": None,
            "offer_raw": "",
            "repurchase_price": None,
            "repurchase_raw": "",
            "ytd": _format_pct_fraction(ret.get("ytd")),
            "mtd": _format_pct_fraction(ret.get("mtd")),
            "one_day": _format_pct_fraction(ret.get("1d")),
            "validity_date": validity_dt,
            "validity_raw": nav_dt_raw,
        }
    return None


def parse_hbl_fund_prices_html(html: str) -> list[dict[str, Any]]:
    """Parse official HBL Asset Management fund-prices HTML tables."""
    return parse_mufap_html(
        html,
        default_amc="HBL Asset Management Limited",
        source_label="HBL Asset Management Fund Prices",
        source_url=HBL_FUND_PRICES_URL,
    )


def fetch_hbl_fund_prices(url: str = HBL_FUND_PRICES_URL) -> list[dict[str, Any]]:
    """Fetch primary official HBL Asset Management fund prices page."""
    local_file = (os.getenv("HBL_HTML_FILE") or "").strip()
    if local_file:
        html = Path(local_file).read_text(encoding="utf-8", errors="ignore")
        return parse_hbl_fund_prices_html(html)

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) "
            "Gecko/20100101 Firefox/133.0"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    try:
        status, body = _http_get_text(url, headers=headers, timeout=(5, 12))
        if status == 200 and _looks_like_valid_mufap_html(body):
            return parse_hbl_fund_prices_html(body)
    except Exception as exc:
        print(f"  ▸ HBL primary HTTP fetch note: {exc}")

    try:
        html = fetch_mufap_html(url)
        return parse_hbl_fund_prices_html(html)
    except Exception as exc:
        print(f"  ⚠  Primary HBL fund-prices fetch failed: {exc}", file=sys.stderr)
        return []


def parse_mcbfunds_html(
    html: str,
    targets: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Parse official MCB Funds (iSave) fund-prices HTML tables or structured text blocks."""
    rows = parse_mufap_html(
        html,
        default_amc="MCB Investment Management Limited",
        source_label="MCB Funds (iSave) Fund Prices",
        source_url=MCB_FUND_PRICES_URL,
    )
    if rows:
        return rows
    if not html:
        return []

    # Fallback text-block extraction if mcbfunds.com renders non-table cards/divs
    stripped = re.sub(r"<script\b[^>]*>.*?</script>", " ", html, flags=re.I | re.S)
    stripped = re.sub(r"<style\b[^>]*>.*?</style>", " ", stripped, flags=re.I | re.S)
    stripped = re.sub(r"</?(?:tr|td|th|div|p|li|br|h[1-6])[^>]*>", "\n", stripped, flags=re.I)
    stripped = re.sub(r"<[^>]+>", " ", stripped)
    lines = [" ".join(ln.split()) for ln in stripped.splitlines() if ln.strip()]

    mcb_targets = [
        t for t in (targets if targets is not None else TARGET_FUNDS)
        if (t.get("amc_filter") or "").lower() == "mcb"
    ]
    extracted: list[dict[str, Any]] = []
    for target in mcb_targets:
        aliases = set(target.get("aliases") or ())
        for idx, ln in enumerate(lines):
            if _normalize_fund_name(ln) not in aliases:
                continue
            window = lines[idx : idx + 8]
            v_dt = None
            v_raw = ""
            nums: list[tuple[float, str]] = []
            for cell in window[1:]:
                if v_dt is None:
                    d_parsed = parse_mufap_date(cell)
                    if d_parsed is not None:
                        v_dt = d_parsed
                        v_raw = cell
                        continue
                if "%" not in cell:
                    f_val = parse_float(cell)
                    if f_val is not None and f_val > 1.0:
                        nums.append((f_val, cell))
            if v_dt is not None and nums:
                nav_val, nav_raw = nums[-1]
                extracted.append(
                    {
                        "fund_id": target.get("fund_id", ""),
                        "fund_name": target["canonical_name"],
                        "amc": "MCB Investment Management Limited",
                        "category": "",
                        "nav": nav_val,
                        "nav_raw": nav_raw,
                        "offer_price": nums[0][0] if len(nums) >= 2 else None,
                        "offer_raw": nums[0][1] if len(nums) >= 2 else "",
                        "repurchase_price": nav_val,
                        "repurchase_raw": nav_raw,
                        "ytd": "",
                        "mtd": "",
                        "one_day": "",
                        "validity_date": v_dt,
                        "validity_raw": v_raw,
                        "source_label": "MCB Funds (iSave) Fund Prices",
                        "source_url": MCB_FUND_PRICES_URL,
                    }
                )
            break
    return extracted


def fetch_mcbfunds_prices(
    url: str = MCB_FUND_PRICES_URL,
    targets: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Fetch primary official MCB Funds (iSave) fund-prices page."""
    local_file = (os.getenv("MCB_HTML_FILE") or "").strip()
    if local_file:
        html = Path(local_file).read_text(encoding="utf-8", errors="ignore")
        return parse_mcbfunds_html(html, targets=targets)

    try:
        html = fetch_mufap_html(url)
        return parse_mcbfunds_html(html, targets=targets)
    except Exception as exc:
        print(f"  ⚠  Primary MCB fund-prices fetch blocked/failed: {exc}", file=sys.stderr)
        return []


def fetch_behtari_records(targets: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Fallback fetcher reading MUFAP-synced official NAVs from Behtari fund pages."""
    records: list[dict[str, Any]] = []
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) "
            "Gecko/20100101 Firefox/133.0"
        ),
        "Accept-Language": "en-US,en;q=0.9",
    }
    for target in (targets if targets is not None else TARGET_FUNDS):
        slug = target.get("behtari_slug")
        if not slug:
            continue
        url = f"{BEHTARI_BASE_URL}/{slug}"
        try:
            status, body = _http_get_text(url, headers=headers, timeout=(5, 20))
            if status != 200:
                print(f"  ▸ Behtari fallback HTTP {status} for {slug}")
                continue
            rec = parse_behtari_fund_html(body, target)
            if rec:
                records.append(rec)
        except Exception as exc:
            print(f"  ▸ Behtari fallback error for {slug}: {exc}")
    return records


# ─── Rolling Memory & ntfy History Backfill ──────────────────────────────────

def _make_state_key(target_key: str, validity_iso: str) -> str:
    return f"{target_key}:{validity_iso}"


def _prune_seen(seen: dict[str, Any], days: int = SEEN_RETENTION_DAYS) -> dict[str, Any]:
    cutoff = time.time() - days * 86_400
    pruned: dict[str, Any] = {}
    for k, v in seen.items():
        if isinstance(v, dict) and v.get("ts", 0) >= cutoff:
            pruned[k] = v
    return pruned


def _sync_seen_from_ntfy(seen: dict[str, Any]) -> dict[str, Any]:
    """Backfill recent notifications from ntfy topic history so cold-cache runs don't re-alert."""
    if not MUFAP_NTFY_TOPIC or os.getenv("MUFAP_TEST_MODE") == "1":
        return seen

    poll_url = f"{NTFY_SERVER}/{MUFAP_NTFY_TOPIC}/json?poll=1&since={NTFY_SYNC_HOURS}h"
    try:
        status_code, text_body = _http_get_text(poll_url, timeout=(3, 6))
        if status_code != 200:
            return seen
        for line in text_body.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except Exception:
                continue
            if item.get("event") != "message":
                continue

            msg = item.get("message") or ""
            title = item.get("title") or ""
            msg_ts = int(item.get("time") or time.time())
            combined = f"{title}\n{msg}"

            msg_pkt_date = datetime.fromtimestamp(msg_ts, tz=PKT).date()
            msg_pkt_iso = msg_pkt_date.isoformat()

            def _record_synced(target_obj: dict[str, Any], parsed_dt: date, nav_val: float) -> None:
                validity_iso = parsed_dt.isoformat()
                keys_to_sync = [validity_iso]
                if parsed_dt > msg_pkt_date:
                    keys_to_sync.append(msg_pkt_iso)
                for k_iso in keys_to_sync:
                    skey = _make_state_key(target_obj["key"], k_iso)
                    existing = seen.get(skey)
                    if not isinstance(existing, dict) or existing.get("ts", 0) < msg_ts:
                        seen[skey] = {
                            "fund_key": target_obj["key"],
                            "fund_name": target_obj["canonical_name"],
                            "validity_date": validity_iso,
                            "nav": nav_val,
                            "ts": msg_ts,
                        }

            # Format 1: Batched digest bullets ("• <Name>: Rs. 109.9869 (...) [Dec 21, 2026]")
            bullet_hits = 0
            for bm in re.finditer(
                r"^\s*[•*-]\s*(.+?):\s*(?:Rs\.?|PKR)?\s*([0-9,]+(?:\.\d+)?)[^\n]*?\[([^\]]+)\]",
                msg,
                re.MULTILINE | re.IGNORECASE,
            ):
                raw_name, raw_nav, raw_dt = bm.group(1).strip(), bm.group(2), bm.group(3).strip()
                parsed_dt = parse_mufap_date(raw_dt)
                nav_val = parse_float(raw_nav)
                if parsed_dt is None or nav_val is None or nav_val <= 0:
                    continue
                matched_target = match_target_fund(raw_name)
                if matched_target:
                    _record_synced(matched_target, parsed_dt, nav_val)
                    bullet_hits += 1

            if bullet_hits > 0:
                continue

            # Format 2: Legacy single-fund notification message
            matched_target = None
            combined_lower = combined.lower()
            for target in TARGET_FUNDS:
                candidates = (
                    target["canonical_name"].lower(),
                    *(a.lower() for a in target["aliases"]),
                    target["user_label"].lower(),
                )
                if any(c in combined_lower for c in candidates):
                    matched_target = target
                    break
            if not matched_target:
                continue

            m_date = re.search(r"Validity Date:\s*([^\n(]+)", msg, re.IGNORECASE)
            if not m_date:
                continue
            parsed_dt = parse_mufap_date(m_date.group(1))
            if parsed_dt is None:
                continue

            m_nav = re.search(r"NAV:\s*(?:Rs\.|PKR)?\s*([0-9,]+\.?\d*)", msg, re.IGNORECASE)
            nav_val = parse_float(m_nav.group(1)) if m_nav else None
            if nav_val is None:
                continue

            _record_synced(matched_target, parsed_dt, nav_val)
    except Exception as exc:
        print(f"  ⚠  MUFAP ntfy history sync skipped: {exc}", file=sys.stderr)
    return seen


def load_seen(state_file: Path = STATE_FILE) -> dict[str, Any]:
    seen: dict[str, Any] = {}
    if state_file.exists():
        try:
            seen = _prune_seen(json.loads(state_file.read_text(encoding="utf-8")))
        except Exception:
            seen = {}
    seen = _sync_seen_from_ntfy(seen)
    return _prune_seen(seen)


def save_seen(seen: dict[str, Any], state_file: Path = STATE_FILE) -> None:
    cleaned = _prune_seen(seen)
    state_file.write_text(json.dumps(cleaned, indent=2), encoding="utf-8")


def _find_previous_nav(target_key: str, today_iso: str, seen: dict[str, Any]) -> float | None:
    """Find the most recent previously recorded NAV strictly prior to today_iso."""
    candidates: list[tuple[str, float]] = []
    prefix = f"{target_key}:"
    for k, rec in seen.items():
        if not k.startswith(prefix) or not isinstance(rec, dict):
            continue
        vdate = rec.get("validity_date") or k.split(":", 1)[1]
        nav = rec.get("nav")
        if vdate < today_iso and isinstance(nav, (int, float)):
            candidates.append((vdate, float(nav)))
    if not candidates:
        return None
    return max(candidates, key=lambda item: item[0])[1]


def count_updated_funds_for_date(
    seen: dict[str, Any],
    target_date: date,
    target_funds: list[dict[str, Any]] | None = None,
) -> tuple[int, int]:
    """Return `(updated_count, total_tracked)` for `target_date`."""
    funds = target_funds if target_funds is not None else TARGET_FUNDS
    date_iso = target_date.isoformat()
    updated = 0
    for target in funds:
        rec = seen.get(_make_state_key(target["key"], date_iso))
        if isinstance(rec, dict) and isinstance(rec.get("nav"), (int, float)):
            updated += 1
    return updated, len(funds)


def are_all_funds_updated_for_date(
    seen: dict[str, Any],
    target_date: date,
    target_funds: list[dict[str, Any]] | None = None,
) -> bool:
    """Return True iff every tracked fund already has a recorded NAV for `target_date`."""
    updated, total = count_updated_funds_for_date(seen, target_date, target_funds=target_funds)
    return total > 0 and updated >= total


def evaluate_schedule_gate(
    seen: dict[str, Any],
    now_utc: datetime | None = None,
    force: bool = False,
) -> tuple[bool, str]:
    """
    Enforce PKT monitoring rules:
      1. Skip Saturday and Sunday (PKT).
      2. Only check for fund changes after 6:00 PM PKT (hour >= 18).
      3. Stop checking for the day once all 5 tracked funds have updated for today_pkt.
    """
    if force:
        return True, "Forced check enabled via MUFAP_FORCE_CHECK."

    ref_utc = now_utc or datetime.now(timezone.utc)
    if ref_utc.tzinfo is None:
        ref_utc = ref_utc.replace(tzinfo=timezone.utc)
    now_pkt = ref_utc.astimezone(PKT)

    if now_pkt.weekday() in WEEKEND_WEEKDAYS:
        return False, f"Skipping weekend ({now_pkt.strftime('%A')}) in PKT."

    if now_pkt.hour < MIN_CHECK_HOUR_PKT:
        return (
            False,
            f"Skipping before 6:00 PM PKT (current PKT time: {now_pkt.strftime('%I:%M %p')}).",
        )

    if are_all_funds_updated_for_date(seen, now_pkt.date()):
        return (
            False,
            f"All {len(TARGET_FUNDS)} funds already updated for {now_pkt.date().isoformat()} (PKT) — stopping checks for today.",
        )

    return True, "Schedule gate open."


# ─── PKT Today Evaluation & Notification ──────────────────────────────────────

def evaluate_fund_updates(
    parsed_rows: list[dict[str, Any]],
    seen: dict[str, Any],
    now_utc: datetime | None = None,
) -> list[dict[str, Any]]:
    """
    Filter parsed MUFAP rows down to the 5 MCB / iSave funds whose Validity Date
    matches today's date in PKT (UTC+5) and either haven't been notified today
    or had their NAV value updated/revised intraday for today.
    """
    ref_utc = now_utc or datetime.now(timezone.utc)
    if ref_utc.tzinfo is None:
        ref_utc = ref_utc.replace(tzinfo=timezone.utc)
    now_pkt = ref_utc.astimezone(PKT)
    today_pkt = now_pkt.date()
    today_iso = today_pkt.isoformat()

    matched_by_key: dict[str, dict[str, Any]] = {}
    for row in parsed_rows:
        target = match_target_fund(
            row.get("fund_name", ""),
            amc=row.get("amc", ""),
            fund_id=row.get("fund_id", ""),
        )
        if not target:
            continue
        key = target["key"]
        prev = matched_by_key.get(key)
        if prev is None:
            matched_by_key[key] = {**row, "target": target}
        else:
            prev_dt = prev.get("validity_date")
            cur_dt = row.get("validity_date")
            if cur_dt is not None and (prev_dt is None or cur_dt > prev_dt):
                matched_by_key[key] = {**row, "target": target}

    alerts: list[dict[str, Any]] = []
    for target in TARGET_FUNDS:
        row = matched_by_key.get(target["key"])
        if not row:
            continue

        validity_dt: date | None = row.get("validity_date")
        if validity_dt is None or validity_dt < today_pkt or (validity_dt - today_pkt).days > 4:
            continue

        nav_val = float(row["nav"])
        skey = _make_state_key(target["key"], today_iso)
        existing = seen.get(skey)

        if isinstance(existing, dict):
            prev_same_day_nav = existing.get("nav")
            if (
                isinstance(prev_same_day_nav, (int, float))
                and abs(float(prev_same_day_nav) - nav_val) <= 1e-6
            ):
                continue
            update_type = "UPDATED TODAY NAV"
            baseline_nav = (
                float(prev_same_day_nav)
                if isinstance(prev_same_day_nav, (int, float))
                else None
            )
        else:
            update_type = "NEW TODAY NAV"
            baseline_nav = _find_previous_nav(target["key"], today_iso, seen)

        alerts.append(
            {
                "target": target,
                "row": row,
                "validity_date": validity_dt,
                "validity_iso": validity_dt.isoformat(),
                "state_date_iso": today_iso,
                "update_type": update_type,
                "baseline_nav": baseline_nav,
                "checked_pkt": now_pkt,
            }
        )

    return alerts


def format_notification(
    alert: dict[str, Any],
    source_url: str = MUFAP_URL,
    updated_count: int | None = None,
    total_tracked: int | None = None,
    pending_names: list[str] | None = None,
) -> tuple[str, str]:
    """Return `(title, body)` for ntfy notification with leading X/total tracked summary."""
    target = alert["target"]
    row = alert["row"]
    validity_dt: date = alert["validity_date"]
    checked_pkt: datetime = alert["checked_pkt"]
    update_type: str = alert["update_type"]

    nav_val = float(row["nav"])
    nav_str = format_nav_value(nav_val, row.get("nav_raw", ""))
    pretty_date = validity_dt.strftime("%b %d, %Y")
    canonical_name = target["canonical_name"]
    user_label = target["user_label"]

    prefix = "UPDATED NAV" if update_type == "UPDATED TODAY NAV" else "NAV"
    title = f"{canonical_name} {prefix}: Rs. {nav_str} ({pretty_date})"
    if len(title) > 120:
        title = title[:117].rstrip() + "..."

    nav_line = f"NAV: Rs. {nav_str}"
    baseline = alert.get("baseline_nav")
    if isinstance(baseline, (int, float)) and baseline > 0:
        diff = nav_val - baseline
        pct = (diff / baseline) * 100.0
        if abs(diff) > 1e-6:
            nav_line += f" ({diff:+.4f} / {pct:+.2f}%)"

    total = total_tracked if total_tracked is not None else len(TARGET_FUNDS)
    lines: list[str] = []
    if updated_count is not None and total > 0:
        checked_pretty = checked_pkt.date().strftime("%b %d, %Y")
        lines.append(f"{updated_count}/{total} funds tracked updated ({checked_pretty} PKT)")
        lines.append("")

    lines.extend(
        [
            f"{canonical_name} ({user_label})",
            "",
            nav_line,
        ]
    )

    offer_val = row.get("offer_price")
    if isinstance(offer_val, (int, float)) and offer_val > 0:
        offer_str = format_nav_value(float(offer_val), row.get("offer_raw", ""))
        lines.append(f"Offer Price: Rs. {offer_str}")

    repurchase_val = row.get("repurchase_price")
    if (
        isinstance(repurchase_val, (int, float))
        and repurchase_val > 0
        and abs(float(repurchase_val) - nav_val) > 1e-6
    ):
        rep_str = format_nav_value(float(repurchase_val), row.get("repurchase_raw", ""))
        lines.append(f"Repurchase Price: Rs. {rep_str}")

    if row.get("category"):
        lines.append(f"Category: {row['category']}")

    perf_parts = []
    if row.get("one_day"):
        perf_parts.append(f"1D: {row['one_day']}")
    if row.get("mtd"):
        perf_parts.append(f"MTD: {row['mtd']}")
    if row.get("ytd"):
        perf_parts.append(f"YTD: {row['ytd']}")
    if perf_parts:
        lines.append(f"Returns: {' | '.join(perf_parts)}")

    effective_source = row.get("source_label") or "MUFAP Daily Industry Statistics"
    effective_link = row.get("source_url") or source_url
    lines.extend(
        [
            f"Validity Date: {pretty_date} (PKT)",
            f"Status: {update_type}",
        ]
    )
    if pending_names is not None:
        lines.append("")
        if pending_names:
            lines.append(f"Pending ({len(pending_names)}):")
            for pname in pending_names:
                lines.append(f"◦ {pname}")
        else:
            lines.append("Pending: None (all tracked funds updated)")
    lines.extend(
        [
            "",
            f"Checked: {checked_pkt.strftime('%b %d, %Y %I:%M %p PKT')}",
            f"Source: {effective_source}",
            f"Link: {effective_link}",
        ]
    )
    return title, "\n".join(lines)


def format_batch_notification(
    alerts: list[dict[str, Any]],
    source_url: str = MUFAP_URL,
    updated_count: int | None = None,
    total_tracked: int | None = None,
    pending_names: list[str] | None = None,
) -> tuple[str, str, str]:
    """
    Format one or more fund alerts from a single run into ONE ntfy message.
    Returns `(title, body, click_link)`.
    """
    if not alerts:
        raise ValueError("alerts must not be empty")

    if len(alerts) == 1:
        title, body = format_notification(
            alerts[0],
            source_url=source_url,
            updated_count=updated_count,
            total_tracked=total_tracked,
            pending_names=pending_names,
        )
        click_link = alerts[0]["row"].get("source_url") or source_url
        return title, body, click_link

    checked_pkt: datetime = alerts[0]["checked_pkt"]
    checked_pretty = checked_pkt.date().strftime("%b %d, %Y")
    total = total_tracked if total_tracked is not None else len(TARGET_FUNDS)
    upd = updated_count if updated_count is not None else len(alerts)

    title = f"{upd}/{total} Funds Updated ({len(alerts)} New) - {checked_pretty}"
    if len(title) > 120:
        title = title[:117].rstrip() + "..."

    lines: list[str] = [f"{upd}/{total} funds tracked updated ({checked_pretty} PKT)", ""]
    sources: list[str] = []
    source_links: list[str] = []

    for alert in alerts:
        target = alert["target"]
        row = alert["row"]
        validity_dt: date = alert["validity_date"]
        nav_val = float(row["nav"])
        nav_str = format_nav_value(nav_val, row.get("nav_raw", ""))
        pretty_date = validity_dt.strftime("%b %d, %Y")

        change_txt = ""
        baseline = alert.get("baseline_nav")
        if isinstance(baseline, (int, float)) and baseline > 0:
            diff = nav_val - float(baseline)
            pct = (diff / float(baseline)) * 100.0
            if abs(diff) > 1e-6:
                change_txt = f" ({diff:+.4f} / {pct:+.2f}%)"

        rev_tag = " [UPDATED]" if alert.get("update_type") == "UPDATED TODAY NAV" else ""
        lines.append(
            f"• {target['canonical_name']}: Rs. {nav_str}{change_txt} [{pretty_date}]{rev_tag}"
        )

        src_label = row.get("source_label") or "MUFAP Daily Industry Statistics"
        if src_label not in sources:
            sources.append(src_label)
        src_link = row.get("source_url") or source_url
        if src_link and src_link not in source_links:
            source_links.append(src_link)

    click_link = source_links[0] if source_links else source_url
    if pending_names is not None:
        lines.append("")
        if pending_names:
            lines.append(f"Pending ({len(pending_names)}):")
            for pname in pending_names:
                lines.append(f"◦ {pname}")
        else:
            lines.append("Pending: None (all tracked funds updated)")
    lines.extend(
        [
            "",
            f"Checked: {checked_pkt.strftime('%b %d, %Y %I:%M %p PKT')}",
            f"Sources: {', '.join(sources)}",
            f"Link: {click_link}",
        ]
    )
    return title, "\n".join(lines), click_link


def send_to_ntfy(message: str, title: str, link: str) -> bool:
    if not link or not link.startswith(("http://", "https://")):
        return False
    url = f"{NTFY_SERVER}/{MUFAP_NTFY_TOPIC}"
    safe_title = (
        title.replace("\u2014", "-").replace("\u2013", "-").encode("latin-1", "ignore").decode("latin-1")[:120]
    )
    headers = {
        "Title": safe_title,
        "Click": link,
        "Tags": "chart_with_upwards_trend,money_with_wings",
        "Priority": "default",
    }
    try:
        status_code = _http_post_bytes(
            url,
            data=message.encode("utf-8"),
            headers=headers,
            timeout=15,
        )
        return status_code in (200, 201)
    except Exception as exc:
        print(f"  ⚠  MUFAP->ntfy POST failed: {exc}", file=sys.stderr)
        return False


def _cc_dispatch_marker_key(target_date: date) -> str:
    return f"{CC_MONITOR_STATE_PREFIX}:{target_date.isoformat()}"


def is_cc_monitor_dispatched_for_date(seen: dict[str, Any], target_date: date) -> bool:
    rec = seen.get(_cc_dispatch_marker_key(target_date))
    return isinstance(rec, dict) and rec.get("status") in (200, 204)


def trigger_cc_statement_monitor(
    seen: dict[str, Any],
    target_date: date,
    *,
    dispatch_url: str | None = None,
    dispatch_ref: str | None = None,
    dispatch_token: str | None = None,
    state_file: Path = STATE_FILE,
) -> bool:
    """Dispatch cc-statement-monitor workflow once per PKT date after all tracked funds update."""
    date_iso = target_date.isoformat()
    if is_cc_monitor_dispatched_for_date(seen, target_date):
        print(f"  ▸ cc-statement-monitor already dispatched for {date_iso} (PKT) — skipping.")
        return False

    url = (
        dispatch_url
        if dispatch_url is not None
        else (os.getenv("CC_MONITOR_DISPATCH_URL") or CC_MONITOR_DISPATCH_URL)
    ).strip()
    ref = (
        dispatch_ref
        if dispatch_ref is not None
        else (os.getenv("CC_MONITOR_DISPATCH_REF") or CC_MONITOR_DISPATCH_REF)
    ).strip() or "main"
    token = (
        dispatch_token
        if dispatch_token is not None
        else (os.getenv("CC_MONITOR_DISPATCH_TOKEN") or CC_MONITOR_DISPATCH_TOKEN)
    ).strip()

    if not url:
        return False
    if not token:
        print(
            "  ⚠  CC_MONITOR_DISPATCH_TOKEN not set; skipping cc-statement-monitor workflow dispatch.",
            file=sys.stderr,
        )
        return False

    payload = json.dumps({"ref": ref}).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json",
        "User-Agent": "mufap-nav-watcher",
    }
    try:
        status_code = _http_post_bytes(url, data=payload, headers=headers, timeout=20)
        if status_code in (200, 204):
            seen[_cc_dispatch_marker_key(target_date)] = {
                "ts": int(time.time()),
                "status": status_code,
                "url": url,
                "ref": ref,
            }
            save_seen(seen, state_file=state_file)
            print(
                f"  ✔ Dispatched cc-statement-monitor workflow ({ref}) for {date_iso} (HTTP {status_code})."
            )
            return True
        print(
            f"  ⚠  cc-statement-monitor dispatch returned HTTP {status_code}; will retry next run.",
            file=sys.stderr,
        )
        return False
    except Exception as exc:
        print(f"  ⚠  cc-statement-monitor dispatch failed: {exc}", file=sys.stderr)
        return False


def _parse_cli_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="MUFAP Daily NAV Watcher & Tracked Fund Manager")
    parser.add_argument("--list", action="store_true", help="List currently tracked funds")
    parser.add_argument("--add", metavar="NAME", help="Add a new fund name to track")
    parser.add_argument("--update", metavar="KEY_OR_NAME", help="Update an existing tracked fund")
    parser.add_argument("--delete", metavar="KEY_OR_NAME", help="Delete a tracked fund")
    parser.add_argument("--name", default="", help="New fund name when using --update")
    parser.add_argument("--label", default="", help="Short display label for --add / --update")
    parser.add_argument("--fund-id", default="", help="Optional MUFAP FundID")
    parser.add_argument("--slug", default="", help="Optional Behtari fund slug")
    parser.add_argument("--amc", default="", help="Optional AMC substring filter (e.g. mcb)")
    parser.add_argument("--aliases", default="", help="Comma-separated name aliases")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = _parse_cli_args(argv)
    aliases_list = (
        [a.strip() for a in args.aliases.split(",") if a.strip()]
        if args.aliases
        else None
    )

    if args.add:
        added = add_tracked_fund(
            args.add,
            user_label=args.label,
            fund_id=args.fund_id,
            behtari_slug=args.slug,
            amc_filter=args.amc,
            aliases=aliases_list,
        )
        print(
            f"✔ Added tracked fund [{added['key']}]: {added['canonical_name']} "
            f"(Total tracked: {len(TARGET_FUNDS)})"
        )
        return

    if args.update:
        updated = update_tracked_fund(
            args.update,
            canonical_name=args.name or None,
            user_label=args.label or None,
            fund_id=args.fund_id if args.fund_id else None,
            behtari_slug=args.slug or None,
            amc_filter=args.amc if args.amc else None,
            aliases=aliases_list,
        )
        print(
            f"✔ Updated tracked fund [{updated['key']}]: {updated['canonical_name']} "
            f"(Label: {updated['user_label']})"
        )
        return

    if args.delete:
        removed = delete_tracked_fund(args.delete)
        print(
            f"✔ Deleted tracked fund [{removed['key']}]: {removed['canonical_name']} "
            f"(Remaining tracked: {len(TARGET_FUNDS)})"
        )
        return

    load_tracked_funds()
    if args.list:
        print(f"Tracked MUFAP funds ({len(TARGET_FUNDS)}):")
        for idx, fund in enumerate(TARGET_FUNDS, 1):
            print(
                f"  {idx}. {fund['canonical_name']} [{fund['key']}] "
                f"(Label: {fund['user_label']} | Slug: {fund['behtari_slug']})"
            )
        return

    now_utc = datetime.now(timezone.utc)
    now_pkt = now_utc.astimezone(PKT)
    force = os.getenv("MUFAP_FORCE_CHECK") == "1"

    print(
        f"═══ MCB / iSave MUFAP NAV Watcher  |  {now_pkt.strftime('%b %d, %Y %I:%M %p PKT')}  "
        f"|  topic={MUFAP_NTFY_TOPIC} ═══\n"
    )

    # Check weekday & 6:00 PM PKT window before hitting state/network
    allowed_time, time_reason = evaluate_schedule_gate({}, now_utc=now_utc, force=force)
    if not allowed_time:
        print(f"  ▸ {time_reason}")
        return

    seen = load_seen()
    cur_updated, total_tracked = count_updated_funds_for_date(seen, now_pkt.date())
    print(f"  ▸ Summary: {cur_updated}/{total_tracked} funds tracked updated for {now_pkt.date().isoformat()} (PKT)")

    allowed, gate_reason = evaluate_schedule_gate(seen, now_utc=now_utc, force=force)
    if not allowed:
        if are_all_funds_updated_for_date(seen, now_pkt.date()):
            trigger_cc_statement_monitor(seen, now_pkt.date())
        print(f"  ▸ {gate_reason}")
        return

    source_url = MUFAP_URL
    today_pkt = now_pkt.date()
    parsed_rows: list[dict[str, Any]] = []

    hbl_targets = [
        t for t in TARGET_FUNDS
        if (t.get("amc_filter") or "").lower() == "hbl"
        or "hbl " in t.get("canonical_name", "").lower()
    ]
    mcb_targets = [
        t for t in TARGET_FUNDS
        if (t.get("amc_filter") or "").lower() == "mcb"
        or "alhamra" in t.get("canonical_name", "").lower()
        or "mcb " in t.get("canonical_name", "").lower()
    ]

    if hbl_targets:
        print(f"  ▸ Checking primary HBL fund prices ({HBL_FUND_PRICES_URL})...")
        hbl_rows = fetch_hbl_fund_prices(HBL_FUND_PRICES_URL)
        if hbl_rows:
            parsed_rows.extend(hbl_rows)

    if mcb_targets:
        print(f"  ▸ Checking primary MCB / iSave fund prices ({MCB_FUND_PRICES_URL})...")
        mcb_rows = fetch_mcbfunds_prices(MCB_FUND_PRICES_URL, targets=mcb_targets)
        if mcb_rows:
            parsed_rows.extend(mcb_rows)

    def _stale_or_missing_targets(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        latest_by_key: dict[str, date] = {}
        for row in rows:
            t = match_target_fund(
                row.get("fund_name", ""),
                amc=row.get("amc", ""),
                fund_id=row.get("fund_id", ""),
            )
            if t and row.get("validity_date") is not None:
                prev_d = latest_by_key.get(t["key"])
                if prev_d is None or row["validity_date"] > prev_d:
                    latest_by_key[t["key"]] = row["validity_date"]
        return [
            t for t in TARGET_FUNDS
            if t["key"] not in latest_by_key or latest_by_key[t["key"]] < today_pkt
        ]

    need_refresh = _stale_or_missing_targets(parsed_rows)
    if need_refresh:
        try:
            print(f"  ▸ Checking MUFAP secondary feed for {len(need_refresh)} remaining fund(s)...")
            html = fetch_mufap_html(MUFAP_URL)
            parsed_rows.extend(parse_mufap_html(html))
        except Exception as mufap_exc:
            print(f"  ⚠  Secondary MUFAP tab=1 fetch blocked/failed: {mufap_exc}", file=sys.stderr)

    need_refresh = _stale_or_missing_targets(parsed_rows)
    if need_refresh:
        print(
            f"  ▸ Fetching {len(need_refresh)} missing/older fund(s) from Behtari MUFAP-synced fallback..."
        )
        behtari_rows = fetch_behtari_records(targets=need_refresh)
        if behtari_rows:
            parsed_rows.extend(behtari_rows)

    print(f"  ▸ Parsed {len(parsed_rows)} fund row(s)")

    matched_count = 0
    for row in parsed_rows:
        target = match_target_fund(
            row.get("fund_name", ""),
            amc=row.get("amc", ""),
            fund_id=row.get("fund_id", ""),
        )
        if target:
            matched_count += 1
            vdt = row["validity_date"].isoformat() if row.get("validity_date") else "unknown"
            print(
                f"    • {target['canonical_name']}: NAV={row['nav']:.4f} | Validity={vdt}"
            )

    if matched_count == 0:
        print("  ⚠  Zero target tracked funds matched across sources.", file=sys.stderr)
        return

    alerts = evaluate_fund_updates(parsed_rows, seen, now_utc=now_utc)
    if not alerts:
        print(
            f"\nNo new NAV updates ({cur_updated}/{total_tracked} funds tracked updated for {now_pkt.date().isoformat()}) — done."
        )
        if are_all_funds_updated_for_date(seen, now_pkt.date()):
            trigger_cc_statement_monitor(seen, now_pkt.date())
        return

    today_iso = now_pkt.date().isoformat()
    already_updated_keys = {
        t["key"]
        for t in TARGET_FUNDS
        if isinstance(seen.get(_make_state_key(t["key"], today_iso)), dict)
        and isinstance(seen[_make_state_key(t["key"], today_iso)].get("nav"), (int, float))
    }
    projected_updated_keys = already_updated_keys | {a["target"]["key"] for a in alerts}
    projected_updated_count = len(projected_updated_keys)
    pending_names = [
        t["canonical_name"] for t in TARGET_FUNDS if t["key"] not in projected_updated_keys
    ]
    total_tracked = len(TARGET_FUNDS)

    sent = 0
    title, body, alert_link = format_batch_notification(
        alerts,
        source_url=source_url,
        updated_count=projected_updated_count,
        total_tracked=total_tracked,
        pending_names=pending_names,
    )
    if send_to_ntfy(body, title=title, link=alert_link):
        sent = 1
        now_ts = int(time.time())
        for alert in alerts:
            target = alert["target"]
            row = alert["row"]
            state_iso = alert.get("state_date_iso") or alert["validity_iso"]
            skey = _make_state_key(target["key"], state_iso)
            seen[skey] = {
                "fund_key": target["key"],
                "fund_name": target["canonical_name"],
                "validity_date": alert["validity_iso"],
                "nav": float(row["nav"]),
                "offer_price": row.get("offer_price"),
                "ts": now_ts,
            }
        save_seen(seen)
        print(f"  ✔ Sent digest ({len(alerts)} fund(s)): {title}")
    else:
        print("  ⚠  Failed to send combined MUFAP NAV digest notification", file=sys.stderr)

    final_updated, total_tracked = count_updated_funds_for_date(seen, now_pkt.date())
    print(
        f"\n  ✔ Sent {sent} combined notification covering {len(alerts)} fund update(s) "
        f"({final_updated}/{total_tracked} funds tracked updated) to ntfy topic: {MUFAP_NTFY_TOPIC}"
    )
    if are_all_funds_updated_for_date(seen, now_pkt.date()):
        print(
            f"  ✔ All {total_tracked} funds updated for {now_pkt.date().isoformat()} (PKT) — remaining checks today will stop early."
        )
        trigger_cc_statement_monitor(seen, now_pkt.date())


if __name__ == "__main__":
    main()
