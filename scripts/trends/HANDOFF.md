# Trends desk handoff

## B — Discovery

Feeds, official-page readers, real UKMTO PDF extraction, social-to-news queries,
entity-ID search spikes, watched-ship AIS gap/jump queries, expiring topic expansion
and the signed desk client are implemented. Only checked news sources reach the
writer. Official authority is checked again after redirects.

See [DISCOVERY.md](DISCOVERY.md) for public endpoint checks and fixture provenance.
UKMTO/JMIC/MARAD requests were blocked; USCG returned empty/blocked content. IMB's
working news feed does not prove individual incident coverage. AIS fixtures match
the reference API schema but are synthetic; recorded tracks still need validation.

## C — Event desk

The runtime groups fresh checked leads into durable events, records state before
seen markers, resumes interrupted corrections, preserves earlier source evidence,
and uses the development date for freshness. A single ordinary source can publish
Developing; independent agreement or an official source permits confirmation.
Contradictions warn the original immediately and publish attributed follow-ups.
Draft claims are checked separately and can be rewritten once.

A correction by one source publishes as Developing with `disputed=false`, naming
its earlier and corrected versions. The original still receives `disputed=true`
and `correctedBy`. This resolves the plan's single-source correction allowance
against the binding API rule that a new disputed story needs two sources.

Dry runs use `dry:` desk namespaces, never PATCH live stories, and use the same
real-spend ledger and daily model counters as live runs. The server alone assigns
publication time. No production write or paid-provider request was made in this
implementation run; endpoint/lifecycle verification uses API fakes.

## D — Speed, money, measures, clock

The workflow accepts fast/full hints, retains its six-hour fallback, and relies
on durable cadence timestamps. Attempts are throttled as well as successes so
provider failures cannot repeat an entire paid sweep every 15 minutes. Limits and
cost arithmetic are in [BUDGET.md](BUDGET.md): the 31-day bound is **$130.558608 at
an explicitly synthetic 1,000 micro-dollar/credit rate**. This is not an account
price verification. The atomic shared ledger remains the hard $150 ceiling.
Reservations and daily counters follow the UTC time of each call, including runs
that cross midnight/month-end.

Daily Telegram measures report observed benchmark coverage, first publication
latency per event (date-only sources excluded), editorial story corrections, and
Developing stories older than 72 hours. Search Console access was not found, so
traffic is explicitly unmeasured. `/trends/corrections` currently exposes a static
editorial log; automatic desk corrections will not enter that metric until the
site connects them to that source. Feed failures also limit observed coverage.

The Secondary Mac deliverable is files only under [clock/](clock/README.md).
Nothing was installed, activated, dispatched, or pushed. GitHub tokens and the
OneUptime heartbeat URL are read from the macOS keychain at runtime.

## Coordinator prerequisites and unverified work

- Verify the account's actual ScrapeCreators purchase rate, set
  `SCRAPECREATORS_CREDIT_MICROS`, and run `monthly_worst_case(actual_rate)`.
  Missing rates refuse paid ScrapeCreators calls. If the actual workload exceeds
  $150, further cadence reduction needs coordinator review.
- Add `INGEST_QUERY_SECRET`, `SHIP_API_KEY`, and production `SHIP_API_ORIGIN` to
  the existing runtime configuration. The reference ship client default is staging.
- Verify blocked official endpoints and replay recorded AIS tracks with the owner
  credentials; do not call the synthetic track tests recorded observations.
- Deploy site migrations/API first, then product-actions. Cross-repo local D1 and
  post-merge fast/full production previews were not available in this lane; the
  coordinator explicitly authorized API fixtures here.
- Connect automatic corrections to the editorial corrections source if that
  daily metric is to cover them. Provide Search Console access if traffic is wanted.
- Supply the Mac's limited token and existing OneUptime heartbeat monitor, then
  install the clock only after both production previews pass.

## Verification environment

All source changes stay in the lane-owned paths. Tests use an ignored virtualenv
at `scripts/trends/.venv` with the existing requirements and pypdf. The full suite
also needs the repo's existing shared AI module for unrelated reports. A local
`.pth` in that virtualenv references the read-only checkout of
`Lascade-Co/actions/scripts/ai`; the Trends runtime itself no longer imports it.
No shared AI code was copied into the public repo.

From repository root:

```
PATH="$PWD/scripts/trends/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1 pytest --basetemp=scripts/trends/.venv/pytest-tmp -q
bash -n scripts/trends/clock/dispatch.sh
plutil -lint scripts/trends/clock/com.lascade.trends-clock.plist
git diff --check
```

The workflow contract tests parse YAML and verify sparse checkout contains every
local runtime import, source data and bundled card fonts. The independent review
found correction replay, month rollover, missing PDF grouping evidence and two
latency-measurement issues; all received regression tests and fixes. No review
finding meeting the defer rule (likelihood <=2 and impact <=3) remains listed.

Final verification on this branch: **1,948 passed, 231 subtests passed in 19.38s**
using the root pytest command above with `--basetemp=scripts/trends/.venv/pytest-tmp-final`.
Shell syntax, launchd plist, YAML/JSON parsing, all local runtime-import and card-font
sparse paths, and `git diff --check` passed. The computed synthetic monthly total
was 130,558,608 micros. Initial missing-dependency collection errors were resolved
in the lane virtualenv; there are no remaining suite failures.
