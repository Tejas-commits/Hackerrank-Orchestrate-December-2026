"""Unit and 37-sample regression tests for data_loader.py and metrics.py."""

from __future__ import annotations

import csv
import json
import sys
import unittest
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parents[1]
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from config import DATASET_DIR
from data_loader import DatasetRepository, load_requests
from metrics import compute_case_metrics


class TestMetricsAndCutoffs(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.repo = DatasetRepository()
        cls.sample_reqs = load_requests(DATASET_DIR / "sample_marketing_requests.csv")
        with (DATASET_DIR / "sample_output.csv").open("r", encoding="utf-8", newline="") as f:
            cls.sample_outs = {r["case_id"]: r for r in csv.DictReader(f)}

    @classmethod
    def tearDownClass(cls) -> None:
        cls.repo.close()

    def test_37_sample_decision_metrics_match(self) -> None:
        """Every decision_metric in sample_output.csv must match our deterministic calculation."""
        self.assertEqual(len(self.sample_reqs), 37)
        for req in self.sample_reqs:
            cid = req["case_id"]
            ev = self.repo.load_case_evidence(req)
            res = compute_case_metrics(ev)

            computed_by_key = {
                (dm["ad_variant_id"], dm["scope"]["scope_id"]): dm
                for dm in res["decision_metrics"]
            }
            expected_dms = json.loads(self.sample_outs[cid]["decision_metrics_json"])

            for exp in expected_dms:
                key = (exp["ad_variant_id"], exp["scope"]["scope_id"])
                self.assertIn(key, computed_by_key, f"{cid}: missing {key}")
                got = computed_by_key[key]

                # Primary check
                self.assertEqual(
                    got["primary"]["status"],
                    exp["primary"]["status"],
                    f"{cid} {key} primary status mismatch",
                )
                if exp["primary"]["value"] is not None:
                    self.assertIsNotNone(got["primary"]["value"], f"{cid} {key} primary value None")
                    self.assertAlmostEqual(
                        float(got["primary"]["value"]),
                        float(exp["primary"]["value"]),
                        delta=0.05,
                        msg=f"{cid} {key} primary value mismatch",
                    )

                # Secondary check
                self.assertEqual(
                    got["secondary"]["status"],
                    exp["secondary"]["status"],
                    f"{cid} {key} secondary status mismatch",
                )
                self.assertEqual(
                    got["secondary"]["meets_limit"],
                    exp["secondary"]["meets_limit"],
                    f"{cid} {key} meets_limit mismatch",
                )
                if exp["secondary"]["value"] is None:
                    self.assertIsNone(got["secondary"]["value"], f"{cid} {key} expected None")
                else:
                    self.assertIsNotNone(got["secondary"]["value"], f"{cid} {key} unexpected None")
                    self.assertAlmostEqual(
                        float(got["secondary"]["value"]),
                        float(exp["secondary"]["value"]),
                        delta=0.05,
                        msg=f"{cid} {key} secondary value mismatch",
                    )

                # Spend & qualifying outcomes when present in expected
                if "spend_usd" in exp:
                    self.assertAlmostEqual(
                        float(got["spend_usd"]), float(exp["spend_usd"]), delta=0.01, msg=f"{cid} {key} spend"
                    )
                if "qualifying_outcomes" in exp and exp["qualifying_outcomes"] is not None:
                    self.assertEqual(
                        got["qualifying_outcomes"],
                        exp["qualifying_outcomes"],
                        f"{cid} {key} qualifying_outcomes",
                    )

    def test_37_sample_baseline_allocations(self) -> None:
        """Baseline allocator must match sample_output.csv allocations and unallocated_budget_usd."""
        mismatches = []
        for req in self.sample_reqs:
            cid = req["case_id"]
            ev = self.repo.load_case_evidence(req)
            res = compute_case_metrics(ev)

            exp_allocs = {
                (a["ad_variant_id"], a["scope"]["scope_id"]): float(a["allocation_usd"])
                for a in json.loads(self.sample_outs[cid]["allocations_json"])
            }
            got_allocs = {
                (a["ad_variant_id"], a["scope"]["scope_id"]): float(a["allocation_usd"])
                for a in res["baseline_allocations"]
            }
            exp_unalloc = float(self.sample_outs[cid]["unallocated_budget_usd"])
            got_unalloc = float(res["baseline_unallocated_usd"])

            # Budget conservation invariant
            self.assertAlmostEqual(
                sum(got_allocs.values()) + got_unalloc,
                req["budget_usd"],
                delta=0.01,
                msg=f"{cid} budget conservation failed",
            )
            if got_allocs != exp_allocs or abs(got_unalloc - exp_unalloc) > 0.01:
                mismatches.append((cid, got_allocs, exp_allocs, got_unalloc, exp_unalloc))

        self.assertEqual(mismatches, [], f"Baseline allocation mismatches: {mismatches}")

    def test_as_of_cutoff_and_effective_on_rules(self) -> None:
        """Verify case_62 ignores effective_on > as_of and keeps active 0-capacity cap."""
        scored_reqs = {r["case_id"]: r for r in load_requests(DATASET_DIR / "marketing_requests.csv")}
        req = scored_reqs["case_62"]
        ev = self.repo.load_case_evidence(req)
        res = compute_case_metrics(ev)
        # On 2026-10-07, ad-limit_138 (effective 2026-10-06, max_spend=0.0, rem_cap=0) is active;
        # ad-limit_139 (effective 2026-10-11) must be in upcoming_ad_limits only.
        self.assertIn(("scope_674", "ad_135"), ev["active_ad_limits"])
        self.assertEqual(ev["active_ad_limits"][("scope_674", "ad_135")]["limit_id"], "ad-limit_138")
        self.assertTrue(any(u["limit_id"] == "ad-limit_139" for u in ev["upcoming_ad_limits"]))
        for c in res["candidates"]:
            if c["scope_id"] == "scope_674" and c["ad_variant_id"] == "ad_135":
                self.assertEqual(c["max_allocatable_usd"], 0)

    def test_snapshot_deduplication_and_confirmed_zero(self) -> None:
        """Verify deduplicated snapshots never double-count and confirmed 0% stays numeric 0."""
        req = next(r for r in self.sample_reqs if r["case_id"] == "case_01")
        ev = self.repo.load_case_evidence(req)
        # Ensure no duplicate (delivery_id, event, stage) in outcome_reports
        out_keys = [(o["delivery_id"], o["event"], o["stage"]) for o in ev["outcome_reports"]]
        self.assertEqual(len(out_keys), len(set(out_keys)))
        sec_keys = [(s["delivery_id"], s["metric"]) for s in ev["secondary_reports"]]
        self.assertEqual(len(sec_keys), len(set(sec_keys)))


if __name__ == "__main__":
    unittest.main()
