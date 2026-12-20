"""Marketing Net delivery dates, frozen snapshot ownership and channel receipts."""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import date, timedelta, timezone
import os
import sys
import time

import gate
import workflow

START, END = date(2026, 12, 20), date(2027, 1, 4)
# The legacy job already posted the 20th's card without a dated Actions
# step. There is no sealed pair for that morning and no email receipt.
LEGACY_RECEIPTS = {START: {"telegram"}}
FIRST_LIVE = date(2026, 12, 21)
IST, PT = "Asia/Kolkata", "America/Los_Angeles"
SCHEDULES = {"23 7,8,13,16,19 * * *": IST, "11 2,5,8,20,21 * * *": PT}
WORKFLOW = "daily-marketing-net.yml"
LABEL = "marketing net"
CHANNELS = ("email", "telegram")
BUILD = "05:05"
RELEASE = "06:00"


def zone_for(day: date) -> str:
    return IST if START <= day <= END else PT


def release(day):
    return gate.target_for(day, zone_for(day), RELEASE)


def latest_delivery(now):
    # Both 06:00 targets fall on their corresponding UTC calendar date.
    day = now.astimezone(timezone.utc).date()
    return day - timedelta(days=now < release(day))


def schedule_day(now, zone):
    """Select the upcoming morning, including starts before 16:00 local."""
    day = now.astimezone(timezone.utc).date()
    if now >= gate.target_for(day, zone, RELEASE):
        day += timedelta(days=1)
    lead = gate.target_for(day, zone, BUILD) - now
    if zone == zone_for(day) and lead.total_seconds() <= gate.MAX_SLEEP + gate.MAX_WAIT:
        return day


def arm(day, now):
    """Bridge very early starts into the two standard 340-minute gates."""
    build = gate.target_for(day, zone_for(day), BUILD)
    wait = (build - now).total_seconds() - gate.MAX_WAIT
    if wait > gate.MAX_SLEEP:
        raise ValueError("outside arming window")
    if wait > 0:
        time.sleep(wait)


def settings(env, now):
    event = env["EVENT"]
    latest = latest_delivery(now)
    if event == "schedule":
        day = schedule_day(now, SCHEDULES[env["SCHEDULE"]])
        if day is None or day < FIRST_LIVE:
            return {"dormant": "true"}
        mode = "real"
    elif event == "workflow_dispatch":
        day = date.fromisoformat(env["INPUT_DATE"]) if env.get("INPUT_DATE") else latest
        if day > latest:
            raise ValueError("future delivery")
        recovery = workflow.truth(env.get("RECOVERY"))
        email_only = workflow.truth(env.get("EMAIL_ONLY"))
        if recovery and email_only:
            raise ValueError("recovery cannot be an email test")
        # A default dispatch must not post an untracked card to the live chat.
        mode = workflow.run_mode(event, recovery, email_only,
                                 workflow.truth(env.get("DRY_RUN")) or not (recovery or email_only))
        if env.get("CONFIRMED_MISSING") and (mode != "real" or not env.get("INPUT_DATE")):
            raise ValueError("reconciliation requires explicit recovery date")
    else:
        raise ValueError("unsupported event")
    if mode == "real":
        guard(day, env, now)
    return {
        "dormant": "false", "report_date": day.isoformat(), "timezone": zone_for(day),
        "mode": mode, "sent_step": workflow.sent_prefix(LABEL, ""),
    }


def guard(day, env, now):
    workflow.guard_real_run(env, day, latest_delivery(now), now)
    if day < FIRST_LIVE:
        raise workflow.SettingsError("Before rollout: legacy card reconciled, no recoverable snapshot")


def check_schedule(day, env, now):
    if env["EVENT"] == "schedule" and now >= release(day):
        raise workflow.SettingsError("Scheduled release missed; use explicit recovery")


def build_step(day):
    return f"Build marketing net snapshot for {day}"


def snapshot_step(day):
    return f"Upload sealed marketing net for {day}"


def attempt_step(day, channel):
    return f"Attempt marketing net {channel} for {day}"


def receipt(day, channel):
    return workflow.step_name(LABEL, channel, day, "real")


@dataclass
class History:
    snapshot: str = ""
    attempted: dict = field(default_factory=dict)
    accepted: set = field(default_factory=set)


def history(day, repo, fetch=gate.gh_json):
    """One bounded scan of trusted runs, including failed jobs and prior attempts.

    Only a successful dated upload owns the snapshot. Never substitute a
    similarly named preview, an untrusted artifact or a fresh build on recovery.
    """
    result = History(accepted=set(LEGACY_RECEIPTS.get(day, ())))
    built = set()
    fetch = gate.budgeted_fetch(fetch)
    since = day - timedelta(days=3)
    path = f"repos/{repo}/actions/workflows/{WORKFLOW}/runs?created=>={since}T00:00:00Z"
    try:
        for run in gate.paginated(fetch, path, "workflow_runs"):
            if not gate.trusted_run(run, repo):
                continue
            run_id = str(int(run["id"]))
            for attempt in range(1, int(run.get("run_attempt", 1)) + 1):
                jobs = f"repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs"
                for job in gate.paginated(fetch, jobs, "jobs"):
                    for step in job.get("steps") or []:
                        name = step["name"]
                        conclusion = step.get("conclusion")
                        if name == snapshot_step(day) and conclusion != "skipped":
                            if conclusion != "success" or result.snapshot not in ("", run_id):
                                raise gate.DedupeUnavailable()
                            result.snapshot = run_id
                        if conclusion != "success":
                            continue
                        if name == build_step(day):
                            built.add(run_id)
                        for channel in CHANNELS:
                            if name == receipt(day, channel):
                                result.accepted.add(channel)
                            if name == attempt_step(day, channel):
                                # A reconciliation is bound to the most recent attempt.
                                result.attempted[channel] = max(int(run_id), result.attempted.get(channel, 0))
        # A runner lost after rendering but before upload must not let a
        # later trigger substitute newer figures for that original build.
        if built and built != {result.snapshot}:
            raise gate.DedupeUnavailable()
    except Exception:
        raise gate.DedupeUnavailable("Cannot verify marketing net delivery history") from None
    return result


def snapshot(day, env, now):
    """Called inside the date's build lock. Recovery may only read."""
    guard(day, env, now)
    check_schedule(day, env, now)
    previous = history(day, env["GITHUB_REPOSITORY"])
    if not previous.snapshot and (env["EVENT"] != "schedule" or previous.attempted or previous.accepted):
        raise workflow.SettingsError("No recoverable sealed snapshot; refusing to rebuild")
    return {"build": str(not previous.snapshot).lower(),
            "run_id": previous.snapshot or env["GITHUB_RUN_ID"],
            "build_step": "" if previous.snapshot else build_step(day),
            "upload_step": "" if previous.snapshot else snapshot_step(day)}


def pending(day, channel, env, now):
    """Inside the per-date, per-channel lock, including on manual recovery."""
    guard(day, env, now)
    previous = history(day, env["GITHUB_REPOSITORY"])
    if previous.snapshot != env["SNAPSHOT_RUN"] or not previous.snapshot:
        raise workflow.SettingsError("Cannot verify snapshot owner")
    if channel in previous.accepted:
        return {"send": "false"}
    check_schedule(day, env, now)
    attempt = previous.attempted.get(channel)
    if attempt and not (env["EVENT"] == "workflow_dispatch" and env.get("INPUT_DATE") == str(day)
                        and env.get("CONFIRMED_MISSING") == f"{channel}:{attempt}"):
        raise workflow.SettingsError(f"Reconcile {channel} attempt in run {attempt} before retrying")
    return {"send": "true", "attempt_step": attempt_step(day, channel),
            "send_step": receipt(day, channel)}


def verify_attempt(day, channel, env):
    """Require the previous Actions step to be durable before issuing the POST."""
    if env["GITHUB_RUN_ATTEMPT"] != "1":
        raise workflow.SettingsError("Refusing a rerun")
    path = f"repos/{env['GITHUB_REPOSITORY']}/actions/runs/{env['GITHUB_RUN_ID']}/attempts/1/jobs"
    for retry in range(6):
        if retry:
            time.sleep(2)
        for job in gate.paginated(gate.gh_json, path, "jobs"):
            if any(step["name"] == attempt_step(day, channel) and step["conclusion"] == "success"
                   for step in job.get("steps") or []):
                return
    raise workflow.SettingsError("Delivery attempt could not be verified")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("settings", "snapshot", "pending"))
    parser.add_argument("--channel", choices=CHANNELS)
    args = parser.parse_args()
    env = os.environ
    try:
        now = gate.now_utc()
        if args.command == "settings":
            values = settings(env, now)
            if env["EVENT"] == "schedule" and values["dormant"] == "false":
                arm(date.fromisoformat(values["report_date"]), now)
        elif args.command == "snapshot":
            values = snapshot(date.fromisoformat(env["REPORT_DATE"]), env, now)
        else:
            if not args.channel:
                raise ValueError("missing channel")
            values = pending(date.fromisoformat(env["REPORT_DATE"]), args.channel, env, now)
        gate.emit(**values)
    except workflow.SettingsError as exc:
        sys.exit(str(exc))
    except (KeyError, ValueError, gate.DedupeUnavailable):
        sys.exit("Invalid marketing net settings or delivery history unavailable")


if __name__ == "__main__":
    main()
