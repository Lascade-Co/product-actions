"""Build the daily website traffic brief for one or both sites.

Each site is built on its own and records its own outcome, so one site's
PostHog failure cannot stop the other from sending. Writes
``email-<site>.html``, ``.txt`` and ``.subject`` into the output directory and
exits non-zero if any requested site failed, after building the rest.

Nothing here prints a figure, a query, a credential or a search term.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import sys

import wt_commentary as C
import wt_fetch as F
import wt_gsc as G
import wt_model as M
import wt_render_email as R

REGISTRY = Path(__file__).resolve().parents[2] / "data" / "web_traffic_sites.json"


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def load_sites(keys: list[str] | None) -> list[dict]:
    sites = json.loads(REGISTRY.read_text())
    if not keys:
        return sites
    chosen = [s for s in sites if s["key"] in keys]
    missing = set(keys) - {s["key"] for s in chosen}
    if missing:
        raise SystemExit(f"unknown site: {', '.join(sorted(missing))}")
    return chosen


def reconcile(model) -> str:
    """Compare PostHog organic sessions with Search Console clicks.

    An investigation threshold, not a verdict. The two count different things
    over different day boundaries, and a domain property covers hosts PostHog
    is not filtered to, so they are never expected to match exactly.
    """
    gsc = model["gsc"]
    if gsc["state"] != "ready":
        return f"{model['site']}: reconcile skipped, Search Console {gsc['state']}"
    sessions, clicks = model["organic"]["sessions"], gsc["clicks"]["now"]
    if not clicks:
        return f"{model['site']}: reconcile skipped, no clicks"
    gap = (sessions - clicks) / clicks
    flag = "INVESTIGATE" if abs(gap) > 0.25 else "ok"
    return (f"{model['site']}: organic sessions {sessions:,} against "
            f"{clicks:,} Search Console clicks, {gap * 100:+.0f}% - {flag} "
            f"(different windows and host scope; a gap is expected)")


def build_site(site: dict, report_date: dt.date, out: Path,
               deadline: dt.datetime | None, test_number: int | None,
               want_reconcile: bool, offline_summary: bool = False,
               partial_day: dt.date = None) -> dict:
    """Build one site. Returns its outcome; raises nothing the caller must catch."""
    result = {"site": site["key"], "ok": False, "degraded": [], "reason": None}
    try:
        facts = F.fetch_site(site, report_date, F.posthog_key(),
                             deadline=deadline, partial_day=partial_day)
    except F.FetchError as error:
        result["reason"] = error.reason
        print(f"{site['key']}: build failed: {error.reason}")
        return result

    gsc = G.fetch(site, report_date)
    if gsc["state"] != "ready":
        result["degraded"].append(f"gsc:{gsc.get('reason', 'unavailable')}")
        print(f"{site['key']}: search console degraded: {gsc.get('reason')}")
    facts["gsc"] = gsc

    try:
        model = M.build_model(report_date, site=site, facts=facts, test_number=test_number)
    except Exception:
        result["reason"] = "model-failed"
        print(f"{site['key']}: build failed: model-failed")
        return result

    if offline_summary:
        summary = C.offline_summary(model["statements"])
        print(f"{site['key']}: summary assembled locally, no Claude call")
    else:
        summary = C.summarize(model["statements"], deadline=deadline)
    if summary == C.FALLBACK:
        result["degraded"].append("summary")

    out.mkdir(parents=True, exist_ok=True)
    (out / f"email-{site['key']}.html").write_text(R.render_html(model, summary))
    (out / f"email-{site['key']}.txt").write_text(R.render_text(model, summary))
    (out / f"email-{site['key']}.subject").write_text(model["subject"])
    result["ok"] = True
    result["guard_fired"] = model["guard"]["fired"]
    result["verdict"] = model["organic"]["verdict"]
    print(f"{site['key']}: built, verdict {result['verdict']}, "
          f"guard {'fired' if result['guard_fired'] else 'quiet'}")
    if want_reconcile:
        print("  " + reconcile(model))
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report-date", required=True,
                        help="Pacific send date; the brief covers the UTC day before it")
    parser.add_argument("--out", default="out", help="directory for the built files")
    parser.add_argument("--site", action="append", dest="sites",
                        help="build only this site key; repeatable")
    parser.add_argument("--reconcile", action="store_true",
                        help="print PostHog organic against Search Console clicks")
    parser.add_argument("--test-number", type=int, default=None,
                        help="label the subject as a test send")
    parser.add_argument("--deadline-minutes", type=int, default=None,
                        help="stop building after this many minutes")
    parser.add_argument("--through-today", metavar="YYYY-MM-DD", default=None,
                        help="draw one more column for a day still being counted; "
                             "no window, verdict or guard reading uses it")
    parser.add_argument("--offline-summary", action="store_true",
                        help="assemble the read locally instead of calling Claude; "
                             "for a local preview on a machine with no key")
    args = parser.parse_args(argv)

    try:
        report_date = dt.date.fromisoformat(args.report_date)
    except ValueError:
        raise SystemExit("report-date must be YYYY-MM-DD")
    if report_date > utc_now().date() + dt.timedelta(days=1):
        raise SystemExit("report-date is in the future")

    deadline = (utc_now() + dt.timedelta(minutes=args.deadline_minutes)
                if args.deadline_minutes else None)
    out = Path(args.out)
    partial = dt.date.fromisoformat(args.through_today) if args.through_today else None
    if partial and partial < report_date:
        parser.error("--through-today must be the report date or later; an earlier "
                     "day is already a complete column")
    results = [build_site(site, report_date, out, deadline, args.test_number,
                          args.reconcile, args.offline_summary, partial)
               for site in load_sites(args.sites)]

    (out / "build-results.json").write_text(json.dumps(results, indent=2))
    failed = [r["site"] for r in results if not r["ok"]]
    degraded = [f"{r['site']}({','.join(r['degraded'])})" for r in results if r["degraded"]]
    if degraded:
        print("degraded: " + " ".join(degraded))
    if failed:
        print("failed: " + " ".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
