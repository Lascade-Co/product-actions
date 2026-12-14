# product-actions

Scheduled product reports for the Lascade product team: catchup, ad spend, install → paid, marketing
net, digests, chat summaries and others. The repository is public and every job's output and artifact
is sealed; see `CLAUDE.md` for the rules and `CONTEXT.md` for the vocabulary.

The Trends pipeline (`trends-pipeline.yml`) writes and publishes Trends stories to www.marineradar.com.
A cron-job.org job dispatches it every 30 minutes (`scripts/trends/SCHEDULER.md`); GitHub's six-hour
schedule is the fallback. The live workflow sets `--alert-on-stall`: if no story was published
in the last 24 hours, the job exits 3 after processing and reporting. The desk suppresses repeat
alerts for 24 hours. Check the sealed report for recent rejection reasons and failed stages. Dry runs
neither trigger nor silence alerts. Enable GitHub Actions failure notifications if Telegram is unset.

To compare model behavior on fixed articles without dispatching GitHub Actions, see the
[local Trends evaluation guide](scripts/trends/EVAL.md). List the cases with
`.venv/bin/python scripts/trends/eval.py --list`.

For a failed draft check, search the sealed job log for `claim_rejection`. Each line records the
attempt, up to three issues and short source excerpts matched by word overlap. These are diagnostic
hints, not proof: check the original article before drawing conclusions. Attempt 1 can still lead to
a successful rewrite. Neither the excerpts nor the rejected copy go into the Telegram report.

A ScrapeCreators HTTP 402 stops subsequent calls to that provider for the run. Check both the team
balance and the API key's credit limit. Unsuccessful searches remain queued until expiry. Ship signals
are optional and require `INGEST_QUERY_SECRET`, `SHIP_API_KEY`, and `SHIP_API_ORIGIN` together in the
production `/trends-pipeline` secret folder; they only seed searches, never verify a story.

Shared pieces (the sealing toolkit and the Claude client in `scripts/ai/`) come from
[Lascade-Co/actions](https://github.com/Lascade-Co/actions). Run `scripts/fetch-ai.sh` before local
tests, then `pip install -r requirements.txt -r scripts/ai/requirements.txt pytest` and `python -m pytest -q`.

Workflows that use secrets run only from `main` (their `production` environment accepts no other
branch), so dispatching one from a branch fails by design. Preview a change after it merges: run the
workflow from `main` with `dry_run=true` and open the sealed preview at
https://ci.lascade.com/?repo=product-actions.
