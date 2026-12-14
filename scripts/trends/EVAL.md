# Local Trends evaluation

Run from the `product-actions` root with the existing project environment. This is a local Python runner, **not** a workflow dispatch. It never publishes, uploads, sends notifications or connects to the live site. Only uncached inference leaves the process, via the OpenAI-compatible gateway at `http://127.0.0.1:8317/v1/chat/completions`. The gateway may forward requests to cloud services and consume account quota. Use only material you are allowed to send. The runner reads `ANTHROPIC_AUTH_TOKEN` from the environment; it never sources shell files. No token is needed to list cases or replay offline.

```sh
.venv/bin/python scripts/trends/eval.py --list
.venv/bin/python scripts/trends/eval.py --case tanker-fire --compare claude codex
.venv/bin/python scripts/trends/eval.py --case hormuz-tankers --provider claude --verifier codex
.venv/bin/python scripts/trends/eval.py --all --compare claude codex
.venv/bin/python scripts/trends/eval.py --all --compare claude codex --offline
```

Without flags, one `tanker-fire` case runs on the `claude` route. Repeat `--case` to select a subset. `claude` uses the production task-specific model names; `codex` selects `gpt-6.3-astra`. `hybrid` uses `codex` only for grouping and `claude` for every other task, including writing. Identical requests reuse the original routes’ cache entries. You can also give a gateway model ID. `--verifier` changes only the `draft` check, so with a populated cache you can change the judge while holding the original draft fixed. A new rewrite prompt can still require a new inference. These are gateway model routes, not CLI sessions. The runner uses production prompts and output budgets, not the live input-token counter, API-specific thinking settings or spending ledger.

## What is being scored?

Each case starts with its own frozen clock, saved articles, previous-story index and empty in-memory desk. The production pipeline runs from source extraction through grouping, agreement, writing, verification, rewrites, editorial gates and local card rendering. Feed discovery is replaced by the fixture. Local preflight checks slug collisions but does **not** validate against the deployed Worker. A preview means the editorial pipeline accepted a draft, not that a publication succeeded.

- `pass`: matches the fixture expectations. A duplicate or unrelated article should yield zero previews.
- `fail`: a count, status, incident, link, source grouping or phrase check failed.
- `review`: no definitive story count is specified. Inspect the evidence and generated copy yourself. Never count these as passes.
- `error`: a processing failure, including an unavailable model or offline cache miss, not a correct editorial rejection.

A failed or errored case yields exit status 1 after the comparisons finish. The JSON report in `out/trends-eval/` includes per-stage outputs, diagnostics, model calls, cache hits, reported tokens and accepted stories. Use `--report path.json` to choose a new file. `reference_usd` uses repository list prices only when every uncached call has known pricing and usage; null means unknown or no uncached calls. It is not a bill. Inspect rejected drafts too: expected counts and literal checks alone do not establish factual accuracy.

The response cache under `.cache/trends-eval/` is keyed by model, task, prompt and request settings. `--offline` refuses cache misses. `--refresh` reruns inference and replaces matching entries. Use `--cache-dir` for independent replicates; never interpret a cache hit as a second independent sample. Errors and malformed JSON aren't cached. Both default paths are ignored by git and can contain sensitive draft material. Remove reports or cache entries when you no longer need them.

## Add a case

The seven bundled cases are **synthetic**, including `hormuz-tankers`, which reproduces ambiguous overnight timing and conflicting counts, not the original articles. Keep real inputs in a private ignored directory and pass `--cases-dir .cache/my-cases`. Use one JSON file per case, matching the `id` to its filename stem. See `eval_cases/follow-up.json` and `distinct-events.json` for examples. Supply an ISO `now` with a timezone, article `url`, `title`, `outlet`, `published` and either `text` or saved `html`. To provide an old source for rechecking without introducing it as a new lead, set `history_only: true`. Include previous stories under `index` with `body` for link checks. Unknown page URLs return a local 404.

Set the expected result **before** running a comparison: `count` (null for manual review), optional `statuses`, `must_include`, `must_avoid`, `event_id`, `event_date`, `linked_slug`, `source_groups` and `stop_before`. Set `stop_before` to `writing` for negatives that should be filtered before drafting, so a later style rejection cannot hide an editorial miss. Expectations are not sent to the model. `must_include` and `must_avoid` check case-insensitive literal substrings in the combined visible headline, summary and article text. Optional `must_include_any` adds a requirement for **each** group: `[["two ships", "2 ships"], ["near Dover", "off Dover"]]` needs both a ship count and a location. Only these alternatives use whole, contiguous phrases after Unicode normalization (NFKC), case folding and collapsing punctuation and whitespace to spaces. No synonyms or approximate matches are inferred. Compare explicit source groups when two events share a place. Add adverse cases alongside positives so a change that simply accepts more stories cannot pass by volume alone.
