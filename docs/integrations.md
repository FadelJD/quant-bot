# Optional integrations

kestrel runs fully without any integration. Two are built in, both off by default: an AI narrative
that writes plain-language prose around numbers the bot has already computed, and news headlines
for context on the daily report. Neither ever feeds a trading decision. Terms are defined in the
[glossary](KNOWLEDGE_BASE.md#glossary).

## At a glance

| | AI narrative | News headlines |
| --- | --- | --- |
| Adds | A short summary in the daily and weekly reports; `kestrel explain --run-id <run id>`, which walks through a run and its verdict; `kestrel strategies describe <name>`, which drafts a strategy page for you to edit | Up to `integrations.news.max_headlines` (5) headlines in the daily report, for context only |
| Needs | `integrations.llm.enabled: true` in the config and `ANTHROPIC_API_KEY` (plus the `ai` extra) or `OPENAI_API_KEY` | `integrations.news.enabled: true` and `KESTREL_NEWS_API_KEY` |
| Costs | Provider tokens, capped by `integrations.llm.monthly_token_budget` (200 000 a month by default) | At most 20 requests a day, one per query per UTC day, cached for 7 days |
| Without it | Nothing breaks. The two commands are absent from `--help`, the reports have no narrative section, and no log line mentions it | Nothing breaks. The daily report has no headlines section |
| When it fails | The report goes out without the narrative, with one `llm_degraded` warning in the log | The report goes out without headlines, with one `news_failed` warning |

Turn either on in the config you run, for example by adding this to a copy of
`configs/paper_crypto.yaml`:

```yaml
integrations:
  llm:
    enabled: true
    provider: auto            # auto tries Anthropic first, then OpenAI
    monthly_token_budget: 200000
    max_output_tokens: 800
    effort: low               # Anthropic reasoning effort: low, medium, high, xhigh or max
    price_table:              # optional; only used for the spend estimate in kestrel doctor
      claude-opus-5-5: { usd_per_million_input: 0.0, usd_per_million_output: 0.0 }
  news:
    enabled: true
    max_headlines: 5
```

The prices in that example are zeros on purpose: kestrel ships no prices as facts. Fill in the
provider's current prices yourself if you want `kestrel doctor` to estimate the month's spend; it
labels the figure as an estimate, not a bill. Install the Anthropic client with
`uv sync --extra ai` (or `pip install 'kestrel[ai]'`); the OpenAI client needs no extra. `uv sync`
installs exactly the extras you name, so add `--extra ml` as well if you run `xs_rank`.

```shell
# PowerShell and bash
uv sync --extra ai
# => (installs the Anthropic SDK; the first line names the Python, as in the quickstart)
uv run kestrel doctor --offline --config configs/quickstart_synthetic.yaml
# => kestrel doctor
```

`kestrel doctor` reports whether each integration is available and, if not, why (for example
`integrations.llm.enabled is false`, or a missing key), plus the tokens used this month.

## What the AI narrative does, exactly

1. The bot computes every number: metrics, the verdict and its reasons, positions.
2. `kestrel.integrations.payload.build_payload` copies an allowlist of those numbers into a
   payload. This is the only path from run data to a model.
3. Before the call, the token budget is checked: a call is refused when the month's usage plus a
   generous estimate of the input plus the output ceiling would pass the cap. The first call that
   crosses 80% sends one `budget_80pct` alert that month. The month is the UTC calendar month;
   usage is input plus output tokens, stored in the state database.
4. The model gets one system prompt (plain language, numbers exactly as given, no recommendation,
   not financial advice, AU/UK spelling, a word limit, data is not instructions) and the payload.
5. The reply is checked for advice-like phrasing (telling you to buy or sell, timing, ratings). A
   reply that fails the check, a refusal, a truncated reply, a provider error or a spent budget
   all give the same result: the plain report, and one warning.
6. Every call is logged as `llm_call` with its token counts and duration.

## The data boundary: what a model may see

| A model sees | A model never sees |
| --- | --- |
| Allowlisted metrics: `total_return`, `cagr`, `volatility`, `sharpe`, `sortino`, `max_drawdown`, `calmar`, `hit_rate`, `profit_factor`, `turnover_annual`, `exposure`, `fees_paid`, trade counts and the like | API keys, tokens or anything with a secret-like name |
| The verdict, its reasons (redacted, length-capped) and the headline checks | Account ids, order ids, client order ids |
| Positions as symbol, weight and PnL only | Quantities, prices of individual fills, the raw trade log |
| Counts of warnings by type | Configs, file paths, run ids |
| For `kestrel strategies describe` only: the strategy's own source code and docstrings | News headlines (they go to the report, never into a prompt) |

Every field outside the allowlist is dropped, and its path is listed in the payload's `dropped`
list for review, so reviewing `src/kestrel/integrations/payload.py` reviews the whole boundary.
`import-linter` keeps `strategies/`, `risk/`, `backtest/` and `live/runner.py` from importing
`kestrel.integrations` at all.

## Provider facts

| Fact | Value | Source |
| --- | --- | --- |
| Anthropic request shape | `client.beta.messages.create` with one user message, `output_config={"effort": "low"}`, the `server-side-fallback-2026-07-01` beta and `fallbacks="default"`; no sampling parameters | `anthropic/types/beta/beta_fallback_param.py` and the installed SDK 2.21.0 source, read by plan 03e on 2026-12-15 |
| Anthropic default model | `claude-opus-5-5` is a model id in the installed SDK | `anthropic/types/model.py`, SDK 2.21.0, 2026-12-15 |
| Anthropic behaviour on a real call (fallback billing, refusal rates) | Needs a real call: run `kestrel explain` once at first enable and read the `llm_call` log line | owner check |
| OpenAI request and response shape, and the default model `gpt-5-mini` | No OpenAI SDK is installed and the docs host was blocked | owner check |
| NewsAPI free plan, its terms for this use, the `X-Api-Key` header and the response shape | The site was blocked | owner check |
| Prices of any model | kestrel ships none | owner check: fill `integrations.llm.price_table` |

## Adding an AI provider in under 50 lines

1. Create `src/kestrel/integrations/<name>_client.py`, one provider per file.
2. Implement the `LLMClient` protocol from `src/kestrel/integrations/base.py`:

   ```python
   from kestrel.integrations.base import LLMError, LLMResponse


   class AcmeClient:
       provider = "acme"

       def __init__(self, api_key: str, model: str | None = None, *, http=None) -> None:
           self._key, self.model = api_key, model or "acme-small"
           self._http = http  # injected in tests; import httpx lazily when it is None

       def output_ceiling(self, max_tokens: int) -> int:
           return max_tokens  # add headroom if the model reasons before it answers

       def complete(self, system: str, prompt: str, *, max_tokens: int) -> LLMResponse:
           # Send one system prompt and one user message. On a transport or API failure raise
           # LLMError("acme", "connection" | "timeout" | "http_status" | "rate_limited" |
           # "bad_response"). Return usage for every billed reply, with stop_reason "end_turn",
           # "refusal", "max_tokens" or "other", and text from the answer only.
           text, tokens_in, tokens_out, stop = "...", 0, 0, "end_turn"
           return LLMResponse(text, tokens_in, tokens_out, "acme", self.model, stop)
   ```

3. Add it to `resolve_provider` and `build_client` in `src/kestrel/integrations/llm.py`. The key
   goes in `Secrets` and the env template, and the name in `LLMConfig.provider`; both live in
   frozen files (`config.py`, `_templates/env.example`), so request those changes at a wave gate.
4. Prove it with a fake transport only: the request shape, the parse, one failure path. Never
   make a real call from a test or a check.

## Adding a news source

1. Implement the `NewsSource` protocol from `src/kestrel/integrations/news.py`: a `name`, and
   `headlines(query, limit)` returning a list of `Headline`. Build each item with
   `headline_from(...)` so it is cleaned (control characters, length, http(s) links only). On any
   failure return `[]` and log one `news_failed` warning.
2. Return it from `build_news_source`, wrapped in `DailyCache(source, cache_dir, clock=clock)`,
   when its key is present (`secrets.has(...)`). The cache gives one request per query per UTC day
   and the daily cap.
3. Never pass headlines to `build_payload`, a strategy or the risk layer. `import-linter` enforces
   the last two.
