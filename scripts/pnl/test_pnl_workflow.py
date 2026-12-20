"""Exercise the workflow's real cron expressions, gates and local release offline."""
import random
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

import gate
import hold
import marketing_net
import pnl_editions as clock
import workflow


PATH = Path(__file__).resolve().parents[2] / ".github/workflows/daily-marketing-net.yml"
WORKFLOW = yaml.load(PATH.read_text(), Loader=yaml.BaseLoader)


def test_email_is_opt_in_on_dispatch_only():
    # In addition to the daily sends, manual email tests remain explicit.
    inputs = WORKFLOW["on"]["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"dry_run", "email_only", "recovery", "report_date", "confirmed_missing"}
    for flag in ("email_only", "recovery", "dry_run"):
        assert inputs[flag]["type"] == "boolean"
        assert inputs[flag]["default"] == "false"
    jobs = WORKFLOW["jobs"]
    assert WORKFLOW["permissions"]["actions"] == "read"
    assert jobs["arm"]["timeout-minutes"] == "350"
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
        "daily-marketing-net-${{ needs.arm.outputs.mode }}-${{ needs.arm.outputs.report_date }}"
    )
    assert int(job["timeout-minutes"]) >= 55 + 20 + 5 + 20
    steps = job["steps"]
    daily, telegram, email = [s for s in steps if "marketing_net.py" in s.get("run", "")]
    assert "--daily" in daily["run"] and "--email-only" not in daily["run"]
    assert daily["if"] == "steps.snapshot.outputs.build == 'true'"
    assert telegram["if"] == "needs.arm.outputs.mode == 'dry' && !inputs.email_only"
    assert "--email-only" not in telegram["run"] and "--dry-run" in telegram["run"]
    assert email["if"] == "github.event_name == 'workflow_dispatch' && inputs.email_only"
    assert "--email-only" in email["run"]
    assert "--to" not in PATH.read_text()
    assert "$DRY_RUN" in email["run"] and "--dry-run" in email["run"]
    for key in ("RESEND_API_KEY", "MAIL_FROM"):
        assert email["env"][key] == "${{ secrets." + key + " }}"
        assert key not in telegram.get("env", {}) and key not in daily.get("env", {})
    upload = next(s for s in steps if "upload-artifact" in s.get("uses", ""))
    pack = next(s for s in steps if "seal-pack" in s.get("run", ""))
    assert steps.index(daily) < steps.index(pack) < steps.index(upload)
    assert "outputs.build_step" in daily["name"]
    assert "outputs.upload_step" in upload["name"]
    assert upload["with"]["if-no-files-found"] == "error"
    assert upload["with"]["retention-days"] == "7"
    assert job["outputs"]["snapshot_run"] == "${{ steps.snapshot.outputs.run_id }}"
    assert "appstore-validated-v1-" in PATH.read_text()

    channel = jobs["deliver"]
    assert channel["needs"] == ["arm", "post"]
    assert channel["strategy"] == {"fail-fast": "false", "matrix": {"channel": ["email", "telegram"]}}
    assert channel["concurrency"] == {
        "group": "daily-marketing-net-${{ matrix.channel }}-${{ needs.arm.outputs.report_date }}",
        "cancel-in-progress": "false",
    }
    assert int(channel["timeout-minutes"]) >= 100
    steps = channel["steps"]
    download = next(s for s in steps if "download-artifact" in s.get("uses", ""))
    assert download["with"]["run-id"] == "${{ needs.post.outputs.snapshot_run }}"
    assert download["with"]["name"] == upload["with"]["name"]
    unpack = next(s for s in steps if "seal-unpack" in s.get("run", ""))
    assert unpack["env"]["REPO_AGE_KEY"] == "${{ secrets.REPO_AGE_KEY }}"
    check = next(s for s in steps if "--preflight" in s.get("run", ""))
    attempt = next(s for s in steps if "outputs.attempt_step" in s.get("name", ""))
    send = next(s for s in steps if "outputs.send_step" in s.get("name", ""))
    assert steps.index(download) < steps.index(unpack) < steps.index(check) < steps.index(attempt) < steps.index(send)
    for step in (download, unpack, check, attempt, send):
        assert step["if"] == "steps.pending.outputs.send == 'true'"
    assert '--send "$CHANNEL"' in send["run"]
    assert "matrix.channel == 'email' && secrets.RESEND_API_KEY" in send["env"]["RESEND_API_KEY"]
    assert jobs["done"]["needs"] == ["arm", "deliver"]
    assert jobs["done"]["steps"][1]["name"] == "Deliver marketing net for ${{ needs.arm.outputs.report_date }}"


def cron_starts(first, last):
    for offset in range((last - first).days + 1):
        for entry in WORKFLOW["on"]["schedule"]:
            cron = entry["cron"]
            minute, hours, *wildcards = cron.split()
            assert wildcards == ["*", "*", "*"]
            for hour in hours.split(","):
                yield first + timedelta(days=offset, hours=int(hour), minutes=int(minute)), cron


def scheduled(now, cron):
    return dict(EVENT="schedule", SCHEDULE=cron, GITHUB_REPOSITORY="org/repo", GITHUB_RUN_ID="50",
                GITHUB_RUN_ATTEMPT="1", RUN_CREATED_AT=now.isoformat())


@pytest.mark.parametrize("delay", [0, 488, 896, -544, "jan5", "independent", "drop-first", "drop-second"],
                         ids=["on-time", "22:08", "04:56-next", "04:56-early", "jan5-delayed",
                              "independent-drift-and-drops", "first-dropped", "second-dropped"])
def test_every_morning_across_both_moves(monkeypatch, delay):
    first = datetime(2026, 12, 18, tzinfo=timezone.utc)
    last = datetime(2027, 1, 8, tzinfo=timezone.utc)
    # Exercise the complete requested calendar independently from the rollout
    # floor. The actual production start and legacy receipts are tested below.
    monkeypatch.setattr(clock, "FIRST_LIVE", first.date())
    rng = random.Random(42)
    receipts = set()
    delivered = []
    histories = {}
    monkeypatch.setattr(clock, "history", lambda day, repo: histories.setdefault(day, clock.History()))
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
        if delay == "jan5":
            minutes = 896 if start.date() == date(2027, 1, 5) else 0
        elif delay == "independent":
            if start.hour in (7, 21) or rng.random() < 0.12:
                continue
            minutes = rng.randint(0, 896)
        elif delay in ("drop-first", "drop-second"):
            # Lose every start except one early slot, delayed to the measured extreme.
            if start.hour not in ((8, 21) if delay == "drop-first" else (7, 20)):
                continue
            minutes = 896
        else:
            minutes = delay
        now = start + timedelta(minutes=minutes)
        env = scheduled(now, cron)
        monkeypatch.setenv("NOW", now.isoformat())
        settings = clock.settings(env, gate.now_utc())
        if settings["dormant"] == "true":
            continue
        day = date.fromisoformat(settings["report_date"])
        if not first.date() <= day <= last.date():
            continue
        zone = settings["timezone"]
        clock.arm(day, now)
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
        owner = clock.snapshot(day, env, now)
        previous = histories[day]
        assert (owner["build"] == "true") == (not previous.snapshot)
        previous.snapshot = owner["run_id"]
        env["SNAPSHOT_RUN"] = previous.snapshot
        checks = {channel: clock.pending(day, channel, env, now) for channel in clock.CHANNELS}
        assert checks["email"]["send"] == checks["telegram"]["send"]
        if checks["email"]["send"] == "false":
            continue
        monkeypatch.setenv("NOW", (now + timedelta(minutes=20)).isoformat())
        monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
        hold.hold_until(day, zone, "05:58")
        assert gate.now_utc() < clock.release(day)
        hold.hold_until(day, zone, clock.RELEASE)
        marketing_net.check_deadline(day)
        delivered.append((day, gate.now_utc()))
        for channel, check in checks.items():
            receipts.add(check["send_step"])
            previous.accepted.add(channel)
        receipts.add(clock.receipt(day, ""))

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
    env.update(GITHUB_REPOSITORY="org/repo", SNAPSHOT_RUN="35")
    original = clock.History(snapshot="35", accepted={accepted})
    monkeypatch.setattr(clock, "history", lambda day, repo: original)
    assert clock.snapshot(day, env, now)["build"] == "false"
    assert clock.snapshot(day, env, now)["run_id"] == "35"
    for channel in clock.CHANNELS:
        check = clock.pending(day, channel, env, now)
        assert clock.receipt(day, channel) == f"Deliver marketing net {channel} for 2026-12-30"
        assert check["send"] == ("false" if channel == accepted else "true")
    assert clock.receipt(day, "") == "Deliver marketing net for 2026-12-30"
    with pytest.raises(workflow.SettingsError):
        clock.pending(day, accepted, dict(env, GITHUB_RUN_ATTEMPT="2"), now)
    with pytest.raises(ValueError):
        clock.settings(dict(env, INPUT_DATE="2027-01-05"), now)
    with pytest.raises(ValueError):
        clock.settings(dict(env, EMAIL_ONLY="true"), now)


def test_unverified_history_cannot_duplicate_telegram(monkeypatch):
    now = datetime(2026, 12, 21, tzinfo=timezone.utc)

    def unavailable(*args, **kwargs):
        raise gate.DedupeUnavailable()

    monkeypatch.setattr(clock, "history", unavailable)
    with pytest.raises(gate.DedupeUnavailable):
        clock.pending(now.date(), "telegram", scheduled(now, next(iter(clock.SCHEDULES))), now)


def recovery(day, now):
    return dict(EVENT="workflow_dispatch", RECOVERY="true", INPUT_DATE=str(day),
                GITHUB_REF="refs/heads/main", GITHUB_RUN_ATTEMPT="1", GITHUB_RUN_ID="99",
                RUN_CREATED_AT=now.isoformat(), GITHUB_REPOSITORY="org/repo", SNAPSHOT_RUN="42")


def test_transition_from_legacy_card_is_explicit_and_has_no_recovery_bypass():
    day = date(2026, 12, 20)
    now = datetime(2026, 12, 20, 18, tzinfo=timezone.utc)
    assert clock.history(day, "org/repo", lambda path: {"workflow_runs": []}).accepted == {"telegram"}
    env = recovery(day, now)
    with pytest.raises(workflow.SettingsError, match="legacy card"):
        clock.settings(env, now)
    with pytest.raises(workflow.SettingsError, match="legacy card"):
        clock.pending(day, "telegram", dict(env, CONFIRMED_MISSING="telegram:42"), now)
    assert clock.settings(dict(env, RECOVERY="false"), now)["mode"] == "dry"
    assert clock.settings(dict(env, RECOVERY="false", EMAIL_ONLY="true"), now)["mode"] == "test"
    first = datetime(2026, 12, 18, tzinfo=timezone.utc)
    live = []
    for start, cron in cron_starts(first, first + timedelta(days=4)):
        value = clock.settings(scheduled(start, cron), start)
        if value["dormant"] == "false":
            live.append(value["report_date"])
    assert min(live) == "2026-12-21"
    assert clock.release(clock.FIRST_LIVE).astimezone(timezone.utc).isoformat() == "2026-12-21T00:30:00+00:00"


def test_snapshot_never_rebuilt_after_upload_even_if_no_receipts(monkeypatch):
    now = datetime(2027, 1, 31, 13, 5, tzinfo=timezone.utc)
    day = now.date()
    previous = clock.History()
    monkeypatch.setattr(clock, "history", lambda day, repo: previous)
    env = scheduled(now, "11 2,5,8,20,21 * * *")
    assert clock.snapshot(day, env, now)["build"] == "true"
    later = now + timedelta(hours=7, minutes=6)
    with pytest.raises(workflow.SettingsError, match="refusing to rebuild"):
        clock.snapshot(day, recovery(day, later), later)
    previous.snapshot = "42"
    for event, at in ((env, now), (recovery(day, later), later)):
        snapshot = clock.snapshot(day, event, at)
        assert snapshot["build"] == "false"
        assert snapshot["run_id"] == "42"
    with pytest.raises(workflow.SettingsError, match="Scheduled release missed"):
        clock.snapshot(day, env, later)


def test_read_history_trusts_only_accepted_steps_and_preserves_attempt_after_runner_loss(monkeypatch):
    day = date(2027, 1, 5)
    now = datetime(2027, 1, 5, 15, tzinfo=timezone.utc)
    repo = "org/repo"
    run = dict(id=42, head_branch="main", event="schedule", head_repository={"full_name": repo})

    def fetch(path):
        if "/runs?" in path:
            return {"workflow_runs": [dict(run, id=41, head_branch="other"), run]}
        assert "/42/attempts/1/jobs" in path
        return {"jobs": [{"conclusion": "cancelled", "steps": [
            {"name": clock.snapshot_step(day), "conclusion": "success"},
            {"name": clock.attempt_step(day, "telegram"), "conclusion": "success"},
            {"name": clock.receipt(day, "telegram"), "conclusion": "cancelled"},
            {"name": clock.attempt_step(day, "email"), "conclusion": "success"},
            {"name": clock.receipt(day, "email"), "conclusion": "success"},
        ]}]}

    previous = clock.history(day, repo, fetch)
    assert previous.snapshot == "42" and previous.accepted == {"email"}
    assert previous.attempted == {"telegram": 42, "email": 42}
    monkeypatch.setattr(clock, "history", lambda day, repo: previous)
    env = recovery(day, now)
    for value in ("", "email:42", "telegram:41"):
        with pytest.raises(workflow.SettingsError, match="Reconcile telegram"):
            clock.pending(day, "telegram", dict(env, CONFIRMED_MISSING=value), now)
    env["CONFIRMED_MISSING"] = "telegram:42"
    assert clock.pending(day, "telegram", env, now)["send"] == "true"
    assert clock.pending(day, "email", env, now)["send"] == "false"
    previous.attempted["telegram"] = 95
    with pytest.raises(workflow.SettingsError, match="Reconcile telegram attempt in run 95"):
        clock.pending(day, "telegram", env, now)
    early = now - timedelta(hours=2)
    with pytest.raises(workflow.SettingsError, match="Reconcile telegram"):
        clock.pending(day, "telegram", dict(env, EVENT="schedule"), early)


def test_attempt_must_be_visible_before_network_send(monkeypatch):
    day = date(2027, 1, 5)
    env = recovery(day, datetime(2027, 1, 5, 15, tzinfo=timezone.utc))
    step = {"name": clock.attempt_step(day, "telegram"), "conclusion": "skipped"}
    monkeypatch.setattr(gate, "gh_json", lambda path: {"jobs": [{"steps": [step]}]})
    monkeypatch.setattr(clock.time, "sleep", lambda seconds: None)
    with pytest.raises(workflow.SettingsError, match="could not be verified"):
        clock.verify_attempt(day, "telegram", env)
    step["conclusion"] = "success"
    clock.verify_attempt(day, "telegram", env)
    with pytest.raises(workflow.SettingsError, match="could not be verified"):
        clock.verify_attempt(day, "email", env)

@pytest.mark.parametrize("conclusion", ["cancelled", "failure", "skipped", None])
def test_interrupted_snapshot_cannot_be_replaced(conclusion):
    day = date(2027, 1, 31)
    repo = "org/repo"

    def fetch(path):
        if "/runs?" in path:
            return {"workflow_runs": [dict(id=42, head_branch="main", event="schedule",
                                           head_repository={"full_name": repo})]}
        return {"jobs": [{"steps": [
            {"name": clock.build_step(day), "conclusion": "success"},
            {"name": clock.snapshot_step(day), "conclusion": conclusion},
        ]}]}

    with pytest.raises(gate.DedupeUnavailable):
        clock.history(day, repo, fetch)
