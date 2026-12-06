# Trends paid-call budget

The signed site's shared spend ledger is the hard ceiling: **150,000,000 micro-dollars per UTC calendar month**, across live and dry runs. Each HTTP attempt reserves before sending using its current UTC month, including a run crossing midnight on the last day of a month. Settlement keeps the original reservation ID, so a December reservation settled in January still adjusts December. Claude daily counters likewise read the current UTC day; the production clock remains live throughout the run. Explicit test-time injection freezes the clock only for fixtures. Failed or unknown outcomes retain the full reservation; retries receive new reservation IDs. Successful responses settle usage once. Ordinary paid-provider HTTP without a reservation, unpriced endpoints/models, unavailable ledgers and invalid ScrapeCreators rate overrides fail closed.

## ScrapeCreators default and optional override

The coordinator-approved conservative default is the public list price: **$47 per 25,000 credits = 1,880 micro-dollars per credit**. `SCRAPECREATORS_DEFAULT_CREDIT_MICROS` supplies this rate when `SCRAPECREATORS_CREDIT_MICROS` is unset or empty, so existing searches continue without new configuration. An explicitly configured override must be a positive integer; an invalid override refuses ScrapeCreators calls before spending. The credit-balance API is not evidence of the account's purchase price.

An optional account-specific override should use verified purchase cost per credit, rounded upward. Recompute `monthly_worst_case(actual_credit_micros)` when changing it. The ledger still stops calls at $150 even if an override makes a full month of workload unaffordable. No paid live-provider calls were made during development.

## Prices and input bounds

Public prices checked on 2026-12-05:

- [Anthropic pricing](https://platform.claude.com/docs/en/about-claude/pricing?v=20261011): Haiku 5.5 input $0.10/million tokens, output $0.50/million; Sonnet 5.5 input $2/million, output $10/million. All admitted prompts stay below 100,000 tokens. Prompt caching discounts are excluded.
- [Gemini pricing](https://ai.google.dev/gemini-api/docs/pricing): Gemini 2.5 Flash input $0.30/million, output $2.50/million; $35/1,000 grounded prompts. The bound charges the grounding fee for every call, without assuming unused account free quotas. Thinking is explicitly disabled. A call reserves **36,588 micros**: 35,000 grounding + ceil(1,024 input × 0.30 + 512 output × 2.50).
- ScrapeCreators' [Google](https://docs.scrapecreators.com/v1/google/search/), [Reddit](https://docs.scrapecreators.com/v1/reddit/search/), [TikTok](https://docs.scrapecreators.com/v1/tiktok/search/keyword/), [Instagram](https://docs.scrapecreators.com/v2/instagram/reels/search/) and [YouTube](https://docs.scrapecreators.com/v1/youtube/search/) search endpoints each specify one credit per request. Zero-credit cache hits refund the reservation when the response reports `credits_charged: 0`.

Claude calls first use the free token-count endpoint on the complete prompt, including framing, source metadata, previous claims and related stories. A prompt over its task limit is refused before inference. This avoids treating an average characters-per-token ratio as a monetary upper bound. Sources remain limited to six × 6,000 characters for writing; grouping uses at most 150 leads and bounded context; agreement evidence is bounded by the event module. Table input limits apply to the complete serialized prompt after those content limits.

| Task | Model | Max input tokens | Max output tokens | Calls/day, including rewrites | 31-day maximum |
| --- | --- | ---: | ---: | ---: | ---: |
| Grouping | Haiku 5.5 | 50,000 | 1,500 | 48 | $8.556000 |
| Agreement | Haiku 5.5 | 10,000 | 500 | 60 | $2.325000 |
| Writing | Sonnet 5.5 | 12,000 | 2,500 | 40 | $60.760000 |
| Draft check | Haiku 5.5 | 50,000 | 500 | 40 | $6.510000 |
| Topic expansion | Haiku 5.5 | 10,000 | 800 | 1 | $0.043400 |

Claude transport has no implicit retries. The 40 writing calls cover 20 drafts and one rewrite each. Daily counters are durable and shared with preview runs. A crash after advancing a counter loses capacity rather than opening extra capacity.

## Cadence reductions and default-rate total

The approved reduction order is applied: social every 6 hours; one rotating social topic per sweep; one targeted search per fast run; one topic expansion/day; at most 48 grouping calls/day; three rotating sweep topics every 6 hours. The full seed list and up to ten active phrases remain available in the rotation. This makes recall increasingly feed-led; a single phrase need not be searched during every six-hour interval.

Search retries come from `tr_news.RETRIES = 2`, so every worst-case search includes **three HTTP attempts**. Claude daily caps already count calls; no extra hidden retry multiplier is applied. Persistent search failures are throttled by durable attempt timestamps, separately from successful completion timestamps. Cache savings are excluded from the bound.

| Search work | Formula for a 31-day month | Default-rate maximum |
| --- | --- | ---: |
| Seed/active-topic sweep | 31 × 4 × 3 topics × 3 attempts × (36,588 Gemini + 1,880 SC) micros | $42.930288 |
| Targeted searches | 31 × 96 × 1 query × 3 attempts × 1,880 micros | $16.784640 |
| Social | 31 × 4 sweeps × 1 topic × 4 sources × 3 attempts × 1,880 micros | $2.797440 |
| All Claude and search work | Sum of both tables | **$140.706768** |

The default-rate total leaves $9.293232 below the cap; no further cadence reduction was required. The cost test computes these values from the production limits and retry constant. Manual dispatches and dry runs also use the atomic monthly ledger; their extra workload may reach the hard cap earlier. Daily Claude limits apply to both. Search inputs have an explicit serialized byte limit, and Gemini's output has `maxOutputTokens=512`.
