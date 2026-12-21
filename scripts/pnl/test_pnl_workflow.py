"""Exercise the workflow's real cron expressions, gates and local release offline."""
import random
from datetime import date, datetime, timedelta, timezone
from functools import partial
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
    assert set(inputs) == {"dry_run", "email_only", "recovery", "report_date",
                           "confirmed_missing", "test_alert"}
    for flag in ("email_only", "recovery", "dry_run", "test_alert"):
        assert inputs[flag]["type"] == "boolean"
        assert inputs[flag]["default"] == "false"
    jobs = WORKFLOW["jobs"]
    assert WORKFLOW["permissions"]["actions"] == "read"
    assert jobs["arm"]["timeout-minutes"] == jobs["elect"]["timeout-minutes"] == "5"
    assert jobs["elect"]["concurrency"] == {
        "group": "marketing-net-elect-${{ needs.arm.outputs.mode }}-${{ needs.arm.outputs.report_date }}",
        "cancel-in-progress": "false",
    }
    assert jobs["bridge"]["timeout-minutes"] == "350"
    assert jobs["bridge"]["if"] == "needs.elect.outputs.role != ''"
    assert jobs["gate"]["needs"] == ["arm", "bridge"]
    assert jobs["gate2"]["needs"] == ["arm", "gate"]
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
    assert "actions/cache" not in PATH.read_text()
    assert ".appstore-cache" not in PATH.read_text()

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
    stop = next(s for s in steps if "outputs.stopped_step" in s.get("name", ""))
    assert "steps.transport.outputs.no_transport == 'true'" in stop["if"]
    assert steps.index(send) < steps.index(stop) and send["id"] == "transport"
    assert channel["name"] == "Marketing net ${{ matrix.channel }} for ${{ needs.arm.outputs.report_date }}"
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
@pytest.mark.parametrize("begin,end,live", [
    (date(2026, 12, 18), date(2027, 1, 8), date(2026, 12, 21)),
    (date(2027, 3, 12), date(2027, 3, 16), date(2027, 3, 12)),
    (date(2027, 11, 5), date(2027, 11, 9), date(2027, 11, 5)),
], ids=["rollout", "spring-forward", "fall-back"])
def test_every_morning_across_both_moves(monkeypatch, delay, begin, end, live):
    first = datetime.combine(begin, datetime.min.time(), tzinfo=timezone.utc)
    last = datetime.combine(end, datetime.min.time(), tzinfo=timezone.utc)
    rng = random.Random(42)
    delivered, posts = [], []
    repo = "org/repo"
    jobs = {}

    def fetch(path):
        if "/runs?" in path:
            return {"workflow_runs": [
                dict(id=run, head_branch="main", event="schedule", head_repository={"full_name": repo})
                for run in jobs
            ]}
        return {"jobs": jobs[path.split("/runs/")[1].split("/")[0]]}

    def record(run, name, *markers):
        steps = [{"name": marker, "conclusion": "success"} for marker in markers]
        jobs.setdefault(run, []).append({"name": name, "steps": steps, "conclusion": "success"})

    monkeypatch.setattr(clock, "history", partial(clock.history, fetch=fetch))
    monkeypatch.setattr(clock, "_fetch_jobs", lambda path, deadline: fetch(path))
    monkeypatch.setattr(gate, "already_sent", partial(gate.already_sent, fetch=fetch, repo=repo))
    monkeypatch.setattr(marketing_net, "snapshot_sender", lambda channel, day:
                        lambda: posts.append((day, channel, gate.now_utc())))
    output = {}
    monkeypatch.setattr(gate, "emit", lambda **values: output.update(values))

    def advance(seconds):
        assert 0 <= seconds <= 340 * 60
        monkeypatch.setenv("NOW", (gate.now_utc() + timedelta(seconds=seconds)).isoformat())

    monkeypatch.setattr(gate.time, "sleep", advance)
    # Elect in actual arrival order, then allow both winners through the
    # gates before either can post. The date and channel locks serialize sends.
    arrivals, ready = [], []
    waits = {}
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
        arrivals.append((start + timedelta(minutes=minutes), cron))

    for run_id, (now, cron) in enumerate(sorted(arrivals), 1):
        env = dict(scheduled(now, cron), GITHUB_RUN_ID=str(run_id))
        monkeypatch.setenv("NOW", now.isoformat())
        settings = clock.settings(env, gate.now_utc())
        if settings["dormant"] == "true":
            continue
        day = date.fromisoformat(settings["report_date"])
        if not first.date() <= day <= last.date():
            continue
        zone = settings["timezone"]
        assert day >= live
        choice = clock.elect(day, env, now)
        role = choice["role"]
        if not role:
            continue
        assert role not in clock.history(day, repo).slots
        record(str(run_id), "elect", choice["marker"])
        clock._verify_marker(env, choice["marker"], now + timedelta(seconds=60))
        if role == "primary":
            clock.arm(day, now)
        else:
            assert role == "standby" and "primary" in clock.history(day, repo).slots
        for phase in ("1", "2"):
            output.clear()
            gate.main(["--phase", phase, "--event", "schedule", "--workflow", clock.WORKFLOW,
                       "--tz", zone, "--target", "05:05", "--sent-step", settings["sent_step"],
                       "--report-date", str(day)])
            if output["proceed"] != "true":
                break
            assert output["report_date"] == day
        else:
            waited = gate.now_utc() - now
            assert waited <= timedelta(hours=17 if role == "primary" else 5)
            waits[day] = waits.get(day, timedelta()) + waited
            ready.append((gate.now_utc(), day, zone, env))

    for now, day, zone, env in sorted(ready, key=lambda item: item[0]):
        owner = clock.snapshot(day, env, now)
        previous = clock.history(day, repo)
        assert (owner["build"] == "true") == (not previous.snapshot)
        run = env["GITHUB_RUN_ID"]
        if owner["build"] == "true":
            record(run, "post", owner["build_step"], owner["upload_step"])
        env["SNAPSHOT_RUN"] = owner["run_id"]
        checks = {channel: clock.pending(day, channel, env, now) for channel in clock.CHANNELS}
        assert checks["email"]["send"] == checks["telegram"]["send"]
        if checks["email"]["send"] == "false":
            continue
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
        for channel, check in checks.items():
            monkeypatch.setenv("NOW", (now + timedelta(minutes=20)).isoformat())
            marketing_net.release_snapshot(channel, day, preflight=True)
            assert gate.now_utc() < clock.release(day)
            job = f"Marketing net {channel} for {day}"
            record(run, job, check["attempt_step"])
            marketing_net.release_snapshot(channel, day)
            jobs[run][-1]["steps"].append({"name": check["send_step"], "conclusion": "success"})
            waits[day] += gate.now_utc() - now - timedelta(minutes=20)
        delivered.append((day, gate.now_utc()))
        record(run, "done", clock.receipt(day, ""))
        assert clock.history(day, repo).accepted == {"email", "telegram"}

    assert posts == [(day, channel, actual) for day, actual in delivered for channel in clock.CHANNELS]
    assert len(delivered) == (end - live).days + 1
    assert max(waits.values()) <= timedelta(hours=23, minutes=50)
    print("peak runner wait", max(waits.values()))
    for index, (day, actual) in enumerate(delivered):
        assert day == live + timedelta(days=index)
        ist = date(2026, 12, 20) <= day <= date(2027, 1, 4)
        pt_hour = 13 if date(2027, 3, 14) <= day < date(2027, 11, 7) else 14
        assert actual == datetime(day.year, day.month, day.day, 0 if ist else pt_hour,
                                  30 if ist else 0, tzinfo=timezone.utc)
    if begin == date(2026, 12, 18):
        assert len(delivered) == 19
        assert clock.history(begin, repo).accepted == set()
        assert clock.history(begin + timedelta(days=1), repo).accepted == set()
        assert clock.history(clock.START, repo).accepted == {"telegram"}
        assert dict(delivered)[date(2027, 1, 4)].isoformat() == "2027-01-04T00:30:00+00:00"
        assert dict(delivered)[date(2027, 1, 5)].isoformat() == "2027-01-05T14:00:00+00:00"
    if delay == 0:
        assert all(clock.history(day, repo).slots == {"primary", "standby"} for day, _ in delivered)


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


def test_transition_from_legacy_card_intentionally_skips_dec20_email_and_starts_dec21():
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
    # At 18:00 UTC on the 20th only the 19:23 IST-window cron remains.
    remaining = [start for start, cron in cron_starts(first, first + timedelta(days=2))
                 if start > now and clock.settings(scheduled(start, cron), start).get("report_date") == "2026-12-21"]
    assert remaining == [datetime(2026, 12, 20, 19, 23, tzinfo=timezone.utc)]


@pytest.mark.parametrize("stage, outcome", [
    ("run", "failure"), ("run", "cancelled"),
    ("bridge", "failure"), ("gate", "cancelled"), ("gate2", "timed_out"),
])
def test_failed_reservation_frees_primary_for_next_early_start(monkeypatch, stage, outcome):
    day = date(2027, 1, 5)
    cron = "11 2,5,8,20,21 * * *"
    now = datetime(2027, 1, 4, 21, 11, tzinfo=timezone.utc)
    env = scheduled(now, cron)
    assert clock.settings(env, now)["report_date"] == str(day)
    run = dict(id=42, head_branch="main", event="schedule", head_repository={"full_name": "org/repo"})
    jobs = [{"name": "elect", "conclusion": "success", "steps": [
        {"name": clock.coverage_step(day, "primary"), "conclusion": "success"}]}]

    def fetch(path):
        if "/runs?" in path:
            return {"workflow_runs": [run]}
        assert "/42/attempts/1/jobs" in path
        return {"jobs": jobs}

    monkeypatch.setattr(clock, "history", partial(clock.history, fetch=fetch))
    assert clock.elect(day, env, now)["role"] == ""
    if stage == "run":
        run["conclusion"] = outcome
    else:
        # The runs endpoint may still show the workflow in progress.
        jobs.append({"name": stage, "conclusion": outcome})
    assert clock.elect(day, env, now)["role"] == "primary"


def test_snapshot_never_rebuilt_after_upload_even_if_no_receipts(monkeypatch):
    now = datetime(2027, 1, 31, 13, 5, tzinfo=timezone.utc)
    day = now.date()
    previous = clock.History()
    monkeypatch.setattr(clock, "history", lambda day, repo: previous)
    env = scheduled(now, "11 2,5,8,20,21 * * *")
    assert clock.snapshot(day, env, now)["build"] == "true"
    later = now + timedelta(hours=7, minutes=6)
    missed = clock.snapshot(day, recovery(day, later), later)
    assert missed["build"] == "true"
    assert missed["run_id"] == "99"
    default_date = dict(recovery(day, later), INPUT_DATE="")
    assert clock.settings(default_date, later)["report_date"] == str(day)
    assert clock.snapshot(day, default_date, later) == missed
    with pytest.raises(workflow.SettingsError, match="recovery=true"):
        clock.snapshot(day, dict(default_date, RECOVERY="false"), later)
    with pytest.raises(workflow.SettingsError, match="Scheduled release missed"):
        clock.snapshot(day, env, later)
    previous.snapshot = "42"
    for event, at in ((env, now), (recovery(day, later), later)):
        snapshot = clock.snapshot(day, event, at)
        assert snapshot["build"] == "false"
        assert snapshot["run_id"] == "42"
    with pytest.raises(workflow.SettingsError, match="Scheduled release missed"):
        clock.snapshot(day, env, later)


@pytest.mark.parametrize("channel", clock.CHANNELS)
def test_failed_run_still_blocks_recovery_build_after_channel_activity(monkeypatch, channel):
    now = datetime(2027, 1, 5, 15, tzinfo=timezone.utc)
    day = now.date()
    repo = "org/repo"
    steps = []

    def fetch(path):
        if "/runs?" in path:
            return {"workflow_runs": [dict(id=42, head_branch="main", event="schedule",
                                           head_repository={"full_name": repo}, conclusion="failure")]}
        return {"jobs": [{"conclusion": "failure", "steps": steps}]}

    monkeypatch.setattr(clock, "history", partial(clock.history, fetch=fetch))
    env = recovery(day, now)
    assert clock.snapshot(day, env, now)["build"] == "true"
    for marker in (clock.attempt_step(day, channel), clock.receipt(day, channel)):
        steps[:] = [{"name": marker, "conclusion": "success"}]
        with pytest.raises(workflow.SettingsError, match="refusing to rebuild"):
            clock.snapshot(day, env, now)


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
    monkeypatch.setattr(clock, "_fetch_jobs", lambda path, deadline: {"jobs": [{"steps": [step]}]})
    monkeypatch.setattr(clock.time, "sleep", lambda seconds: None)
    with pytest.raises(workflow.SettingsError, match="could not be verified"):
        clock.verify_attempt(day, "telegram", env)
    step["conclusion"] = "success"
    clock.verify_attempt(day, "telegram", env)
    with pytest.raises(workflow.SettingsError, match="could not be verified"):
        clock.verify_attempt(day, "email", env)


@pytest.mark.parametrize("conclusion", ["cancelled", "failure", "skipped", None])
def test_interrupted_snapshot_cannot_be_replaced(conclusion):
    # Missing job completion and no verifiable artifacts list. A replacement
    # remains forbidden until we can prove the upload is over and absent.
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


# Keep the real scanner when passing each successive history to snapshot/pending.
def scanned(day, jobs, artifacts=(), scan=clock.history):
    repo = "org/repo"

    def fetch(path):
        if "/runs?" in path:
            return {"workflow_runs": [dict(id=42, head_branch="main", event="schedule",
                                           head_repository={"full_name": repo})]}
        if "/42/artifacts?" in path:
            return {"artifacts": list(artifacts)}
        assert "/42/attempts/1/jobs" in path
        return {"jobs": jobs}

    return scan(day, repo, fetch)


@pytest.mark.parametrize("outcome", ["cancelled", "failure", "skipped", None])
def test_completed_interrupted_upload_requires_verified_absence_and_no_attempt(monkeypatch, outcome):
    now = datetime(2027, 1, 31, 13, 5, tzinfo=timezone.utc)
    day = now.date()
    steps = [{"name": clock.build_step(day), "conclusion": "success"}]
    if outcome:
        steps.append({"name": clock.snapshot_step(day), "conclusion": outcome})
    jobs = [{"status": "completed", "conclusion": "failure", "steps": steps}]
    history = scanned(day, jobs)
    monkeypatch.setattr(clock, "history", lambda *_: history)
    scheduled_env = scheduled(now, "11 2,5,8,20,21 * * *")
    later = now + timedelta(hours=2)
    for env, at in ((scheduled_env, now), (recovery(day, later), later)):
        assert clock.snapshot(day, env, at)["build"] == "true"
        assert clock.snapshot(day, env, at)["run_id"] == env["GITHUB_RUN_ID"]
    artifact = dict(name="marketing-net-message", size_in_bytes=512, expired=False)
    history = scanned(day, jobs, [artifact])
    assert clock.snapshot(day, scheduled_env, now)["build"] == "false"
    assert clock.snapshot(day, scheduled_env, now)["run_id"] == "42"
    jobs.append({"steps": [{"name": clock.attempt_step(day, "telegram"), "conclusion": "success"}]})
    history = scanned(day, jobs)
    for env, at in ((scheduled_env, now), (recovery(day, later), later)):
        with pytest.raises(workflow.SettingsError, match="refusing to rebuild"):
            clock.snapshot(day, env, at)


@pytest.mark.parametrize("job_name", ["Marketing net telegram for 2027-01-05", "deliver (telegram)"])
@pytest.mark.parametrize("details", [{}, {"steps": []}, {"steps": [{"name": "Checkout", "conclusion": "success"}]}])
def test_missing_completed_channel_details_require_explicit_reconciliation(monkeypatch, job_name, details):
    now = datetime(2027, 1, 5, 15, tzinfo=timezone.utc)
    day = now.date()
    history = scanned(day, [
        {"steps": [{"name": clock.snapshot_step(day), "conclusion": "success"}]},
        {"name": job_name, "status": "completed", "conclusion": "success", **details},
    ])
    monkeypatch.setattr(clock, "history", lambda *_: history)
    env = recovery(day, now)
    assert clock.pending(day, "email", env, now)["send"] == "true"
    with pytest.raises(workflow.SettingsError, match="Reconcile telegram attempt in run 42"):
        clock.pending(day, "telegram", env, now)
    env["CONFIRMED_MISSING"] = "telegram:42"
    assert clock.pending(day, "telegram", env, now)["send"] == "true"


def test_attempt_visibility_can_lag_until_just_before_release(monkeypatch):
    now = datetime(2027, 1, 5, 13, 58, tzinfo=timezone.utc)
    day = now.date()
    env = scheduled(now, "11 2,5,8,20,21 * * *")
    monkeypatch.setenv("NOW", now.isoformat())

    def advance(seconds):
        monkeypatch.setenv("NOW", (gate.now_utc() + timedelta(seconds=seconds)).isoformat())

    def fetch(path, deadline):
        assert deadline == clock.release(day) - timedelta(seconds=2)
        if gate.now_utc() < now + timedelta(seconds=116):
            return {"jobs": []}
        step = {"name": clock.attempt_step(day, "telegram"), "conclusion": "success"}
        return {"jobs": [{"steps": [step]}]}

    monkeypatch.setattr(clock, "_fetch_jobs", fetch)
    monkeypatch.setattr(clock.time, "sleep", advance)
    clock.verify_attempt(day, "telegram", env)
    assert gate.now_utc() == now + timedelta(seconds=116)
    with pytest.raises(workflow.SettingsError, match="could not be verified"):
        clock.verify_attempt(day, "email", env)
    assert gate.now_utc() == now + timedelta(seconds=118)


def test_only_pretransport_failures_allow_retry(monkeypatch):
    now = datetime(2027, 1, 5, 15, tzinfo=timezone.utc)
    day = now.date()
    channel = "telegram"
    env = recovery(day, now)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("RECOVERY", "true")
    calls = []
    outputs = {}

    def send():
        calls.append("POST")
        raise TimeoutError()

    def unverified(*_):
        raise workflow.SettingsError("No marker")

    monkeypatch.setattr(gate, "emit", lambda **values: outputs.update(values))
    monkeypatch.setattr(marketing_net, "snapshot_sender", lambda *_: send)
    monkeypatch.setattr(clock, "verify_attempt", unverified)
    with pytest.raises(workflow.SettingsError, match="No marker"):
        marketing_net.release_snapshot(channel, day)
    assert outputs == {"no_transport": "true"} and calls == []
    steps = [
        {"name": clock.attempt_step(day, channel), "conclusion": "success"},
        {"name": clock.receipt(day, channel), "conclusion": "failure"},
        {"name": clock.stopped_step(day, channel), "conclusion": "success"},
    ]
    jobs = [{"steps": [{"name": clock.snapshot_step(day), "conclusion": "success"}]},
            {"name": f"Marketing net telegram for {day}", "conclusion": "failure", "steps": steps}]
    previous = scanned(day, jobs)
    monkeypatch.setattr(clock, "history", lambda *_: previous)
    assert clock.pending(day, channel, env, now)["send"] == "true"
    outputs.clear()
    monkeypatch.setattr(clock, "verify_attempt", lambda *_: None)
    with pytest.raises(TimeoutError):
        marketing_net.release_snapshot(channel, day)
    assert outputs == {} and calls == ["POST"]
    steps[-1]["conclusion"] = "skipped"
    previous = scanned(day, jobs)
    with pytest.raises(workflow.SettingsError, match="Reconcile telegram"):
        clock.pending(day, channel, env, now)


# --- Failure alerting -------------------------------------------------------
# An email that simply never arrives is the hardest failure to notice, and
# every other daily report in this repo already alerts on Telegram.


def test_a_failure_anywhere_reaches_the_notify_job():
    notify = WORKFLOW["jobs"]["notify"]
    assert set(notify["needs"]) == set(WORKFLOW["jobs"]) - {"notify"}
    assert "always()" in notify["if"] and "failure()" in notify["if"]


def test_the_alert_needs_no_package_install():
    """A dependency install must not be able to stop a run reporting itself."""
    steps = WORKFLOW["jobs"]["notify"]["steps"]
    assert not any("pip install" in str(step.get("run", "")) for step in steps)


def test_the_alert_test_fails_before_anything_in_its_own_job_can_send():
    assert "test_alert" in WORKFLOW["on"]["workflow_dispatch"]["inputs"]
    post = WORKFLOW["jobs"]["post"]["steps"]
    fail_at = next(i for i, s in enumerate(post) if "alert test" in s.get("name", ""))
    assert "inputs.test_alert" in post[fail_at]["if"]
    # Within `post`, the email test is the one step that can reach a provider.
    sending = [i for i, s in enumerate(post)
               if "--email-only" in str(s.get("run", "")) or "--send" in str(s.get("run", ""))]
    assert sending, "no sending step found in post; this test would be vacuous"
    assert all(fail_at < i for i in sending)
    # And the real sends live downstream, which cannot start unless post passed.
    assert "post" in WORKFLOW["jobs"]["deliver"]["needs"]


def _alert(env, post=None):
    sent = []

    def record(url, payload):
        sent.append((url, payload))
        return 200

    code = clock.alert(env, post=post or record)
    return code, sent


def test_the_alert_names_the_day_the_stage_and_the_run():
    code, sent = _alert({"TOKEN": "t", "CHAT": "c", "REPORT_DATE": "2026-12-21",
                         "FAILED_STAGE": "post failure", "RUN_URL": "http://run/1"})
    assert code == 0
    url, payload = sent[0]
    assert "bott" in url and payload["chat_id"] == "c"
    for part in ("2026-12-21", "post failure", "http://run/1"):
        assert part in payload["text"]


def test_the_alert_never_claims_a_delivery_was_missed():
    """Five starts are armed each morning and several are MEANT to exit."""
    _, sent = _alert({"TOKEN": "t", "CHAT": "c", "REPORT_DATE": "2026-12-21"})
    text = sent[0][1]["text"]
    assert "not confirmed either way" in text
    assert "failed to deliver" not in text


def test_an_alert_test_is_labelled_as_one():
    _, sent = _alert({"TOKEN": "t", "CHAT": "c", "TEST_ALERT": "true"})
    assert "ALERT TEST" in sent[0][1]["text"]


def test_a_preview_run_is_not_announced_as_a_production_failure():
    _, sent = _alert({"TOKEN": "t", "CHAT": "c", "MODE": "preview"})
    assert "preview run" in sent[0][1]["text"]


def test_the_alert_still_speaks_when_no_date_was_resolved():
    """A run can die before a report date exists; that still needs an alert."""
    code, sent = _alert({"TOKEN": "t", "CHAT": "c"})
    assert code == 0 and "unresolved date" in sent[0][1]["text"]


def test_a_blank_credential_fails_the_job_rather_than_passing_quietly():
    """GitHub supplies an empty string for a secret that does not exist."""
    assert _alert({"TOKEN": "", "CHAT": "c"})[0] == 1
    assert _alert({"TOKEN": "t", "CHAT": "  "})[0] == 1
    assert _alert({})[0] == 1


def test_a_refused_send_fails_the_job():
    assert clock.alert({"TOKEN": "t", "CHAT": "c"}, post=lambda url, payload: 403) == 1


def test_a_transport_error_fails_the_job():
    def boom(url, payload):
        raise OSError("network")

    assert clock.alert({"TOKEN": "t", "CHAT": "c"}, post=boom) == 1


def test_the_cli_propagates_the_alert_exit_code(monkeypatch):
    """alert() returning 1 must become a failing process, not a silent pass."""
    import subprocess, sys as _sys
    script = Path(__file__).resolve().parents[1] / "common/pnl_editions.py"
    done = subprocess.run([_sys.executable, str(script), "notify"],
                          capture_output=True, text=True,
                          env={"PATH": "/usr/bin:/bin", "TOKEN": "", "CHAT": ""})
    assert done.returncode == 1
