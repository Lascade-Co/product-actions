"""Marketing Net has one delivery day, one zone and two independent receipts.

The date carried through both gates identifies the local *delivery* morning.
The inclusive month-to-date report ends on the day before that morning.
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import date, timedelta, timezone

import gate
import workflow

START, END = date(2026, 12, 20), date(2027, 1, 4)
IST, PT = "Asia/Kolkata", "America/Los_Angeles"
SCHEDULES = {"23 7,13,16,19 * * *": IST, "11 2,5,8,20 * * *": PT}
WORKFLOW = "daily-marketing-net.yml"
LABEL = "marketing net"
CHANNELS = ("email", "telegram")
RELEASE = "06:00"


def zone_for(day: date) -> str:
    return IST if START <= day <= END else PT


def latest_delivery(now):
    # Both 06:00 targets fall on their corresponding UTC calendar date.
    day = now.astimezone(timezone.utc).date()
    if now < gate.target_for(day, zone_for(day), RELEASE):
        day -= timedelta(days=1)
    return day


def settings(env, now):
    event = env["EVENT"]
    latest = latest_delivery(now)
    if event == "schedule":
        zone = SCHEDULES[env["SCHEDULE"]]
        day, _, _ = gate.plan(now, zone, "05:05")
        if zone != zone_for(day):
            return {"dormant": "true"}
        mode = "real"
    elif event == "workflow_dispatch":
        day = date.fromisoformat(env["INPUT_DATE"]) if env.get("INPUT_DATE") else latest
        if day > latest:
            raise ValueError("future delivery")
        recovery = workflow.truth(env.get("RECOVERY"))
        if recovery and workflow.truth(env.get("EMAIL_ONLY")):
            raise ValueError("recovery cannot be an email test")
        mode = workflow.run_mode(event, recovery, not recovery, workflow.truth(env.get("DRY_RUN")))
    else:
        raise ValueError("unsupported event")
    if mode == "real":
        workflow.guard_real_run(env, day, latest, now)
    return {
        "dormant": "false", "report_date": day.isoformat(), "timezone": zone_for(day),
        "mode": mode, "sent_step": workflow.sent_prefix(LABEL, ""),
    }


def pending(day: date, env, now):
    """Run inside the per-date job lock, shared with manual recovery.

    Check *both* receipts even on schedule. Telegram has no idempotency
    key, so incomplete history must fail closed. Retain the lock through
    the hold and markers so no history scan delays the 06:00 release.
    """
    workflow.guard_real_run(env, day, latest_delivery(now), now)
    result = {"pair_step": workflow.step_name(LABEL, "", day, "real")}
    for channel in CHANNELS:
        sent = gate.already_sent(day, now, workflow=WORKFLOW,
                                 sent_step=workflow.sent_prefix(LABEL, channel))
        result[f"send_{channel}"] = str(not sent).lower()
        result[f"{channel}_step"] = workflow.step_name(LABEL, channel, day, "real")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("settings", "pending"))
    args = parser.parse_args()
    try:
        now = gate.now_utc()
        if args.command == "settings":
            gate.emit(**settings(os.environ, now))
        else:
            gate.emit(**pending(date.fromisoformat(os.environ["REPORT_DATE"]), os.environ, now))
    except (KeyError, ValueError, gate.DedupeUnavailable):
        sys.exit("Invalid marketing net settings or delivery history unavailable")


if __name__ == "__main__":
    main()
