"""
Tests for the vaccine-misfiling repair planner (no network, no DB).

Run from the repo root:
    python3 -m unittest backend.scripts.test_repair_vaccine_misfiling -v
"""
import unittest
from collections import Counter

from backend.scripts.repair_vaccine_misfiling import NEW, Planner, _FakeInsert, _sid, may_change

SRC, CC = "src-1", "RO"


class _Cls:
    SOURCE_ID, COUNTRY_CODE, SOURCE_NAME = SRC, CC, "Test"
    SNAPSHOT_IDENTITY = False


def _row(rid, drug, start, status="active", updated="2026-12-01"):
    return {"id": rid, "drug_id": drug, "start_date": start, "status": status,
            "shortage_id": _sid(drug, SRC, CC, start, None), "updated_at": updated,
            "created_at": updated, "vaccine_type": None, "raw_data": {}}


def _planner(rows, matches, live_events=()):
    p = Planner.__new__(Planner)
    p.cls, p.sid, p.cc = _Cls, SRC, CC
    p.rows = rows
    p.by_sid = {r["shortage_id"]: r for r in rows}
    p.by_id = {r["id"]: r for r in rows}
    p.matches = matches
    p.live_events = list(live_events)
    p.stats = Counter()
    return p


def _m(to, current_pick=True, live=True):
    return {"to_drug": to, "generic_name": "x", "brand_names": [], "product": None,
            "current_pick": current_pick, "live": live, "payload_scraped_at": "t", "owns_raw": True}


class Actions(unittest.TestCase):
    def test_single_misfiled_row_moves_with_recomputed_id(self):
        p = _planner([_row("r1", "hib-row", "2026-11-05")], {"r1": _m(NEW + "Vaccin Gripal Inactivat")})
        (a,) = p.actions()
        self.assertEqual(a["action"], "move")
        self.assertEqual(a["new_shortage_id"], _sid(NEW + "Vaccin Gripal Inactivat", SRC, CC, "2026-11-05", None))
        self.assertNotEqual(a["new_shortage_id"], a["old_shortage_id"])

    def test_orphan_copy_of_same_notice_is_dropped_keeping_current_pick(self):
        # Same notice stored twice: on the old Hib row (orphan) and on the
        # row today's unordered prefix query returns (current pick).
        rows = [_row("orphan", "hib-row", "2016-11-08", updated="2026-07-05"),
                _row("current", "vaccinotoxinum", "2016-11-08", updated="2026-12-05")]
        p = _planner(rows, {"orphan": _m(NEW + "Vaccin Hepatitic B", current_pick=False),
                            "current": _m(NEW + "Vaccin Hepatitic B", current_pick=True)})
        acts = {a["row_id"]: a for a in p.actions()}
        self.assertEqual(acts["current"]["action"], "move")
        self.assertEqual(acts["orphan"]["action"], "drop_duplicate")
        self.assertEqual(acts["orphan"]["keeper_id"], "current")

    def test_row_already_on_target_is_keeper(self):
        target = "flu-row"
        rows = [_row("resident", target, "2026-01-14"), _row("misfiled", "hib-row", "2026-01-14")]
        p = _planner(rows, {"misfiled": _m(target)})
        (a,) = p.actions()
        self.assertEqual(a["action"], "drop_duplicate")
        self.assertEqual(a["keeper_id"], "resident")


class DuplicateCheck(unittest.TestCase):
    def _live(self, name_id, start, row_ids):
        return {"ev": {"generic_name": "x", "start_date": start}, "old_id": "hib-row",
                "new_id": name_id, "product": None, "row_ids": row_ids,
                "inserts_before_fix": False}

    def test_moved_notice_upserts_onto_moved_row(self):
        to = NEW + "Vaccin Gripal Inactivat"
        p = _planner([_row("r1", "hib-row", "2026-11-05")], {"r1": _m(to)},
                     [self._live(to, "2026-11-05", ["r1"])])
        chk = p.duplicate_check(p.actions())
        self.assertEqual(chk, Counter({"live_events_upsert_onto_existing": 1}))

    def test_unmoved_stored_notice_is_a_duplicate_risk(self):
        to = NEW + "Vaccin Gripal Inactivat"
        p = _planner([_row("r1", "hib-row", "2026-11-05")], {}, [self._live(to, "2026-11-05", ["r1"])])
        chk = p.duplicate_check(p.actions())
        self.assertEqual(chk["DUPLICATE_RISK"], 1)

    def test_previously_collapsed_notice_gets_its_own_row(self):
        # Flu and varicella notices on one date shared one old id → one row
        # holding the flu notice. Varicella is a new row, not a copy.
        flu, var = NEW + "Vaccin Gripal Inactivat", NEW + "Vaccin Varicelic Viu Atenuat"
        p = _planner([_row("r1", "vaccinotoxinum", "2026-11-05")], {"r1": _m(flu)},
                     [self._live(flu, "2026-11-05", ["r1"]), self._live(var, "2026-11-05", ["r1"])])
        chk = p.duplicate_check(p.actions())
        self.assertEqual(chk, Counter({"live_events_upsert_onto_existing": 1, "live_events_uncollapsed_new_row": 1}))


class Helpers(unittest.TestCase):
    def test_fake_insert_returns_placeholder_id(self):
        self.assertEqual(_FakeInsert({"generic_name": "Vaccin Bcg"}).execute().data[0]["id"], NEW + "Vaccin Bcg")

    def test_may_change(self):
        typed = ["boostrix", "vaccino haemophilus influenzae b"]
        self.assertTrue(may_change("VACCIN GRIPAL INACTIVAT", typed))      # stop-listed first word
        self.assertTrue(may_change("Boostrix Polio", typed))               # vaccine name
        self.assertFalse(may_change("Amoxicillin trihydrate", typed))      # untouched by the guards
        self.assertFalse(may_change("BCG", typed))                         # no prefix tier either way


if __name__ == "__main__":
    unittest.main()
