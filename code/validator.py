"""Deterministic validator for campaign plans against output_json.md and metrics.py."""

from __future__ import annotations

from typing import Any


def validate_plan(
    plan: dict[str, Any],
    evidence: dict[str, Any],
    metrics_result: dict[str, Any],
) -> list[str]:
    """Return a list of human-readable validation errors (empty list == valid)."""
    errors: list[str] = []
    req = evidence["request"]
    budget = float(req["budget_usd"])

    required_top = {
        "allocations_json",
        "unallocated_budget_usd",
        "decision_metrics_json",
        "creative_recommendations_json",
        "comparisons_json",
        "evidence_refs_json",
        "rationale",
    }
    missing_top = sorted(required_top - set(plan.keys()))
    if missing_top:
        errors.append(f"Missing top-level keys: {missing_top}")
        return errors

    for list_key in (
        "allocations_json",
        "decision_metrics_json",
        "creative_recommendations_json",
        "comparisons_json",
        "evidence_refs_json",
    ):
        if not isinstance(plan[list_key], list):
            errors.append(f"{list_key} must be a JSON array, got {type(plan[list_key]).__name__}.")

    if not isinstance(plan["rationale"], str) or not plan["rationale"].strip():
        errors.append("rationale must be a non-empty string.")

    unalloc = plan["unallocated_budget_usd"]
    if not isinstance(unalloc, (int, float)) or isinstance(unalloc, bool) or unalloc < -1e-6:
        errors.append(f"unallocated_budget_usd must be a non-negative number, got {unalloc!r}.")
        unalloc_f = 0.0
    else:
        unalloc_f = float(unalloc)

    if errors:
        return errors

    # 1. Validate allocations_json, budget conservation, eligibility, caps, and secondary limits
    cand_by_key = {(c["ad_variant_id"], c["scope_id"]): c for c in metrics_result["candidates"]}
    scopes_by_id = {s["scope_id"]: s for s in evidence["scopes"]}
    seen_alloc_pairs: set[tuple[str, str]] = set()
    scope_totals: dict[str, float] = {}
    total_alloc = 0.0

    for idx, alloc in enumerate(plan["allocations_json"]):
        if not isinstance(alloc, dict):
            errors.append(f"allocations_json[{idx}] must be an object.")
            continue
        ad_id = alloc.get("ad_variant_id")
        scope_obj = alloc.get("scope")
        scope_id = scope_obj.get("scope_id") if isinstance(scope_obj, dict) else None
        amt = alloc.get("allocation_usd")

        if not ad_id or not scope_id:
            errors.append(f"allocations_json[{idx}] missing ad_variant_id or scope.scope_id.")
            continue
        if not isinstance(amt, (int, float)) or isinstance(amt, bool) or amt <= 0:
            errors.append(f"allocations_json[{idx}] ({ad_id}, {scope_id}) allocation_usd must be > 0, got {amt!r}.")
            continue

        pair = (ad_id, scope_id)
        if pair in seen_alloc_pairs:
            errors.append(f"Duplicate allocation for {pair}.")
        seen_alloc_pairs.add(pair)

        amt_f = float(amt)
        total_alloc += amt_f
        scope_totals[scope_id] = scope_totals.get(scope_id, 0.0) + amt_f

        cand = cand_by_key.get(pair)
        if cand is None:
            errors.append(f"Allocated pair {pair} has no eligible historical delivery in this case.")
            continue
        if not cand["eligible"]:
            errors.append(f"Allocated scope {scope_id} is ineligible (eligible=0).")
        if cand["ad_source"] != "campaign":
            errors.append(f"Allocated ad {ad_id} has ad_source={cand['ad_source']!r}; peer ads cannot be funded.")
        if cand["secondary_status"] != "confirmed" or cand["meets_limit"] is not True:
            errors.append(
                f"Allocated {pair} fails secondary limit check (status={cand['secondary_status']}, meets_limit={cand['meets_limit']})."
            )
        if amt_f > float(cand["max_allocatable_usd"]) + 0.01:
            errors.append(
                f"Allocated {amt_f} to {pair} exceeds max_allocatable_usd={cand['max_allocatable_usd']}."
            )

    for sid, stot in scope_totals.items():
        sc = scopes_by_id.get(sid)
        if sc and sc["max_spend_usd"] is not None and stot > float(sc["max_spend_usd"]) + 0.01:
            errors.append(f"Total allocated in {sid} ({stot}) exceeds scope max_spend_usd ({sc['max_spend_usd']}).")

    if abs((total_alloc + unalloc_f) - budget) > 0.01:
        errors.append(
            f"Budget mismatch: sum(allocations)={total_alloc} + unallocated={unalloc_f} != budget_usd={budget}."
        )

    # 2. Validate decision_metrics_json against deterministic metrics.py ground truth
    gt_by_key = {
        (dm["ad_variant_id"], dm["scope"]["scope_id"]): dm
        for dm in metrics_result["decision_metrics"]
    }
    seen_dm_keys: set[tuple[str, str]] = set()
    for idx, dm in enumerate(plan["decision_metrics_json"]):
        if not isinstance(dm, dict):
            errors.append(f"decision_metrics_json[{idx}] must be an object.")
            continue
        ad_id = dm.get("ad_variant_id")
        scope_obj = dm.get("scope")
        scope_id = scope_obj.get("scope_id") if isinstance(scope_obj, dict) else None
        key = (ad_id, scope_id)
        if key not in gt_by_key:
            errors.append(f"decision_metrics_json[{idx}] unknown pair {key}.")
            continue
        seen_dm_keys.add(key)
        gt = gt_by_key[key]
        p = dm.get("primary") or {}
        s = dm.get("secondary") or {}

        if p.get("status") != gt["primary"]["status"]:
            errors.append(
                f"decision_metrics {key} primary.status={p.get('status')!r}, expected {gt['primary']['status']!r}."
            )
        if gt["primary"]["value"] is not None:
            if p.get("value") is None or abs(float(p["value"]) - float(gt["primary"]["value"])) > 0.1:
                errors.append(
                    f"decision_metrics {key} primary.value={p.get('value')!r}, expected {gt['primary']['value']!r}."
                )

        if s.get("status") != gt["secondary"]["status"]:
            errors.append(
                f"decision_metrics {key} secondary.status={s.get('status')!r}, expected {gt['secondary']['status']!r}."
            )
        if s.get("meets_limit") != gt["secondary"]["meets_limit"]:
            errors.append(
                f"decision_metrics {key} secondary.meets_limit={s.get('meets_limit')!r}, expected {gt['secondary']['meets_limit']!r}."
            )
        if gt["secondary"]["value"] is None:
            if s.get("value") is not None:
                errors.append(f"decision_metrics {key} secondary.value must be null when pending/unavailable.")
        else:
            if s.get("value") is None or abs(float(s["value"]) - float(gt["secondary"]["value"])) > 0.1:
                errors.append(
                    f"decision_metrics {key} secondary.value={s.get('value')!r}, expected {gt['secondary']['value']!r}."
                )

    missing_dm = sorted(set(gt_by_key.keys()) - seen_dm_keys)
    if missing_dm:
        errors.append(f"decision_metrics_json missing required deterministic pairs: {missing_dm}")

    # 3. Validate comparisons_json structure & test feasibility math
    valid_comp_ids = {ab["comparison_id"] for ab in metrics_result["ab_summaries"]}
    for idx, comp in enumerate(plan["comparisons_json"]):
        if not isinstance(comp, dict):
            errors.append(f"comparisons_json[{idx}] must be an object.")
            continue
        st = comp.get("status")
        if st not in {"analyzed", "proposed"}:
            errors.append(f"comparisons_json[{idx}] status must be 'analyzed' or 'proposed', got {st!r}.")
        for list_f in ("arms", "varied", "held_fixed"):
            if not isinstance(comp.get(list_f), list):
                errors.append(f"comparisons_json[{idx}].{list_f} must be a list of strings.")
        if st == "analyzed":
            cid = comp.get("comparison_id")
            if cid not in valid_comp_ids:
                errors.append(f"comparisons_json[{idx}] analyzed comparison_id={cid!r} not in valid as_of ab_tests {sorted(valid_comp_ids)}.")
            if not comp.get("finding"):
                errors.append(f"comparisons_json[{idx}] analyzed comparison must include 'finding'.")
        elif st == "proposed":
            if comp.get("comparison_id") is not None:
                errors.append(f"comparisons_json[{idx}] proposed comparison must have comparison_id=null.")
            if not comp.get("decision_rule"):
                errors.append(f"comparisons_json[{idx}] proposed comparison must include 'decision_rule'.")
            if "estimated_cost_usd" in comp and comp["estimated_cost_usd"] is not None:
                est = float(comp["estimated_cost_usd"])
                avail = comp.get("available_for_test_usd")
                if avail is None or abs(float(avail) - unalloc_f) > 0.01:
                    errors.append(
                        f"comparisons_json[{idx}] available_for_test_usd={avail!r} must equal unallocated_budget_usd={unalloc_f}."
                    )
                expected_fits = (unalloc_f + 1e-9) >= est
                if comp.get("fits_budget") != expected_fits:
                    errors.append(
                        f"comparisons_json[{idx}] fits_budget={comp.get('fits_budget')!r} should be {expected_fits} (avail={unalloc_f}, cost={est})."
                    )
            if "fits_deadline" in comp and not isinstance(comp["fits_deadline"], bool):
                errors.append(f"comparisons_json[{idx}] fits_deadline must be boolean if provided.")

    # 3b. Ensure creative/copy/framing/opening proposed tests also populate creative_recommendations_json
    creative_kw = (
        "creative",
        "copy",
        "framing",
        "opening",
        "visual",
        "message",
        "wording",
        "cta",
        "hook",
        "caption",
        "still",
        "video",
        "image",
        "text",
        "script",
        "instruction",
        "headline",
        "cup",
    )
    has_creative_proposed = False
    for comp in plan["comparisons_json"]:
        if isinstance(comp, dict) and comp.get("status") == "proposed":
            blob = " ".join(
                str(x)
                for x in (comp.get("varied") or []) + (comp.get("arms") or [])
            ).lower()
            if any(kw in blob for kw in creative_kw):
                has_creative_proposed = True
                break
    if has_creative_proposed and not plan["creative_recommendations_json"]:
        errors.append(
            "comparisons_json proposes a creative/copy/framing/opening test, so creative_recommendations_json must not be empty; include the concrete creative/copy recommendation with exact reference."
        )

    # 4. Validate evidence_refs_json against as_of-filtered valid_source_ids whitelist
    valid_sources = set(metrics_result["valid_source_ids"])
    if not plan["evidence_refs_json"]:
        errors.append("evidence_refs_json must not be empty.")
    for idx, ref in enumerate(plan["evidence_refs_json"]):
        if not isinstance(ref, dict):
            errors.append(f"evidence_refs_json[{idx}] must be an object.")
            continue
        sid = ref.get("source_id")
        detail = ref.get("detail")
        if not sid or sid not in valid_sources:
            errors.append(f"evidence_refs_json[{idx}] invalid or future source_id={sid!r}.")
        if not isinstance(detail, str) or not detail.strip():
            errors.append(f"evidence_refs_json[{idx}] missing non-empty 'detail'.")

    return errors
