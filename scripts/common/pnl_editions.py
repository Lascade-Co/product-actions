"""Marketing Net delivery dates, frozen snapshot ownership and channel receipts."""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import date, timedelta, timezone
import json
import os
import subprocess
import sys
import time

import gate
import workflow

START, END = date(2026, 12, 20), date(2027, 1, 4)
# The legacy job already posted the 20th's card without a dated Actions
# step. Intentionally no email or backfill on Dec 20. Start both on Dec 21.
LEGACY_RECEIPTS = {START: {"telegram"}}
FIRST_LIVE = date(2026, 12, 21)
IST, PT = "Asia/Kolkata", "America/Los_Angeles"
SCHEDULES = {"23 7,8,13,16,19 * * *": IST, "11 2,5,8,20,21 * * *": PT}
WORKFLOW = "daily-marketing-net.yml"
LABEL = "marketing net"
CHANNELS = ("email", "telegram")
STANDBY_LEAD = timedelta(hours=5)
FAILED = {"failure", "cancelled", "timed_out"}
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


def stopped_step(day, channel):
    return f"No transport marketing net {channel} for {day}"


def coverage_step(day, role):
    return f"Cover marketing net {role} for {day}"


def elect(day, env, now):
    """Reserve at most two waits under the short, per-morning election lock."""
    if env["EVENT"] != "schedule":
        return {"role": "manual"}
    guard(day, env, now)
    check_schedule(day, env, now)
    slots = history(day, env["GITHUB_REPOSITORY"]).slots
    if "primary" not in slots:
        role = "primary"
    elif "standby" not in slots and gate.target_for(day, zone_for(day), BUILD) - now <= STANDBY_LEAD:
        role = "standby"
    else:
        return {"role": ""}
    return {"role": role, "marker": coverage_step(day, role)}


def receipt(day, channel):
    return workflow.step_name(LABEL, channel, day, "real")


@dataclass
class History:
    snapshot: str = ""
    attempted: dict = field(default_factory=dict)
    accepted: set = field(default_factory=set)
    slots: set = field(default_factory=set)
    had_attempt: bool = False


def _read_job(result, day, run_id, job, *, can_cover):
    """Only an explicit pre-POST stop can clear this job's own attempt."""
    steps = {step["name"]: step.get("conclusion") for step in job.get("steps") or []}
    succeeded = {name for name, status in steps.items() if status == "success"}
    if can_cover:
        for role in ("primary", "standby"):
            if coverage_step(day, role) in succeeded:
                result.slots.add(role)
    completed = job.get("status") == "completed" or bool(job.get("conclusion"))
    for channel in CHANNELS:
        send = receipt(day, channel)
        attempt = attempt_step(day, channel)
        if send in succeeded:
            result.accepted.add(channel)
        # The job name survives an omitted or truncated steps list. Include
        # the previous matrix naming format during rollout.
        delivery = job.get("name") in (f"Marketing net {channel} for {day}", f"deliver ({channel})", "deliver")
        incomplete = (completed and delivery and job.get("conclusion") != "skipped"
                      and not (steps.get("Attempt disabled") == steps.get("Delivery disabled") == "skipped")
                      and (not steps.get(attempt) or not steps.get(send)))
        if attempt in succeeded:
            result.had_attempt = True
        if incomplete or (attempt in succeeded and stopped_step(day, channel) not in succeeded):
            result.attempted[channel] = max(int(run_id), result.attempted.get(channel, 0))
    upload = snapshot_step(day)
    if upload in succeeded:
        if result.snapshot not in ("", run_id):
            raise gate.DedupeUnavailable()
        result.snapshot = run_id
    elif build_step(day) in succeeded or steps.get(upload) in ("failure", "cancelled"):
        if not completed:
            raise gate.DedupeUnavailable()
        return True
    return False


def history(day, repo, fetch=gate.gh_json):
    """Read trusted dated steps and verify artifacts after interrupted uploads."""
    result = History(accepted=set(LEGACY_RECEIPTS.get(day, ())))
    interrupted = set()
    fetch = gate.budgeted_fetch(fetch)
    since = day - timedelta(days=3)
    path = f"repos/{repo}/actions/workflows/{WORKFLOW}/runs?created=>={since}T00:00:00Z"
    try:
        for run in gate.paginated(fetch, path, "workflow_runs"):
            if not gate.trusted_run(run, repo):
                continue
            run_id = str(int(run["id"]))
            for attempt in range(1, int(run.get("run_attempt", 1)) + 1):
                url = f"repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs"
                jobs = list(gate.paginated(fetch, url, "jobs"))
                # A failed bridge or gate frees this reservation even before
                # the run concludes. Its snapshot and channel history still count.
                can_cover = run.get("conclusion") not in FAILED and not any(
                    job.get("conclusion") in FAILED for job in jobs
                )
                for job in jobs:
                    if _read_job(result, day, run_id, job, can_cover=can_cover):
                        interrupted.add(run_id)
        # The runner may have lost the upload acknowledgement. Always prefer
        # the finalized sealed artifact, never a similarly named dry run.
        for run_id in interrupted:
            path = f"repos/{repo}/actions/runs/{run_id}/artifacts"
            for artifact in gate.paginated(fetch, path, "artifacts"):
                if artifact["name"] != "marketing-net-message" or artifact["expired"]:
                    continue
                if artifact["size_in_bytes"] > 0:
                    if result.snapshot not in ("", run_id):
                        raise gate.DedupeUnavailable()
                    result.snapshot = run_id
    except Exception:
        raise gate.DedupeUnavailable("Cannot verify marketing net delivery history") from None
    return result


def snapshot(day, env, now):
    """Build a missed or interrupted report inside the date lock, before any send."""
    guard(day, env, now)
    check_schedule(day, env, now)
    previous = history(day, env["GITHUB_REPOSITORY"])
    # guard requires an explicit recovery dispatch from main for a manual
    # build. The schedule deadline still applies to every automatic start.
    if not previous.snapshot and (previous.had_attempt or previous.attempted or previous.accepted):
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
            "send_step": receipt(day, channel), "stopped_step": stopped_step(day, channel)}


def _fetch_jobs(path, deadline):
    remaining = (deadline - gate.now_utc()).total_seconds()
    if remaining <= 0:
        raise TimeoutError()
    response = subprocess.run(["gh", "api", path], capture_output=True, check=True,
                              timeout=min(8, remaining))
    return json.loads(response.stdout)


def _verify_marker(env, marker, deadline):
    """Do not release a lock or start a POST on an unobservable marker."""
    path = f"repos/{env['GITHUB_REPOSITORY']}/actions/runs/{env['GITHUB_RUN_ID']}/attempts/1/jobs"
    for _ in range(60):
        if gate.now_utc() >= deadline:
            break
        try:
            for job in gate.paginated(lambda url: _fetch_jobs(url, deadline), path, "jobs"):
                if any(step["name"] == marker and step["conclusion"] == "success"
                       for step in job.get("steps") or []):
                    return
        except (OSError, subprocess.SubprocessError, ValueError, gate.DedupeUnavailable):
            pass
        remaining = (deadline - gate.now_utc()).total_seconds()
        if remaining > 0:
            time.sleep(min(2, remaining))
    raise workflow.SettingsError("Delivery attempt could not be verified")


def verify_attempt(day, channel, env):
    """Poll from 05:58 until two seconds before release, or 118s on recovery."""
    if env["GITHUB_RUN_ATTEMPT"] != "1":
        raise workflow.SettingsError("Refusing a rerun")
    deadline = gate.now_utc() + timedelta(seconds=118)
    if env["EVENT"] == "schedule":
        deadline = min(deadline, release(day) - timedelta(seconds=2))
    _verify_marker(env, attempt_step(day, channel), deadline)


def alert(env, post=None) -> int:
    """Say on Telegram that a marketing net run failed.

    States what is known - a run failed, at which stage - and never that a
    delivery was missed: five starts are armed each morning and several are
    MEANT to exit, so a failed start often sits beside a successful delivery.
    Confirming a genuinely missing delivery would mean reading the very
    history this run could not reach.

    Deliberately does no date resolution: a run can die before a report date
    exists, and an alert that needs the broken machinery is not an alert.
    Uses urllib, not requests, so the alert needs no package install.
    """
    token, chat = env.get("TOKEN", "").strip(), env.get("CHAT", "").strip()
    if not token or not chat:
        # GitHub supplies an empty string for a missing secret, so a blank
        # credential must fail loudly rather than look like a sent alert.
        print("alert-failed: missing Telegram credentials", file=sys.stderr)
        return 1

    day = env.get("REPORT_DATE") or "an unresolved date"
    stage = env.get("FAILED_STAGE") or "unknown stage"
    mode = (env.get("MODE") or "").strip()
    lead = "Marketing net ALERT TEST" if env.get("TEST_ALERT") == "true" else (
        f"Marketing net {mode} run" if mode and mode != "real" else "Marketing net")
    message = (f"{lead} for {day} failed ({stage}). "
               f"Delivery not confirmed either way. Run: {env.get('RUN_URL', '')}")

    import json as _json
    import urllib.error
    import urllib.request

    if post is None:
        def post(url, payload):
            request = urllib.request.Request(
                url, data=_json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.status
    try:
        status = post(f"https://api.telegram.org/bot{token}/sendMessage",
                      {"chat_id": chat, "text": message})
    except (urllib.error.URLError, OSError, ValueError):
        print("alert-failed: transport", file=sys.stderr)
        return 1
    if status != 200:
        print(f"alert-failed: HTTP {status}", file=sys.stderr)
        return 1
    print("alert-sent")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command",
                        choices=("settings", "elect", "confirm", "wait", "snapshot", "pending", "notify"))
    parser.add_argument("--channel", choices=CHANNELS)
    args = parser.parse_args()
    env = os.environ
    if args.command == "notify":
        return alert(env)                # never gated: a failure must still speak
    try:
        now = gate.now_utc()
        if args.command == "settings":
            values = settings(env, now)
        elif args.command == "elect":
            values = elect(date.fromisoformat(env["REPORT_DATE"]), env, now)
        elif args.command == "confirm":
            return _verify_marker(env, env["MARKER"], now + timedelta(seconds=60))
        elif args.command == "wait":
            return arm(date.fromisoformat(env["REPORT_DATE"]), now)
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
    sys.exit(main())
