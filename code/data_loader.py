"""Read-only SQLite, CSV, and campaign brief loader with strict as_of filtering."""

from __future__ import annotations

import csv
import re
import sqlite3
from pathlib import Path
from typing import Any

from config import BRIEFS_DIR, DATASET_DIR, SQLITE_FILES


def parse_id_num(identifier: str | None) -> int:
    """Extract trailing integer from IDs like 'ad-limit_927' for deterministic tie-breaking."""
    if not identifier:
        return 0
    m = re.search(r"(\d+)$", str(identifier))
    return int(m.group(1)) if m else 0


def _to_float_or_none(val: Any) -> float | None:
    if val is None or val == "":
        return None
    return float(val)


def load_requests(csv_path: Path | None = None) -> list[dict[str, Any]]:
    """Load marketing_requests.csv or sample_marketing_requests.csv with typed numeric fields."""
    path = csv_path or (DATASET_DIR / "marketing_requests.csv")
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            rows.append(
                {
                    "case_id": row["case_id"],
                    "campaign_id": row["campaign_id"],
                    "question": row["question"],
                    "as_of": row["as_of"],
                    "decision_deadline": row["decision_deadline"],
                    "budget_usd": float(row["budget_usd"]),
                    "objective": row["objective"],
                    "success_event": row["success_event"],
                    "outcome_value_usd": _to_float_or_none(row.get("outcome_value_usd")),
                    "incentive_cost_usd": _to_float_or_none(row.get("incentive_cost_usd")),
                    "secondary_metric": row["secondary_metric"],
                    "secondary_operator": row["secondary_operator"],
                    "secondary_limit_pct": float(row["secondary_limit_pct"]),
                }
            )
    return rows


class DatasetRepository:
    """Read-only repository over all 8 SQLite DBs and 30 campaign briefs."""

    def __init__(self, briefs_dir: Path | None = None) -> None:
        self._briefs_dir = briefs_dir or BRIEFS_DIR
        self._conns: dict[str, sqlite3.Connection] = {}
        self._brief_cache: dict[str, dict[str, str]] = {}
        self._load_all_briefs()

    def _conn(self, name: str) -> sqlite3.Connection:
        if name not in self._conns:
            db_path = SQLITE_FILES[name]
            uri = f"file:{db_path.as_posix()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            self._conns[name] = conn
        return self._conns[name]

    def close(self) -> None:
        for conn in self._conns.values():
            conn.close()
        self._conns.clear()

    def _load_all_briefs(self) -> None:
        for md_path in sorted(self._briefs_dir.glob("*.md")):
            text = md_path.read_text(encoding="utf-8")
            m = re.search(r"\*\*Campaign ID\*\*\s*`([^`]+)`", text)
            if m:
                cid = m.group(1).strip()
                self._brief_cache[cid] = {
                    "campaign_id": cid,
                    "filename": md_path.name,
                    "raw_text": text,
                }

    def get_brief(self, campaign_id: str) -> dict[str, str]:
        return self._brief_cache.get(
            campaign_id,
            {"campaign_id": campaign_id, "filename": "", "raw_text": ""},
        )

    def load_case_evidence(self, request: dict[str, Any]) -> dict[str, Any]:
        """Load all evidence visible at request['as_of'], with snapshot deduplication."""
        case_id = request["case_id"]
        campaign_id = request["campaign_id"]
        as_of = request["as_of"]

        scopes = [
            dict(r)
            for r in self._conn("case_scopes")
            .execute("SELECT * FROM case_scopes WHERE case_id = ? ORDER BY scope_id", (case_id,))
            .fetchall()
        ]
        scope_ids = [s["scope_id"] for s in scopes]

        deliveries: list[dict[str, Any]] = []
        if scope_ids:
            qm = ",".join("?" * len(scope_ids))
            deliveries = [
                dict(r)
                for r in self._conn("delivery_report")
                .execute(
                    f"SELECT * FROM delivery_report WHERE scope_id IN ({qm}) AND delivery_date <= ? ORDER BY delivery_id",
                    [*scope_ids, as_of],
                )
                .fetchall()
            ]
        delivery_ids = [d["delivery_id"] for d in deliveries]
        delivered_ad_ids = {d["ad_id"] for d in deliveries}

        # Load all ads for this campaign plus any delivered ad_ids (including peer ads)
        ads_rows = [
            dict(r)
            for r in self._conn("ads")
            .execute("SELECT * FROM ads WHERE campaign_id = ? ORDER BY ad_id", (campaign_id,))
            .fetchall()
        ]
        ads_by_id = {a["ad_id"]: a for a in ads_rows}
        missing_ad_ids = sorted(delivered_ad_ids - set(ads_by_id.keys()))
        if missing_ad_ids:
            aq = ",".join("?" * len(missing_ad_ids))
            for r in self._conn("ads").execute(f"SELECT * FROM ads WHERE ad_id IN ({aq})", missing_ad_ids).fetchall():
                d = dict(r)
                ads_by_id[d["ad_id"]] = d

        # Load ad_limits with reported_on <= as_of; separate active (effective_on <= as_of) vs upcoming
        active_ad_limits: dict[tuple[str, str], dict[str, Any]] = {}
        upcoming_ad_limits: list[dict[str, Any]] = []
        if scope_ids:
            qm = ",".join("?" * len(scope_ids))
            raw_limits = [
                dict(r)
                for r in self._conn("ad_limits")
                .execute(
                    f"SELECT * FROM ad_limits WHERE scope_id IN ({qm}) AND reported_on <= ?",
                    [*scope_ids, as_of],
                )
                .fetchall()
            ]
            # Sort chronologically so later effective_on/reported_on/limit_id supersedes earlier ones
            raw_limits.sort(
                key=lambda x: (x["effective_on"], x["reported_on"], parse_id_num(x["limit_id"]))
            )
            for lim in raw_limits:
                if lim["effective_on"] <= as_of:
                    active_ad_limits[(lim["scope_id"], lim["ad_id"])] = lim
                else:
                    upcoming_ad_limits.append(lim)

        # Deduplicate outcome_reports per (delivery_id, event, stage) keeping latest snapshot <= as_of
        outcome_snapshots: dict[tuple[str, str, str], dict[str, Any]] = {}
        secondary_snapshots: dict[tuple[str, str], dict[str, Any]] = {}
        ab_test_rows: list[dict[str, Any]] = []
        video_segments: list[dict[str, Any]] = []

        if delivery_ids:
            dq = ",".join("?" * len(delivery_ids))
            raw_outcomes = [
                dict(r)
                for r in self._conn("outcome_reports")
                .execute(
                    f"SELECT * FROM outcome_reports WHERE delivery_id IN ({dq}) AND reported_on <= ?",
                    [*delivery_ids, as_of],
                )
                .fetchall()
            ]
            raw_outcomes.sort(key=lambda x: (x["reported_on"], parse_id_num(x["report_id"])))
            for row in raw_outcomes:
                outcome_snapshots[(row["delivery_id"], row["event"], row["stage"])] = row

            raw_sec = [
                dict(r)
                for r in self._conn("secondary_reports")
                .execute(
                    f"SELECT * FROM secondary_reports WHERE delivery_id IN ({dq}) AND reported_on <= ?",
                    [*delivery_ids, as_of],
                )
                .fetchall()
            ]
            raw_sec.sort(key=lambda x: (x["reported_on"], parse_id_num(x["report_id"])))
            for row in raw_sec:
                secondary_snapshots[(row["delivery_id"], row["metric"])] = row

            # Find comparison_ids touched by case deliveries, then load all arms <= as_of
            comp_ids = sorted(
                {
                    r["comparison_id"]
                    for r in self._conn("ab_tests")
                    .execute(
                        f"SELECT DISTINCT comparison_id FROM ab_tests WHERE delivery_id IN ({dq}) AND reported_on <= ?",
                        [*delivery_ids, as_of],
                    )
                    .fetchall()
                }
            )
            if comp_ids:
                cq = ",".join("?" * len(comp_ids))
                ab_test_rows = [
                    dict(r)
                    for r in self._conn("ab_tests")
                    .execute(
                        f"SELECT * FROM ab_tests WHERE comparison_id IN ({cq}) AND reported_on <= ? ORDER BY comparison_id, arm_id, delivery_id",
                        [*comp_ids, as_of],
                    )
                    .fetchall()
                ]
                # Ensure any deliveries referenced by other arms of the comparison are also loaded
                extra_del_ids = sorted({r["delivery_id"] for r in ab_test_rows} - set(delivery_ids))
                if extra_del_ids:
                    eq = ",".join("?" * len(extra_del_ids))
                    for r in self._conn("delivery_report").execute(
                        f"SELECT * FROM delivery_report WHERE delivery_id IN ({eq}) AND delivery_date <= ?",
                        [*extra_del_ids, as_of],
                    ).fetchall():
                        deliveries.append(dict(r))
                    for r in sorted(
                        [dict(x) for x in self._conn("outcome_reports").execute(f"SELECT * FROM outcome_reports WHERE delivery_id IN ({eq}) AND reported_on <= ?", [*extra_del_ids, as_of]).fetchall()],
                        key=lambda x: (x["reported_on"], parse_id_num(x["report_id"])),
                    ):
                        outcome_snapshots[(r["delivery_id"], r["event"], r["stage"])] = r
                    for r in sorted(
                        [dict(x) for x in self._conn("secondary_reports").execute(f"SELECT * FROM secondary_reports WHERE delivery_id IN ({eq}) AND reported_on <= ?", [*extra_del_ids, as_of]).fetchall()],
                        key=lambda x: (x["reported_on"], parse_id_num(x["report_id"])),
                    ):
                        secondary_snapshots[(r["delivery_id"], r["metric"])] = r

            video_segments = [
                dict(r)
                for r in self._conn("video_segment_metrics")
                .execute(
                    f"SELECT * FROM video_segment_metrics WHERE delivery_id IN ({dq}) AND reported_on <= ? ORDER BY delivery_id, segment_start_ms",
                    [*delivery_ids, as_of],
                )
                .fetchall()
            ]

        return {
            "request": request,
            "brief": self.get_brief(campaign_id),
            "scopes": scopes,
            "deliveries": deliveries,
            "ads": ads_by_id,
            "active_ad_limits": active_ad_limits,
            "upcoming_ad_limits": upcoming_ad_limits,
            "outcome_reports": list(outcome_snapshots.values()),
            "secondary_reports": list(secondary_snapshots.values()),
            "ab_tests": ab_test_rows,
            "video_segments": video_segments,
        }
