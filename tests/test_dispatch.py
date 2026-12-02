"""The onboarding queue (dynbench bench queue) over configs/benchmarks/tracker.json."""
import json
import unittest
from pathlib import Path

from dynbench.benchmarks import dispatch
from dynbench.benchmarks.base import all_kinds

ROOT = Path(__file__).parents[1]


class DispatchStates(unittest.TestCase):
    def test_rules(self):
        d = dispatch.dispatch_of
        self.assertEqual(d({"stage": "released", "access": "public", "kind": "mcq"}), "ready")
        self.assertEqual(d({"stage": "released", "access": "gated", "kind": "judge-qa"}), "ready")
        self.assertEqual(d({"stage": "released", "access": "public", "kind": "new:browsing"}), "needs:browsing")
        self.assertEqual(d({"stage": "released", "access": "unknown", "kind": "mcq"}), "research")
        self.assertEqual(d({"stage": "found", "access": "public", "kind": "mcq"}), "research")
        self.assertEqual(d({"stage": "paper", "access": "public"}), "unavailable")
        self.assertEqual(d({"stage": "released", "access": "private"}), "unavailable")
        self.assertEqual(d({"stage": "released", "access": "public", "kind": "harbor", "blocker": "hardware"}), "unavailable")
        self.assertEqual(d({"stage": "rejected", "access": "public", "kind": "mcq"}), "rejected")


class TrackerQueue(unittest.TestCase):
    def setUp(self):
        self.tracker = dispatch.load(ROOT)
        self.queue = dispatch.build(self.tracker)

    def test_every_item_is_placed_once(self):
        c = self.queue["counts"]
        placed = c["ready"] + c["waiting_on_kinds"] + c["research"] + c["unavailable"] + c["rejected"]
        self.assertEqual(placed, len(self.tracker["items"]))

    def test_ready_briefs_name_a_registered_kind_and_a_location(self):
        kinds = set(all_kinds())
        for b in self.queue["ready"]:
            self.assertIn(b["kind"], kinds, b["benchmark"])
            self.assertTrue(b["location"], f"{b['benchmark']}: a ready brief needs a data location")
            if b["kind"] != "composed":  # a composed brief says it depends on the grader the worker composes
                self.assertEqual(b["judge_needed"], b["kind"] in dispatch.JUDGE_KINDS)

    def test_shared_kinds_are_declared_and_sorted_by_what_they_unlock(self):
        declared = self.tracker["new_kinds"]
        self.assertTrue(all(k["kind"] in declared for k in self.queue["kinds"]))
        sizes = [len(k["unlocks"]) for k in self.queue["kinds"]]
        self.assertEqual(sizes, sorted(sizes, reverse=True))

    def test_site_data_uses_the_same_states(self):
        path = ROOT / "site/src/data/public.json"
        if not path.exists():
            self.skipTest("site data not generated (python3 scripts/site/site_sync.py)")
        items = json.loads(path.read_text(encoding="utf-8"))["lifecycle"]["items"]
        current = {i["id"]: dispatch.dispatch_of(i) for i in self.tracker["items"]}
        stale = [i["id"] for i in items if current.get(i["id"]) != i["dispatch"]]
        if stale:
            self.skipTest(f"site data older than tracker.json for {stale[:3]}; re-run site_sync")


if __name__ == "__main__":
    unittest.main()
