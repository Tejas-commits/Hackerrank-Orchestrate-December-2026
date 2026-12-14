"""Verify GEMINI_API_KEY connectivity and test available Gemini Flash models."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv
from google import genai


def main() -> None:
    env_path = Path(__file__).resolve().parent / ".env"
    load_dotenv(env_path)
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise SystemExit("ERROR: GEMINI_API_KEY missing from code/.env or environment.")

    print(f"Key loaded (length={len(api_key)}). Testing Gemini API connectivity...")
    client = genai.Client(api_key=api_key)
    models = list(client.models.list())
    flash_models = []
    for m in models:
        name = getattr(m, "name", "")
        actions = getattr(m, "supported_actions", None) or []
        if "flash" in name.lower() and "image" not in name.lower() and (not actions or "generateContent" in actions):
            flash_models.append(name.replace("models/", ""))

    print("Candidate Flash models:", sorted(flash_models))

    # Test top candidates in preference order
    candidates = [
        "gemini-3.5-flash",
        "gemini-3.5-flash-lite",
        "gemini-3.8-flash",
        "gemini-3.7-flash",
        "gemini-3.6-flash",
        "gemini-3.1-flash-lite",
        "gemini-2.5-flash-lite",
    ]
    working = []
    for model_id in candidates:
        if model_id not in flash_models:
            continue
        try:
            resp = client.models.generate_content(model=model_id, contents="Reply with exactly OK.")
            usage = getattr(resp, "usage_metadata", None)
            in_tok = getattr(usage, "prompt_token_count", None)
            out_tok = getattr(usage, "candidates_token_count", None)
            print(f"  PASS {model_id}: {resp.text.strip()!r} (in={in_tok}, out={out_tok})")
            working.append(model_id)
        except Exception as exc:
            print(f"  FAIL {model_id}: {type(exc).__name__}: {str(exc)[:180]}")

    if not working:
        raise SystemExit("ERROR: No Flash models succeeded.")
    print(f"\nVerified working Flash models: {working}")
    print(f"Recommended default: {working[0]}")


if __name__ == "__main__":
    main()
