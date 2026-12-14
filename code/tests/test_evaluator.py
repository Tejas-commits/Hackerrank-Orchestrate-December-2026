"""Unit tests for code/evaluation/main.py including negative mutation checks."""

from __future__ import annotations

import copy
import csv
import json
import sys
import unittest
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent.parent
EVAL_DIR = CODE_DIR / "evaluation"
REPO_ROOT = CODE_DIR.parent
for p in (str(CODE_DIR), str(EVAL_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from data_loader import DatasetRepository, load_requests
from main import _build_future_source_lookup, _load_creative_cache, evaluate_case
from metrics import compute_case_metrics


class TestEvaluatorMutations(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.repo = DatasetRepository()
        reqs = load_requests(REPO_ROOT / "dataset" / "sample_marketing_requests.csv")
        cls.req = next(r for r in reqs if r["case_id"] == "case_01")
        cls.evidence = cls.repo.load_case_evidence(cls.req)
        cls.metrics_result = compute_case_metrics(cls.evidence)
        cls.future_ids = _build_future_source_lookup(cls.repo, cls.req)
        cls.creative_cache = _load_creative_cache()

        sample_out = REPO_ROOT / "scratch_sample_out.csv"
        with sample_out.open("r", encoding="utf-8", newline="") as f:
            cls.base_row = next(r for r in csv.DictReader(f) if r["case_id"] == "case_01")

        trace_path = CODE_DIR / "traces_sample" / "case_01.json"
        cls.base_trace = json.loads(trace_path.read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls) -> None:
        cls.repo.close()

    def _eval(self, row: dict[str, str], trace: dict | None = None) -> dict:
        return evaluate_case(
            req=self.req,
            row=row,
            trace=trace if trace is not None else copy.deepcopy(self.base_trace),
            evidence=self.evidence,
            metrics_result=self.metrics_result,
            future_source_ids=self.future_ids,
            creative_cache=self.creative_cache,
        )

    def test_clean_case_01_passes(self) -> None:
        res = self._eval(copy.deepcopy(self.base_row))
        self.assertEqual(res["verdict"], "PASS", msg=f"Unexpected non-PASS: {res}")

    def test_future_date_leak_fails(self) -> None:
        row = copy.deepcopy(self.base_row)
        refs = json.loads(row["evidence_refs_json"])
        refs.append({"source_id": "secondary-report_05", "detail": "Leaked future report"})
        row["evidence_refs_json"] = json.dumps(refs)
        res = self._eval(row)
        self.assertEqual(res["verdict"], "FAIL")
        self.assertEqual(res["evidence"][0], "FAIL")
        self.assertTrue(any("Future-date cutoff leak" in m for m in res["evidence"][1]))

    def test_budget_mismatch_fails(self) -> None:
        row = copy.deepcopy(self.base_row)
        row["unallocated_budget_usd"] = str(float(row["unallocated_budget_usd"]) + 10.0)
        res = self._eval(row)
        self.assertEqual(res["verdict"], "FAIL")
        self.assertEqual(res["decision"][0], "FAIL")
        self.assertTrue(any("Budget conservation failed" in m for m in res["decision"][1]))

    def test_secondary_limit_breach_fails(self) -> None:
        row = copy.deepcopy(self.base_row)
        allocs = json.loads(row["allocations_json"])
        # ad_13 in scope_110 has confirmed secondary limit breach (meets_limit == False)
        allocs.append({"ad_variant_id": "ad_13", "scope": {"scope_id": "scope_110"}, "allocation_usd": 15.0})
        row["allocations_json"] = json.dumps(allocs)
        row["unallocated_budget_usd"] = str(float(row["unallocated_budget_usd"]) - 15.0)
        res = self._eval(row)
        self.assertEqual(res["verdict"], "FAIL")
        self.assertEqual(res["decision"][0], "FAIL")
        self.assertTrue(any("Secondary limit breach" in m for m in res["decision"][1]))

    def test_hallucinated_source_id_fails(self) -> None:
        row = copy.deepcopy(self.base_row)
        refs = json.loads(row["evidence_refs_json"])
        refs.append({"source_id": "fake_hallucinated_source_999", "detail": "Fabricated ref"})
        row["evidence_refs_json"] = json.dumps(refs)
        res = self._eval(row)
        self.assertEqual(res["verdict"], "FAIL")
        self.assertEqual(res["evidence"][0], "FAIL")
        self.assertTrue(any("Invalid/hallucinated source_id" in m for m in res["evidence"][1]))


if __name__ == "__main__":
    unittest.main()
