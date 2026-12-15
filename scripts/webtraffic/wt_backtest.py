"""Run the measurement guard over past days and report what it did.

Evidence for the Gate 1 hand-over, and the check that this does not become an
email nobody reads. It reads PostHog at run time and writes nothing: this
repository is public, so no real traffic figure may be committed. The output is
a count of firing days, printed for a human, not an assertion that passes.

Margins are frozen in wt_model. This tool measures them; it never tunes them.
Tuning a margin against the same days used to certify it proves nothing.

    python3 wt_backtest.py --site marine --days 120 --from 2026-08-17
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
from pathlib import Path
import sys

import wt_fetch as F
import wt_model as M

REGISTRY = Path(__file__).resolve().parents[2] / "data" / "web_traffic_sites.json"


def checkable(daily, day):
    """A day can be judged only with its own row, last week's, and 8 same-weekdays."""
    rows = {r["day"] for r in daily}
    needed = [day, day - dt.timedelta(days=7)]
    needed += [day - dt.timedelta(days=7 * (i + 1)) for i in range(M.BAND_WEEKS)]
    return all(d in rows for d in needed)


def run(site: dict, report_date: dt.date, days: int, start: dt.date | None):
    # Enough history that the oldest judged day still has its 8 same-weekdays:
    # judging N days needs N + 8 weeks of rows behind the first of them.
    span = days + 7 * M.BAND_WEEKS + 7
    facts = F.fetch_site(site, report_date, F.posthog_key(), days=span)
    daily = [{**r, "day": M._date(r["day"])} for r in facts["daily"]]
    last = max(r["day"] for r in daily)
    window = [last - dt.timedelta(days=i) for i in range(days - 1, -1, -1)]
    if start:
        window = [d for d in window if d >= start]

    judged, fires = 0, []
    for day in window:
        if not checkable(daily, day):
            continue
        judged += 1
        guard = M.measurement_guard(daily, day)
        if guard["fired"]:
            legs = [name for name in ("divergence", "range") if guard[name]["fired"]]
            fires.append((day, legs))

    print(f"\n{site['name']} — guard over {len(window)} days "
          f"ending {last}, {judged} of them judgeable")
    print(f"  margins, frozen: divergence {M.DIVERGENCE_MARGIN}, "
          f"range {M.FLOOR_MARGIN}/{M.CEILING_MARGIN} over {M.BAND_WEEKS} weekdays")
    if not judged:
        print("  not enough history in this window to judge any day")
        return
    print(f"  fired on {len(fires)} of {judged} days "
          f"({len(fires) / judged * 100:.0f}%)")
    for day, legs in fires:
        print(f"    {day}  {', '.join(legs)}")
    if not fires:
        print("    none")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site", action="append", dest="sites")
    parser.add_argument("--report-date", default=None)
    parser.add_argument("--days", type=int, default=90)
    parser.add_argument("--from", dest="start", default=None,
                        help="only judge days on or after this date")
    args = parser.parse_args(argv)

    report_date = (dt.date.fromisoformat(args.report_date) if args.report_date
                   else dt.datetime.now(dt.timezone.utc).date())
    start = dt.date.fromisoformat(args.start) if args.start else None
    sites = json.loads(REGISTRY.read_text())
    if args.sites:
        sites = [s for s in sites if s["key"] in args.sites]
    for site in sites:
        try:
            run(site, report_date, args.days, start)
        except F.FetchError as error:
            print(f"\n{site['name']} — could not read: {error.reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
