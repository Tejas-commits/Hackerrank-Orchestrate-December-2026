"""Automated evaluator and usage reporter for HackerRank Orchestrate December 2026."""

from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CODE_DIR = Path(__file__).resolve().parent.parent
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from config import (
    DATASET_DIR,
    EVAL_DIR,
    LOGS_DIR,
    MODEL_PRICING_PER_1M,
    PROMPTS_DIR,
    REPO_ROOT,
    SQLITE_FILES,
    TRACES_DIR,
)
from data_loader import DatasetRepository, load_requests
from metrics import compute_case_metrics


def _parse_json_cell(raw: str, field_name: str, errors: list[str]) -> Any:
    try:
        return json.loads(raw)
    except Exception as exc:
        errors.append(f"Invalid JSON in {field_name}: {exc}")
        return None


def _load_creative_cache() -> dict[str, Any]:
    path = PROMPTS_DIR / "creative_cache.json"
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _build_future_source_lookup(repo: DatasetRepository, req: dict[str, Any]) -> set[str]:
    """Return source_ids belonging to this campaign/case that exist ONLY after as_of."""
    as_of = req["as_of"]
    case_id = req["case_id"]
    campaign_id = req["campaign_id"]
    future_ids: set[str] = set()

    # Scopes & ads for this case/campaign
    scope_rows = repo._conn("case_scopes").execute(
        "SELECT scope_id FROM case_scopes WHERE case_id = ?", (case_id,)
    ).fetchall()
    scope_ids = [r["scope_id"] for r in scope_rows]
    ad_rows = repo._conn("ads").execute(
        "SELECT ad_id FROM ads WHERE campaign_id = ?", (campaign_id,)
    ).fetchall()
    ad_ids = [r["ad_id"] for r in ad_rows]

    if scope_ids:
        ph = ",".join("?" for _ in scope_ids)
        for r in repo._conn("ad_limits").execute(
            f"SELECT limit_id, reported_on, effective_on FROM ad_limits WHERE scope_id IN ({ph})",
            scope_ids,
        ):
            if r["reported_on"] > as_of or (r["effective_on"] and r["effective_on"] > as_of):
                future_ids.add(r["limit_id"])

        deliv_rows = repo._conn("delivery_report").execute(
            f"SELECT delivery_id, delivery_date FROM delivery_report WHERE scope_id IN ({ph})",
            scope_ids,
        ).fetchall()
        all_deliv_ids = [r["delivery_id"] for r in deliv_rows]
        for r in deliv_rows:
            if r["delivery_date"] > as_of:
                future_ids.add(r["delivery_id"])

        if all_deliv_ids:
            dph = ",".join("?" for _ in all_deliv_ids)
            for r in repo._conn("outcome_reports").execute(
                f"SELECT report_id, reported_on FROM outcome_reports WHERE delivery_id IN ({dph})",
                all_deliv_ids,
            ):
                if r["reported_on"] > as_of:
                    future_ids.add(r["report_id"])
            for r in repo._conn("secondary_reports").execute(
                f"SELECT report_id, reported_on FROM secondary_reports WHERE delivery_id IN ({dph})",
                all_deliv_ids,
            ):
                if r["reported_on"] > as_of:
                    future_ids.add(r["report_id"])
            for r in repo._conn("ab_tests").execute(
                f"SELECT comparison_id, reported_on FROM ab_tests WHERE delivery_id IN ({dph})",
                all_deliv_ids,
            ):
                if r["reported_on"] > as_of:
                    future_ids.add(r["comparison_id"])
            for r in repo._conn("video_segment_metrics").execute(
                f"SELECT segment_report_id, reported_on FROM video_segment_metrics WHERE delivery_id IN ({dph})",
                all_deliv_ids,
            ):
                if r["reported_on"] > as_of:
                    future_ids.add(r["segment_report_id"])

    return future_ids


def evaluate_case(
    req: dict[str, Any],
    row: dict[str, str] | None,
    trace: dict[str, Any] | None,
    evidence: dict[str, Any],
    metrics_result: dict[str, Any],
    future_source_ids: set[str],
    creative_cache: dict[str, Any],
) -> dict[str, Any]:
    """Audit one case_id across Evidence, Reasoning, and Decision."""
    case_id = req["case_id"]
    as_of = req["as_of"]
    budget = float(req["budget_usd"])

    ev_fails: list[str] = []
    ev_warns: list[str] = []
    rs_fails: list[str] = []
    rs_warns: list[str] = []
    dc_fails: list[str] = []
    dc_warns: list[str] = []

    if row is None:
        ev_fails.append("Missing row in output.csv.")
        return {
            "case_id": case_id,
            "verdict": "FAIL",
            "evidence": ("FAIL", ev_fails),
            "reasoning": ("FAIL", ["No output row to audit."]),
            "decision": ("FAIL", ["No output row to audit."]),
            "steps": "output_row(missing)",
        }

    # Parse JSON cells
    parse_errs: list[str] = []
    allocations = _parse_json_cell(row.get("allocations_json", ""), "allocations_json", parse_errs)
    decision_metrics = _parse_json_cell(row.get("decision_metrics_json", ""), "decision_metrics_json", parse_errs)
    creative_recs = _parse_json_cell(row.get("creative_recommendations_json", ""), "creative_recommendations_json", parse_errs)
    comparisons = _parse_json_cell(row.get("comparisons_json", ""), "comparisons_json", parse_errs)
    evidence_refs = _parse_json_cell(row.get("evidence_refs_json", ""), "evidence_refs_json", parse_errs)
    rationale = (row.get("rationale") or "").strip()

    try:
        unalloc = float(row.get("unallocated_budget_usd", ""))
    except Exception:
        unalloc = -1.0
        parse_errs.append(f"Invalid unallocated_budget_usd={row.get('unallocated_budget_usd')!r}")

    if parse_errs:
        ev_fails.extend(parse_errs)

    # --- 1. EVIDENCE AUDIT ---
    if trace is None:
        ev_warns.append("Missing trace JSON file.")
        step_str = f"data_loader(as_of={as_of}), metrics(baseline), trace(missing)"
    else:
        if trace.get("as_of") != as_of:
            ev_fails.append(f"Trace as_of={trace.get('as_of')!r} != request as_of={as_of!r}.")
        ev_sum = trace.get("evidence_summary") or {}
        if ev_sum.get("scopes_count") != len(evidence["scopes"]):
            ev_fails.append(
                f"Trace scopes_count={ev_sum.get('scopes_count')} != {len(evidence['scopes'])}."
            )
        if ev_sum.get("deliveries_count") != len(evidence["deliveries"]):
            ev_fails.append(
                f"Trace deliveries_count={ev_sum.get('deliveries_count')} != {len(evidence['deliveries'])}."
            )
        attempts = trace.get("attempts") or []
        val_errs = trace.get("final_validation_errors") or []
        step_str = (
            f"data_loader(as_of={as_of}, scopes={len(evidence['scopes'])}, deliv={len(evidence['deliveries'])}), "
            f"metrics(cands={len(metrics_result['candidates'])}), "
            f"agent(attempts={len(attempts)}, fallback={bool(trace.get('fallback_used'))}), "
            f"validator(errors={len(val_errs)})"
        )
        if trace.get("fallback_used"):
            dc_warns.append("Deterministic fallback was used after LLM retries.")

    valid_sources = set(metrics_result["valid_source_ids"])
    if not isinstance(evidence_refs, list) or not evidence_refs:
        ev_fails.append("evidence_refs_json is empty or not a list.")
    else:
        for idx, ref in enumerate(evidence_refs):
            if not isinstance(ref, dict):
                ev_fails.append(f"evidence_refs_json[{idx}] is not an object.")
                continue
            sid = ref.get("source_id")
            if not sid:
                ev_fails.append(f"evidence_refs_json[{idx}] missing source_id.")
            elif sid in future_source_ids:
                ev_fails.append(f"Future-date cutoff leak: source_id={sid!r} has reported_on/effective_on > as_of ({as_of}).")
            elif sid not in valid_sources:
                ev_fails.append(f"Invalid/hallucinated source_id={sid!r} not in as_of-valid sources.")
            if not (ref.get("detail") or "").strip():
                ev_warns.append(f"evidence_refs_json[{idx}] has empty detail.")

    # --- 2. REASONING AUDIT ---
    # 2a. decision_metrics_json vs metrics.py ground truth
    if isinstance(decision_metrics, list):
        gt_by_key = {
            (dm["ad_variant_id"], dm["scope"]["scope_id"]): dm
            for dm in metrics_result["decision_metrics"]
        }
        seen_keys: set[tuple[str, str]] = set()
        for idx, dm in enumerate(decision_metrics):
            if not isinstance(dm, dict):
                rs_fails.append(f"decision_metrics_json[{idx}] is not an object.")
                continue
            key = (dm.get("ad_variant_id"), (dm.get("scope") or {}).get("scope_id"))
            if key not in gt_by_key:
                rs_fails.append(f"decision_metrics_json[{idx}] unknown pair {key}.")
                continue
            seen_keys.add(key)
            gt = gt_by_key[key]
            p = dm.get("primary") or {}
            s = dm.get("secondary") or {}
            if p.get("status") != gt["primary"]["status"]:
                rs_fails.append(f"{key} primary.status={p.get('status')!r} != {gt['primary']['status']!r}.")
            if gt["primary"]["value"] is not None:
                if p.get("value") is None or abs(float(p["value"]) - float(gt["primary"]["value"])) > 0.1:
                    rs_fails.append(f"{key} primary.value={p.get('value')!r} != {gt['primary']['value']!r}.")
            if s.get("status") != gt["secondary"]["status"]:
                rs_fails.append(f"{key} secondary.status={s.get('status')!r} != {gt['secondary']['status']!r}.")
            if s.get("meets_limit") != gt["secondary"]["meets_limit"]:
                rs_fails.append(f"{key} secondary.meets_limit={s.get('meets_limit')!r} != {gt['secondary']['meets_limit']!r}.")
            if gt["secondary"]["value"] is None:
                if s.get("value") is not None:
                    rs_fails.append(f"{key} secondary.value must be null when pending/unavailable.")
            elif s.get("value") is None or abs(float(s["value"]) - float(gt["secondary"]["value"])) > 0.1:
                rs_fails.append(f"{key} secondary.value={s.get('value')!r} != {gt['secondary']['value']!r}.")
        missing_dm = sorted(set(gt_by_key.keys()) - seen_keys)
        if missing_dm:
            rs_fails.append(f"Missing decision_metrics pairs: {missing_dm}.")
    else:
        rs_fails.append("decision_metrics_json is not a list.")

    # 2b. Creative grounding
    if isinstance(creative_recs, list):
        for idx, cr in enumerate(creative_recs):
            if not isinstance(cr, dict):
                rs_fails.append(f"creative_recommendations_json[{idx}] is not an object.")
                continue
            ad_id = cr.get("ad_variant_id")
            if ad_id is not None and ad_id not in evidence["ads"]:
                rs_fails.append(f"creative_recommendations_json[{idx}] unknown ad_variant_id={ad_id!r}.")
            sid = cr.get("source_id")
            if sid and sid in future_source_ids:
                rs_fails.append(f"creative_recommendations_json[{idx}] cites future source_id={sid!r}.")
            elif sid and sid not in valid_sources:
                rs_fails.append(f"creative_recommendations_json[{idx}] cites invalid source_id={sid!r}.")
            ref_txt = str(cr.get("reference") or "")
            if not ref_txt.strip():
                rs_warns.append(f"creative_recommendations_json[{idx}] missing reference.")
            # Verify any MM:SS timestamp cited in reference against video_summaries or creative_cache
            ts_matches = re.findall(r"\b\d{2}:\d{2}(?:\.\d+)?\b", ref_txt)
            if ts_matches:
                known_ts = " ".join(
                    str(vs.get("range", "")) for vs in metrics_result["video_summaries"]
                )
                for ad in evidence["ads"].values():
                    mp = (ad.get("media_path") or "").strip()
                    if mp and mp in creative_cache:
                        known_ts += " " + json.dumps(creative_cache[mp])
                for ts in ts_matches:
                    if ts not in known_ts:
                        rs_warns.append(f"Timestamp {ts} in creative_recommendations_json[{idx}] not found in video_segment_metrics/creative_cache.")

    # 2c. Comparisons, A/B isolation & proposed test math
    valid_comp_ids = {ab["comparison_id"] for ab in metrics_result["ab_summaries"]}
    if isinstance(comparisons, list):
        for idx, comp in enumerate(comparisons):
            if not isinstance(comp, dict):
                rs_fails.append(f"comparisons_json[{idx}] is not an object.")
                continue
            st = comp.get("status")
            if st not in {"analyzed", "proposed"}:
                rs_fails.append(f"comparisons_json[{idx}] invalid status={st!r}.")
            for lf in ("arms", "varied", "held_fixed"):
                if not isinstance(comp.get(lf), list):
                    rs_fails.append(f"comparisons_json[{idx}].{lf} must be a list.")
            if st == "analyzed":
                cid = comp.get("comparison_id")
                if cid in future_source_ids:
                    rs_fails.append(f"Future-date leak: analyzed comparison_id={cid!r} has reported_on > as_of.")
                elif cid not in valid_comp_ids:
                    rs_fails.append(f"comparisons_json[{idx}] comparison_id={cid!r} not in valid as_of ab_tests.")
                if not comp.get("varied") or not comp.get("held_fixed"):
                    rs_warns.append(f"comparisons_json[{idx}] analyzed comparison missing varied or held_fixed for A/B isolation.")
                if not comp.get("finding"):
                    rs_fails.append(f"comparisons_json[{idx}] analyzed comparison missing finding.")
            elif st == "proposed":
                if comp.get("comparison_id") is not None:
                    rs_fails.append(f"comparisons_json[{idx}] proposed comparison must have comparison_id=null.")
                if not comp.get("decision_rule"):
                    rs_fails.append(f"comparisons_json[{idx}] proposed comparison missing decision_rule.")
                if "estimated_cost_usd" in comp and comp["estimated_cost_usd"] is not None:
                    est = float(comp["estimated_cost_usd"])
                    avail = comp.get("available_for_test_usd")
                    if avail is None or abs(float(avail) - unalloc) > 0.01:
                        rs_fails.append(
                            f"comparisons_json[{idx}] available_for_test_usd={avail!r} != unallocated_budget_usd={unalloc}."
                        )
                    expected_fits = (unalloc + 1e-9) >= est
                    if comp.get("fits_budget") != expected_fits:
                        rs_fails.append(
                            f"comparisons_json[{idx}] fits_budget={comp.get('fits_budget')!r} != {expected_fits}."
                        )
                if "fits_deadline" in comp and not isinstance(comp["fits_deadline"], bool):
                    rs_fails.append(f"comparisons_json[{idx}] fits_deadline must be boolean.")

    if not rationale:
        rs_warns.append("Empty rationale.")

    # --- 3. DECISION AUDIT ---
    cand_by_key = {(c["ad_variant_id"], c["scope_id"]): c for c in metrics_result["candidates"]}
    scopes_by_id = {s["scope_id"]: s for s in evidence["scopes"]}
    total_alloc = 0.0
    scope_totals: dict[str, float] = defaultdict(float)

    if not isinstance(allocations, list):
        dc_fails.append("allocations_json is not a list.")
    else:
        seen_pairs: set[tuple[str, str]] = set()
        for idx, alloc in enumerate(allocations):
            if not isinstance(alloc, dict):
                dc_fails.append(f"allocations_json[{idx}] is not an object.")
                continue
            ad_id = alloc.get("ad_variant_id")
            scope_id = (alloc.get("scope") or {}).get("scope_id")
            amt = alloc.get("allocation_usd")
            if not ad_id or not scope_id or not isinstance(amt, (int, float)) or isinstance(amt, bool) or amt <= 0:
                dc_fails.append(f"allocations_json[{idx}] invalid ad_id/scope_id/allocation_usd.")
                continue
            pair = (ad_id, scope_id)
            if pair in seen_pairs:
                dc_fails.append(f"Duplicate allocation for {pair}.")
            seen_pairs.add(pair)
            amt_f = float(amt)
            total_alloc += amt_f
            scope_totals[scope_id] += amt_f

            cand = cand_by_key.get(pair)
            if cand is None:
                dc_fails.append(f"Allocated {pair} has no eligible historical delivery.")
                continue
            if not cand["eligible"]:
                dc_fails.append(f"Allocated ineligible scope {scope_id} (eligible=0).")
            if cand["ad_source"] != "campaign":
                dc_fails.append(f"Allocated peer ad {ad_id} (ad_source={cand['ad_source']!r}).")
            if cand["secondary_status"] != "confirmed" or cand["meets_limit"] is not True:
                dc_fails.append(
                    f"Secondary limit breach/unsettled for {pair} (status={cand['secondary_status']}, meets_limit={cand['meets_limit']})."
                )
            if amt_f > float(cand["max_allocatable_usd"]) + 0.01:
                dc_fails.append(
                    f"Allocation {amt_f} for {pair} exceeds max_allocatable_usd={cand['max_allocatable_usd']}."
                )

        for sid, stot in scope_totals.items():
            sc = scopes_by_id.get(sid)
            if sc and sc["max_spend_usd"] is not None and stot > float(sc["max_spend_usd"]) + 0.01:
                dc_fails.append(f"Scope {sid} total {stot} exceeds scope max_spend_usd={sc['max_spend_usd']}.")

        if abs((total_alloc + unalloc) - budget) > 0.01:
            dc_fails.append(
                f"Budget conservation failed: sum(allocations)={total_alloc} + unallocated={unalloc} != budget_usd={budget}."
            )

    def _dim_status(fails: list[str], warns: list[str]) -> tuple[str, list[str]]:
        if fails:
            return "FAIL", fails + warns
        if warns:
            return "WARN", warns
        return "PASS", []

    ev_res = _dim_status(ev_fails, ev_warns)
    rs_res = _dim_status(rs_fails, rs_warns)
    dc_res = _dim_status(dc_fails, dc_warns)

    if "FAIL" in (ev_res[0], rs_res[0], dc_res[0]):
        overall = "FAIL"
    elif "WARN" in (ev_res[0], rs_res[0], dc_res[0]):
        overall = "WARN"
    else:
        overall = "PASS"

    return {
        "case_id": case_id,
        "verdict": overall,
        "evidence": ev_res,
        "reasoning": rs_res,
        "decision": dc_res,
        "steps": step_str,
    }


def _estimate_cost(model: str, in_tok: int, out_tok: int) -> float:
    rates = MODEL_PRICING_PER_1M.get(model, {"input": 0.10, "output": 0.40})
    return (in_tok / 1_000_000.0) * rates["input"] + (out_tok / 1_000_000.0) * rates["output"]


def build_usage_report(
    requests: list[dict[str, Any]],
    traces_by_case: dict[str, dict[str, Any]],
    media_usage_path: Path,
) -> str:
    """Aggregate per-model and overall token/call/cost metrics into Markdown."""
    total_reqs = len(requests)
    per_model: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"calls": 0, "input_tokens": 0, "output_tokens": 0}
    )
    fallback_count = 0

    for req in requests:
        cid = req["case_id"]
        tr = traces_by_case.get(cid)
        if not tr:
            continue
        if tr.get("fallback_used"):
            fallback_count += 1
        attempts = tr.get("attempts") or []
        if attempts:
            for att in attempts:
                m = att.get("model")
                if not m:
                    continue
                per_model[m]["calls"] += 1
                per_model[m]["input_tokens"] += int(att.get("input_tokens") or 0)
                per_model[m]["output_tokens"] += int(att.get("output_tokens") or 0)
        else:
            models = tr.get("models_used") or []
            m = models[0] if models else "unknown"
            per_model[m]["calls"] += 1
            per_model[m]["input_tokens"] += int(tr.get("input_tokens") or 0)
            per_model[m]["output_tokens"] += int(tr.get("output_tokens") or 0)

    lines = [
        "# Token & Cost Usage Report",
        "",
        f"- Generated: `{datetime.now(timezone.utc).isoformat()}`",
        f"- Total requests in run: **{total_reqs}**",
        f"- Traces found: **{len(traces_by_case)}**",
        f"- Deterministic fallbacks used: **{fallback_count}**",
        "",
        "## Per-Model Runtime Usage",
        "",
        "| Provider | Model | Calls | Input Tokens | Output Tokens | Total Tokens | Avg Tokens / Request | Est. Total Cost (USD) | Est. Cost / Request (USD) |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]

    grand_calls = 0
    grand_in = 0
    grand_out = 0
    grand_cost = 0.0
    denom = max(total_reqs, 1)

    for model in sorted(per_model.keys()):
        st = per_model[model]
        calls = st["calls"]
        in_tok = st["input_tokens"]
        out_tok = st["output_tokens"]
        tot_tok = in_tok + out_tok
        cost = _estimate_cost(model, in_tok, out_tok)

        grand_calls += calls
        grand_in += in_tok
        grand_out += out_tok
        grand_cost += cost

        lines.append(
            f"| Google Gemini | `{model}` | {calls:,} | {in_tok:,} | {out_tok:,} | {tot_tok:,} | "
            f"{tot_tok / denom:,.1f} | ${cost:.4f} | ${cost / denom:.6f} |"
        )

    grand_tot = grand_in + grand_out
    lines.append(
        f"| **All** | **Total** | **{grand_calls:,}** | **{grand_in:,}** | **{grand_out:,}** | **{grand_tot:,}** | "
        f"**{grand_tot / denom:,.1f}** | **${grand_cost:.4f}** | **${grand_cost / denom:.6f}** |"
    )

    lines.extend(["", "## Footnote: One-Time Offline Multimodal Cache Pass", ""])
    if media_usage_path.exists():
        m_stats: dict[str, dict[str, int]] = defaultdict(lambda: {"calls": 0, "in": 0, "out": 0})
        for raw_line in media_usage_path.read_text(encoding="utf-8").splitlines():
            if not raw_line.strip():
                continue
            rec = json.loads(raw_line)
            m = rec.get("model", "unknown")
            m_stats[m]["calls"] += 1
            m_stats[m]["in"] += int(rec.get("input_tokens") or 0)
            m_stats[m]["out"] += int(rec.get("output_tokens") or 0)

        m_tot_calls = sum(v["calls"] for v in m_stats.values())
        m_tot_in = sum(v["in"] for v in m_stats.values())
        m_tot_out = sum(v["out"] for v in m_stats.values())
        m_tot_cost = sum(_estimate_cost(m, v["in"], v["out"]) for m, v in m_stats.items())
        lines.append(
            f"> [!NOTE]\n"
            f"> Offline `media_cache.py` pre-inspection of the 88 media assets (`code/logs/media_cache_usage.jsonl`, excluded from per-request runtime totals above): "
            f"**{m_tot_calls}** calls, **{m_tot_in:,}** input tokens, **{m_tot_out:,}** output tokens, "
            f"**{m_tot_in + m_tot_out:,}** total tokens, estimated cost **${m_tot_cost:.4f}**."
        )
    else:
        lines.append("> [!NOTE]\n> No `code/logs/media_cache_usage.jsonl` found.")

    return "\n".join(lines) + "\n"


def build_evaluation_markdown(results: list[dict[str, Any]]) -> str:
    """Format per-case verdicts into evaluation.md."""
    counts = defaultdict(int)
    for r in results:
        counts[r["verdict"]] += 1

    lines = [
        "# Campaign Planner Evaluation Report",
        "",
        f"- Generated: `{datetime.now(timezone.utc).isoformat()}`",
        f"- Total Cases Audited: **{len(results)}**",
        f"- Verdicts: **PASS={counts['PASS']}**, **WARN={counts['WARN']}**, **FAIL={counts['FAIL']}**",
        "",
        "## Per-Case Verdicts",
        "",
        "| Case ID | Verdict | Evidence | Reasoning | Decision | Steps & Notes |",
        "| --- | --- | --- | --- | --- | --- |",
    ]

    for r in results:
        ev_s, ev_notes = r["evidence"]
        rs_s, rs_notes = r["reasoning"]
        dc_s, dc_notes = r["decision"]
        notes = ev_notes + rs_notes + dc_notes
        note_str = "; ".join(notes) if notes else "All checks passed."
        note_str = note_str.replace("|", "\\|").replace("\n", " ")
        lines.append(
            f"| `{r['case_id']}` | **{r['verdict']}** | {ev_s} | {rs_s} | {dc_s} | `{r['steps']}` — {note_str} |"
        )

    return "\n".join(lines) + "\n"


def run_evaluation(
    requests_path: Path,
    output_path: Path,
    traces_dir: Path,
    eval_out: Path,
    usage_out: Path,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    requests = load_requests(requests_path)
    creative_cache = _load_creative_cache()

    rows_by_case: dict[str, dict[str, str]] = {}
    if output_path.exists():
        with output_path.open("r", encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                rows_by_case[row["case_id"]] = row

    traces_by_case: dict[str, dict[str, Any]] = {}
    results: list[dict[str, Any]] = []
    repo = DatasetRepository()
    try:
        for req in requests:
            cid = req["case_id"]
            tpath = traces_dir / f"{cid}.json"
            trace = json.loads(tpath.read_text(encoding="utf-8")) if tpath.exists() else None
            if trace is not None:
                traces_by_case[cid] = trace
            evidence = repo.load_case_evidence(req)
            metrics_result = compute_case_metrics(evidence)
            future_ids = _build_future_source_lookup(repo, req)
            res = evaluate_case(
                req=req,
                row=rows_by_case.get(cid),
                trace=trace,
                evidence=evidence,
                metrics_result=metrics_result,
                future_source_ids=future_ids,
                creative_cache=creative_cache,
            )
            results.append(res)
    finally:
        repo.close()

    eval_out.parent.mkdir(parents=True, exist_ok=True)
    usage_out.parent.mkdir(parents=True, exist_ok=True)
    eval_out.write_text(build_evaluation_markdown(results), encoding="utf-8", newline="\n")
    usage_out.write_text(
        build_usage_report(requests, traces_by_case, LOGS_DIR / "media_cache_usage.jsonl"),
        encoding="utf-8",
        newline="\n",
    )

    summary = {"PASS": 0, "WARN": 0, "FAIL": 0}
    for r in results:
        summary[r["verdict"]] += 1
    return results, summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate campaign plans and report token/cost usage.")
    parser.add_argument("--requests", type=Path, default=DATASET_DIR / "marketing_requests.csv")
    parser.add_argument("--output", type=Path, default=REPO_ROOT / "output.csv")
    parser.add_argument("--traces-dir", type=Path, default=TRACES_DIR)
    parser.add_argument("--eval-out", type=Path, default=EVAL_DIR / "evaluation.md")
    parser.add_argument("--usage-out", type=Path, default=EVAL_DIR / "usage_report.md")
    args = parser.parse_args()

    _, summary = run_evaluation(
        requests_path=args.requests,
        output_path=args.output,
        traces_dir=args.traces_dir,
        eval_out=args.eval_out,
        usage_out=args.usage_out,
    )
    print(
        f"Evaluation complete: PASS={summary['PASS']} WARN={summary['WARN']} FAIL={summary['FAIL']} "
        f"| wrote {args.eval_out} and {args.usage_out}"
    )


if __name__ == "__main__":
    main()
