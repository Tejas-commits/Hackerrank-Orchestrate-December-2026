"""Per-case Gemini planner agent with deterministic evidence packing, repair loop, and trace logging."""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from google import genai
from google.genai import types

from config import (
    BASE_BACKOFF_SECONDS,
    DEFAULT_GEMINI_MODEL,
    MAX_RETRIES,
    PROMPTS_DIR,
    get_gemini_api_key,
)
from validator import validate_plan

FALLBACK_GEMINI_MODEL = "gemini-3.1-flash-lite"


def load_creative_cache() -> dict[str, Any]:
    cache_path = PROMPTS_DIR / "creative_cache.json"
    if not cache_path.exists():
        return {}
    return json.loads(cache_path.read_text(encoding="utf-8"))


def build_case_context(
    evidence: dict[str, Any],
    metrics_result: dict[str, Any],
    creative_cache: dict[str, Any],
) -> dict[str, Any]:
    """Assemble compact, case-scoped context for the LLM."""
    ads_context = []
    for ad_id, ad in sorted(evidence["ads"].items()):
        mp = (ad.get("media_path") or "").strip()
        cached_media = creative_cache.get(mp) if mp else None
        ads_context.append(
            {
                "ad_id": ad_id,
                "ad_source": ad.get("ad_source"),
                "brand": ad.get("brand"),
                "ad_copy": ad.get("ad_copy"),
                "cta": ad.get("cta"),
                "media_path": mp or None,
                "media_analysis": cached_media,
            }
        )

    scopes_context = [
        {
            "scope_id": s["scope_id"],
            "country": s["country"],
            "region": s["region"],
            "audience": s["audience"],
            "platform": s["platform"],
            "channel": s["channel"],
            "device": s["device"],
            "os": s["os"],
            "language": s["language"],
            "age_band": s["age_band"],
            "eligible": bool(s["eligible"]),
            "max_spend_usd": s["max_spend_usd"],
        }
        for s in evidence["scopes"]
    ]

    active_limits_ctx = [
        {
            "limit_id": lim["limit_id"],
            "scope_id": lim["scope_id"],
            "ad_id": lim["ad_id"],
            "max_spend_usd": lim["max_spend_usd"],
            "remaining_capacity": lim["remaining_capacity"],
            "effective_on": lim["effective_on"],
            "reported_on": lim["reported_on"],
            "reason": lim["reason"],
        }
        for lim in evidence["active_ad_limits"].values()
    ]

    return {
        "request": evidence["request"],
        "campaign_brief": evidence["brief"]["raw_text"],
        "scopes": scopes_context,
        "ads_and_creatives": ads_context,
        "active_ad_limits": active_limits_ctx,
        "upcoming_ad_limits_not_yet_effective": evidence["upcoming_ad_limits"],
        "deterministic_metrics": {
            "decision_metrics": metrics_result["decision_metrics"],
            "candidates": [
                {
                    "ad_variant_id": c["ad_variant_id"],
                    "scope_id": c["scope_id"],
                    "ad_source": c["ad_source"],
                    "eligible": c["eligible"],
                    "max_allocatable_usd": c["max_allocatable_usd"],
                    "spend_usd": c["spend_usd"],
                    "impressions": c["impressions"],
                    "clicks": c["clicks"],
                    "qualifying_outcomes": c["qualifying_outcomes"],
                    "primary_status": c["primary_status"],
                    "primary_raw": c["primary_raw"],
                    "secondary_status": c["secondary_status"],
                    "secondary_raw": c["secondary_raw"],
                    "meets_limit": c["meets_limit"],
                    "funnel_diagnostics": c["funnel_diagnostics"],
                }
                for c in metrics_result["candidates"]
            ],
            "baseline_allocations": metrics_result["baseline_allocations"],
            "baseline_unallocated_usd": metrics_result["baseline_unallocated_usd"],
        },
        "ab_summaries": metrics_result["ab_summaries"],
        "video_summaries": metrics_result["video_summaries"],
        "valid_source_ids": metrics_result["valid_source_ids"],
    }


def _call_gemini_json(
    client: genai.Client,
    model_id: str,
    system_prompt: str,
    contents: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Call Gemini with exponential backoff and 429-RPD model fallback."""
    models_to_try = [model_id]
    if FALLBACK_GEMINI_MODEL not in models_to_try:
        models_to_try.append(FALLBACK_GEMINI_MODEL)

    last_err: Exception | None = None
    for current_model in models_to_try:
        for attempt in range(MAX_RETRIES + 1):
            try:
                t0 = time.perf_counter()
                resp = client.models.generate_content(
                    model=current_model,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        system_instruction=system_prompt,
                        response_mime_type="application/json",
                        temperature=0.1,
                    ),
                )
                latency_ms = round((time.perf_counter() - t0) * 1000, 1)
                raw = (resp.text or "").strip()
                parsed = json.loads(raw)
                if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
                    parsed = parsed[0]
                if not isinstance(parsed, dict):
                    raise ValueError(f"Expected JSON object, got {type(parsed).__name__}")
                usage = getattr(resp, "usage_metadata", None)
                in_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
                out_tok = int(getattr(usage, "candidates_token_count", 0) or 0)
                meta = {
                    "model": current_model,
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "total_tokens": in_tok + out_tok,
                    "latency_ms": latency_ms,
                }
                return parsed, meta
            except Exception as exc:
                last_err = exc
                err_str = str(exc)
                if "getaddrinfo failed" in err_str or "NameResolutionError" in err_str:
                    raise RuntimeError(f"Network/DNS unavailable for Gemini API: {exc}") from exc
                m_delay = re.search(r"retryDelay[\"']?\s*[:=]\s*[\"']?(\d+)s", err_str)
                is_daily = "PerDay" in err_str or (m_delay is not None and int(m_delay.group(1)) > 120)
                if is_daily:
                    # Break inner loop to try fallback model
                    break
                if attempt >= MAX_RETRIES:
                    break
                sleep_s = (int(m_delay.group(1)) + 2.0) if m_delay else (BASE_BACKOFF_SECONDS * (2 ** attempt))
                time.sleep(sleep_s)

    raise RuntimeError(f"Gemini call failed across models {models_to_try}: {last_err}")


def _deterministic_fallback_plan(
    evidence: dict[str, Any],
    metrics_result: dict[str, Any],
) -> dict[str, Any]:
    """Safe deterministic fallback if LLM output fails validation after all retries."""
    req = evidence["request"]
    refs = [{"source_id": req["case_id"], "detail": "Deterministic fallback plan from verified request and reports."}]
    for dm in metrics_result["decision_metrics"]:
        refs.append(
            {
                "source_id": dm["scope"]["scope_id"],
                "detail": f"Evaluated {dm['ad_variant_id']} in {dm['scope']['scope_id']}.",
            }
        )
    return {
        "allocations_json": metrics_result["baseline_allocations"],
        "unallocated_budget_usd": metrics_result["baseline_unallocated_usd"],
        "decision_metrics_json": metrics_result["decision_metrics"],
        "creative_recommendations_json": [],
        "comparisons_json": [],
        "evidence_refs_json": refs,
        "rationale": "Allocated budget deterministically to eligible placements meeting primary objective and settled secondary limits.",
    }


def run_case(
    client: genai.Client,
    evidence: dict[str, Any],
    metrics_result: dict[str, Any],
    creative_cache: dict[str, Any],
    traces_dir: Path,
    model_id: str = DEFAULT_GEMINI_MODEL,
) -> dict[str, Any]:
    """Run planner + validator + up to 2 repair retries for one case and save trace."""
    req = evidence["request"]
    case_id = req["case_id"]
    system_prompt = (PROMPTS_DIR / "planner_system.txt").read_text(encoding="utf-8")
    repair_template = (PROMPTS_DIR / "repair_prompt.txt").read_text(encoding="utf-8")

    context_obj = build_case_context(evidence, metrics_result, creative_cache)
    context_str = json.dumps(context_obj, ensure_ascii=False)

    attempts: list[dict[str, Any]] = []
    total_in = 0
    total_out = 0
    total_latency_ms = 0.0
    models_used: set[str] = set()

    current_prompt = f"Plan the campaign for this case context:\n{context_str}"
    plan: dict[str, Any] = {}
    errors: list[str] = []
    fallback_used = False

    for retry_idx in range(3):  # 1 initial + up to 2 repairs
        try:
            plan, meta = _call_gemini_json(client, model_id, system_prompt, current_prompt)
            total_in += meta["input_tokens"]
            total_out += meta["output_tokens"]
            total_latency_ms += meta["latency_ms"]
            models_used.add(meta["model"])
            errors = validate_plan(plan, evidence, metrics_result)
            attempts.append(
                {
                    "attempt": retry_idx + 1,
                    "model": meta["model"],
                    "input_tokens": meta["input_tokens"],
                    "output_tokens": meta["output_tokens"],
                    "latency_ms": meta["latency_ms"],
                    "validation_errors": errors,
                }
            )
            if not errors:
                break
            err_bullets = "\n".join(f"- {e}" for e in errors)
            repair_msg = repair_template.format(
                case_id=case_id,
                errors_bulleted=err_bullets,
                budget_usd=req["budget_usd"],
            )
            current_prompt = (
                f"Case context:\n{context_str}\n\n"
                f"Previous invalid JSON:\n{json.dumps(plan, ensure_ascii=False)}\n\n"
                f"{repair_msg}"
            )
        except Exception as exc:
            errors = [f"Exception during attempt {retry_idx + 1}: {exc}"]
            attempts.append({"attempt": retry_idx + 1, "error": str(exc)})
            break

    if errors:
        fallback_used = True
        plan = _deterministic_fallback_plan(evidence, metrics_result)
        errors = validate_plan(plan, evidence, metrics_result)

    trace_record = {
        "case_id": case_id,
        "campaign_id": req["campaign_id"],
        "as_of": req["as_of"],
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "models_used": sorted(models_used),
        "input_tokens": total_in,
        "output_tokens": total_out,
        "total_tokens": total_in + total_out,
        "latency_ms": round(total_latency_ms, 1),
        "attempts": attempts,
        "fallback_used": fallback_used,
        "final_validation_errors": errors,
        "evidence_summary": {
            "scopes_count": len(evidence["scopes"]),
            "deliveries_count": len(evidence["deliveries"]),
            "active_ad_limits_count": len(evidence["active_ad_limits"]),
            "ab_tests_count": len(metrics_result["ab_summaries"]),
            "video_segments_count": len(metrics_result["video_summaries"]),
            "valid_source_ids": metrics_result["valid_source_ids"],
        },
        "final_plan": plan,
    }

    traces_dir.mkdir(parents=True, exist_ok=True)
    trace_path = traces_dir / f"{case_id}.json"
    trace_path.write_text(json.dumps(trace_record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    return trace_record
