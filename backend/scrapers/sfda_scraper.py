"""
SFDA Saudi Arabia Drug Shortage Scraper
---------------------------------------
Source:  Saudi Food and Drug Authority — "Currently in shortage" list
URL:     https://www.sfda.gov.sa/ar/currentlyInShortageList

v2 (2026-12-17). SFDA rebuilt its website around 2026-08-07: the Excel export
(/GetExcel.php?ftype=CurrentlyInShortage) and the JSON search API
(/GetCurrentlyInShortageSearch.php) now return 404 and the English list page
returns 500, so v1 never wrote a single Saudi row. The same data is still
published, server-rendered, in Arabic, three levels deep:

  1. List      /ar/currentlyInShortageList?page=N        (10 generics a page)
               scientific name | availability | trade-name count | details link
  2. Generic   /ar/details_data?nid=17594&id=<generic>   (trade-name links)
  3. Product   /ar/shortage/17594?name=<generic>&id=<product id>
               registration no, manufacturer, agent, then the product's own
               current record (div#SDr): status, shortage start date, duration
               in months, expected next shipment date, reason, update date.

The product page also shows a "status timeline" (div#availabilityStatus). It
is NOT reliable per product: for two IRATEN registrations (ids 6093/6180) it
showed the same card, 6180's, on both pages, so it appears keyed by trade name.
We keep it in raw_data for reference but take every field from div#SDr, which
matches the product it belongs to.

One event per product (1,648 product pages across 693 generics on
2026-12-17; a handful have no start date — "لا يوجد" — and are skipped rather
than given an invented one). Identity: IDENTITY_KEY="product_key" (the
registration number, or SFDA's product id when a page has none), so two
registrations of one molecule that went short on the same day stay two rows.

Request volume: 72 list pages + ~690 generic pages + ~1,650 product pages.
SFDA answers in 3–7 s a page, so the crawl uses 3 workers with a shared
minimum gap between requests (≤ ~1 req/s overall) and takes ~45 min, plus up
to two retry rounds (2 and 10 min cooldowns) for pages SFDA 500'd. It runs
WEEKLY (railway/shortage_cron_daily/run.py), not daily.

The list is the complete current list, so RECONCILE_ABSENT closes open SA rows
the list no longer contains — but only when every page of the crawl was read;
an incomplete crawl skips reconciliation rather than closing real shortages.

Data source UUID:  10000000-0000-0000-0000-000000000043
Country:           Saudi Arabia (SA)
"""

from __future__ import annotations

import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

import httpx
from bs4 import BeautifulSoup

from backend.scrapers.base_scraper import BaseScraper, ScraperError
from backend.utils.reason_mapper import map_reason_category

SITE = "https://www.sfda.gov.sa"
NID = "17594"

# Arabic field labels on the product page → our keys
_INFO_LABELS = {
    "الاسم العلمي":   "scientific_name",
    "الاسم التجاري":  "trade_name",
    "رقم التسجيل":    "registration_no",
    "الشركة المصنعة": "manufacturer",
    "اسم الوكيل":     "agent",
}
_STATUS_LABELS = {
    "حالة توفر المستحضر":            "availability",   # div#SDr
    "حالة التوفر":                   "availability",   # timeline cards
    "تاريخ بداية النقص":             "start_date",
    "مدة النقص (بالأشهر)":           "duration_months",
    "التاريخ المتوقع للشحنة القادمة": "expected_shipment_date",
    "سبب النقص":                     "reason_ar",
    "تاريخ التحديث":                 "update_date",
}

# SFDA's four shortage reasons. The list page's filter gives the English
# labels; the product pages print the Arabic ones (exact strings seen
# 2026-12-17 below; substring fallbacks after them for minor rewording).
_REASONS_EXACT: dict[str, tuple[str, str]] = {
    "مشكلة تسويقية/تصنيعية":       ("Commercial /Manufacturing Issue", "manufacturing_issue"),
    "نقص عالمي":                   ("Global Shortage",                 "supply_chain"),
    "مشاكل تنظيمية":               ("Regulations Related Issue",       "regulatory_action"),
    "تغير الشركة المسوقة/الوكيل":   ("MAH/Agent Changed",               "supply_chain"),
}
_REASONS: list[tuple[str, str, str]] = [
    # (arabic substring, English SFDA label, reason_category)
    ("تسويقية",  "Commercial /Manufacturing Issue", "manufacturing_issue"),
    ("تصنيعية",  "Commercial /Manufacturing Issue", "manufacturing_issue"),
    ("عالمي",    "Global Shortage",                 "supply_chain"),
    ("الوكيل",   "MAH/Agent Changed",               "supply_chain"),
    ("صاحب",     "MAH/Agent Changed",               "supply_chain"),
    ("تنظيمي",   "Regulations Related Issue",       "regulatory_action"),
    ("التنظيم",  "Regulations Related Issue",       "regulatory_action"),
    ("لوائح",    "Regulations Related Issue",       "regulatory_action"),
    ("أنظمة",    "Regulations Related Issue",       "regulatory_action"),
    ("الأنظمة",  "Regulations Related Issue",       "regulatory_action"),
]
_REASONS_EN: dict[str, str] = {
    "commercial /manufacturing issue": "manufacturing_issue",
    "commercial/manufacturing issue":  "manufacturing_issue",
    "global shortage":                 "supply_chain",
    "mah/agent changed":               "supply_chain",
    "regulations related issue":       "regulatory_action",
}

# Availability → our status. "غير متوفر" = unavailable; "متوفر" = available.
_UNAVAILABLE = ("غير متوفر", "unavailable", "not available")
_AVAILABLE = ("متوفر", "available")


def _text(el) -> str:
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip() if el else ""


def _pairs(container) -> dict[str, str]:
    """Two-cell <tr><td>label</td><td>value</td></tr> rows → {label: value}."""
    out: dict[str, str] = {}
    if container is None:
        return out
    for tr in container.find_all("tr"):
        cells = tr.find_all(["td", "th"], recursive=False)
        if len(cells) == 2:
            out[_text(cells[0])] = _text(cells[1])
    return out


def _dmy(raw: str | None) -> str | None:
    """SFDA dates are dd/mm/yyyy. Returns ISO date or None — never guesses."""
    if not raw:
        return None
    m = re.fullmatch(r"\s*(\d{1,2})/(\d{1,2})/(\d{4})\s*", raw)
    if not m:
        return None
    try:
        return date(int(m.group(3)), int(m.group(2)), int(m.group(1))).isoformat()
    except ValueError:
        return None


class SFDAScraper(BaseScraper):
    SOURCE_ID: str    = "10000000-0000-0000-0000-000000000043"
    SOURCE_NAME: str  = "Saudi Food and Drug Authority - Drug Shortage List"
    BASE_URL: str     = f"{SITE}/ar/currentlyInShortageList"
    COUNTRY: str      = "Saudi Arabia"
    COUNTRY_CODE: str = "SA"

    REQUEST_TIMEOUT: float = 60.0
    SCRAPER_VERSION: str   = "2.0.0"

    IDENTITY_KEY = "product_key"
    RECONCILE_ABSENT = True

    WORKERS: int = 3
    MIN_GAP_S: float = 0.8      # minimum gap between request starts, all workers
    MAX_ATTEMPTS: int = 4
    # SFDA has bursts of 500s / half-rendered pages lasting minutes (dry run
    # 2026-12-17: 34 pages 500'd for 4 attempts in one 10-min window, all fine
    # when re-fetched later). Failed pages get a second pass after a cooldown.
    # Live run 2: 20 pages still failed after one 120 s pass, so two rounds.
    RETRY_COOLDOWNS_S: tuple[float, ...] = (120.0, 600.0)

    DEFAULT_HEADERS = {
        **BaseScraper.DEFAULT_HEADERS,
        "Accept":          "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ar,en;q=0.8",
    }

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._gap_lock = threading.Lock()
        self._next_slot = 0.0
        self._client: httpx.Client | None = None
        self._failures: list[str] = []
        self._crawl_complete = False

    # ─────────────────────────────────────────────────────────────────────
    # HTTP
    # ─────────────────────────────────────────────────────────────────────

    def _wait_slot(self) -> None:
        with self._gap_lock:
            now = time.monotonic()
            slot = max(now, self._next_slot)
            self._next_slot = slot + self.MIN_GAP_S
        if slot > now:
            time.sleep(slot - now)

    def _html(self, url: str) -> BeautifulSoup | None:
        """GET with retry on network errors and 5xx (SFDA throws sporadic
        500s that succeed on retry). Returns None after the last attempt and
        records the URL as a failure."""
        assert self._client is not None
        for attempt in range(1, self.MAX_ATTEMPTS + 1):
            self._wait_slot()
            try:
                r = self._client.get(url)
                if r.status_code == 200:
                    return BeautifulSoup(r.text, "lxml")
                if r.status_code < 500 and r.status_code != 429:
                    self.log.warning("SFDA non-retryable status", extra={"url": url, "status": r.status_code})
                    break
                err = f"HTTP {r.status_code}"
            except httpx.HTTPError as exc:
                err = str(exc) or type(exc).__name__
            if attempt < self.MAX_ATTEMPTS:
                time.sleep(min(30.0, 3.0 * 2 ** (attempt - 1)))
            else:
                self.log.info("SFDA fetch gave up (will retry later)", extra={"url": url, "error": err})
        return None

    def _map_with_retry(self, fn, items: list, label) -> list:
        """pool.map(fn, items); items whose result is None are retried once,
        one at a time, after a cooldown. Still-None items are recorded as
        crawl failures (label(item) names them)."""
        with ThreadPoolExecutor(max_workers=self.WORKERS) as pool:
            results = list(pool.map(fn, items))
        for cooldown in self.RETRY_COOLDOWNS_S:
            failed = [i for i, r in enumerate(results) if r is None]
            if not failed:
                break
            self.log.info("SFDA retry pass", extra={"what": label(items[failed[0]]).split(":")[0],
                                                    "count": len(failed), "cooldown_s": cooldown})
            time.sleep(cooldown)
            for i in failed:
                results[i] = fn(items[i])
        for i, r in enumerate(results):
            if r is None:
                self._failures.append(label(items[i]))
                self.log.warning("SFDA page failed after retry passes", extra={"page": label(items[i])})
        return results

    # ─────────────────────────────────────────────────────────────────────
    # fetch()
    # ─────────────────────────────────────────────────────────────────────

    def fetch(self) -> list[dict]:
        self._failures = []
        self._crawl_complete = False
        started = time.monotonic()
        with httpx.Client(headers=self.DEFAULT_HEADERS, timeout=self.REQUEST_TIMEOUT,
                          follow_redirects=True) as client:
            self._client = client
            try:
                generics = self._fetch_list()
                if not generics:
                    raise ScraperError("SFDA list returned no generics — layout changed or site down")

                product_lists = self._map_with_retry(
                    self._fetch_generic, generics, lambda g: f"generic:{g['generic_id'].strip()}")

                jobs: list[tuple[dict, dict]] = []
                for g, prods in zip(generics, product_lists):
                    if prods is None:
                        continue
                    # The list's count is not a product count (PREGABALIN: listed
                    # 1, nine product links; it seems to count distinct trade
                    # names), so more links than the count is normal. Fewer
                    # means links were missed.
                    if g["trade_name_count"] is not None and len(prods) < g["trade_name_count"]:
                        self.log.warning("SFDA fewer products than listed count", extra={
                            "generic": g["scientific_name"], "listed": g["trade_name_count"], "found": len(prods)})
                        self._failures.append(f"count-short:{g['scientific_name']}")
                    jobs.extend((g, p) for p in prods)

                records = [r for r in self._map_with_retry(
                    lambda gp: self._fetch_product(*gp), jobs,
                    lambda gp: f"product:{gp[1]['product_id']}") if r]
            finally:
                self._client = None

        self._crawl_complete = not self._failures
        self.log.info("SFDA crawl done", extra={
            "generics": len(generics), "products_listed": len(jobs), "products_read": len(records),
            "failures": len(self._failures), "minutes": round((time.monotonic() - started) / 60, 1)})
        if self._failures:
            self.log.warning("SFDA crawl incomplete — reconciliation will be skipped",
                             extra={"failures": self._failures[:20]})
        if jobs and len(records) < 0.5 * len(jobs):
            raise ScraperError(f"SFDA crawl read only {len(records)}/{len(jobs)} product pages")
        # Stable order → stable content hash for raw_scrapes duplicate detection.
        records.sort(key=lambda r: (r["scientific_name"], int(r["product_id"]) if r["product_id"].isdigit() else 0))
        return records

    def _fetch_list(self) -> list[dict]:
        first = self._html(f"{self.BASE_URL}?page=0")
        if first is None:
            raise ScraperError("SFDA list page 0 unreachable")
        pages = [int(m) for a in first.select("a[href*='page=']")
                 for m in re.findall(r"[?&]page=(\d+)", a.get("href", ""))
                 if "details_data" not in a.get("href", "")]
        last = max(pages, default=0)
        self.log.info("SFDA list pages", extra={"pages": last + 1})

        def page(n: int):
            soup = self._html(f"{self.BASE_URL}?page={n}")
            table = soup.find("table") if soup else None
            return soup if table and table.select("tbody tr") else None

        soups = [first] + self._map_with_retry(page, list(range(1, last + 1)), lambda n: f"list-page:{n}")
        generics: list[dict] = []
        seen: set[str] = set()
        for n, soup in enumerate(soups):
            if soup is None:
                continue
            table = soup.find("table")
            for tr in table.select("tbody tr") if table else []:
                tds = tr.find_all("td")
                link = tr.find("a", href=re.compile(r"details_data"))
                if len(tds) < 3 or not link:
                    continue
                generic_id = parse_qs(urlparse(link["href"]).query).get("id", [""])[0]
                if not generic_id or generic_id in seen:
                    continue
                seen.add(generic_id)
                count = _text(tds[2])
                generics.append({
                    "scientific_name":  _text(tds[0]),
                    "generic_id":       generic_id,           # exact id SFDA uses in its URLs
                    "list_availability": _text(tds[1]),
                    "trade_name_count": int(count) if count.isdigit() else None,
                })
        return generics

    def _fetch_generic(self, g: dict) -> list[dict] | None:
        base = f"{SITE}/ar/details_data?nid={NID}&id={quote(g['generic_id'], safe='/')}"
        products: list[dict] = []
        seen: set[str] = set()
        page = 0
        while True:
            soup = self._html(base if page == 0 else f"{base}&page={page}")
            if soup is None:
                return None
            new = 0
            for a in soup.select("a[href*='/shortage/']"):
                q = parse_qs(urlparse(a["href"]).query)
                pid = q.get("id", [""])[0]
                if pid and pid not in seen:
                    seen.add(pid)
                    new += 1
                    products.append({"product_id": pid, "name_param": q.get("name", [g["generic_id"]])[0],
                                     "listed_trade_name": _text(a)})
            # Follow the details pager only if one exists and gave new rows.
            more = soup.select_one(f"a[href*='details_data'][href*='page={page + 1}']")
            if not more or not new:
                # Every listed generic has at least one product; an empty
                # page is a half-rendered response → retry later.
                return products or None
            page += 1

    def _fetch_product(self, g: dict, p: dict) -> dict | None:
        url = f"{SITE}/ar/shortage/{NID}?name={quote(p['name_param'], safe='/')}&id={p['product_id']}"
        soup = self._html(url)
        if soup is None:
            return None
        info_raw = _pairs(soup.select_one("#SD"))
        current_raw = _pairs(soup.select_one("#SDr"))
        if not info_raw or not current_raw:
            # Seen in bursts during SFDA hiccups (200 with the tables
            # missing); the page parses fine on a later fetch.
            self.log.info("SFDA product page missing tables", extra={"url": url})
            return None
        info = {_INFO_LABELS[k]: v for k, v in info_raw.items() if k in _INFO_LABELS}
        current = {_STATUS_LABELS[k]: v for k, v in current_raw.items() if k in _STATUS_LABELS}
        timeline = []
        hist = soup.select_one("#availabilityStatus")
        for card in hist.select(".card") if hist else []:
            fields = _pairs(card)
            timeline.append({"header": _text(card.select_one(".card-header")),
                             **{_STATUS_LABELS.get(k, k): v for k, v in fields.items()}})
        reg = info.get("registration_no", "").strip()
        return {
            "product_id":        p["product_id"],
            "product_key":       reg or f"sfda-id:{p['product_id']}",
            "product_url":       url,
            "scientific_name":   info.get("scientific_name") or g["scientific_name"],
            "trade_name":        info.get("trade_name") or p["listed_trade_name"],
            "registration_no":   reg,
            "manufacturer":      info.get("manufacturer", ""),
            "agent":             info.get("agent", ""),
            **current,
            "list_availability": g["list_availability"],
            # Site-wide status timeline: NOT reliably this product's (see
            # module docstring). Reference only — never read for fields.
            "timeline_unreliable": timeline,
        }

    def reconcile_absent(self, *, found: int, execute: bool = True) -> dict[str, Any]:
        if not self._crawl_complete:
            return {"skipped_reason": f"crawl incomplete ({len(self._failures)} failed fetches)"}
        return super().reconcile_absent(found=found, execute=execute)

    # ─────────────────────────────────────────────────────────────────────
    # normalize()
    # ─────────────────────────────────────────────────────────────────────

    def normalize(self, raw: list[dict]) -> list[dict]:
        out: list[dict] = []
        skipped: dict[str, int] = {}
        for rec in raw:
            ev, why = self._normalise_record(rec)
            if ev:
                out.append(ev)
            else:
                skipped[why] = skipped.get(why, 0) + 1
        self.log.info("SFDA normalised", extra={"total": len(raw), "events": len(out), "skipped": skipped})
        return out

    def _normalise_record(self, rec: dict) -> tuple[dict | None, str]:
        generic = (rec.get("scientific_name") or "").strip()
        if not generic:
            return None, "no_generic"
        # Real start date from the product page — never today's date.
        start = _dmy(rec.get("start_date"))
        if not start:
            return None, "no_start_date"

        avail = (rec.get("availability") or "").strip().lower()
        update = _dmy(rec.get("update_date"))
        end_date = None
        if any(u in avail for u in _UNAVAILABLE):
            status = "active"
        elif any(a == avail or a in avail for a in _AVAILABLE):
            # Product listed but reported available again: SFDA's update date
            # is the date it recorded that.
            status, end_date = "resolved", update
        else:
            return None, f"unknown_availability:{avail[:30]}"

        reason_ar = (rec.get("reason_ar") or "").strip()
        reason_en, category = self._map_reason(reason_ar)
        trade = (rec.get("trade_name") or "").strip()
        expected = _dmy(rec.get("expected_shipment_date"))

        notes = "; ".join(x for x in (
            f"Registration: {rec['registration_no']}" if rec.get("registration_no") else "",
            f"Agent: {rec['agent']}" if rec.get("agent") else "",
            f"Manufacturer: {rec['manufacturer']}" if rec.get("manufacturer") else "",
            f"Duration: {rec['duration_months']} months (SFDA)" if (rec.get("duration_months") or "").isdigit() else "",
            f"Expected next shipment: {expected}" if expected else "",
            f"SFDA last updated: {update}" if update else "",
        ) if x) or None

        return {
            "generic_name":              generic.title(),
            "brand_names":               [trade] if trade and trade.lower() != generic.lower() else [],
            "status":                    status,
            "severity":                  "medium",
            "reason":                    reason_en or reason_ar or None,
            "reason_category":           category,
            "start_date":                start,
            "end_date":                  end_date,
            "estimated_resolution_date": expected if status == "active" else None,
            "source_url":                rec.get("product_url") or self.BASE_URL,
            "notes":                     notes,
            "source_confidence_score":   70,
            "raw_record":                rec,
        }, ""

    @staticmethod
    def _map_reason(reason_ar: str) -> tuple[str | None, str]:
        """Arabic SFDA reason → (English SFDA label, reason_category)."""
        if not reason_ar:
            return None, "unknown"
        if reason_ar in _REASONS_EXACT:
            return _REASONS_EXACT[reason_ar]
        # Agent/MAH change before the commercial check: "المسوقة" (marketing
        # company) appears in the agent-change label.
        if "الوكيل" in reason_ar:
            return "MAH/Agent Changed", "supply_chain"
        for needle, en, cat in _REASONS:
            if needle in reason_ar:
                return en, cat
        lower = reason_ar.lower()
        for en, cat in _REASONS_EN.items():
            if en in lower:
                return reason_ar, cat
        return None, map_reason_category(reason_ar)


# -------------------------------------------------------------------------
# Standalone entrypoint
# -------------------------------------------------------------------------

if __name__ == "__main__":
    import json
    import os
    import sys
    from collections import Counter

    from dotenv import load_dotenv

    load_dotenv()

    if os.environ.get("MEDERTI_DRY_RUN", "0").strip() == "1":
        from unittest.mock import MagicMock

        print("DRY RUN (MEDERTI_DRY_RUN=1) — live SFDA fetch, no DB writes")
        scraper = SFDAScraper(db_client=MagicMock())
        raw = scraper.fetch()
        events = scraper.normalize(raw)
        print(f"raw products: {len(raw)}  events: {len(events)}  failures: {len(scraper._failures)}")
        if events:
            print(json.dumps({k: v for k, v in events[0].items() if k != "raw_record"}, indent=2, ensure_ascii=False))
        for field in ("status", "reason_category", "reason"):
            print(field, dict(Counter(e.get(field) for e in events)))
        print("Arabic reasons:", dict(Counter(r.get("reason_ar") for r in raw)))
        print("Availability:", dict(Counter(r.get("availability") for r in raw)))
        sys.exit(0)

    summary = SFDAScraper().run()
    print(json.dumps(summary, indent=2, default=str))
    sys.exit(0 if summary["status"] in ("success", "duplicate") else 1)
