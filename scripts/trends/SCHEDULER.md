# Trends desk scheduler

A [cron-job.org](https://cron-job.org) job dispatches `trends-pipeline.yml` every 30 minutes.
GitHub's own `25 */6 * * *` schedule in the workflow stays as the fallback if that job stops.
The trigger only starts a run. Each stage decides from the desk's stored last-success times whether
it is due (feeds every run, the paid sweep and social every six hours, topic expansion daily), so an
extra, late or missed dispatch does not change how often paid work runs.

Start the job only after the site's migrations and API are deployed, product-actions is merged, and
a `dry_run=true` dispatch from `main` has produced a good preview.

## GitHub token

Create a fine-grained personal access token:

- Resource owner: `Lascade-Co`; repository access: only `Lascade-Co/product-actions`.
- Repository permissions: **Actions: Read and write** (GitHub adds Metadata: Read). Nothing else.
- Set an expiry and a calendar reminder to rotate it. The token lives only in the cron-job.org job;
  never put it in this repository.

## cron-job.org job

| Field | Value |
| --- | --- |
| URL | `https://api.github.com/repos/Lascade-Co/product-actions/actions/workflows/trends-pipeline.yml/dispatches` |
| Schedule | Every 30 minutes |
| Request method | `POST` |
| Header `Authorization` | `Bearer <token>` |
| Header `Accept` | `application/vnd.github+json` |
| Header `X-GitHub-Api-Version` | `2022-11-28` |
| Header `Content-Type` | `application/json` |
| Request body | `{"ref":"main","inputs":{"dry_run":"false"}}` |
| Expected response | HTTP `204` (no body) |
| Notifications | Turn on failure notifications (and "job disabled" notifications) to the owner's email |

`dry_run=false` makes the run live only while the repository variable `TRENDS_LIVE` is `true`;
`TRENDS_LIVE` stays the master switch. Leave `max_stories` unset (default 6).

To check the request before saving the job, use cron-job.org's "Test run": it must return 204 and a
new "Trends Pipeline" run must appear in the repository's Actions tab. A 404 usually means the token
cannot see the repository; a 403 means it lacks Actions write; a 422 means the body or `ref` is wrong.

## Overlapping runs

The workflow's `concurrency` group (`trends-pipeline`, `cancel-in-progress: false`) never runs two
desk runs in parallel. A dispatch that arrives while a run is in progress waits as the one pending
run; if another arrives before it starts, GitHub replaces the pending run with the newer one. This
is safe because the desk, not the trigger, decides what work is due. Runs time out after 40 minutes.

## Stopping

Pause or delete the cron-job.org job, or set `TRENDS_LIVE` to anything other than `true` to keep
runs dry. Revoke the token in GitHub settings if it may have leaked.
