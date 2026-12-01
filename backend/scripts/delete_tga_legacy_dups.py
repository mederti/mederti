#!/usr/bin/env python3
"""
Delete duplicate TGA shortage rows written under the LEGACY shortage_id.

Background (2026-11-23): a TGA run on pre-PR-#258 code, from a runner
outside Railway and the Mac cron, wrote 887 rows keyed
md5(drug_id|source|AU|start_date) (no ARTG). Every one duplicates a row the
current scraper keeps under the product-level key md5(...|start_date|artg).
The copies double-count TGA notices (249 were open on 2026-11-23; all
'resolved' by 2026-12-01).

A row is deleted only if, at run time:
  * it is a TGA row whose shortage_id equals the legacy formula, AND
  * a DIFFERENT row exists under the product-level key for the same
    drug_id + start_date + ARTG (the canonical copy).

Before deleting, recall_shortage_links on the duplicate are re-pointed to
the canonical row (unless that exact link already exists there). Other
references cascade by FK: shortage_status_log (the duplicate's own history)
and alert_notifications (all 'failed' — never delivered).

Usage:
  python3 -m backend.scripts.delete_tga_legacy_dups --manifest FILE            # dry run
  python3 -m backend.scripts.delete_tga_legacy_dups --manifest FILE --execute --limit 1
  python3 -m backend.scripts.delete_tga_legacy_dups --manifest FILE --execute
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys

from backend.utils.db import get_supabase_client

TGA = "10000000-0000-0000-0000-000000000003"


def _legacy(r: dict) -> str:
    return hashlib.md5(f"{r['drug_id']}|{TGA}|AU|{r['start_date']}".encode()).hexdigest()


def _product(r: dict) -> str:
    return hashlib.md5(f"{r['drug_id']}|{TGA}|AU|{r['start_date']}|{r['artg']}".encode()).hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--execute", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    db = get_supabase_client()
    ids = [x["id"] for x in json.load(open(args.manifest))["duplicates"]]
    if args.limit:
        ids = ids[: args.limit]

    deleted = repointed = dropped_links = skipped = 0
    for rid in ids:
        rows = (db.table("shortage_events")
                .select("id, shortage_id, drug_id, start_date, data_source_id, artg:raw_data->>artg_numb")
                .eq("id", rid).execute().data)
        if not rows:
            skipped += 1
            continue
        r = rows[0]
        if r["data_source_id"] != TGA or not r.get("artg") or r["shortage_id"] != _legacy(r):
            print(f"SKIP {rid}: not a legacy-key TGA row")
            skipped += 1
            continue
        canon = db.table("shortage_events").select("id").eq("shortage_id", _product(r)).execute().data
        if not canon or canon[0]["id"] == rid:
            print(f"SKIP {rid}: no canonical product-key row")
            skipped += 1
            continue
        cid = canon[0]["id"]

        links = db.table("recall_shortage_links").select("id, recall_id").eq("shortage_id", rid).execute().data or []
        have = {x["recall_id"] for x in (db.table("recall_shortage_links").select("recall_id")
                                          .eq("shortage_id", cid).execute().data or [])}
        for ln in links:
            if ln["recall_id"] in have:
                dropped_links += 1  # identical link already on the canonical row; cascades away
            else:
                if args.execute:
                    db.table("recall_shortage_links").update({"shortage_id": cid}).eq("id", ln["id"]).execute()
                have.add(ln["recall_id"])
                repointed += 1

        if args.execute:
            db.table("shortage_events").delete().eq("id", rid).execute()
        deleted += 1

    mode = "EXECUTED" if args.execute else "DRY RUN"
    print(f"{mode}: delete={deleted} recall_links_repointed={repointed} "
          f"recall_links_already_on_canonical={dropped_links} skipped={skipped}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
