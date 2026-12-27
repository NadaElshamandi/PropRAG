# LLM free-tier limits

Checked on: 2026-12-27 (re-check before evals and before deploying; these change)

| Provider | Model | Requests / min | Requests / day | Tokens / min | Tokens / day | Where I read it |
| --- | --- | --- | --- | --- | --- | --- |
| Gemini | Gemini 3.8 Flash | 5 | 20 | 250K | — | aistudio.google.com/rate-limit |
| Gemini (backup) | Gemini 3.5 Flash Lite | 15 | 500 | 250K | — | aistudio.google.com/rate-limit |
| Groq | openai/gpt-oss-120b | 10 | 100 | 8K | 200K | console.groq.com/settings/limits |

## Notes

- Gemini limits are per Google Cloud project, not per key. Daily quotas reset at midnight Pacific time.
- Gemini's free tier may use prompts to improve Google's products: send listing data only, never personal data.
- Groq limits are per organization and per model; whichever limit is hit first returns HTTP 429.
- Budget for the 20-question eval: 20 /ask calls per run.
  - Groq: 100 requests/day → at most 5 full eval runs a day.
  - Gemini 3.8 Flash: only 20 requests/day → one full eval run uses the whole day. Use it for the live demo only.
  - Gemini 3.5 Flash Lite (500/day, 15/min) or Groq (100/day) for evals; at 15/min the script waits ~4 s between calls.
