# Trends paid-call budget

The hard monthly budget remains **150,000,000 micro-dollars ($150) per UTC calendar month**, across live and dry runs. The client admits reservations only up to **149,000,000 micro-dollars ($149)** through the signed site's shared ledger, leaving **$1 for settlement overruns**. An explicit $150 or larger client cap cannot consume this headroom; a lower configured cap still applies. The site enforces the monthly cap itself (default $150, `TRENDS_SPEND_CAP_MICROS`): the client's `capMicros` can only lower it, so the client value is never the authority. A reservation or settlement the server refuses with HTTP 409 raises `BudgetError` and stops paid calls (fail closed). Each HTTP attempt reserves before sending using its current UTC month, including a run crossing midnight on the last day of a month. Settlement keeps the original reservation ID, so a December reservation settled in January still adjusts December. Claude daily counters likewise read the current UTC day; the production clock remains live throughout the run. Explicit test-time injection freezes the clock only for fixtures. Failed or unknown outcomes retain the full reservation; retries receive new reservation IDs. The exception is a ScrapeCreators HTTP 401, 402 or 403 (bad key, no credits, plan): those are not charged, so the attempt settles to zero, later ScrapeCreators calls in the same run are not sent, and the run report names the refusal once. Successful responses settle usage once, including actual usage above the reservation. Input estimates reserve an additional 10%, rounded up to whole tokens. An overrun is recorded even if it crosses the cap, so later reservations use the true spend. Ordinary paid-provider HTTP without a reservation, unpriced endpoints/models, unavailable ledgers and invalid ScrapeCreators rate overrides fail closed.

## ScrapeCreators default and optional override

The coordinator-approved conservative default is the public list price: **$47 per 25,000 credits = 1,880 micro-dollars per credit**. `SCRAPECREATORS_DEFAULT_CREDIT_MICROS` supplies this rate when `SCRAPECREATORS_CREDIT_MICROS` is unset or empty, so existing searches continue without new configuration. An explicitly configured override must be a positive integer; an invalid override refuses ScrapeCreators calls before spending. The credit-balance API is not evidence of the account's purchase price.

An optional account-specific override should use verified purchase cost per credit, rounded upward. Recompute `monthly_worst_case(actual_credit_micros)` when changing it. The ledger still refuses new reservations above $149 even if an override makes a full month of workload unaffordable. No paid live-provider calls were made during development.

## Gemini model and billing

The coordinator approved **`gemini-2.5-flash-lite`**, which uses per-grounded-prompt billing. [Google's pricing](https://aistudio.google.com/docs/pricing#gemini-2.5-flash-lite), verified on **2026-12-05**, lists standard text input at $0.10/million tokens, output at $0.40/million tokens and Google Search grounding at $35/1,000 grounded prompts. Every attempt reserves the full grounding fee, with no assumed free quota or refund based on `webSearchQueries`.

Google's [deprecations documentation](https://aistudio.google.com/docs/deprecations#gemini-2.5-flash-models) says this model remains available to projects with prior Gemini 2.5 usage. **This account's eligibility remains unverified**; no paid provider call was made to test access. The configured model must not silently fall back to a model billed per individual search query: the [grounding documentation](https://aistudio.google.com/docs/google-search?generate-content=true#counting-billed-search-queries) says `webSearchQueries` omits some billed queries and the response does not return the billed total.

## Prices and input bounds

Public prices checked on 2026-12-05:

- [Anthropic pricing](https://platform.claude.com/docs/en/about-claude/pricing?v=20261011): Haiku 5.5 input $0.10/million tokens, output $0.50/million; Sonnet 5.5 input $2/million, output $10/million. All admitted prompts stay below 100,000 tokens. Prompt caching discounts are excluded.
- [Gemini 2.5 Flash-Lite pricing](https://aistudio.google.com/docs/pricing#gemini-2.5-flash-lite): standard text input $0.10/million tokens, output $0.40/million; $35/1,000 grounded prompts. The bound charges the grounding fee for every call, without assuming unused account free quotas. Thinking is explicitly disabled. A call reserves **35,318 micros**: 35,000 grounding + ceil(1,127 reserved input × 0.10 + 512 output × 0.40). The reserved input is ceil(1,024 admitted input tokens × 1.10).
- ScrapeCreators' [Google](https://docs.scrapecreators.com/v1/google/search/), [Reddit](https://docs.scrapecreators.com/v1/reddit/search/), [TikTok](https://docs.scrapecreators.com/v1/tiktok/search/keyword/), [Instagram](https://docs.scrapecreators.com/v2/instagram/reels/search/) and [YouTube](https://docs.scrapecreators.com/v1/youtube/search/) search endpoints each specify one credit per request. Zero-credit cache hits refund the reservation when the response reports `credits_charged: 0`.

Claude calls first use the free token-count endpoint on the complete prompt, including framing, source metadata, previous claims and related stories. A prompt over its task limit is refused before inference. This avoids treating an average characters-per-token ratio as a monetary upper bound. Sources remain limited to six × 6,000 characters for writing; grouping uses at most 150 leads and bounded context; agreement evidence is bounded by the event module. Table input limits apply to the complete serialized prompt after those content limits. Reservations and the workload calculation add a 10% input-token margin beyond those admission limits. Anthropic describes its [token counts as estimates](https://platform.claude.com/docs/en/build-with-claude/token-counting), without guaranteeing a maximum estimation error. The 10% input margin and $1 settlement headroom reduce overrun risk but do not mathematically guarantee the $150 ceiling: if actual usage exceeds a reservation, settlement records it even if that crosses the cap, and subsequent paid calls stop.

| Task | Model | Max input tokens | Max output tokens | Calls/day, including rewrites | 31-day maximum |
| --- | --- | ---: | ---: | ---: | ---: |
| Grouping | Haiku 5.5 | 50,000 | 4,000 | 48 | $11.160000 |
| Agreement | Haiku 5.5 | 10,000 | 2,000 | 60 | $3.906000 |
| Writing | Sonnet 5.5 | 12,000 | 4,000 | 32 | $65.868800 |
| Draft check | Haiku 5.5 | 50,000 | 2,000 | 40 | $8.060000 |
| Topic expansion | Haiku 5.5 | 10,000 | 2,000 | 1 | $0.065100 |

Haiku 5.5 and Sonnet 5.5 think adaptively when the request omits `thinking`, and thinking tokens count toward `max_tokens`, so the earlier 500 to 2,500 token limits could cut replies off. Every request now turns thinking off: Haiku sends `{"type": "disabled"}` (accepted at its default `medium` effort), and Sonnet 5.5, which rejects `disabled` with a 400, sends `{"type": "between_tools"}` with no other field (accepted at its default `high` effort). No effort or sampling parameters are sent. The free token count omits `thinking`; with thinking off it does not change the input count. The output limits above leave room for a complete JSON reply with margin. A reply that stops for `max_tokens`, `refusal` or any reason other than `end_turn`/`stop_sequence` is unusable: its usage is still settled, and the run skips only that event.

Claude transport has no implicit retries. The 32 writing calls cover 16 drafts and one rewrite each. This is the lever trimmed to pay for the larger output limits: at 40 calls/day writing would model $82.336000 and the month would exceed the $149 cap. The 20-stories-a-day publication ceiling still applies; drafts that need no rewrite let more than 16 events reach the writer. Discovery benchmark headline scoring shares the existing grouping allowance (including its token bounds), so the monthly model includes it within the same 48 calls/day. Daily counters are durable and isolated by live versus dry desk namespace; previews do not consume live call quotas. Only the money ledger is shared. A crash after advancing a counter loses capacity rather than opening extra capacity. Reaching a task's daily limit is not a run failure: that task's work stops for the rest of the UTC day (grouping is skipped, queued events wait, unscored benchmark headlines stay unscored), and the report carries one notice per task per day.

## Cadence reductions and default-rate total

The approved reduction order is applied: social every 6 hours; one rotating social topic per sweep; one targeted search per fast run; one topic expansion/day; at most 48 grouping calls/day; three rotating sweep topics every 6 hours. The full seed list and up to ten active phrases remain available in the rotation. This makes recall increasingly feed-led; a single phrase need not be searched during every six-hour interval.

Six-hour stages (sweep, social) are due once their interval has passed less a 30-minute tolerance (`tr_desk.DUE_TOLERANCE`), so dispatch jitter does not skip a cycle. A run inside the tolerance records the scheduled slot (previous + six hours), not its own time, so the slots stay six hours apart: a 31-day month holds at most ceil((744 h + 30 min) / 6 h) = **125** sweeps.

Targeted searches run one query per run. Runs come from the cron-job.org dispatch every 30 minutes (48 a day) plus GitHub's six-hourly fallback (4 a day): `tr_budget.RUNS_PER_DAY = 52`. The earlier model assumed a 15-minute clock (96 runs a day).

Search retries come from `tr_news.RETRIES = 2`, so every worst-case search includes **three HTTP attempts**. Claude daily caps already count calls; no extra hidden retry multiplier is applied. Persistent search failures are throttled by durable attempt timestamps, separately from successful completion timestamps. Cache savings are excluded from the bound.

| Search work | Formula for a 31-day month | Default-rate maximum |
| --- | --- | ---: |
| Seed/active-topic sweep | 125 sweeps × 3 topics × 3 attempts × (35,318 Gemini + 1,880 SC) micros | $41.847750 |
| Targeted searches | 31 × 52 runs × 1 query × 3 attempts × 1,880 micros | $9.091680 |
| Social | 125 sweeps × 1 topic × 4 sources × 3 attempts × 1,880 micros | $2.820000 |
| All Claude and search work | Sum of both tables | **$142.819330** |

The modeled maximum is **$142.819330**, or **$6.180670 below the $149 reservation cap** and **$7.180670 below the $150 hard budget**, using the approved model, default ScrapeCreators rate and 10% input margin. The input-estimation caveat above still applies. The cost test computes these values from the production limits and retry constant. Manual dispatches and dry runs also use the atomic monthly ledger; their extra workload may reach the $149 reservation cap earlier. Daily Claude limits apply to both. Search inputs have an explicit serialized byte limit, and Gemini's output has `maxOutputTokens=512`.
