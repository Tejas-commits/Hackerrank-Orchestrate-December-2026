"""Atomic JSONL checkpointing and UTF-8 LF CSV output writer."""

from __future__ import annotations

import csv
import json
import threading
from pathlib import Path
from typing import Any

from config import OUTPUT_COLUMNS


def compact_json(value: Any) -> str:
    """Serialize JSON compactly on a single line for CSV cells."""
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


class CheckpointManager:
    """Thread-safe JSONL checkpoint manager keyed by case_id."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def load(self) -> dict[str, dict[str, Any]]:
        records: dict[str, dict[str, Any]] = {}
        if not self.path.exists():
            return records
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            records[rec["case_id"]] = rec
        return records

    def append(self, trace_record: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(trace_record, ensure_ascii=False) + "\n"
        with self._lock:
            with self.path.open("a", encoding="utf-8", newline="\n") as f:
                f.write(line)


def write_output_csv(
    output_path: Path,
    requests: list[dict[str, Any]],
    results_by_case: dict[str, dict[str, Any]],
) -> None:
    """Write output.csv in exact request order using UTF-8 and LF line endings."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.with_suffix(".csv.tmp")
    with tmp_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(OUTPUT_COLUMNS)
        for req in requests:
            cid = req["case_id"]
            if cid not in results_by_case:
                continue
            plan = results_by_case[cid]["final_plan"]
            unalloc = plan["unallocated_budget_usd"]
            if isinstance(unalloc, float) and abs(unalloc - round(unalloc)) < 1e-9:
                unalloc = int(round(unalloc))
            writer.writerow(
                [
                    cid,
                    compact_json(plan["allocations_json"]),
                    unalloc,
                    compact_json(plan["decision_metrics_json"]),
                    compact_json(plan["creative_recommendations_json"]),
                    compact_json(plan["comparisons_json"]),
                    compact_json(plan["evidence_refs_json"]),
                    " ".join(str(plan["rationale"]).splitlines()).strip(),
                ]
            )
    tmp_path.replace(output_path)
