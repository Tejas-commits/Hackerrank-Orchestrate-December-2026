"""Deterministic metric calculation, constraint resolution, and baseline allocation."""

from __future__ import annotations

import math
from typing import Any


def format_ms_timestamp(ms: int) -> str:
    """Format milliseconds as MM:SS or MM:SS.d (matching sample_output.csv)."""
    total_sec = ms / 1000.0
    mins = int(total_sec // 60)
    rem = total_sec - mins * 60
    if abs(rem - round(rem)) < 1e-6:
        return f"{mins:02d}:{int(round(rem)):02d}"
    return f"{mins:02d}:{rem:04.1f}"


def check_secondary_limit(value_pct: float, operator: str, limit_pct: float) -> bool:
    """Evaluate secondary metric against limit using exact comparison."""
    if operator == "<=":
        return value_pct <= limit_pct + 1e-9
    if operator == ">=":
        return value_pct >= limit_pct - 1e-9
    raise ValueError(f"Unsupported secondary_operator: {operator}")


def _round_num(val: float) -> int | float:
    if abs(val - round(val)) < 1e-9:
        return int(round(val))
    return round(val, 2)


def compute_case_metrics(evidence: dict[str, Any]) -> dict[str, Any]:
    """Compute deterministic per-(ad, scope) metrics, A/B summaries, video segments, and baseline plan.

    ad_limits rules enforced:
    1. Only rows with reported_on <= as_of and effective_on <= as_of constrain today's spend;
       among multiple snapshots for (scope_id, ad_id), the latest (effective_on, reported_on, limit_id) wins.
    2. When remaining_capacity == 0, effective max_spend_usd is 0.0 (all 17 zero-capacity rows also have max_spend_usd == 0.0).
    3. Future-effective limits (reported_on <= as_of < effective_on) are exposed as upcoming context only.
    """
    req = evidence["request"]
    as_of = req["as_of"]
    objective = req["objective"]
    success_event = req["success_event"]
    sec_metric_name = req["secondary_metric"]
    sec_op = req["secondary_operator"]
    sec_limit = req["secondary_limit_pct"]
    outcome_val = req["outcome_value_usd"]
    incentive_cost = req["incentive_cost_usd"] or 0.0

    scopes_by_id = {s["scope_id"]: s for s in evidence["scopes"]}
    ads = evidence["ads"]
    active_limits = evidence["active_ad_limits"]

    # Index deduplicated outcome & secondary reports by delivery_id
    outcomes_by_del: dict[str, list[dict[str, Any]]] = {}
    for o in evidence["outcome_reports"]:
        outcomes_by_del.setdefault(o["delivery_id"], []).append(o)

    sec_by_del: dict[str, dict[str, Any]] = {}
    for s in evidence["secondary_reports"]:
        if s["metric"] == sec_metric_name:
            sec_by_del[s["delivery_id"]] = s

    # Group deliveries belonging to this case's scopes by (ad_id, scope_id)
    by_pair: dict[tuple[str, str], list[dict[str, Any]]] = {}
    del_by_id: dict[str, dict[str, Any]] = {}
    for d in evidence["deliveries"]:
        del_by_id[d["delivery_id"]] = d
        if d["scope_id"] in scopes_by_id:
            by_pair.setdefault((d["ad_id"], d["scope_id"]), []).append(d)

    decision_metrics: list[dict[str, Any]] = []
    candidates: list[dict[str, Any]] = []
    valid_source_ids: set[str] = {req["case_id"]}

    for s in evidence["scopes"]:
        valid_source_ids.add(s["scope_id"])
    for ad_id in ads:
        valid_source_ids.add(ad_id)
    for lim in active_limits.values():
        valid_source_ids.add(lim["limit_id"])

    for (ad_id, scope_id), dels in sorted(by_pair.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        scope = scopes_by_id[scope_id]
        ad = ads.get(ad_id, {})
        ad_source = ad.get("ad_source", "campaign")

        spend_usd = sum(float(d["spend_usd"]) for d in dels)
        impressions = sum(int(d["impressions"]) for d in dels)
        clicks = sum(int(d["clicks"]) for d in dels)

        # Primary outcomes: strictly stage == 'outcome' AND event == success_event
        matched_outcomes = []
        funnel_diagnostics = []
        for d in dels:
            valid_source_ids.add(d["delivery_id"])
            for o in outcomes_by_del.get(d["delivery_id"], []):
                if o["stage"] == "outcome" and o["event"] == success_event:
                    matched_outcomes.append(o)
                    valid_source_ids.add(o["report_id"])
                elif o["stage"] == "funnel":
                    funnel_diagnostics.append(o)

        primary_pending = any(
            (o["count"] is None) or (o["settles_on"] and o["settles_on"] > as_of)
            for o in matched_outcomes
        )
        if not matched_outcomes:
            primary_status = "unavailable"
            total_outcomes = None
        elif primary_pending:
            primary_status = "pending"
            total_outcomes = None
        else:
            primary_status = "confirmed"
            total_outcomes = sum(int(o["count"]) for o in matched_outcomes)

        # Compute primary metric value
        if objective == "cost_per_outcome":
            p_name, p_unit = "cost_per_outcome", "USD"
            if primary_status == "confirmed" and total_outcomes and total_outcomes > 0:
                p_val: int | float | None = _round_num(spend_usd / total_outcomes)
                p_raw = spend_usd / total_outcomes
            else:
                p_val = None
                p_raw = None
                if primary_status == "confirmed":
                    primary_status = "unavailable"
        elif objective == "max_confirmed_outcomes":
            p_name, p_unit = "confirmed_outcomes", "outcomes"
            p_val = total_outcomes if primary_status == "confirmed" else None
            p_raw = float(total_outcomes) if total_outcomes is not None else None
        elif objective == "net_value":
            p_name, p_unit = "net_value", "USD"
            if primary_status == "confirmed" and total_outcomes is not None and outcome_val is not None:
                nv = total_outcomes * (outcome_val - incentive_cost) - spend_usd
                p_val = _round_num(nv)
                p_raw = nv
            else:
                p_val = None
                p_raw = None
        else:
            p_name, p_unit, p_val, p_raw = objective, "USD", None, None

        # Secondary metric across deliveries
        sec_rows = [sec_by_del[d["delivery_id"]] for d in dels if d["delivery_id"] in sec_by_del]
        for sr in sec_rows:
            valid_source_ids.add(sr["report_id"])

        sec_pending = any(
            (sr["numerator"] is None) or (sr["settles_on"] and sr["settles_on"] > as_of)
            for sr in sec_rows
        )
        if not sec_rows:
            sec_status = "unavailable"
            sec_val: int | float | None = None
            sec_raw: float | None = None
            meets_limit: bool | None = None
        elif sec_pending:
            sec_status = "pending"
            sec_val = None
            sec_raw = None
            meets_limit = None
        else:
            tot_num = sum(int(sr["numerator"]) for sr in sec_rows)
            tot_den = sum(int(sr["denominator"]) for sr in sec_rows)
            if tot_den <= 0:
                sec_status = "unavailable"
                sec_val = None
                sec_raw = None
                meets_limit = None
            else:
                sec_status = "confirmed"
                sec_raw = (tot_num / tot_den) * 100.0
                sec_val = 0 if tot_num == 0 else _round_num(sec_raw)
                meets_limit = check_secondary_limit(sec_raw, sec_op, sec_limit)

        # Effective spend cap for (ad_id, scope_id)
        cap = req["budget_usd"]
        if scope["max_spend_usd"] is not None:
            cap = min(cap, float(scope["max_spend_usd"]))
        lim = active_limits.get((scope_id, ad_id))
        if lim is not None:
            cap = min(cap, float(lim["max_spend_usd"]))
            if lim["remaining_capacity"] is not None and int(lim["remaining_capacity"]) == 0:
                cap = 0.0
        if int(scope["eligible"]) != 1 or ad_source != "campaign":
            cap = 0.0

        dm_entry = {
            "ad_variant_id": ad_id,
            "scope": {"scope_id": scope_id},
            "spend_usd": _round_num(spend_usd),
            "qualifying_outcomes": total_outcomes,
            "primary": {
                "name": p_name,
                "value": p_val,
                "unit": p_unit,
                "status": primary_status,
            },
            "secondary": {
                "name": sec_metric_name,
                "value": sec_val,
                "unit": "percent",
                "status": sec_status,
                "operator": sec_op,
                "limit": _round_num(sec_limit),
                "meets_limit": meets_limit,
            },
        }
        decision_metrics.append(dm_entry)

        candidates.append(
            {
                "ad_variant_id": ad_id,
                "scope_id": scope_id,
                "ad_source": ad_source,
                "eligible": int(scope["eligible"]) == 1,
                "scope_max_spend_usd": scope["max_spend_usd"],
                "ad_limit": lim,
                "max_allocatable_usd": _round_num(max(0.0, cap)),
                "spend_usd": spend_usd,
                "impressions": impressions,
                "clicks": clicks,
                "qualifying_outcomes": total_outcomes,
                "primary_status": primary_status,
                "primary_raw": p_raw,
                "secondary_status": sec_status,
                "secondary_raw": sec_raw,
                "meets_limit": meets_limit,
                "funnel_diagnostics": funnel_diagnostics,
            }
        )

    baseline_allocations, unallocated_usd = compute_baseline_allocation(
        req=req,
        candidates=candidates,
        scopes_by_id=scopes_by_id,
    )

    ab_summaries = summarize_ab_tests(
        ab_rows=evidence["ab_tests"],
        del_by_id=del_by_id,
        outcomes_by_del=outcomes_by_del,
        sec_by_del=sec_by_del,
        req=req,
        valid_source_ids=valid_source_ids,
    )

    video_summaries = []
    for seg in evidence["video_segments"]:
        valid_source_ids.add(seg["segment_report_id"])
        starts = int(seg["playbacks_at_start"])
        clicks = int(seg["cta_clicks"])
        rate = round((clicks / starts) * 100.0, 2) if starts > 0 else 0.0
        video_summaries.append(
            {
                "segment_report_id": seg["segment_report_id"],
                "delivery_id": seg["delivery_id"],
                "timestamp_range": f"{format_ms_timestamp(seg['segment_start_ms'])}–{format_ms_timestamp(seg['segment_end_ms'])}",
                "playbacks_at_start": starts,
                "playbacks_at_end": int(seg["playbacks_at_end"]),
                "cta_clicks": clicks,
                "cta_clicks_per_100_playbacks": rate,
            }
        )

    return {
        "decision_metrics": decision_metrics,
        "candidates": candidates,
        "baseline_allocations": baseline_allocations,
        "baseline_unallocated_usd": unallocated_usd,
        "ab_summaries": ab_summaries,
        "video_summaries": video_summaries,
        "valid_source_ids": sorted(valid_source_ids),
    }


def compute_baseline_allocation(
    req: dict[str, Any],
    candidates: list[dict[str, Any]],
    scopes_by_id: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], int | float]:
    """Deterministically allocate budget across feasible, limit-passing candidates."""
    objective = req["objective"]
    budget = float(req["budget_usd"])
    if budget <= 0:
        return [], 0

    feasible = [
        c
        for c in candidates
        if c["eligible"]
        and c["ad_source"] == "campaign"
        and c["max_allocatable_usd"] > 0
        and c["primary_status"] == "confirmed"
        and c["primary_raw"] is not None
        and c["secondary_status"] == "confirmed"
        and c["meets_limit"] is True
    ]

    if objective == "net_value":
        feasible = [c for c in feasible if c["primary_raw"] > 0]
        feasible.sort(
            key=lambda c: (
                -(c["primary_raw"] / c["spend_usd"]) if c["spend_usd"] > 0 else 0.0,
                -c["primary_raw"],
                c["scope_id"],
                c["ad_variant_id"],
            )
        )
    elif objective == "max_confirmed_outcomes":
        feasible.sort(
            key=lambda c: (
                -(c["qualifying_outcomes"] / c["spend_usd"]) if c["spend_usd"] > 0 else 0.0,
                -(c["qualifying_outcomes"] or 0),
                c["scope_id"],
                c["ad_variant_id"],
            )
        )
    else:  # cost_per_outcome
        feasible.sort(
            key=lambda c: (
                c["primary_raw"],
                -(c["qualifying_outcomes"] or 0),
                c["scope_id"],
                c["ad_variant_id"],
            )
        )

    remaining_budget = budget
    scope_remaining: dict[str, float] = {}
    for sid, s in scopes_by_id.items():
        scope_remaining[sid] = float(s["max_spend_usd"]) if s["max_spend_usd"] is not None else budget

    allocations: list[dict[str, Any]] = []
    for c in feasible:
        if remaining_budget <= 1e-9:
            break
        sid = c["scope_id"]
        allow = min(remaining_budget, float(c["max_allocatable_usd"]), scope_remaining.get(sid, remaining_budget))
        if allow <= 1e-9:
            continue
        alloc_amt = _round_num(allow)
        allocations.append(
            {
                "ad_variant_id": c["ad_variant_id"],
                "scope": {"scope_id": sid},
                "allocation_usd": alloc_amt,
            }
        )
        remaining_budget -= float(alloc_amt)
        scope_remaining[sid] = scope_remaining.get(sid, budget) - float(alloc_amt)

    return allocations, _round_num(max(0.0, remaining_budget))


def summarize_ab_tests(
    ab_rows: list[dict[str, Any]],
    del_by_id: dict[str, dict[str, Any]],
    outcomes_by_del: dict[str, list[dict[str, Any]]],
    sec_by_del: dict[str, dict[str, Any]],
    req: dict[str, Any],
    valid_source_ids: set[str],
) -> list[dict[str, Any]]:
    """Summarize completed A/B comparisons visible by as_of."""
    by_comp: dict[str, list[dict[str, Any]]] = {}
    for row in ab_rows:
        by_comp.setdefault(row["comparison_id"], []).append(row)
        valid_source_ids.add(row["comparison_id"])

    summaries: list[dict[str, Any]] = []
    for comp_id, rows in sorted(by_comp.items()):
        arms: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            arms.setdefault(r["arm_id"], []).append(r)

        arm_details = []
        for arm_id, arm_rows in sorted(arms.items()):
            del_ids = [ar["delivery_id"] for ar in arm_rows]
            spend = sum(float(del_by_id[did]["spend_usd"]) for did in del_ids if did in del_by_id)
            outcomes = 0
            has_outcome = False
            for did in del_ids:
                for o in outcomes_by_del.get(did, []):
                    if o["stage"] == "outcome" and o["event"] == req["success_event"] and o["count"] is not None:
                        outcomes += int(o["count"])
                        has_outcome = True
            sec_num = 0
            sec_den = 0
            sec_pending = False
            has_sec = False
            for did in del_ids:
                sr = sec_by_del.get(did)
                if sr:
                    has_sec = True
                    if sr["numerator"] is None or (sr["settles_on"] and sr["settles_on"] > req["as_of"]):
                        sec_pending = True
                    else:
                        sec_num += int(sr["numerator"])
                        sec_den += int(sr["denominator"])

            sec_pct = None
            meets = None
            if has_sec and not sec_pending and sec_den > 0:
                raw_pct = (sec_num / sec_den) * 100.0
                sec_pct = 0 if sec_num == 0 else _round_num(raw_pct)
                meets = check_secondary_limit(raw_pct, req["secondary_operator"], req["secondary_limit_pct"])

            arm_details.append(
                {
                    "arm_id": arm_id,
                    "delivery_ids": del_ids,
                    "ad_ids": sorted({del_by_id[did]["ad_id"] for did in del_ids if did in del_by_id}),
                    "spend_usd": _round_num(spend),
                    "qualifying_outcomes": outcomes if has_outcome else None,
                    "cost_per_outcome_usd": _round_num(spend / outcomes) if (has_outcome and outcomes > 0) else None,
                    "secondary_pct": sec_pct,
                    "secondary_status": "pending" if sec_pending else ("confirmed" if sec_pct is not None else "unavailable"),
                    "meets_limit": meets,
                    "changed_element": arm_rows[0]["changed_element"],
                    "held_fixed": arm_rows[0]["held_fixed"],
                }
            )

        summaries.append(
            {
                "comparison_id": comp_id,
                "reported_on": rows[0]["reported_on"],
                "arms": arm_details,
            }
        )
    return summaries
