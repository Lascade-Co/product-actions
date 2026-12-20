"""Exercise the workflow's real cron expressions, gates and local release offline."""
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

import gate
import hold
import pnl_editions as clock
import workflow


PATH = Path(__file__).resolve().parents[2] / ".github/workflows/daily-marketing-net.yml"
WORKFLOW = yaml.load(PATH.read_text(), Loader=yaml.BaseLoader)


def test_email_is_opt_in_on_dispatch_only():
    # In addition to the daily sends, manual email tests remain explicit.
    inputs = WORKFLOW["on"]["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"dry_run", "email_only", "recovery", "report_date"}
    for flag in ("email_only", "recovery", "dry_run"):
        assert inputs[flag]["type"] == "boolean"
        assert inputs[flag]["default"] == "false"
    jobs = WORKFLOW["jobs"]
    assert WORKFLOW["permissions"]["actions"] == "read"
    for phase, name in enumerate(("gate", "gate2"), 1):
        job = jobs[name]
        assert int(job["timeout-minutes"]) == 350
        timing = next(s for s in job["steps"] if s.get("id") == "timing")
        assert f"gate.py --phase {phase}" in timing["run"]
        assert '--target 05:05 --report-date "$REPORT_DATE"' in timing["run"]
        assert '--sent-step "$SENT_STEP" --tz "$ZONE"' in timing["run"]
    job = jobs["post"]
    assert job["concurrency"]["cancel-in-progress"] == "false"
    assert job["concurrency"]["group"] == (
        "daily-marketing-net-${{ needs.gate.outputs.mode }}-${{ needs.gate.outputs.report_date }}"
    )
    assert int(job["timeout-minutes"]) >= 55 + 20 + 5 + 20
    steps = job["steps"]
    daily, telegram, email = [s for s in steps if "marketing_net.py" in s.get("run", "")]
    assert "--daily" in daily["run"] and "--email-only" not in daily["run"]
    assert "send_email == 'true'" in daily["if"] and "send_telegram == 'true'" in daily["if"]
    assert telegram["if"] == "needs.gate.outputs.mode != 'real' && !inputs.email_only"
    assert "--email-only" not in telegram["run"]
    assert email["if"] == "github.event_name == 'workflow_dispatch' && inputs.email_only"
    assert "--email-only" in email["run"]
    assert "--to" not in PATH.read_text()
    for step in (telegram, email):
        assert "$DRY_RUN" in step["run"] and "--dry-run" in step["run"]
    for key in ("RESEND_API_KEY", "MAIL_FROM"):
        assert email["env"][key] == "${{ secrets." + key + " }}"
        assert key not in telegram.get("env", {})
    assert daily["env"]["RESEND_API_KEY"] == "${{ secrets.RESEND_API_KEY }}"
    for channel in clock.CHANNELS:
        marker = next(s for s in steps if f"outputs.{channel}_step" in s.get("name", ""))
        assert marker["if"] == (
            "${{ !cancelled() && steps.daily.outputs." + channel + " == 'accepted' }}"
        )
    pair = next(s for s in steps if "outputs.pair_step" in s.get("name", ""))
    assert "success()" in pair["if"] and "steps.pending.outcome == 'success'" in pair["if"]


def cron_starts(first, last):
    for offset in range((last - first).days + 1):
        for entry in WORKFLOW["on"]["schedule"]:
            cron = entry["cron"]
            minute, hours, *wildcards = cron.split()
            assert wildcards == ["*", "*", "*"]
            for hour in hours.split(","):
                yield first + timedelta(days=offset, hours=int(hour), minutes=int(minute)), cron


def scheduled(now, cron):
    return dict(EVENT="schedule", SCHEDULE=cron, GITHUB_RUN_ATTEMPT="1", RUN_CREATED_AT=now.isoformat())


@pytest.mark.parametrize("delay", [0, 488, 896, -544], ids=["on-time", "22:08", "04:56-next", "04:56-early"])
def test_every_morning_across_both_moves(monkeypatch, delay):
    first = datetime(2026, 12, 18, tzinfo=timezone.utc)
    last = datetime(2027, 1, 8, tzinfo=timezone.utc)
    receipts = set()
    delivered = []
    output = {}
    monkeypatch.setattr(gate, "emit", lambda **values: output.update(values))
    monkeypatch.setattr(gate, "already_sent", lambda day, now, *, sent_step, workflow:
                        f"{sent_step}{day}" in receipts)

    def advance(seconds):
        assert 0 <= seconds <= 340 * 60
        monkeypatch.setenv("NOW", (gate.now_utc() + timedelta(seconds=seconds)).isoformat())

    monkeypatch.setattr(gate.time, "sleep", advance)
    # Overlap the starts as Actions does. All candidates may pass both gates
    # before any can send. Serialize only the post jobs, ordered by readiness.
    ready = []
    for start, cron in cron_starts(first - timedelta(days=2), last + timedelta(days=1)):
        now = start + timedelta(minutes=delay)
        env = scheduled(now, cron)
        monkeypatch.setenv("NOW", now.isoformat())
        settings = clock.settings(env, gate.now_utc())
        if settings["dormant"] == "true":
            continue
        day = date.fromisoformat(settings["report_date"])
        if not first.date() <= day <= last.date():
            continue
        zone = settings["timezone"]
        for phase in ("1", "2"):
            output.clear()
            gate.main(["--phase", phase, "--event", "schedule", "--workflow", clock.WORKFLOW,
                       "--tz", zone, "--target", "05:05", "--sent-step", settings["sent_step"],
                       "--report-date", str(day)])
            if output["proceed"] != "true":
                break
            assert output["report_date"] == day
        else:
            ready.append((gate.now_utc(), day, zone, env))

    for now, day, zone, env in sorted(ready, key=lambda item: item[0]):
        pending = clock.pending(day, env, now)
        assert pending["send_email"] == pending["send_telegram"]
        if pending["send_email"] == "false":
            continue
        monkeypatch.setenv("NOW", (now + timedelta(minutes=20)).isoformat())
        hold.hold_until(day, zone, clock.RELEASE)
        delivered.append((day, gate.now_utc()))
        for key in ("email_step", "telegram_step", "pair_step"):
            receipts.add(pending[key])

    assert len(delivered) == 22
    for index, (day, actual) in enumerate(delivered):
        assert day == first.date() + timedelta(days=index)
        ist = date(2026, 12, 20) <= day <= date(2027, 1, 4)
        assert actual == datetime(day.year, day.month, day.day, 0 if ist else 14,
                                  30 if ist else 0, tzinfo=timezone.utc)
    assert dict(delivered)[date(2027, 1, 4)].isoformat() == "2027-01-04T00:30:00+00:00"
    assert dict(delivered)[date(2027, 1, 5)].isoformat() == "2027-01-05T14:00:00+00:00"


def test_pacific_release_tracks_daylight_time():
    day = date(2027, 7, 1)
    assert hold.target_for(day, clock.zone_for(day), clock.RELEASE).astimezone(timezone.utc).hour == 13


@pytest.mark.parametrize("accepted", ["email", "telegram"])
def test_manual_recovery_uses_identical_receipts_and_only_retries_missing_channel(monkeypatch, accepted):
    now = datetime(2027, 1, 5, 12, tzinfo=timezone.utc)
    env = dict(EVENT="workflow_dispatch", GITHUB_RUN_ATTEMPT="1", RUN_CREATED_AT=now.isoformat(),
               GITHUB_REF="refs/heads/main", RECOVERY="true")
    assert clock.settings(env, now)["report_date"] == "2027-01-04"
    day = date(2026, 12, 30)
    env["INPUT_DATE"] = str(day)
    assert clock.settings(env, now)["timezone"] == "Asia/Kolkata"
    assert clock.settings(env, now)["mode"] == "real"
    monkeypatch.setattr(gate, "already_sent", lambda day, now, *, sent_step, workflow:
                        sent_step == f"Deliver marketing net {accepted} for ")
    check = clock.pending(day, env, now)
    for channel in clock.CHANNELS:
        assert check[f"{channel}_step"] == f"Deliver marketing net {channel} for 2026-12-30"
        assert check[f"send_{channel}"] == ("false" if channel == accepted else "true")
    assert check["pair_step"] == "Deliver marketing net for 2026-12-30"
    with pytest.raises(workflow.SettingsError):
        clock.pending(day, dict(env, GITHUB_RUN_ATTEMPT="2"), now)
    with pytest.raises(ValueError):
        clock.settings(dict(env, INPUT_DATE="2027-01-05"), now)
    with pytest.raises(ValueError):
        clock.settings(dict(env, EMAIL_ONLY="true"), now)


def test_unverified_history_cannot_duplicate_telegram(monkeypatch):
    now = datetime(2026, 12, 21, tzinfo=timezone.utc)

    def unavailable(*args, **kwargs):
        raise gate.DedupeUnavailable()

    monkeypatch.setattr(gate, "already_sent", unavailable)
    with pytest.raises(gate.DedupeUnavailable):
        clock.pending(now.date(), scheduled(now, next(iter(clock.SCHEDULES))), now)
