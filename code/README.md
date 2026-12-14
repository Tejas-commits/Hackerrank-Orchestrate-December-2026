# HackerRank Orchestrate · December 2026 — Campaign Planner Solution

## Overview

This directory contains a deterministic-grounded LLM campaign planning pipeline, constraint validator, offline multimodal media cache, and automated evaluator for the December 2026 Marketing Agency Orchestrate challenge.

## Directory Layout

- `main.py` — CLI entrypoint (`python code/main.py`) with bounded concurrency, exponential backoff, and atomic JSONL checkpoint/resume.
- `config.py` — Dataset/output paths, Gemini model defaults (`gemini-3.5-flash-lite` with `gemini-3.1-flash-lite` 429-RPD fallback), and per-1M token pricing.
- `data_loader.py` — Read-only SQLite + campaign brief loader enforcing strict `as_of` cutoffs across all 8 databases.
- `metrics.py` — Deterministic calculation of `cost_per_outcome`, `net_value`, full-budget reservation math, secondary limits, `pending`/`confirmed` statuses, A/B summaries, video segment summaries, and feasible baseline allocations.
- `media_cache.py` — One-time offline multimodal analyzer for all 88 assets in `dataset/media/` (60 `.jpg` + 28 `.mp4`), cached in `prompts/creative_cache.json`.
- `validator.py` — Deterministic schema, budget conservation, eligibility, cap, secondary limit, metric accuracy, test feasibility, and `valid_source_ids` checker.
- `agent.py` — Case context builder, structured JSON Gemini call, up to 2 validation-driven repair retries (`prompts/repair_prompt.txt`), safe deterministic fallback, and per-case trace logger (`traces/`).
- `checkpoint.py` — Atomic JSONL checkpoint manager and UTF-8 LF CSV writer (`output.csv`).
- `evaluation/main.py` — Independent evaluator & token/cost reporter generating `evaluation/evaluation.md` and `evaluation/usage_report.md`.
- `tests/` — Unit tests (`test_metrics_and_cutoffs.py`, `test_evaluator.py`).

## Setup

1. Install Python 3.11+ and dependencies:
   ```bash
   pip install -r code/requirements.txt
   ```
2. Configure your Gemini API key in `code/.env` (copy from `code/.env.example`):
   ```bash
   cp code/.env.example code/.env
   # Edit code/.env and set GEMINI_API_KEY=...
   ```
   *(Optional)* Verify connectivity:
   ```bash
   python code/check_gemini.py
   ```
   *(Optional — precomputed in `code/prompts/creative_cache.json`)* Re-run offline media inspection:
   ```bash
   python code/media_cache.py --verify
   ```

## Reproduction Commands

Generate `output.csv` at the repository root and all 500 scored traces in `code/traces/`:
```bash
python code/main.py
```

Run the automated evaluator and token/cost usage reporter (`code/evaluation/evaluation.md` and `code/evaluation/usage_report.md`):
```bash
python code/evaluation/main.py
```

Run unit & negative-mutation tests:
```bash
python -m unittest discover -s code/tests -v
```

## How Comparisons & Creative Evidence Are Used

- **A/B Comparisons (`ab_tests.sqlite`)**: Filtered strictly by `reported_on <= as_of`, joined to `delivery_report`, `outcome_reports`, and `secondary_reports`. The agent reports `analyzed` comparisons with explicit `comparison_id`, `arm_id`s, `varied` vs `held_fixed` factors, and per-arm primary/secondary metrics without attributing causality when multiple variables differ.
- **Peer Ads (`ad_source == 'peer'`)**: Never funded (`validator.py` rejects any allocation to `peer` or `eligible == 0`). Peer creatives are used strictly as directional creative/copy benchmarks when goal, audience, and window align.
- **Proposed Follow-Up Tests**: When requested, the agent emits `status: "proposed"` comparisons with `estimated_cost_usd`, `available_for_test_usd == unallocated_budget_usd` (test cost is never subtracted from `unallocated_budget_usd`), `fits_budget`, `fits_deadline` (accounting for delivery + `window_days` settlement), and a paired entry in `creative_recommendations_json` when creative/copy/framing/opening changes are proposed.

## How the Evaluator Audits Decisions

`code/evaluation/main.py` independently re-loads `dataset/` via `DatasetRepository` and `compute_case_metrics` for every `case_id` and assigns `PASS` / `WARN` / `FAIL` across three dimensions:
1. **Evidence**: Verifies trace presence/counts, `as_of` alignment, non-empty `evidence_refs_json`, and zero `reported_on > as_of` or `effective_on > as_of` or hallucinated `source_id`s.
2. **Reasoning**: Verifies `decision_metrics_json` matches `metrics.py` ground truth (`null` vs numeric `0`), creative/timestamp grounding against `video_segment_metrics` and `creative_cache.json`, A/B isolation (`varied`/`held_fixed`), and proposed test budget/deadline math.
3. **Decision**: Verifies `sum(allocations) + unallocated_budget_usd == budget_usd`, `eligible == 1`, `ad_source != 'peer'`, scope/ad caps, and settled `meets_limit == true` compliance.

## Model Costs & Nondeterminism Notes

- Runtime calls use `gemini-3.5-flash-lite` (with automatic `gemini-3.1-flash-lite` fallback on daily 429 RPD limits) at `temperature=0.1` and `response_mime_type="application/json"`.
- Deterministic metrics, `as_of` cutoffs, and allocation constraints are enforced in Python (`metrics.py` + `validator.py`), keeping numeric outputs reproducible; minor phrasing variations in `rationale`, `detail`, and `creative_recommendations_json` may occur across runs due to LLM sampling.
- Exact runtime call counts, input/output tokens, and estimated USD costs (plus a separate footnote for the one-time offline `media_cache.py` pass) are recorded in `code/evaluation/usage_report.md`.
