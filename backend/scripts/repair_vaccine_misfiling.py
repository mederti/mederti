"""
Move shortage rows the old first-word prefix match misfiled onto the drug row
the fixed resolver picks, re-keying shortage_id so the next scrape upserts
onto them instead of inserting a duplicate.
──────────────────────────────────────────────────────────────────────────────
The resolver change (backend/utils/drug_resolution.py) makes a notice like
"VACCIN GRIPAL INACTIVAT" resolve to its own drug row instead of the Italian
"Vaccino Haemophilus influenzae B…" row it used to land on. Its shortage_id is
MD5(drug_id|source|country|start_date[|product]), so on the next scrape the
same notice gets a NEW id: it would be inserted as a fresh row while the old,
misfiled row stays active — the JP/CH phantom-duplicate failure (PR #173).
This script moves each such row first, with the id the scraper will compute.

Nothing here is hand-typed per source. For each source it replays the
source's own stored payload (raw_scrapes.raw_data) through the scraper's real
normalize(), then resolves every event twice with the scraper's real
_find_or_create_drug() against prod (read-only — drug inserts are
intercepted): once with the old prefix rule, once with the new one. An event
whose drug changes is matched to its stored row by the shortage_id the OLD
resolver computes (exactly what upsert() would compute today). Older payloads
are replayed too, newest first, so resolved history rows move as well.

The old prefix query had no ORDER BY, so its pick drifted whenever a new
row starting with the same word appeared: Romanian vaccine notices sat on the
Italian Hib row until 2026-12-05, then on a homeopathic "Vaccinotoxinum" row,
and the older copies were left behind as open duplicates no scrape touches.
So each changed event is matched against EVERY drug its first word could have
prefix-matched, not only today's pick. Rows that land on the same new
shortage_id are copies of one notice: one is kept (a row already there, else
the copy current scrapes update, else the most recently updated), the others
are dropped — references repointed to the keeper, then deleted, as
dedupe_snapshot_shortages.py does (PR #173).

After planning it replays the newest payload's changed events through
upsert()'s id logic on the post-repair state (start-date carry-forward
included); any event that would still insert a row for a notice that is
stored is a duplicate risk, and --execute refuses to run.

Drug rows the new resolver would auto-create are created here first, with
the same fields the scraper writes (Title-cased generic name, brand names,
"Auto-created by <source> scraper"), so the next scrape's exact match finds
them. Run classify_vaccines --execute afterwards so they get typed (it runs
nightly anyway).

Deploy order: merge the resolver change, then run this with --execute right
before the next scrape that uses the new resolver (Railway, daily 02:00 UTC
from main). A scrape with the OLD resolver after this repair would resolve
the moved notices back to the old rows and insert them again there.

Usage:
    python3 -m backend.scripts.repair_vaccine_misfiling                    # dry run + manifest
    python3 -m backend.scripts.repair_vaccine_misfiling --sources ZVA,AIFA # subset (abbreviation or id)
    python3 -m backend.scripts.repair_vaccine_misfiling --execute          # apply (backup first)
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import inspect
import json
import os
import pkgutil
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from supabase import create_client

import backend.scrapers as scrapers_pkg
import backend.scrapers.base_scraper as base_mod
from backend.scrapers.base_scraper import BaseScraper
from backend.utils.drug_resolution import MIN_PREFIX_LEN, prefix_first_word
from backend.utils.vaccine_types import NOT_A_VACCINE, event_vaccine_type, is_vaccine_text

NEW = "NEW::"           # prefix of a synthetic id for a drug row the resolver would create
OPEN = ("active", "anticipated", "stale")
MAX_PAYLOADS = 400      # distinct stored payloads replayed per source (newest first): all retained
# (table, column) pairs that reference shortage_events.id (as dedupe_snapshot_shortages)
REFS = [
    ("shortage_status_log", "shortage_event_id"),
    ("recall_shortage_links", "shortage_id"),
    ("alert_notifications", "shortage_event_id"),
    ("intelligence_articles", "shortage_event_id"),
]

# ─────────────────────────────────────────────────────────────────────────────
# Read-only DB proxy: reads go to prod, drug inserts return a synthetic id
# ─────────────────────────────────────────────────────────────────────────────


class _FakeInsert:
    def __init__(self, row: dict):
        self.row = row

    def execute(self):
        name = str(self.row.get("generic_name") or "")
        return type("R", (), {"data": [{"id": NEW + name}]})()


class _Table:
    def __init__(self, name: str, t):
        self._name, self._t = name, t

    def insert(self, row, *a, **k):
        if self._name != "drugs":
            raise RuntimeError(f"dry-run proxy: refused insert into {self._name}")
        return _FakeInsert(row)

    def update(self, *a, **k):
        raise RuntimeError(f"dry-run proxy: refused update of {self._name}")

    def upsert(self, *a, **k):
        raise RuntimeError(f"dry-run proxy: refused upsert into {self._name}")

    def delete(self, *a, **k):
        raise RuntimeError(f"dry-run proxy: refused delete from {self._name}")

    def __getattr__(self, n):
        return getattr(self._t, n)


class ReadOnlyDB:
    def __init__(self, db):
        self._db = db

    def table(self, name: str):
        return _Table(name, self._db.table(name))

    def __getattr__(self, n):
        return getattr(self._db, n)


@contextmanager
def old_resolver():
    """Run BaseScraper._find_or_create_drug with the pre-fix prefix rule."""
    saved = (base_mod.prefix_first_word, base_mod.prefix_match_allowed)

    def old_first_word(normalised: str):
        w = normalised.split()[0].rstrip(";,") if normalised.split() else ""
        return w if len(w) >= MIN_PREFIX_LEN else None

    base_mod.prefix_first_word = old_first_word
    base_mod.prefix_match_allowed = lambda _q, _c: True
    try:
        yield
    finally:
        base_mod.prefix_first_word, base_mod.prefix_match_allowed = saved


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────


def _pages(q_factory, size: int = 1000) -> list[dict]:
    out, start = [], 0
    while True:
        page = q_factory().range(start, start + size - 1).execute().data or []
        out += page
        if len(page) < size:
            return out
        start += size


def scraper_classes() -> dict[str, type]:
    """SOURCE_ID → BaseScraper subclass, for every scraper module."""
    out: dict[str, type] = {}
    for m in pkgutil.iter_modules(scrapers_pkg.__path__):
        if not m.name.endswith("_scraper") or m.name == "base_scraper":
            continue
        try:
            mod = importlib.import_module(f"backend.scrapers.{m.name}")
        except Exception:
            continue
        for _, cls in inspect.getmembers(mod, inspect.isclass):
            if (issubclass(cls, BaseScraper) and cls is not BaseScraper and cls.__module__ == mod.__name__
                    and getattr(cls, "SOURCE_ID", "") and not inspect.isabstract(cls)):
                out.setdefault(cls.SOURCE_ID, cls)
    return out


def typed_vaccine_prefixes(db) -> list[str]:
    rows = _pages(lambda: db.table("drugs").select("generic_name_normalised")
                  .not_.is_("vaccine_type", "null").neq("vaccine_type", NOT_A_VACCINE).order("id"))
    return [r["generic_name_normalised"] or "" for r in rows]


def may_change(name: str, typed_names: list[str]) -> bool:
    """Can the new resolver pick a different drug than the old for this name?
    Exact by construction: the guards only bite when the first word is
    stop-listed, the name is a vaccine, or a prefix candidate is a typed
    vaccine (whose name then starts with the first word)."""
    n = name.strip().lower()
    parts = n.split()
    if not parts:
        return False
    w = parts[0].rstrip(";,")
    if len(w) < MIN_PREFIX_LEN:
        return False                                # no prefix tier either way
    if prefix_first_word(n) is None or is_vaccine_text(n):
        return True
    return any(t.startswith(w) for t in typed_names)


def payloads(db, source_id: str, limit: int):
    """Distinct stored payloads for a source, newest first."""
    seen: set[str] = set()
    metas = (db.table("raw_scrapes").select("id, scraped_at, content_hash, status")
             .eq("data_source_id", source_id).in_("status", ["processed", "duplicate"])
             .order("scraped_at", desc=True).limit(400).execute().data or [])
    for m in metas:
        if m["content_hash"] in seen:
            continue
        seen.add(m["content_hash"])
        raw = db.table("raw_scrapes").select("raw_data").eq("id", m["id"]).execute().data[0]["raw_data"]
        if isinstance(raw, dict) and set(raw) == {"items"}:
            raw = raw["items"]
        yield m, raw
        if len(seen) >= limit:
            return


# ─────────────────────────────────────────────────────────────────────────────
# Planning
# ─────────────────────────────────────────────────────────────────────────────


def _sid(drug_id: str, source_id: str, cc: str, start: str, product: str | None) -> str:
    """BaseScraper._shortage_id, for any drug id (placeholders included)."""
    raw = f"{drug_id}|{source_id}|{cc}|{start}" + (f"|{product}" if product else "")
    return hashlib.md5(raw.encode()).hexdigest()


def _raw_key(raw: dict | None) -> str:
    """A notice's identity by content: its raw record, minus what upsert() adds."""
    return json.dumps({k: v for k, v in (raw or {}).items()
                       if k not in ("start_date_basis", "start_date_basis_detail")}, sort_keys=True, default=str)


def _same_raw(ev: dict, row: dict) -> bool:
    return _raw_key(ev.get("raw_record")) == _raw_key(row.get("raw_data"))


class Planner:
    """Plans the moves for one source."""

    def __init__(self, db, ro, cls, typed_names: list[str]):
        self.db, self.cls, self.typed = db, cls, typed_names
        self.sid, self.cc = cls.SOURCE_ID, cls.COUNTRY_CODE
        self.new_s, self.old_s = cls(db_client=ro), cls(db_client=ro)
        self.rows = _pages(lambda: db.table("shortage_events")
                           .select("id, shortage_id, drug_id, status, start_date, vaccine_type, "
                                   "created_at, updated_at, raw_data")
                           .eq("data_source_id", self.sid).order("id"))
        self.by_sid = {r["shortage_id"]: r for r in self.rows}
        self.by_id = {r["id"]: r for r in self.rows}
        self.by_raw: dict[str, list[dict]] = defaultdict(list)
        for r in self.rows:
            self.by_raw[_raw_key(r.get("raw_data"))].append(r)
        self._may: dict[str, bool] = {}
        self._candidates: dict[str, list[str]] = {}
        self.matches: dict[str, dict] = {}      # row id → what the fixed resolver says it is
        self.live_events: list[dict] = []       # newest readable payload's changed events
        self.stats = Counter()
        self.payload = None

    def candidates(self, first_word: str) -> list[str]:
        """Every drug the old, unordered prefix query could have returned for
        this first word — its pick changed whenever a new row starting with the
        word appeared (Romanian vaccines moved from the Italian Hib row to a
        homeopathic "Vaccinotoxinum" row on 2026-12-05), leaving the older
        copies behind as orphaned open rows."""
        if first_word not in self._candidates:
            rows = _pages(lambda: self.db.table("drugs").select("id")
                          .ilike("generic_name_normalised", f"{first_word}%").order("id"))
            self._candidates[first_word] = [r["id"] for r in rows]
        return self._candidates[first_word]

    def replay(self, max_payloads: int) -> None:
        for idx, (meta, raw) in enumerate(payloads(self.db, self.sid, max_payloads)):
            try:
                events = self.new_s.normalize(raw)
            except Exception as exc:        # an old payload shape today's normalize() can't read
                self.stats["payloads_unreadable"] += 1
                if idx == 0:
                    print(f"   ! latest payload {meta['scraped_at']} unreadable: {exc!r}"[:300])
                continue
            if not events:
                self.stats["payloads_empty"] += 1
                continue
            self.stats["payloads_replayed"] += 1
            is_latest = self.payload is None
            if is_latest:
                self.payload = {"scraped_at": meta["scraped_at"], "events": len(events)}
            self._replay_events(events, is_latest, meta["scraped_at"])

    def _replay_events(self, events: list[dict], is_latest: bool, scraped_at: str) -> None:
        # Every event the guards can touch — also those whose drug does not
        # change today: older copies of them may sit on a row an earlier,
        # drifted prefix pick chose (Health Canada hepatitis B notices on the
        # hepatitis A row), and they move to the same place.
        changed = []
        for ev in events:
            name = ev.get("generic_name") or ""
            if name not in self._may:
                self._may[name] = bool(name.strip()) and may_change(name, self.typed)
            if not self._may[name]:
                continue
            new_id = self.new_s._find_or_create_drug(name, ev.get("brand_names"))
            with old_resolver():
                old_id = self.old_s._find_or_create_drug(name, ev.get("brand_names"))
            changed.append((ev, old_id, new_id))
        if not changed:
            return

        cand_of = {}
        for ev, old_id, _ in changed:
            w = ev["generic_name"].strip().lower().split()[0].rstrip(";,")
            cand_of[id(ev)] = sorted(set(self.candidates(w)) | {old_id})
        carry_ids = sorted({d for ev, _, _ in changed for d in cand_of[id(ev)]
                            if self.cls.SNAPSHOT_IDENTITY or not ev.get("start_date")})
        carry = self.old_s._open_start_dates(carry_ids) if carry_ids else {}
        today = datetime.now(timezone.utc).date().isoformat()

        for ev, old_id, new_id in changed:
            given = ev.get("start_date")
            product = self.old_s._event_product(ev)
            cands = set(cand_of[id(ev)]) | {new_id}
            hits = {}
            for d in cands:
                carried = carry.get(d) if (self.cls.SNAPSHOT_IDENTITY or not given) else None
                row = self.by_sid.get(_sid(d, self.sid, self.cc, carried or given or today, product))
                if row:
                    hits[row["id"]] = row
            # By content too: a carried-forward start date has moved on since
            # an older payload was stored, so its id no longer recomputes.
            for row in self.by_raw.get(_raw_key(ev.get("raw_record")), []):
                if row["drug_id"] in cands:
                    hits[row["id"]] = row
            hits = list(hits.values())
            if old_id == new_id and all(r["drug_id"] == new_id for r in hits):
                continue                    # nothing misfiled for this notice
            if is_latest:
                carried = carry.get(old_id) if (self.cls.SNAPSHOT_IDENTITY or not given) else None
                old_sid = _sid(old_id, self.sid, self.cc, carried or given or today, product)
                self.live_events.append({"ev": ev, "old_id": old_id, "new_id": new_id, "product": product,
                                         "row_ids": [r["id"] for r in hits],
                                         # would today's code insert it too? (baseline)
                                         "inserts_before_fix": old_sid not in self.by_sid})
            if not hits:
                self.stats["latest_changed_not_stored" if is_latest else "older_changed_not_stored"] += 1
            for row in hits:
                if row["drug_id"] == new_id:
                    continue                # already in place
                prev = self.matches.get(row["id"])
                if prev and not (prev["payload_scraped_at"] == scraped_at and not prev["owns_raw"]
                                 and _same_raw(ev, row)):
                    continue                # newest payload wins
                # Within one payload several notices can share an old id (same
                # drug + date) and were stored as ONE row; the row belongs to
                # the notice whose raw record it holds, the others get rows of
                # their own on the next scrape.
                self.matches[row["id"]] = {
                    "to_drug": new_id, "generic_name": ev.get("generic_name"),
                    "brand_names": ev.get("brand_names") or [], "product": product,
                    "current_pick": row["drug_id"] == old_id,   # the row scrapes keep updating
                    "live": is_latest, "payload_scraped_at": scraped_at, "owns_raw": _same_raw(ev, row),
                }

    def actions(self) -> list[dict]:
        """Moves and duplicate drops. Rows that land on the same new shortage_id
        are copies of one notice: the keeper is a row already there, else the
        copy current scrapes update, else the most recently updated."""
        groups: dict[str, list[dict]] = defaultdict(list)
        for rid, m in self.matches.items():
            row = self.by_id[rid]
            new_sid = _sid(m["to_drug"], self.sid, self.cc, row["start_date"], m["product"])
            groups[new_sid].append({**m, "row": row, "new_shortage_id": new_sid})
        moving = set(self.matches)
        out = []
        for new_sid, members in groups.items():
            resident = self.by_sid.get(new_sid)
            if resident and resident["id"] not in moving:
                keeper_id, keep_move = resident["id"], None
            else:
                members.sort(key=lambda m: (m["current_pick"], m["row"].get("updated_at") or "",
                                            m["row"].get("created_at") or ""), reverse=True)
                keep_move = members[0]
                keeper_id = keep_move["row"]["id"]
            for m in members:
                row = m["row"]
                out.append({
                    "action": "move" if m is keep_move else "drop_duplicate",
                    "row_id": row["id"], "keeper_id": keeper_id,
                    "source_id": self.sid, "source": self.cls.SOURCE_NAME, "country": self.cc,
                    "status": row["status"], "start_date": row["start_date"],
                    "from_drug": row["drug_id"], "to_drug": m["to_drug"], "product": m["product"],
                    "old_shortage_id": row["shortage_id"], "new_shortage_id": new_sid,
                    "generic_name": m["generic_name"], "brand_names": m["brand_names"],
                    "event_vaccine_type": row.get("vaccine_type") or event_vaccine_type(row.get("raw_data")),
                    "live": m["live"], "current_pick": m["current_pick"],
                    "payload_scraped_at": m["payload_scraped_at"],
                    # for a drop: is it byte-for-byte the keeper's notice? (else a
                    # later re-publication, or a second product the source's
                    # identity cannot tell apart — review in the manifest)
                    "raw_identical": None if m is keep_move else
                        _raw_key(row.get("raw_data")) == _raw_key(self.by_id[keeper_id].get("raw_data")),
                })
        return out

    def duplicate_check(self, actions: list[dict]) -> Counter:
        """Replays the newest payload's changed events through upsert()'s id
        logic on the post-repair state. Any event that would insert while a row
        for its notice exists is a duplicate the repair failed to prevent."""
        out = Counter()
        moved = {a["row_id"]: a for a in actions if a["action"] == "move"}
        dropped = {a["row_id"] for a in actions if a["action"] == "drop_duplicate"}
        post = {}
        for r in self.rows:
            if r["id"] in dropped:
                continue
            a = moved.get(r["id"])
            post[a["new_shortage_id"] if a else r["shortage_id"]] = (a["to_drug"] if a else r["drug_id"], r)
        open_start: dict[str, str] = {}
        for d, r in post.values():
            if r["status"] in OPEN and (d not in open_start or r["start_date"] < open_start[d]):
                open_start[d] = r["start_date"]
        claimed = {a["row_id"]: a["to_drug"] for a in actions}
        today = datetime.now(timezone.utc).date().isoformat()
        for le in self.live_events:
            ev, new_id = le["ev"], le["new_id"]
            given = ev.get("start_date")
            carried = open_start.get(new_id) if (self.cls.SNAPSHOT_IDENTITY or not given) else None
            if _sid(new_id, self.sid, self.cc, carried or given or today, le["product"]) in post:
                out["live_events_upsert_onto_existing"] += 1
            elif not le["row_ids"]:
                out["live_events_new_notice"] += 1      # not stored today either: a normal insert
            elif le["inserts_before_fix"]:
                # e.g. an undated Romanian notice: normalize() stamps today, so
                # it mints a row every run with or without this fix.
                out["live_events_insert_also_before_fix"] += 1
            elif all(r in claimed and claimed[r] != new_id for r in le["row_ids"]):
                # Its only stored row was shared with another notice (same old
                # id) and holds that notice: this one was never stored on its
                # own, and gets its own row now — an insert, not a copy.
                out["live_events_uncollapsed_new_row"] += 1
            else:
                out["DUPLICATE_RISK"] += 1
                le["dup"] = True
        return out


# ─────────────────────────────────────────────────────────────────────────────
# Main
# ─────────────────────────────────────────────────────────────────────────────


def plan_one(sid: str, label: str, max_payloads: int) -> dict:
    """Plan one source in its own process (old_resolver() patches module
    globals, so sources run in processes, not threads)."""
    load_dotenv()
    db = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_ROLE_KEY"])
    cls = scraper_classes().get(sid)
    if not cls:
        return {"label": label, "skipped": "no BaseScraper class"}
    if "_find_or_create_drug" in cls.__dict__ or "upsert" in cls.__dict__:
        return {"label": label, "skipped": f"{cls.__name__} has its own resolver/upsert (no prefix tier)"}
    last = None
    for attempt in range(4):            # transient Supabase resets / timeouts: retry the source
        try:
            pl = Planner(db, ReadOnlyDB(db), cls, typed_vaccine_prefixes(db))
            pl.replay(max_payloads)
            acts = pl.actions()
            chk = pl.duplicate_check(acts)
            break
        except Exception as exc:
            last = exc
            time.sleep(10 * (attempt + 1))
            db = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_ROLE_KEY"])
    else:
        return {"label": label, "error": f"{last!r}"[:300]}
    lines = []
    if acts or pl.live_events:
        lines.append(f"── {label} ({cls.__name__}) payload {pl.payload}: "
                     f"{dict(Counter(a['action'] for a in acts))} checks {dict(chk)} {dict(pl.stats)}")
        lines += [f"   DUP RISK: {le['ev'].get('generic_name')!r} start {le['ev'].get('start_date')}"
                  for le in pl.live_events if le.get("dup")]
    return {"label": label, "actions": acts, "checks": dict(chk), "lines": lines,
            "skipped": None if pl.payload else "no readable stored payload",
            "per_source": {"payload": pl.payload, "stats": dict(pl.stats), "checks": dict(chk)}}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--execute", action="store_true")
    ap.add_argument("--sources", help="comma list of data_sources abbreviation or id (default: every shortage scraper)")
    ap.add_argument("--max-payloads", type=int, default=MAX_PAYLOADS)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--manifest", default=None)
    args = ap.parse_args()
    load_dotenv()
    db = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_ROLE_KEY"])

    sources = db.table("data_sources").select("id, abbreviation").execute().data
    abbr = {s["id"]: s["abbreviation"] for s in sources}
    if args.sources:
        wanted = {x.strip() for x in args.sources.split(",")}
        ids = [s["id"] for s in sources if s["id"] in wanted or s["abbreviation"] in wanted]
    else:
        ids = sorted(scraper_classes())

    actions, skipped, errors, per_source, checks = [], {}, {}, {}, Counter()
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(plan_one, sid, abbr.get(sid, sid), args.max_payloads): sid for sid in ids}
        for fut in as_completed(futures):
            r = fut.result()
            for line in r.get("lines", []):
                print(line, flush=True)
            if r.get("error"):
                errors[r["label"]] = r["error"]
                print(f"── {r['label']}: ! planning failed: {r['error']}", flush=True)
            if r.get("skipped"):
                skipped[r["label"]] = r["skipped"]
            if "per_source" in r:
                per_source[r["label"]] = r["per_source"]
                checks += Counter(r["checks"])
                actions += r["actions"]
    actions.sort(key=lambda a: (a["source"], a["row_id"]))

    new_drugs = sorted({a["to_drug"] for a in actions if a["action"] == "move" and a["to_drug"].startswith(NEW)})
    moves = [a for a in actions if a["action"] == "move"]
    drops = [a for a in actions if a["action"] == "drop_duplicate"]
    summary = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "moves": len(moves), "drop_duplicates": len(drops),
        "moves_open": sum(a["status"] in OPEN for a in moves),
        "drops_open": sum(a["status"] in OPEN for a in drops),
        "drops_raw_identical_to_keeper": sum(bool(a["raw_identical"]) for a in drops),
        "moves_by_source_status": dict(sorted(Counter(f"{abbr.get(a['source_id'])}:{a['status']}" for a in moves).items())),
        "drops_by_source_status": dict(sorted(Counter(f"{abbr.get(a['source_id'])}:{a['status']}" for a in drops).items())),
        "moves_from_newest_payload": sum(a["live"] for a in moves),
        "drug_rows_to_create": len(new_drugs),
        "checks": dict(checks), "skipped_sources": skipped, "planning_errors": errors,
    }
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    manifest = Path(args.manifest or f"logs/repair_vaccine_misfiling_{stamp}.json")
    manifest.parent.mkdir(exist_ok=True)
    manifest.write_text(json.dumps({"summary": summary, "per_source": per_source, "new_drugs": new_drugs,
                                    "actions": actions}, default=str, indent=1, ensure_ascii=False))
    print(json.dumps(summary, indent=1, default=str, ensure_ascii=False))
    print(f"Manifest: {manifest}")

    if errors:
        print(f"\nREFUSING to execute: {len(errors)} source(s) could not be planned — re-run.")
        return
    if checks.get("DUPLICATE_RISK"):
        print("\nREFUSING to execute: some newest-payload events would still insert a duplicate.")
        return
    if not args.execute:
        print("\nDry run — nothing changed. Re-run with --execute to apply.")
        return
    execute(db, actions, stamp)


def execute(db, actions: list[dict], stamp: str) -> None:
    # 0. Full backup of every row touched (moved, dropped, and the keepers).
    touched = sorted({a["row_id"] for a in actions} | {a["keeper_id"] for a in actions})
    full: list[dict] = []
    for i in range(0, len(touched), 100):
        full += db.table("shortage_events").select("*").in_("id", touched[i:i + 100]).execute().data or []
    backup = Path("logs") / f"repair_vaccine_misfiling_backup_{stamp}.json"
    backup.write_text(json.dumps({"rows": full, "actions": actions}, default=str))
    print(f"Backup of {len(full)} rows: {backup}")

    # 1. Create the drug rows the scraper would auto-create, with its exact fields.
    real: dict[str, str] = {}
    for a in actions:
        to = a["to_drug"]
        if a["action"] != "move" or not to.startswith(NEW) or to in real:
            continue
        name = to[len(NEW):]
        norm = name.strip().lower()
        hit = db.table("drugs").select("id").eq("generic_name_normalised", norm).order("id").limit(1).execute().data
        if not hit:
            db.table("drugs").insert({
                "generic_name": name, "brand_names": a["brand_names"],
                "therapeutic_category": f"Auto-created by {a['source']} scraper",
            }).execute()
            hit = db.table("drugs").select("id").eq("generic_name_normalised", norm).order("id").limit(1).execute().data
        if not hit:
            raise SystemExit(f"Exact match does not find the drug row created for {name!r} — stopping.")
        real[to] = hit[0]["id"]
    print(f"Drug rows created or found: {len(real)}")

    # 2. Drop duplicate copies: repoint references to the keeper, then delete.
    drops = [a for a in actions if a["action"] == "drop_duplicate"]
    for a in drops:
        for table, col in REFS:
            try:
                db.table(table).update({col: a["keeper_id"]}).eq(col, a["row_id"]).execute()
            except Exception as exc:    # table absent in this env, etc.
                print(f"   warn: repoint {table}.{col}: {exc}", file=sys.stderr)
        db.table("shortage_events").delete().eq("id", a["row_id"]).eq("shortage_id", a["old_shortage_id"]).execute()
    print(f"Dropped {len(drops)} duplicate rows.")

    # 3. Move: drug_id + shortage_id (the INSERT-only trigger never recomputes it).
    done = 0
    for a in actions:
        if a["action"] != "move":
            continue
        to = real.get(a["to_drug"], a["to_drug"])
        new_sid = _sid(to, a["source_id"], a["country"], a["start_date"], a["product"])
        res = (db.table("shortage_events").update({"drug_id": to, "shortage_id": new_sid})
               .eq("id", a["row_id"]).eq("shortage_id", a["old_shortage_id"]).execute())
        done += len(res.data or [])
    print(f"Moved {done} of {sum(a['action'] == 'move' for a in actions)} rows. "
          "Next: python3 -m backend.scripts.classify_vaccines --execute")


if __name__ == "__main__":
    main()
