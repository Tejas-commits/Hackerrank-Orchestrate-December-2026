"""Offline multimodal creative analyzer and cache builder for dataset/media/."""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from google import genai
from google.genai import types

from config import (
    BASE_BACKOFF_SECONDS,
    DATASET_DIR,
    LOGS_DIR,
    MAX_RETRIES,
    MEDIA_DIR,
    MULTIMODAL_GEMINI_MODEL,
    PROMPTS_DIR,
    SQLITE_FILES,
    get_gemini_api_key,
)

CACHE_PATH = PROMPTS_DIR / "creative_cache.json"
USAGE_LOG_PATH = LOGS_DIR / "media_cache_usage.jsonl"
PROMPT_PATH = PROMPTS_DIR / "media_analyzer.txt"

MIME_MAP = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".mp4": "video/mp4",
}

INLINE_MAX_BYTES = 18 * 1024 * 1024


def discover_media_assets() -> list[dict[str, Any]]:
    """List all media files in dataset/media/ joined with ads.sqlite metadata."""
    conn = sqlite3.connect(f"file:{SQLITE_FILES['ads'].as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    ads_by_path: dict[str, list[dict[str, Any]]] = {}
    for r in conn.execute("SELECT ad_id, campaign_id, brand, ad_source, media_path FROM ads").fetchall():
        mp = (r["media_path"] or "").strip()
        if mp:
            ads_by_path.setdefault(mp, []).append(dict(r))
    conn.close()

    assets: list[dict[str, Any]] = []
    for path in sorted(MEDIA_DIR.rglob("*")):
        if not path.is_file():
            continue
        rel_path = path.relative_to(DATASET_DIR).as_posix()
        linked_ads = ads_by_path.get(rel_path, [])
        ad_ids = [a["ad_id"] for a in linked_ads]
        campaigns = sorted({a["campaign_id"] for a in linked_ads})
        brands = sorted({a["brand"] for a in linked_ads if a.get("brand")})
        assets.append(
            {
                "media_path": rel_path,
                "abs_path": path,
                "media_type": "video" if path.suffix.lower() == ".mp4" else "image",
                "mime_type": MIME_MAP.get(path.suffix.lower(), "application/octet-stream"),
                "size_bytes": path.stat().st_size,
                "ad_ids": ad_ids,
                "campaign_id": ", ".join(campaigns) if campaigns else path.parent.name,
                "brand": ", ".join(brands) if brands else path.parent.name,
            }
        )
    return assets


def load_cache() -> dict[str, Any]:
    if not CACHE_PATH.exists():
        return {}
    return json.loads(CACHE_PATH.read_text(encoding="utf-8"))


def save_cache(cache: dict[str, Any]) -> None:
    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CACHE_PATH.with_suffix(".json.tmp")
    text = json.dumps(cache, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    tmp.write_text(text, encoding="utf-8", newline="\n")
    tmp.replace(CACHE_PATH)


def append_usage_log(record: dict[str, Any]) -> None:
    USAGE_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False) + "\n"
    with USAGE_LOG_PATH.open("a", encoding="utf-8", newline="\n") as f:
        f.write(line)


def analyze_single_asset(
    client: genai.Client,
    model_id: str,
    prompt_template: str,
    asset: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Call Gemini multimodal API for one image or video with exponential backoff."""
    prompt = prompt_template.format(
        media_type=asset["media_type"],
        campaign_id=asset["campaign_id"],
        ad_id=", ".join(asset["ad_ids"]) or "unlinked",
        brand=asset["brand"],
        media_path=asset["media_path"],
    )
    abs_path: Path = asset["abs_path"]
    mime_type: str = asset["mime_type"]

    last_err: Exception | None = None
    for attempt in range(MAX_RETRIES + 1):
        uploaded_file = None
        try:
            t0 = time.perf_counter()
            if asset["size_bytes"] <= INLINE_MAX_BYTES:
                part = types.Part.from_bytes(data=abs_path.read_bytes(), mime_type=mime_type)
                contents: list[Any] = [part, prompt]
            else:
                uploaded_file = client.files.upload(file=str(abs_path))
                while getattr(uploaded_file.state, "name", "") == "PROCESSING":
                    time.sleep(2.0)
                    uploaded_file = client.files.get(name=uploaded_file.name)
                contents = [uploaded_file, prompt]

            resp = client.models.generate_content(
                model=model_id,
                contents=contents,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.1,
                ),
            )
            latency_ms = round((time.perf_counter() - t0) * 1000, 1)
            raw_text = (resp.text or "").strip()
            parsed = json.loads(raw_text)
            if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
                parsed = parsed[0]
            if not isinstance(parsed, dict):
                raise ValueError(f"Expected JSON object, got {type(parsed).__name__}")
            # Enforce canonical fields
            parsed["media_path"] = asset["media_path"]
            parsed["media_type"] = asset["media_type"]
            parsed["ad_ids"] = asset["ad_ids"]
            parsed["campaign_id"] = asset["campaign_id"]
            parsed["brand"] = asset["brand"]

            usage = getattr(resp, "usage_metadata", None)
            in_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
            out_tok = int(getattr(usage, "candidates_token_count", 0) or 0)
            tot_tok = int(getattr(usage, "total_token_count", in_tok + out_tok) or (in_tok + out_tok))
            log_rec = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "media_path": asset["media_path"],
                "media_type": asset["media_type"],
                "model": model_id,
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "total_tokens": tot_tok,
                "latency_ms": latency_ms,
            }
            return parsed, log_rec
        except Exception as exc:
            last_err = exc
            err_str = str(exc)
            # Fail immediately if daily quota exhausted (retryDelay > 120s)
            m_delay = re.search(r"retryDelay[\"']?\s*[:=]\s*[\"']?(\d+)s", err_str)
            if m_delay and int(m_delay.group(1)) > 120:
                break
            if attempt >= MAX_RETRIES:
                break
            if m_delay:
                sleep_s = int(m_delay.group(1)) + 2.0
            else:
                sleep_s = BASE_BACKOFF_SECONDS * (2 ** attempt)
            time.sleep(sleep_s)
        finally:
            if uploaded_file is not None:
                try:
                    client.files.delete(name=uploaded_file.name)
                except Exception:
                    pass

    raise RuntimeError(f"Failed analyzing {asset['media_path']}: {last_err}")


def verify_cache() -> int:
    """Verify creative_cache.json covers all dataset/media/ files and report stats."""
    assets = discover_media_assets()
    cache = load_cache()
    expected = {a["media_path"] for a in assets}
    cached = set(cache.keys())
    missing = sorted(expected - cached)
    extra = sorted(cached - expected)

    required_keys = {
        "media_path",
        "media_type",
        "language",
        "summary",
        "subjects_and_setting",
        "on_screen_text",
        "cta_visible_or_spoken",
        "brand_and_location_mentions",
        "offers_or_incentives",
        "video_timeline",
    }
    schema_errors = []
    empty_timelines = []
    for mp in sorted(expected & cached):
        entry = cache[mp]
        miss_k = sorted(required_keys - set(entry.keys()))
        if miss_k:
            schema_errors.append((mp, miss_k))
        if entry.get("media_type") == "video" and not entry.get("video_timeline"):
            empty_timelines.append(mp)

    # Sum token usage from media_cache_usage.jsonl
    total_in, total_out, calls = 0, 0, 0
    if USAGE_LOG_PATH.exists():
        for line in USAGE_LOG_PATH.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            calls += 1
            total_in += int(rec.get("input_tokens", 0))
            total_out += int(rec.get("output_tokens", 0))

    print(f"Total assets in dataset/media/: {len(expected)} (images={sum(1 for a in assets if a['media_type']=='image')}, videos={sum(1 for a in assets if a['media_type']=='video')})")
    print(f"Cached entries: {len(cached)} | Missing: {len(missing)} | Extra: {len(extra)}")
    print(f"Schema errors: {len(schema_errors)} | Videos with empty timeline: {len(empty_timelines)}")
    print(f"Usage log calls={calls} | input_tokens={total_in:,} | output_tokens={total_out:,} | total_tokens={total_in + total_out:,}")
    if missing:
        print("Missing paths:", missing[:10])
    if schema_errors:
        print("Schema errors:", schema_errors[:5])
    if empty_timelines:
        print("Empty video timelines:", empty_timelines[:5])
    return 0 if (not missing and not schema_errors and not empty_timelines) else 1


def main() -> None:
    parser = argparse.ArgumentParser(description="Build or verify offline multimodal creative cache.")
    parser.add_argument("--verify", action="store_true", help="Verify cache coverage and exit.")
    parser.add_argument("--limit", type=int, default=0, help="Process at most N uncached assets.")
    parser.add_argument("--test-pair", action="store_true", help="Process 1 sample image + 1 sample video (case_01/case_34).")
    parser.add_argument("--model", default=MULTIMODAL_GEMINI_MODEL, help="Gemini model ID.")
    parser.add_argument("--concurrency", type=int, default=4, help="Worker thread count.")
    args = parser.parse_args()

    if args.verify:
        raise SystemExit(verify_cache())

    api_key = get_gemini_api_key()
    client = genai.Client(api_key=api_key)
    prompt_template = PROMPT_PATH.read_text(encoding="utf-8")
    assets = discover_media_assets()
    cache = load_cache()

    if args.test_pair:
        # Pick 1 image (e.g., starbucks/or first jpg) and 1 video (starbucks mp4 if present)
        imgs = [a for a in assets if a["media_type"] == "image" and a["media_path"] not in cache]
        vids = [a for a in assets if a["media_type"] == "video" and "starbucks" in a["media_path"].lower() and a["media_path"] not in cache]
        if not vids:
            vids = [a for a in assets if a["media_type"] == "video" and a["media_path"] not in cache]
        todo = (imgs[:1] + vids[:1])
    else:
        todo = [a for a in assets if a["media_path"] not in cache]
        if args.limit > 0:
            todo = todo[: args.limit]

    print(f"Discovered {len(assets)} media assets; already cached={len(cache)}; to process={len(todo)} (model={args.model}).")
    if not todo:
        return

    lock = threading.Lock()
    done_count = 0
    errors: list[str] = []

    def worker(asset: dict[str, Any]) -> None:
        nonlocal done_count
        parsed, log_rec = analyze_single_asset(client, args.model, prompt_template, asset)
        with lock:
            cache[asset["media_path"]] = parsed
            save_cache(cache)
            append_usage_log(log_rec)
            done_count += 1
            print(
                f"[{done_count}/{len(todo)}] {asset['media_path']} ({asset['media_type']}) "
                f"in={log_rec['input_tokens']} out={log_rec['output_tokens']} {log_rec['latency_ms']}ms"
            )

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as pool:
        futures = {pool.submit(worker, a): a["media_path"] for a in todo}
        for fut in concurrent.futures.as_completed(futures):
            mp = futures[fut]
            try:
                fut.result()
            except Exception as exc:
                errors.append(f"{mp}: {exc}")
                print(f"ERROR {mp}: {exc}")

    if errors:
        raise SystemExit(f"Completed with {len(errors)} errors.")


if __name__ == "__main__":
    main()
