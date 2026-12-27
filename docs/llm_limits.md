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
  - Gemini: 5 requests/min → the eval script must wait ~12 s between calls (a run takes ~4 min).
