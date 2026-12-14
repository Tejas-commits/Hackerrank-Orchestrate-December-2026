"""Scorecard comparing generated sample output against dataset/sample_output.csv."""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parents[1]
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from config import DATASET_DIR
from data_loader import DatasetRepository, load_requests
from metrics import compute_case_metrics
from validator import validate_plan


def main() -> None:
    out_path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("scratch_sample_out.csv")
    traces_dir = Path(sys.argv[2]) if len(sys.argv) > 2 else (CODE_DIR / "traces_sample")

    reqs = load_requests(DATASET_DIR / "sample_marketing_requests.csv")
    with (DATASET_DIR / "sample_output.csv").open("r", encoding="utf-8", newline="") as f:
        ref_rows = {r["case_id"]: r for r in csv.DictReader(f)}
    with out_path.open("r", encoding="utf-8", newline="") as f:
        got_rows = {r["case_id"]: r for r in csv.DictReader(f)}

    repo = DatasetRepository()
    val_pass = 0
    alloc_match = 0
    dm_match = 0
    creative_cov = []
    comp_cov = []
    cite_counts = []
    total_in = 0
    total_out = 0
    fallbacks = 0
    repairs = 0

    try:
        for req in reqs:
            cid = req["case_id"]
            ev = repo.load_case_evidence(req)
            met = compute_case_metrics(ev)

            got = got_rows[cid]
            ref = ref_rows[cid]

            plan = {
                "allocations_json": json.loads(got["allocations_json"]),
                "unallocated_budget_usd": float(got["unallocated_budget_usd"]),
                "decision_metrics_json": json.loads(got["decision_metrics_json"]),
                "creative_recommendations_json": json.loads(got["creative_recommendations_json"]),
                "comparisons_json": json.loads(got["comparisons_json"]),
                "evidence_refs_json": json.loads(got["evidence_refs_json"]),
                "rationale": got["rationale"],
            }
            errs = validate_plan(plan, ev, met)
            if not errs:
                val_pass += 1
            else:
                print(f"VALIDATOR FAIL {cid}: {errs}")

            # Allocation & unallocated match
            got_alloc = {(a["ad_variant_id"], a["scope"]["scope_id"]): float(a["allocation_usd"]) for a in plan["allocations_json"]}
            ref_alloc = {(a["ad_variant_id"], a["scope"]["scope_id"]): float(a["allocation_usd"]) for a in json.loads(ref["allocations_json"])}
            if got_alloc == ref_alloc and abs(plan["unallocated_budget_usd"] - float(ref["unallocated_budget_usd"])) <= 0.01:
                alloc_match += 1
            else:
                print(f"ALLOC DIFF {cid}: got={got_alloc} (unalloc={plan['unallocated_budget_usd']}) vs ref={ref_alloc} (unalloc={ref['unallocated_budget_usd']})")

            # Decision metrics match
            got_dm = {(d["ad_variant_id"], d["scope"]["scope_id"]): d for d in plan["decision_metrics_json"]}
            ref_dm = {(d["ad_variant_id"], d["scope"]["scope_id"]): d for d in json.loads(ref["decision_metrics_json"])}
            ok_dm = True
            for k, rdm in ref_dm.items():
                if k not in got_dm:
                    ok_dm = False
                    break
                gdm = got_dm[k]
                if gdm["primary"]["status"] != rdm["primary"]["status"] or gdm["secondary"]["status"] != rdm["secondary"]["status"] or gdm["secondary"]["meets_limit"] != rdm["secondary"]["meets_limit"]:
                    ok_dm = False
                    break
            if ok_dm:
                dm_match += 1
            else:
                print(f"DM DIFF {cid}")

            # Qualitative coverage when reference has creative_recommendations or comparisons
            ref_cr = json.loads(ref["creative_recommendations_json"])
            if ref_cr:
                creative_cov.append((cid, len(plan["creative_recommendations_json"]) > 0))
            ref_cp = json.loads(ref["comparisons_json"])
            if ref_cp:
                comp_cov.append((cid, len(plan["comparisons_json"]) > 0))
            cite_counts.append(len(plan["evidence_refs_json"]))

            trace_file = traces_dir / f"{cid}.json"
            if trace_file.exists():
                tr = json.loads(trace_file.read_text(encoding="utf-8"))
                total_in += tr.get("input_tokens", 0)
                total_out += tr.get("output_tokens", 0)
                if tr.get("fallback_used"):
                    fallbacks += 1
                if len(tr.get("attempts", [])) > 1:
                    repairs += 1
    finally:
        repo.close()

    print("\n=== 37-SAMPLE SCORECARD ===")
    print(f"Validator pass:         {val_pass}/37")
    print(f"Allocation/budget match:{alloc_match}/37")
    print(f"Decision metrics match: {dm_match}/37")
    print(f"Creative rec coverage:  {sum(1 for _, ok in creative_cov if ok)}/{len(creative_cov)} ({[c for c, ok in creative_cov if not ok]})")
    print(f"Comparison coverage:    {sum(1 for _, ok in comp_cov if ok)}/{len(comp_cov)} ({[c for c, ok in comp_cov if not ok]})")
    print(f"Avg citations/case:     {sum(cite_counts)/len(cite_counts):.1f}")
    print(f"Repairs triggered:      {repairs} | Fallbacks used: {fallbacks}")
    print(f"Tokens: in={total_in:,}, out={total_out:,}, total={total_in+total_out:,} (avg={(total_in+total_out)/37:.0f}/case)")


if __name__ == "__main__":
    main()
