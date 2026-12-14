# Token & Cost Usage Report

- Generated: `2026-12-12T19:44:28.541640+00:00`
- Total requests in run: **500**
- Traces found: **500**
- Deterministic fallbacks used: **0**

## Per-Model Runtime Usage

| Provider | Model | Calls | Input Tokens | Output Tokens | Total Tokens | Avg Tokens / Request | Est. Total Cost (USD) | Est. Cost / Request (USD) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Google Gemini | `gemini-3.1-flash-lite` | 313 | 2,586,134 | 324,908 | 2,911,042 | 5,822.1 | $0.3886 | $0.000777 |
| Google Gemini | `gemini-3.5-flash-lite` | 298 | 2,346,229 | 351,688 | 2,697,917 | 5,395.8 | $0.3753 | $0.000751 |
| **All** | **Total** | **611** | **4,932,363** | **676,596** | **5,608,959** | **11,217.9** | **$0.7639** | **$0.001528** |

## Footnote: One-Time Offline Multimodal Cache Pass

> [!NOTE]
> Offline `media_cache.py` pre-inspection of the 88 media assets (`code/logs/media_cache_usage.jsonl`, excluded from per-request runtime totals above): **88** calls, **163,060** input tokens, **41,095** output tokens, **204,155** total tokens, estimated cost **$0.0600**.
