# Implementation Plan — HackerRank Orchestrate December 2026

> Verified against `AGENTS.md`, `SUBMISSION.md`, `agent_trace_instructions.md`, `problem_statement.md`, `dataset/output_json.md`, `code/`, and live inspection of `dataset/` on `2026-12-12`.

---

## 1. Submission & Compliance Checklist

- [ ] **Repository & `dataset/` integrity**: Keep all files inside `dataset/` unmodified and out of `code.zip`. Keep `log.txt`, `agent-trace/`, `agent-trace.zip`, `code.zip`, `output.csv`, and `chat_transcript.zip` out of version control (`.gitignore`).
- [ ] **Append-only `log.txt`**: Maintain `log.txt` at repo root beside `AGENTS.md` in UTF-8 with LF line endings. Start with a `SESSION START` block and append one entry per user turn with `User Prompt:`, `Agent Response Summary:`, `Actions:`, and `Context:` (marking summaries/omissions/redactions, never storing secrets).
- [ ] **Runnable solution inside `code/`**:
  - [ ] Place all agent, retrieval, validator, multimodal cache, prompt templates, dependency manifest (`code/requirements.txt`), runtime config template (`code/.env.example`), and `code/README.md` inside `code/`.
  - [ ] Document setup instructions and a single reproduction command (`python code/main.py`) in `code/README.md`, plus comparison logic, evaluator checks, and model cost/nondeterminism notes.
  - [ ] Store scored agent traces (for all 500 `marketing_requests.csv` cases) inside `code/traces/` so they are included in `code.zip`.
- [ ] **Output & File Hygiene (Windows LF)**: Explicitly write `output.csv`, `log.txt`, and evaluation reports with UTF-8 + LF (`newline="\n"`), compact single-line JSON in `_json` cells (`[]` when empty, JSON `null` for pending/unavailable, numeric `0` for confirmed zero), and bounded concurrency + exponential backoff in `code/main.py`.
- [ ] **Generated `output.csv` at repository root**:
  - [ ] Produce `output.csv` directly via `code/main.py` (never hand-edit or post-patch rows).
  - [ ] Exact 8-column header matching `dataset/output.csv`: `case_id,allocations_json,unallocated_budget_usd,decision_metrics_json,creative_recommendations_json,comparisons_json,evidence_refs_json,rationale`.
  - [ ] Exactly 500 data rows covering every `case_id` in `dataset/marketing_requests.csv`, UTF-8, LF line endings, compact single-line JSON arrays in `_json` cells (`[]` when empty, JSON `null` for pending/unavailable, numeric `0` for confirmed zero).
- [ ] **Evaluation & Token Reports inside `code/evaluation/`**:
  - [ ] `code/evaluation/evaluation.md`: One verdict (`PASS`/`WARN`/`FAIL`) per scored `case_id` (500 entries) covering **Evidence**, **Reasoning**, and **Decision**, with reasons and relevant steps.
  - [ ] `code/evaluation/usage_report.md`: Provider(s), model name(s), call counts, input/output tokens, total & average tokens per request, and estimated total & per-request cost for the final 500-request run that generated `output.csv`.
- [ ] **Final Submission Archives at repo root**:
  - [ ] `code.zip`: Staged cleanly from `code/` (excluding `.venv/`, `__pycache__/`, `.git/`, `dataset/`, `.env`, API keys, nested archives) so `main.py`, `README.md`, `traces/`, `evaluation/evaluation.md`, and `evaluation/usage_report.md` sit directly at the ZIP root.
  - [ ] `agent-trace.zip`: Built from `agent-trace/antigravity/<conversation-id>/` (containing `.system_generated/logs/transcript.jsonl` + sanitized attachments after closing/completing sessions), verified with `python -m zipfile -l` and `-t`.
  - [ ] `chat_transcript.zip`: Contains `log.txt` and `agent-trace.zip` directly at archive root (`python -m zipfile -c chat_transcript.zip log.txt agent-trace.zip`).

---

## 2. Verified Data & Schema Map

### 2.1 CSV Files

| File | Rows | Columns | Verified Key Findings |
| --- | ---: | ---: | --- |
| `dataset/marketing_requests.csv` | 500 | 13 | `case_id`, `campaign_id` (30 unique), `question` (329 unique), `as_of` (`2026-01-13`..`2026-12-20`), `decision_deadline` (`2026-01-17`..`2026-12-23`), `budget_usd` (`120`..`215`), `objective` (`cost_per_outcome`: 418, `net_value`: 52, `max_confirmed_outcomes`: 30), `success_event` (30), `outcome_value_usd` (`''`, `26.0`, `42.0`), `incentive_cost_usd` (`''` or `0.55`..`3.00`), `secondary_metric` (33), `secondary_operator` (`<=`, `>=`), `secondary_limit_pct` (`2`..`95`). **0 overlap** with `sample_marketing_requests.csv`. |
| `dataset/sample_marketing_requests.csv` | 37 | 13 | Same 13 columns, spanning all 30 campaigns (`cost_per_outcome`, `net_value`, `max_confirmed_outcomes`). |
| `dataset/sample_output.csv` | 37 | 8 | Worked reference outputs 1:1 matched by `case_id` to `sample_marketing_requests.csv`. |
| `dataset/output.csv` | 0 | 8 | Blank header template (`case_id,allocations_json,...`). |

### 2.2 SQLite Tables, Join Keys & `as_of` Cutoff Rules

```text
marketing_requests.case_id ──► case_scopes.case_id (scope_id)
marketing_requests.campaign_id ──► campaign_briefs/*.md & ads.campaign_id
case_scopes.scope_id ──► delivery_report.scope_id (delivery_id, ad_id)
case_scopes.scope_id + ads.ad_id ──► ad_limits.(scope_id, ad_id)
delivery_report.ad_id ──► ads.ad_id (ad_source: 'campaign' | 'peer')
delivery_report.delivery_id ──► outcome_reports.delivery_id
delivery_report.delivery_id ──► secondary_reports.delivery_id
delivery_report.delivery_id ──► ab_tests.delivery_id (grouped by comparison_id, arm_id)
delivery_report.delivery_id ──► video_segment_metrics.delivery_id
```

| SQLite DB & Table | Rows | Key Columns & Types | `as_of` Cutoff & Settlement Rules |
| --- | ---: | --- | --- |
| `case_scopes.sqlite` / `case_scopes` | 1,239 | `scope_id` (TEXT), `case_id` (TEXT), `country`, `region`, `audience`, `platform`, `channel`, `device`, `os`, `language`, `age_band` (TEXT), `eligible` (INTEGER 0/1), `max_spend_usd` (REAL, 593 null) | Static per `case_id`; only `eligible == 1` scopes may receive allocations (peer/ineligible scopes have `eligible == 0`). |
| `ads.sqlite` / `ads` | 221 | `ad_id` (TEXT), `campaign_id` (TEXT), `ad_copy` (TEXT), `cta` (TEXT), `media_path` (TEXT, 8 null/empty = text-only), `ad_source` (`campaign`: 207, `peer`: 14), `brand` (TEXT) | Static catalog; never allocate budget to `ad_source == 'peer'`. |
| `ad_limits.sqlite` / `ad_limits` | 792 | `limit_id`, `scope_id`, `ad_id` (TEXT), `max_spend_usd` (REAL, `0.0`..`160.0`), `remaining_capacity` (INTEGER, 18 non-null `0`..`12`), `effective_on`, `reported_on` (TEXT), `reason` (TEXT) | Filter `reported_on <= as_of` (and verify `effective_on <= as_of`; flag future effective dates if applicable). Cap allocation at `min(scope.max_spend_usd, ad_limit.max_spend_usd)`. |
| `delivery_report.sqlite` / `delivery_report` | 2,155 | `delivery_id`, `scope_id`, `ad_id`, `delivery_date` (TEXT `2025-02-18`..`2026-12-09`), `impressions`, `clicks`, `interactions` (INTEGER), `video_starts` (INTEGER, 1,252 null), `spend_usd` (REAL) | Filter `delivery_date <= as_of`. |
| `outcome_reports.sqlite` / `outcome_reports` | 4,571 | `report_id`, `delivery_id`, `event`, `stage` (`funnel`: 2,289, `outcome`: 2,282), `count` (INTEGER), `reported_on`, `settles_on` (TEXT, 4,509 null), `measurement_definition` (TEXT, 522 non-null) | Filter `reported_on <= as_of` (54 scored rows have `reported_on > as_of` and MUST be excluded). If `settles_on > as_of` (32 scored rows) or `count IS NULL`, mark primary status `pending` / `unavailable` rather than `confirmed`. |
| `secondary_reports.sqlite` / `secondary_reports` | 2,193 | `report_id`, `delivery_id`, `metric`, `numerator` (INTEGER, 77 null), `denominator` (INTEGER `6`..`2227`), `window_days` (INTEGER `2`..`8`), `reported_on`, `settles_on` (TEXT, 2,116 null) | Filter `reported_on <= as_of` (11 scored rows have `reported_on > as_of`). A delivery can have both a pending stub (`reported_on <= as_of`, `numerator IS NULL`, `settles_on > as_of`) and a later settled row (`reported_on > as_of`). When `numerator IS NULL` or `settles_on > as_of` (12 scored rows), set `status="pending"`, `value=null`, `meets_limit=null`. |
| `ab_tests.sqlite` / `ab_tests` | 210 | `comparison_id`, `arm_id`, `delivery_id`, `assignment_method`, `changed_element`, `held_fixed`, `reported_on` (TEXT `2025-07-28`..`2026-12-17`) | Filter `reported_on <= as_of`. Join `delivery_id` to `delivery_report`, `outcome_reports`, and `secondary_reports` for arm metrics. |
| `video_segment_metrics.sqlite` / `video_segment_metrics` | 594 | `segment_report_id`, `delivery_id`, `segment_start_ms`, `segment_end_ms`, `playbacks_at_start`, `playbacks_at_end`, `cta_clicks` (INTEGER), `reported_on` (TEXT) | Filter `reported_on <= as_of`. Compute CTA rate as `cta_clicks / playbacks_at_start * 100` and format `ms` as `MM:SS–MM:SS` (with tenths when non-integer seconds, e.g., `00:04–00:07.8`). |

### 2.3 Briefs & Media Inventory

- **`dataset/campaign_briefs/`**: 30 Markdown files (0.02 MB total), one per `campaign_id`, containing goal, target geography/audience, primary metric, qualifying outcome definition, total campaign budget, testing allowance, and decision deadline.
- **`dataset/media/`**: 88 files (22.33 MB total) across 30 brand folders — **60 `.jpg` images** and **28 `.mp4` videos** (top folders: `dailyobjects`: 9, `chagee`: 6, `ikea`: 4, `target`: 4, `cadbury`: 3, 25 others: 1–2 each). 8 ads in `ads.sqlite` are text-only (`media_path` empty/null).

---

## 3. Edge Cases Observed in the 37 Sample Plans (Rules to Enforce)

- [ ] **Partial and `$0` allocations**: In `sample_output.csv`, 25/37 cases are partial allocations, 10/37 are full, and 2/37 allocate `$0` (`case_13` all candidates fail or are pending -> `$200` unallocated; `case_34` `$0` diagnostic budget). Always enforce `sum(allocation_usd) + unallocated_budget_usd == budget_usd` and never fund ineligible/breaching/unsettled ads just to spend the budget.
- [ ] **Cap & capacity enforcement**: Respect `case_scopes.eligible == 1`, `case_scopes.max_spend_usd`, `ad_limits.max_spend_usd` (e.g., `case_01` caps `ad_12` at `$55`, `ad_limits` blocks market-mismatched creatives with `max_spend_usd = 0.0`), and `ad_limits.remaining_capacity` when present.
- [ ] **Secondary limit breaches & status semantics**:
  - [ ] Evaluate `secondary_operator` (`<=` or `>=`) against `secondary_limit_pct` (`numerator / denominator * 100`).
  - [ ] Confirmed breach -> `meets_limit: false` (96/270 metric rows in samples); never fund a breaching placement.
  - [ ] Pending/unsettled (`numerator IS NULL` or `settles_on > as_of`) -> `status: "pending"`, `value: null`, `meets_limit: null` (64/270 sample rows); do not assume a pending ad passes.
  - [ ] Confirmed zero rate (`numerator == 0`) -> numeric `0` (not `null`), `status: "confirmed"`. Empty JSON lists -> `[]`.
- [ ] **A/B isolation & pooling**: For `ab_tests` (`status: "analyzed"`), cite `comparison_id` and `arm_id`s, explicitly list `varied` vs `held_fixed`, and report spend, outcomes, primary metric, and secondary limit status per arm. Never attribute causality to a single creative element when multiple variables or flights differ (`case_33`). Only pool deliveries when design/audience/measurement window match.
- [ ] **Language & creative-placement verification**: Match `case_scopes.language` against `ads.ad_copy` language (2 explicit language cases in the 500 scored set) and verify market/storefront names in copy/images (e.g., Parbhani vs Nashik parlour wording, 16 cases).
- [ ] **Peer ads (`ad_source == 'peer'`)**: Use peer creatives strictly as inspiration or comparable benchmarks when goal, audience, and window align (`case_33`: Meesho free-delivery copy vs bundled discount); never allocate budget to peer ads or treat peer results as client performance.
- [ ] **Video segment timestamps**: Cite exact `MM:SS–MM:SS` ranges from `video_segment_metrics` (`case_01`: `00:03–00:04`; `case_34`: `00:04–00:07.8`) alongside `cta_clicks / playbacks_at_start * 100` when recommending video cuts.
- [ ] **Proposed test cost & timing feasibility**:
  - [ ] `estimated_cost_usd` = sum of both test arms + any one-time setup fees.
  - [ ] `available_for_test_usd` = `unallocated_budget_usd` (test cost is NOT subtracted from `unallocated_budget_usd`).
  - [ ] `fits_budget = available_for_test_usd >= estimated_cost_usd` (`case_636`: `$50 <= $60` -> `true`; `case_637`: `$50 <= $30` -> `false`).
  - [ ] Include `fits_deadline` when a result deadline is specified, accounting for both delivery duration and reporting/settlement window (`window_days`).
- [ ] **`net_value` & reservation math**:
  - [ ] Standard `net_value = outcomes * (outcome_value_usd - incentive_cost_usd) - spend_usd` (verified on `case_12` and `case_27`).
  - [ ] Full-budget reservation blocks (14 scored requests): compute `floor(reservation_price * hist_outcomes / hist_spend)`, multiply by net per-order contribution `(basket_contribution - incentive_cost_usd)`, subtract `reservation_price`, check settled secondary limit, and leave budget unallocated if neither option yields positive net value.

---

## 4. Architecture & File Layout (Pure Python inside `code/`)

Building directly on the empty starter files `code/main.py` and `code/evaluation/main.py`:

```text
code/
├── main.py                  # CLI entrypoint (`python code/main.py`)
├── config.py                # Paths, provider/model settings from env, pricing table
├── data_loader.py           # Read-only SQLite + brief loader with strict as_of cutoff filtering
├── metrics.py               # Deterministic primary/secondary/net_value/reservation/AB/video math
├── media_cache.py           # Offline one-time multimodal analyzer for the 88 media assets
├── validator.py             # Schema + budget/cap/secondary-limit/citation deterministic checker
├── agent.py                 # Context builder, structured JSON LLM call, repair loop, trace logger
├── checkpoint.py            # Atomic JSONL checkpoint/resume + UTF-8 LF CSV writer
├── prompts/
│   ├── creative_cache.json  # Cached structured descriptions & timestamps for 88 media files
│   ├── media_analyzer.txt   # Prompt for offline image/video inspection
│   ├── planner_system.txt   # System prompt aligned to output_json.md & sample_output.csv
│   └── repair_prompt.txt    # Targeted correction prompt triggered on validator errors
├── traces/                  # Scored per-case JSON traces (`case_*.json`) included in code.zip
├── evaluation/
│   ├── main.py              # Full evaluator -> writes evaluation.md & usage_report.md
│   ├── evaluation.md        # Per-case Evidence / Reasoning / Decision verdicts (500 cases)
│   └── usage_report.md      # Exact provider/model/calls/tokens/cost report for final run
├── tests/                   # Unit & sample-regression tests (37 sample cases + edge cases)
├── requirements.txt
├── .env.example
└── README.md
```

- **Deterministic Snapshot & Stage Rules**:
  - When a `delivery_id` has multiple rows in `outcome_reports` or `secondary_reports` with `reported_on <= as_of`, select the **latest valid snapshot** (by `reported_on`, tie-broken by `report_id`) and never double-count.
  - Filter primary outcomes strictly by `stage == 'outcome'` and `event == success_event` (retain `stage == 'funnel'` as diagnostic context only).
  - Resolve `ad_limits` `remaining_capacity` (18 non-null rows) and `effective_on > as_of` rules deterministically in `code/metrics.py`.

### Key Pipeline Stages
1. **Offline Multimodal Cache (`code/media_cache.py`)**: Inspect all 88 files in `dataset/media/` (60 `.jpg` + 28 `.mp4`) once via Gemini (`google-genai`) using `GEMINI_API_KEY` from `code/.env`, extracting visual scene details, on-screen text, spoken/audio cues, language, and timestamped moments (aligned with `video_segment_metrics`), storing the result in `code/prompts/creative_cache.json`. Log offline cache token usage separately from the 500-case runtime totals in `code/evaluation/usage_report.md`.
2. **Deterministic Retrieval, `as_of` Filtering & Baseline Allocator (`code/data_loader.py` + `code/metrics.py`)**: For a given `case_id`, load the campaign brief, `case_scopes`, `ads` (splitting `campaign` vs `peer`), `ad_limits` (`reported_on <= as_of`), `delivery_report` (`delivery_date <= as_of`), `outcome_reports` (`reported_on <= as_of`, latest snapshot per `delivery_id`, `stage == 'outcome'` & `event == success_event`), `secondary_reports` (`reported_on <= as_of`, latest snapshot per `delivery_id`), `ab_tests` (`reported_on <= as_of`), and `video_segment_metrics` (`reported_on <= as_of`). Pre-compute exact primary/secondary values, `net_value`, reservation projections, `max_allocatable_usd`, valid `source_id` whitelist, and a **deterministic feasible baseline allocation** (respecting `eligible == 1`, `ad_source != 'peer'`, caps, settled secondary limits, and `net_value`/reservation math) passed as verified context to the LLM.
3. **Structured Agent, Concurrency & Repair Loop (`code/agent.py` + `code/validator.py` + `code/main.py`)**:
   - Use `google-genai` (Gemini Flash) with `GEMINI_API_KEY` from `code/.env` (never printed or logged) and a connectivity/model-list check script (`code/check_gemini.py`). Run with bounded concurrency + exponential backoff in `code/main.py`.
   - Feed the verified deterministic evidence pack + baseline allocation + creative cache entries + request question into the LLM to produce strict JSON matching `dataset/output_json.md`.
   - Run `validator.py` on the response: checks JSON schema, `sum(allocations) + unallocated == budget_usd`, `eligible == 1`, scope & ad spend caps, `ad_source != 'peer'`, secondary limit compliance (no funding on `meets_limit == false` or `pending` when prohibited), `null` vs `0` vs `[]`, exact metric numbers vs deterministic math, `evidence_refs_json` IDs, and test cost/deadline math.
   - If any check fails, automatically send the exact violation list back to the LLM via `repair_prompt.txt` (up to 2 repair retries) before accepting or falling back safely.
   - Record full prompt/tool/evidence/validation trace + exact input/output token counts and latency to `code/traces/<case_id>.json`.
4. **Checkpoint/Resume & CSV Output (`code/checkpoint.py`)**: Append each completed `case_id` atomically to a JSONL checkpoint so 500-case runs can safely resume after interruptions without losing progress or duplicating calls; emit `output.csv` at repo root using UTF-8, LF endings, and compact single-line JSON.
5. **Automated Evaluator (`code/evaluation/main.py`)**: Audits all 500 `code/traces/*.json` + `output.csv` against deterministic ground-truth checks (Evidence cutoff/scope/citations, Reasoning math/creative/A-B/test feasibility, Decision objective/budget/caps/secondary limits), outputs `code/evaluation/evaluation.md` (500 verdicts) and `code/evaluation/usage_report.md`, and supports `--sample` mode to score against the 37 `dataset/sample_output.csv` cases.

---

## 5. Phased Checklist (~12–14 Active Hours)

- [x] **Phase 1: Core Data, Cutoff & Math Engine (Hours 1–3)**
  - [x] Implement `code/config.py`, `code/data_loader.py`, and `code/metrics.py` with strict `as_of` filtering across all 8 SQLite DBs and `campaign_briefs/*.md` parsing.
  - [x] Verify against all 37 `sample_marketing_requests.csv` + `sample_output.csv` rows that deterministic primary/secondary metrics, pending statuses, `net_value`, caps, and `ab_tests` match 100%.
  - [x] Verification command: `python -m unittest discover -s code/tests -v`.
- [x] **Phase 2: Offline Multimodal Creative Cache (Hours 3–5)**
  - [x] Implement `code/media_cache.py` + `code/prompts/media_analyzer.txt` to inspect all 60 `.jpg` and 28 `.mp4` assets once and save `code/prompts/creative_cache.json`.
  - [x] Spot-check key creatives (`case_01`, `case_33`, `case_34`, `case_16` Amul, `case_10` language/Seoul, peer ads) to confirm accurate copy/visual/timestamp details.
  - [x] Verification command: `python code/media_cache.py --verify`.
- [x] **Phase 3: Constraint Validator & Agent Loop (Hours 5–8)**
  - [x] Implement `code/validator.py`, `code/agent.py`, `code/checkpoint.py`, `code/main.py`, and prompt templates (`planner_system.txt`, `repair_prompt.txt`).
  - [x] Run end-to-end on the 37 `sample_marketing_requests.csv` cases, compare decisions/metrics/allocations/tests against `sample_output.csv`, and tune prompts/repair rules until 37/37 pass validation and match worked-plan behavior.
  - [x] Verification command: `python code/main.py --input dataset/sample_marketing_requests.csv --output scratch_sample_out.csv --traces-dir code/traces_sample`.
- [x] **Phase 4: Automated Evaluator & Usage Reporter (Hours 8–10)**
  - [x] Implement `code/evaluation/main.py` to audit Evidence, Reasoning, and Decision per `case_id` and aggregate exact token/call/cost metrics from traces.
  - [x] Test evaluator on the 37-case sample run (plus negative/synthetic mutation tests to confirm the evaluator catches cutoff leaks, limit breaches, and math errors).
  - [x] Verification command: `python code/evaluation/main.py --requests dataset/sample_marketing_requests.csv --output scratch_sample_out.csv --traces-dir code/traces_sample`.
- [x] **Phase 5: Full 500-Case Run, Audit & Packaging (Hours 10–13)**
  - [x] Run `python code/main.py` on `dataset/marketing_requests.csv` (with checkpoint/resume enabled) to generate `output.csv` at repo root and 500 traces in `code/traces/`.
  - [x] Run `python code/evaluation/main.py` to generate `code/evaluation/evaluation.md` and `code/evaluation/usage_report.md`; inspect any `FAIL`/`WARN` verdicts, fix code/prompts if systemic issues appear, and re-run affected pipeline cleanly.
  - [x] Write `code/README.md`, `code/requirements.txt`, `code/.env.example`, and `.gitignore`.
  - [x] Stage and verify `code.zip`, plus integrity check `output.csv` (500 rows, UTF-8 LF, valid JSON cells).
  - [x] Verification commands:
    - `python code/main.py`
    - `python code/evaluation/main.py`
    - `python -m zipfile -l code.zip` & `python -m zipfile -t code.zip`

---

## 6. Risks & Open Questions

1. **LLM Provider & Model Verification**: Using `google-genai` with `GEMINI_API_KEY` from `code/.env`. Verify exact available Gemini Flash model IDs via `code/check_gemini.py` before Phase 2/3.
2. **`net_value` & Reservation Math in Scored Requests**: 52/500 scored requests use `objective=net_value`, and 14 mention full-budget "reservation" rules where `outcome_value_usd` is blank in the CSV and instead appears in `question` or `campaign_briefs/*.md` ("signed basket contribution"). Deterministic regex/structured parsing of the brief + question for reservation price, basket contribution, and per-order incentive must be cross-checked by the LLM and validator.
3. **`ad_limits.effective_on` & `remaining_capacity`**: Resolving exact rules across the 18 non-null `remaining_capacity` rows and any `effective_on > as_of` rows in Phase 1 (`code/metrics.py`).
4. **Test Timing / Deadline Feasibility (`fits_deadline`)**: `sample_output.csv` had 0 `fits_deadline` cases, whereas `marketing_requests.csv` has 43 `deadline` and 44 `settle` mentions. We must derive exact delivery + `window_days` settlement math cleanly from the request text and `secondary_reports.window_days`.
