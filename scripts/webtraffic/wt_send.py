#!/usr/bin/env python3
"""Hand one site's built email to the shared Resend delivery.

One invocation sends one site, so a MarineRadar failure cannot stop
TravelAnimator. The workflow holds until 05:55 Pacific and runs the delivery
check first.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import re
import sys

import delivery

FROM = "Lascade Web Traffic <noreply@metrics.lascade.com>"
TO = "cherian@lascade.com"
ADDRESS = re.compile(r"[^\s@,;<>]+@[^\s@,;<>]+\.[^\s@,;<>]+")
SITE = re.compile(r"[a-z][a-z0-9_-]*")


def safe_suffix(value):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", str(value)):
        raise ValueError("invalid-run-id")
    return str(value)


def safe_site(value):
    if not SITE.fullmatch(str(value)):
        raise ValueError("invalid-site")
    return str(value)


def manual_test(event, recovery=False):
    if event not in ("schedule", "workflow_dispatch"):
        raise ValueError("invalid-event")
    return event == "workflow_dispatch" and not recovery


def send_key(site, date, event, run_id, recovery=False):
    """Resend's idempotency key.

    A scheduled send is keyed by site and date alone, so a retry of the same
    day cannot deliver twice. A hand-dispatched test adds the run id, because
    the test and the real recipient are the same address here: sharing one key
    would make the first test of a day silently swallow every later one.
    """
    site = safe_site(site)
    suffix = f"-manual-{safe_suffix(run_id)}" if manual_test(event, recovery) else ""
    return f"web-traffic-{site}-{date}{suffix}"


def recipient(event, recovery=False, to=None):
    to = to or TO
    if not ADDRESS.fullmatch(to):
        raise ValueError("invalid-recipient")
    if not manual_test(event, recovery) and to != TO:
        raise ValueError("recipient-override-forbidden")
    return to


def build_payload(out, site, run_id, event, recovery=False, to=None):
    """The Resend body for one site, from the three files the build wrote."""
    site = safe_site(site)
    to = recipient(event, recovery, to)
    out = Path(out)
    parts = {"subject": out / f"email-{site}.subject",
             "html": out / f"email-{site}.html",
             "text": out / f"email-{site}.txt"}
    missing = [name for name, path in parts.items() if not path.exists()]
    if missing:
        # The build failed or never ran for this site. Refusing here is what
        # keeps a half-built email out of the inbox.
        raise ValueError("missing-email-parts")
    body = {"from": FROM, "to": [to],
            **{name: path.read_text() for name, path in parts.items()}}
    body["subject"] = body["subject"].strip()
    if any(not body[field].strip() for field in ("subject", "html", "text")):
        raise ValueError("invalid-email")
    if manual_test(event, recovery) and not re.match(r"^\[Test [A-Za-z0-9_-]+\] ", body["subject"]):
        tag = safe_suffix(os.environ.get("WT_TEST_NUMBER") or run_id)
        body["subject"] = f"[Test {tag}] {body['subject']}"
    return body


def check_frozen(path, key, to):
    """Refuse an envelope on disk that this invocation would not have written."""
    envelope = json.loads(Path(path).read_text())
    if envelope.get("key") != key:
        raise ValueError("frozen-key-mismatch")
    if json.loads(envelope["body"]).get("to") != [to]:
        raise ValueError("frozen-recipient-mismatch")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site", required=True)
    parser.add_argument("--report-date", type=dt.date.fromisoformat, required=True)
    parser.add_argument("--event", choices=("schedule", "workflow_dispatch"), required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--out", type=Path, default=Path("out"))
    parser.add_argument("--recovery", action="store_true")
    parser.add_argument("--to")
    args = parser.parse_args(argv)
    api_key = os.environ.get("RESEND_API_KEY")
    if not api_key:
        print("resend-key-missing", file=sys.stderr)
        return 2
    try:
        site = safe_site(args.site)
        key = send_key(site, args.report_date, args.event, args.run_id, args.recovery)
        path = args.out / f"frozen-web-traffic-{site}-{args.report_date}-{safe_suffix(args.run_id)}.json"
        if path.exists():
            # An envelope written by an earlier invocation is sent as-is, so the
            # recipient lock has to be re-checked here: without this, a test
            # envelope frozen under the same site, date and run id would be
            # delivered by a later real run without its recipient being looked at
            # again.
            check_frozen(path, key, recipient(args.event, args.recovery, args.to))
        else:
            body = build_payload(args.out, site, args.run_id, args.event,
                                 recovery=args.recovery, to=args.to)
            delivery.freeze_envelope(path, key, body)
        delivery.send_frozen(path, api_key)
        print("accepted")
        return 0
    except Exception:
        print("send-failed", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
