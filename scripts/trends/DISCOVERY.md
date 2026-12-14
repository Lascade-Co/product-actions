# Discovery sources and verification

Checked 2026-12-05. Feed reads are free HTTP requests. Failed sources are logged and reported in Telegram; they do not suppress working sources. Discovery never marks an item seen; the caller must persist its event first and then call `mark_seen`. Updated timestamps cause an item to re-enter while retaining its original `first_seen`.

Every run prints its full report to the (sealed) job log, whether or not Telegram is configured. The report says what grouping made of the run's leads: how many leads and events, how many events reached importance 3, and up to ten example headlines for each rejection reason.

A targeted search requires both maritime context and an incident or disruption. This applies to signals, social tips, Developing stories and previously queued queries. Search results are checked against their own title, snippet and article path, not the query that found them.

Article extraction examines at most one million HTML characters because some publishers put large style blocks ahead of their articles. Layout labels on the document body (such as `no-sidebar`) must not cause the whole page to be removed. Explicit article paragraphs take precedence over related-post widgets. Headings and menus alone are still insufficient.

Grouping sees the opening and selected passages about injuries, evacuations, damage or operational effects from the first 6,000 characters. A small batch can use up to 1,000 characters per title and excerpt combined. The whole batch retains the 45,000-character ceiling for those fields. These signals help choose stories; they are not evidence for writing and do not force a score. The headline benchmark and grouping use the same importance rubric. The minimum remains 3/5; a safe evacuation, refloating or rescue does not erase the disruption.

The Google News feed is **tips-only** (`"tips_only": true` in `data/trends_feeds.json`). Its item links are `news.google.com/rss/articles/…` wrappers that Google resolves only in JavaScript, so the link check can never reach the outlet (checked 2026-12-12: 25 of 25 items rejected as an aggregator host). Its items are therefore not leads. Their headlines go through the same maritime-incident filter into the targeted-search queue, where a paid search can find the outlet's own article. The report counts tips and how many were queued.

## Feed checks

HTTP 200 with RSS/XML: gCaptain, Splash247, Hellenic Shipping News, Seatrade Maritime, Offshore Energy, Google News, Maritime Executive (`/articles.rss`), and IMB (`https://icc-ccs.org/feed/`).

Safety4Sea's `/feed/` returned the homepage HTML. The configuration now reads the homepage's article headings and dates (`.jeg_post_title`, `.jeg_meta_date`); this markup was inspected on the live page. Date-only sources retain date-only values. They can enter on their publication day but are excluded from time-to-live measurement: a date does not establish an exact six-hour age. Items with full timestamps must be at most six hours old, using the newer publication or update time.

JMIC and MARAD returned HTTP 403. USCG's RSS endpoint returned HTTP 200 with an empty body; its RSS index returned HTTP 403. These sources remain configured but live parsing is unverified until the upstream endpoints permit access. No claim is made that they currently provide working coverage in this environment. IMB's old live-report URL returned 404; its current piracy-broadcast page contains an empty table. The working ICC/IMB news RSS replaces it, but incident-by-incident IMB coverage remains unverified.

UKMTO was rechecked on 2026-12-05. The previous `/indian-ocean/ukmto-products` URL redirects in the web reader to the [product category](https://www.ukmto.org/ukmto-products), which links to the actual [warnings](https://www.ukmto.org/ukmto-products/warnings) and [advisories](https://www.ukmto.org/ukmto-products/advisories) listings. Both listings are now configured separately. Plain requests returned Cloudflare HTTP 403 (4,545-byte challenge pages); requests using the pipeline's `BROWSER_UA` returned HTTP 200 (12,551 and 12,883 bytes respectively), but both product-list containers were empty and contained zero PDF links. The web reader also exposed no document links. Live UKMTO document discovery therefore remains **unverified**, despite correcting the listing URLs. Runtime reports these empty listings as unavailable. Exact product-list section excerpts and response/fixture SHA-256 hashes are recorded in `fixtures/ukmto_listing_provenance.json`; the regression verifies the unavailable signal, not successful alert extraction. No listing or alert content was fabricated.

The real UKMTO PDF fixture was downloaded unchanged from MSCIO's public mirror. See `fixtures/ukmto_pdf_provenance.txt`. This tests actual PDF text extraction without relying on access to UKMTO's blocked host.

## Ship service contracts and fixtures

The spike SQL and HMAC transport were ported from the local read-only reference files `marineradar-trends/scripts/spike-alert.mjs` and `marineradar-trends/lib/clickhouse.ts`. The query uses unique devices over the same two 24-hour windows, excludes the same default ship names, groups by `entity_id`, retains the latest name as a label, and has no five-result limit. Every retry is freshly signed with `X-Timestamp` and `X-Signature: sha256=<HMAC(timestamp.body)>`.

The ship API contract came from `marine_web/lib/shipApi.ts` and `lib/types.ts`: Bearer authorization, `/ships/?longitude&latitude&radius`, `/ships/{mmsi}/track/`, and track `positions` containing `lat`, `lon`, `speed`, `lastPositionUtc`. Set `SHIP_API_ORIGIN` to the production origin. When any of `INGEST_QUERY_SECRET`, `SHIP_API_KEY`, or `SHIP_API_ORIGIN` is absent, the entire signals stage is skipped with one Telegram notice; the rest of the run proceeds. The pipeline does not implicitly select staging. No key was read or committed. Live ship responses were not requested without an authorized runtime key.

AIS work is bounded per run: at most **20 ships per chokepoint** (in the ship API's order) qualify as nearby, and at most **60 track lookups per run**. Search-spike ships are polled first; every other watched ship is polled least recently checked first (never-checked ships first), so ships over the bound are polled on a later run. Skipped lookups are counted once in the run report. With 30-minute dispatches this caps ship API work at 60 tracks plus one nearby query per chokepoint per run.

AIS tests use explicit synthetic track fixtures matching that reference schema; they are not represented as recorded vessel observations. Tests cover the six-hour and three-knot gap boundaries, the 100-nautical-mile chokepoint rule, jump speed, chronological sorting, equal timestamps, and antimeridian crossing. Recorded production track validation remains an owner check once the ship key is installed. Signals contain search queries only and cannot themselves serve as story sources.

## Official-source attribution

An official feed's outbound link is authoritative only when its HTTPS destination belongs to that configured authority. Third-party articles retain ordinary-source status. Verified official mirrors can be listed explicitly in a feed's `allowed_hosts`; no mirror is trusted by filename or label alone. The pipeline must repeat `is_official_url` against the checked final URL after redirects before granting official-source confirmation.

Fixture provenance remains unchanged: the PDF is an actual UKMTO document from MSCIO, while the AIS point sequences are synthetic schema-matching cases, not recorded ship tracks.

## Runtime configuration and deployment

Infisical's existing `/trends-pipeline` export passes all configured values to the pipeline. New settings are optional: `INGEST_QUERY_SECRET`, `SHIP_API_KEY`, and `SHIP_API_ORIGIN` enable signals together; `INGEST_QUERY_ENDPOINT` can override the default ingest endpoint; `SCRAPECREATORS_CREDIT_MICROS` can override the 1,880-micro default documented in [BUDGET.md](BUDGET.md). None is required to start a run.

Deploy the site's migrations and API first, then product-actions.

Desk state follows the site's limits. `DeskClient.list` follows the `next` cursor (`after=`) page by page, at most 50 pages. Keys over 1,024 characters (long URLs) are stored under their SHA-256. A value over 256 KiB is not sent: event snapshots first drop older source versions (at most three are kept per source) and cut long texts; anything still too large, or refused with HTTP 413, skips only that event or cache entry.

On 2026-12-05 the coordinator verified product-actions SiteClient, DeskClient, Budget and assemble_story against the real marine_radar_blog local Worker (`wrangler dev`, both migrations on fresh local D1). All checks passed: one-source Developing POST returned 201 and server publishedAt; the index returned status/eventId; dry PATCH returned the would-be story without mutation; live confirmation PATCH added sources; same-event source reuse returned 201 and other-event reuse returned 409 duplicate-source; disputed/correctedBy PATCH succeeded; live and dry desk put/get/delete were isolated; double settlement applied the delta of 400 only once; over-cap reservation was refused. Pending-correction recovery itself was exercised only against fakes.

Post-merge production dry previews still need verification. Add signal credentials and the production ship origin through Infisical, then verify blocked official feeds and recorded ship tracks. The current AIS fixtures are synthetic.

A cron-job.org job dispatches the desk every 30 minutes, with GitHub's six-hour schedule as the fallback; [SCHEDULER.md](SCHEDULER.md) gives the exact request and token scope. Start that job only after the production previews pass. No scheduler was created or dispatched in this lane.

Daily reports count desk corrections from index stories carrying `correctedBy`, separately from the site's editorial takedowns/corrections log. Traffic remains explicitly unmeasured without Search Console access. A correction by one source is a Developing follow-up with `disputed=false`, naming both versions; the original receives `disputed=true` and `correctedBy` in one PATCH, sent only after that follow-up has passed every gate and the claim check and been published (a later run completes the PATCH if it failed), consistent with the API's two-source requirement for new disputed stories. A disagreement that publishes nothing changes nothing. A Developing story is upgraded to Confirmed (with `addSources`) only after its sources pass the source gate, checked against final URLs, and agree.

Coverage counts discovered benchmark headlines, including UKMTO/IMB items and gCaptain/Splash247 headlines independently scored at importance 3+. Records are saved before article fetch or event grouping; publication matches by source URL or later event identity. A bounded headline-scoring call shares the existing grouping token and daily-call limits, so it adds no paid allowance. Unscored headlines remain in desk state and appear separately as `benchmark_unscored`; they are not silently treated as rejected. Later publication gates enrich the records without changing their qualification.

## Rejected events

An event skipped by a gate (story gates, the claim check after its rewrite, the site's dry-publish checks), by the publication rule, or as a stale development is recorded with its reason and the `{url: page hash}` set it was judged on; `needs_publish` is cleared and its leads are marked seen with that reason. Later runs do not regroup or rewrite it. It re-opens only when a lead outside that set arrives for it, or a judged page changes (a new hash, including a source recheck). Daily limits and site failures are not rejections: those events stay queued. A failed Claude attempt (unusable reply, refusal, `max_tokens`, token-count or HTTP error, in agreement or writing) keeps the event queued, but after three failed attempts on the same judged set it is parked like a rejection, with reason `claude: <last reason>`. A changed judged set restarts the count.
