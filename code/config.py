"""Configuration, paths, environment loading, and model settings."""

from __future__ import annotations

import os
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
REPO_ROOT = CODE_DIR.parent
DATASET_DIR = REPO_ROOT / "dataset"
BRIEFS_DIR = DATASET_DIR / "campaign_briefs"
MEDIA_DIR = DATASET_DIR / "media"
PROMPTS_DIR = CODE_DIR / "prompts"
TRACES_DIR = CODE_DIR / "traces"
EVAL_DIR = CODE_DIR / "evaluation"
LOGS_DIR = CODE_DIR / "logs"

SQLITE_FILES = {
    "ab_tests": DATASET_DIR / "ab_tests.sqlite",
    "ad_limits": DATASET_DIR / "ad_limits.sqlite",
    "ads": DATASET_DIR / "ads.sqlite",
    "case_scopes": DATASET_DIR / "case_scopes.sqlite",
    "delivery_report": DATASET_DIR / "delivery_report.sqlite",
    "outcome_reports": DATASET_DIR / "outcome_reports.sqlite",
    "secondary_reports": DATASET_DIR / "secondary_reports.sqlite",
    "video_segment_metrics": DATASET_DIR / "video_segment_metrics.sqlite",
}

OUTPUT_COLUMNS = [
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
]

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
MULTIMODAL_GEMINI_MODEL = "gemini-3.5-flash-lite"
MAX_CONCURRENCY = 6
MAX_RETRIES = 4
BASE_BACKOFF_SECONDS = 1.5

# Approximate USD per 1M tokens for usage_report.md (standard Gemini Flash rates; override via env if needed)
MODEL_PRICING_PER_1M = {
    "gemini-3.5-flash": {"input": 0.30, "output": 2.50},
    "gemini-3.5-flash-lite": {"input": 0.10, "output": 0.40},
    "gemini-3.6-flash": {"input": 0.30, "output": 2.50},
    "gemini-3.7-flash": {"input": 0.30, "output": 2.50},
    "gemini-3.8-flash": {"input": 0.30, "output": 2.50},
    "gemini-3.1-flash-lite": {"input": 0.10, "output": 0.40},
    "gemini-2.5-flash": {"input": 0.30, "output": 2.50},
    "gemini-2.5-flash-lite": {"input": 0.10, "output": 0.40},
    "gemini-2.0-flash": {"input": 0.10, "output": 0.40},
}


def load_dotenv(env_path: Path | None = None) -> None:
    """Load key=value pairs from code/.env into os.environ without overwriting."""
    path = env_path or (CODE_DIR / ".env")
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def get_gemini_api_key() -> str:
    """Return GEMINI_API_KEY from environment or code/.env."""
    load_dotenv()
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        raise RuntimeError("GEMINI_API_KEY is not set in environment or code/.env")
    return key
