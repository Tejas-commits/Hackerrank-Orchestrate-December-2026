"""Main CLI entrypoint for the December 2026 marketing campaign agent."""

from __future__ import annotations

import argparse
import concurrent.futures
import sys
from pathlib import Path

from google import genai

CODE_DIR = Path(__file__).resolve().parent
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from agent import load_creative_cache, run_case
from checkpoint import CheckpointManager, write_output_csv
from config import (
    DATASET_DIR,
    DEFAULT_GEMINI_MODEL,
    LOGS_DIR,
    REPO_ROOT,
    TRACES_DIR,
    get_gemini_api_key,
)
from data_loader import DatasetRepository, load_requests
from metrics import compute_case_metrics


def main() -> None:
    parser = argparse.ArgumentParser(description="Run marketing campaign planning agent.")
    parser.add_argument(
        "--input",
        type=Path,
        default=DATASET_DIR / "marketing_requests.csv",
        help="Input requests CSV.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=REPO_ROOT / "output.csv",
        help="Output CSV path.",
    )
    parser.add_argument(
        "--traces-dir",
        type=Path,
        default=TRACES_DIR,
        help="Directory for per-case scored traces.",
    )
    parser.add_argument(
        "--checkpoint",
        type=Path,
        default=None,
        help="Checkpoint JSONL path (defaults to code/logs/<output_stem>_checkpoint.jsonl).",
    )
    parser.add_argument("--concurrency", type=int, default=4, help="Worker thread count.")
    parser.add_argument("--model", default=DEFAULT_GEMINI_MODEL, help="Primary Gemini model ID.")
    parser.add_argument("--limit", type=int, default=0, help="Process at most N requests.")
    parser.add_argument("--no-resume", action="store_true", help="Ignore existing checkpoint and start fresh.")
    args = parser.parse_args()

    requests = load_requests(args.input)
    if args.limit > 0:
        requests = requests[: args.limit]

    ckpt_path = args.checkpoint or (LOGS_DIR / f"{args.output.stem}_checkpoint.jsonl")
    if args.no_resume and ckpt_path.exists():
        ckpt_path.unlink()

    ckpt = CheckpointManager(ckpt_path)
    results_by_case = {} if args.no_resume else ckpt.load()
    todo = [r for r in requests if r["case_id"] not in results_by_case]

    print(
        f"Loaded {len(requests)} requests from {args.input.name}; "
        f"already completed={len(results_by_case)}; remaining={len(todo)} (model={args.model}).",
        flush=True,
    )

    if todo:
        api_key = get_gemini_api_key()
        client = genai.Client(api_key=api_key)
        creative_cache = load_creative_cache()
        repo = DatasetRepository()
        try:
            # Preload SQLite evidence & deterministic metrics on main thread (SQLite safety)
            prepared: list[tuple[dict, dict, dict]] = []
            for req in todo:
                ev = repo.load_case_evidence(req)
                met = compute_case_metrics(ev)
                prepared.append((req, ev, met))
        finally:
            repo.close()

        done = 0
        errors: list[str] = []

        def worker(item: tuple[dict, dict, dict]) -> dict:
            _, ev, met = item
            return run_case(
                client=client,
                evidence=ev,
                metrics_result=met,
                creative_cache=creative_cache,
                traces_dir=args.traces_dir,
                model_id=args.model,
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as pool:
            futs = {pool.submit(worker, item): item[0]["case_id"] for item in prepared}
            for fut in concurrent.futures.as_completed(futs):
                cid = futs[fut]
                try:
                    rec = fut.result()
                    ckpt.append(rec)
                    results_by_case[cid] = rec
                    done += 1
                    print(
                        f"[{done}/{len(todo)}] {cid} | models={rec['models_used']} "
                        f"in={rec['input_tokens']} out={rec['output_tokens']} "
                        f"attempts={len(rec['attempts'])} fallback={rec['fallback_used']}",
                        flush=True,
                    )
                except Exception as exc:
                    errors.append(f"{cid}: {exc}")
                    print(f"ERROR {cid}: {exc}", flush=True)

        if errors:
            raise SystemExit(f"Run finished with {len(errors)} errors: {errors[:5]}")

    write_output_csv(args.output, requests, results_by_case)
    print(f"Wrote {len(results_by_case)} rows to {args.output}", flush=True)


if __name__ == "__main__":
    main()
