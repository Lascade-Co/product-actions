"""Workflow lint for the delivery guarantees that execute on GitHub runners."""
import contextlib
from datetime import timedelta
import io
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import yaml

import audience
import workflow as digest_workflow


ROOT = Path(__file__).resolve().parents[2]
DAY = timedelta(days=1)
TA_WORKFLOW = "daily-ta-web-revenue.yml"


def workflow(name):
    return yaml.load((ROOT / ".github/workflows" / name).read_text(), Loader=yaml.BaseLoader)


class WorkflowContractTests(unittest.TestCase):
    def setUp(self):
        self.reusable = workflow("_digest.yml")
        self.email = self.reusable["jobs"]["email"]

    def test_lock_covers_build_hold_dedupe_and_final_send_across_events(self):
        group = self.email["concurrency"]["group"]
        self.assertEqual(group, "digest-${{ inputs.workflow }}-${{ matrix.digest }}-${{ inputs.edition }}")
        self.assertEqual(self.email["concurrency"]["cancel-in-progress"], "false")
        self.assertGreaterEqual(int(self.email["timeout-minutes"]), 75)
        steps = self.email["steps"]
        build = next(i for i, step in enumerate(steps) if step.get("name") == "Build email")
        hold = next(i for i, step in enumerate(steps) if "hold.py" in step.get("run", ""))
        dedupe = next(i for i, step in enumerate(steps) if step.get("id") == "dedupe")
        self.assertLess(build, hold)
        self.assertEqual(hold + 1, dedupe)
        self.assertEqual(steps[hold]["if"], "${{ github.event_name == 'schedule' }}")
        self.assertEqual(steps[-1]["uses"], "Lascade-Co/actions/actions/seal-upload@seal-v1")
        send = steps[-2]
        self.assertIn("delivery.py", send["run"])
        send_env = send["env"]
        self.assertIn("RESEND_API_KEY", send_env)
        self.assertIn("MAIL_FROM", send_env)
        self.assertNotIn("GMAIL_USER", send_env)
        self.assertNotIn("GMAIL_APP_PASSWORD", send_env)
        self.assertEqual(send["name"], "${{ steps.settings.outputs.send_step }}")
        self.assertEqual(send["if"], "${{ !inputs.dry_run }}")

    def test_partial_matrix_dry_and_test_cannot_emit_aggregate_delivery_marker(self):
        done = self.reusable["jobs"]["done"]
        self.assertEqual(done["needs"], "email")
        self.assertEqual(done["if"], "${{ !inputs.dry_run && !inputs.ta_test && inputs.to == '' && needs.email.result == 'success' }}")
        self.assertEqual(self.email["strategy"]["fail-fast"], "false")
        self.assertNotIn("continue-on-error", self.email)
        for step in self.email["steps"]:
            self.assertNotIn("continue-on-error", step)

    def test_aggregate_delivery_marker_uses_the_callers_frozen_report_day(self):
        done = self.reusable["jobs"]["done"]
        self.assertEqual(done["steps"][1]["name"],
                         "Delivered ${{ inputs.edition == 'pt' && 'PT' || 'IST' }} for ${{ inputs.report_date }}")
        self.assertNotIn("report_date", self.email.get("outputs", {}))
        self.assertEqual(self.reusable["env"]["REPORT_DATE"], "${{ inputs.report_date }}")

    def assert_triggers(self, filename, triggers):
        self.assertIn("workflow_dispatch", triggers)
        if filename == TA_WORKFLOW and set(triggers) == {"workflow_dispatch"}:
            return  # Inbox verification precedes activating both schedules.
        pt, ist, _ = digest_workflow.WORKFLOWS[filename]
        self.assertEqual([s["cron"] for s in triggers.get("schedule", [])],
                         [f"{pt} 3,6,9 * * *", f"{ist} 13,16,19 * * *"])

    def test_travel_animator_can_roll_out_dispatch_only_then_both_schedules(self):
        manual = {"workflow_dispatch": workflow(TA_WORKFLOW)["on"]["workflow_dispatch"]}
        schedules = [{"cron": "45 3,6,9 * * *"}, {"cron": "11 13,16,19 * * *"}]
        self.assert_triggers(TA_WORKFLOW, manual)
        self.assert_triggers(TA_WORKFLOW, {**manual, "schedule": schedules})
        with self.assertRaises(AssertionError):
            self.assert_triggers(TA_WORKFLOW, {**manual, "schedule": schedules[:1]})
        with self.assertRaises(AssertionError):
            self.assert_triggers("daily-revenue.yml", manual)

    def test_travel_animator_uses_dedicated_key_and_fixed_recipient_test_mode(self):
        caller = workflow(TA_WORKFLOW)
        inputs = caller["on"]["workflow_dispatch"]["inputs"]
        self.assertNotIn("to", inputs)
        self.assertEqual(inputs["test"]["type"], "boolean")
        self.assertEqual(inputs["test"]["default"], "false")
        self.assertEqual(caller["env"]["TEST_MODE"], "${{ inputs.test || false }}")
        for gate in ("gate", "gate2"):
            step = next(s for s in caller["jobs"][gate]["steps"] if s.get("id") == "timing")
            self.assertIn('if [ "$EVENT" = workflow_dispatch ]; then', step["run"])
        passed = caller["jobs"]["email"]["with"]
        self.assertNotIn("to", passed)
        self.assertEqual(passed["ta_test"], caller["env"]["TEST_MODE"])
        self.assertEqual(self.reusable["on"]["workflow_call"]["inputs"]["ta_test"],
                         {"type": "boolean", "default": "false"})
        self.assertEqual(self.reusable["env"]["TEST_MODE"], "${{ inputs.ta_test || inputs.to != '' }}")
        build = next(s for s in self.email["steps"] if s.get("name") == "Build email")
        self.assertEqual(build["env"]["STRIPE_API_KEY_TRAVELANIMATOR"],
                         "${{ matrix.digest == 'ta_web_revenue' && secrets.STRIPE_API_KEY_TRAVELANIMATOR || '' }}")
        self.assertEqual(build["env"]["STRIPE_API_KEY"],
                         "${{ matrix.digest != 'ta_web_revenue' && secrets.STRIPE_API_KEY || '' }}")
        send = self.email["steps"][-2]["run"]
        self.assertIn('if [ "$DIGEST" = ta_web_revenue ] && [ "$TEST_MODE" = true ]; then', send)
        self.assertIn("FLAGS+=(--ta-test)", send)

    def test_callers_dispatch_same_branch_and_manual_both_fans_out(self):
        for filename, (_, _, digests) in digest_workflow.WORKFLOWS.items():
            with self.subTest(filename=filename):
                caller = workflow(filename)
                self.assert_triggers(filename, caller["on"])
                job = caller["jobs"]["email"]
                self.assertEqual(json.loads(job["with"]["digests"]), list(digests))
                self.assertEqual(job["uses"], "./.github/workflows/_digest.yml")
                self.assertEqual(job["strategy"]["matrix"],
                                 {"include": "${{ fromJSON(needs.gate2.outputs.editions) }}"})
                self.assertEqual(job["with"]["edition"], "${{ matrix.edition }}")
                self.assertEqual(job["with"]["report_date"], "${{ matrix.report_date }}")
                self.assertEqual(caller["jobs"]["gate"]["outputs"]["editions"],
                                 "${{ steps.settings.outputs.editions }}")
                self.assertEqual(caller["jobs"]["gate2"]["outputs"]["editions"],
                                 "${{ needs.gate.outputs.editions }}")
                self.assertEqual(job["secrets"], "inherit")
                self.assertEqual(set(caller["jobs"]), {"gate", "gate2", "email"})
        checkout = next(s for s in self.email["steps"] if s.get("uses", "").startswith("actions/checkout@v7"))
        self.assertEqual(checkout["with"]["ref"], "${{ github.sha }}")

    def test_settings_can_query_the_current_runs_creation_time(self):
        self.assertEqual(self.reusable["env"].get("GH_TOKEN"), "${{ github.token }}")
        for filename in digest_workflow.WORKFLOWS:
            with self.subTest(filename=filename):
                caller = workflow(filename)
                settings = next(step for step in caller["jobs"]["gate"]["steps"]
                                if step.get("id") == "settings")
                self.assertEqual(settings.get("env", {}).get("GH_TOKEN"), "${{ github.token }}")

    def test_timing_gates_use_the_report_day_frozen_before_sleep(self):
        for filename in digest_workflow.WORKFLOWS:
            with self.subTest(filename=filename):
                jobs = workflow(filename)["jobs"]
                self.assertEqual(jobs["gate"]["outputs"]["report_date"],
                                 "${{ steps.settings.outputs.report_date }}")
                first = next(step for step in jobs["gate"]["steps"] if step.get("id") == "timing")
                self.assertEqual(first["if"], "steps.settings.outputs.dormant != 'true'")
                self.assertEqual(jobs["gate"]["outputs"]["proceed"],
                                 "${{ steps.settings.outputs.dormant == 'true' && 'false' || steps.timing.outputs.proceed }}")
                self.assertEqual(jobs["gate2"]["if"], "needs.gate.outputs.proceed == 'true'")
                self.assertEqual(jobs["gate2"]["outputs"]["proceed"], "${{ steps.timing.outputs.proceed }}")
                self.assertEqual(jobs["email"]["if"], "needs.gate2.outputs.proceed == 'true'")
                self.assertEqual(first["env"].get("REPORT_DATE"), "${{ steps.settings.outputs.report_date }}")
                self.assertIn('--report-date "$REPORT_DATE"', first["run"])
                second = next(step for step in jobs["gate2"]["steps"] if step.get("id") == "timing")
                self.assertEqual(second["env"]["REPORT_DATE"], "${{ needs.gate.outputs.report_date }}")
                self.assertIn('--report-date "$REPORT_DATE"', second["run"])

    def test_digest_preview_is_sealed_pack(self):
        text = (ROOT / ".github/workflows/_digest.yml").read_text()
        self.assertNotIn("openssl", text)
        self.assertNotIn("PREVIEW_KEY", text)
        steps = self.email["steps"]
        uploads = [i for i, s in enumerate(steps) if s.get("uses", "").startswith("actions/upload-artifact@")
                   and "seal/out" not in s["with"]["path"]]
        self.assertEqual(len(uploads), 1)
        upload = steps[uploads[0]]
        self.assertEqual(upload["if"], "${{ inputs.dry_run }}")
        self.assertEqual(upload["with"]["path"],
                         "${{ runner.temp }}/seal/art/preview-${{ matrix.digest }}-${{ inputs.edition }}/")
        self.assertEqual(upload["with"]["name"], "preview-${{ matrix.digest }}-${{ inputs.edition }}")
        self.assertLessEqual(int(upload["with"]["retention-days"]), 7)
        pack = steps[uploads[0] - 1]
        self.assertEqual(pack["if"], "${{ inputs.dry_run }}")
        self.assertIn("seal-pack preview-${{ matrix.digest }}-${{ inputs.edition }} out", pack["run"])

    def test_every_job_is_sealed_first_and_last_with_the_sealed_shell(self):
        names = ["_digest.yml", "daily-incomplete-checkout.yml", "live-translation-check.yml",
                 "ta-digest-trigger.yml", *digest_workflow.WORKFLOWS]
        for name in names:
            document = workflow(name)
            self.assertEqual(document["defaults"]["run"]["shell"], "seal-bash-e {0}")
            for job_id, job in document["jobs"].items():
                if "steps" not in job:
                    continue
                with self.subTest(workflow=name, job=job_id):
                    self.assertEqual(job["steps"][0]["uses"], "Lascade-Co/actions/actions/seal@seal-v1")
                    self.assertEqual(job["steps"][-1]["uses"], "Lascade-Co/actions/actions/seal-upload@seal-v1")
                    self.assertEqual(job["steps"][-1]["if"], "always()")

    def test_digest_job_has_production_environment(self):
        self.assertEqual(self.email["environment"], "production")
        for name in digest_workflow.WORKFLOWS:
            with self.subTest(name=name):
                self.assertNotIn("environment", workflow(name)["jobs"]["email"])
                self.assertEqual(workflow(name)["jobs"]["email"]["secrets"], "inherit")

    def test_recipient_input_is_not_exposed_in_actions_environment_headers(self):
        for name in ["_digest.yml", *digest_workflow.WORKFLOWS]:
            document = workflow(name)
            envs = [document.get("env", {})]
            for job in document["jobs"].values():
                envs.append(job.get("env", {}))
                envs.extend(step.get("env", {}) for step in job.get("steps", []))
            for env in envs:
                self.assertNotIn("${{ inputs.to }}", env.values())


class AudienceGateTests(unittest.TestCase):
    def settings(self, now, **overrides):
        env = {"NOW": now, "RUN_CREATED_AT": now, "GITHUB_RUN_ATTEMPT": "1",
               "GITHUB_REF": "refs/heads/main", "WORKFLOW": "daily-revenue.yml",
               "EVENT": "workflow_dispatch", "INPUT_EDITION": "both", "RECOVERY": "true",
               **overrides}
        output = io.StringIO()
        with patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(output):
            self.assertEqual(digest_workflow.main(["settings"]), 0)
        return dict(line.split("=", 1) for line in output.getvalue().splitlines())

    def test_recovery_filters_dormant_pt_before_checking_future_dates(self):
        # At 05:30 IST the Pacific edition is still on the previous day.
        start = audience.START.isoformat()
        now = f"{start}T00:00:00Z"
        both = self.settings(now, INPUT_DATE=start)
        self.assertEqual(both["dormant"], "false")
        self.assertEqual(both["report_date"], start)
        self.assertEqual(json.loads(both["editions"]), [{"edition": "ist", "report_date": start}])
        pt = self.settings(now, INPUT_EDITION="pt", INPUT_DATE=start)
        self.assertEqual(pt["dormant"], "true")
        self.assertEqual(json.loads(pt["editions"]), [])
        # Without a supplied date the previous PT report is still live.
        self.assertEqual(json.loads(self.settings(now)["editions"]), [
            {"edition": "pt", "report_date": (audience.START - DAY).isoformat()},
            {"edition": "ist", "report_date": start},
        ])
        tomorrow = (audience.START + DAY).isoformat()
        next_day = self.settings(f"{tomorrow}T00:00:00Z")
        self.assertEqual(next_day["report_date"], tomorrow)
        self.assertEqual(json.loads(next_day["editions"]), [{"edition": "ist", "report_date": tomorrow}])

    def test_travel_animator_production_matrix_drops_empty_editions_before_gates(self):
        for day, editions in [("2027-01-03", ["ist"]), ("2027-01-04", ["pt", "ist"]),
                              ("2027-01-05", ["pt"])]:
            with self.subTest(day=day):
                recovery = self.settings(f"{day}T14:00:00Z", WORKFLOW=TA_WORKFLOW, INPUT_DATE=day)
                self.assertEqual(json.loads(recovery["editions"]),
                                 [{"edition": e, "report_date": day} for e in editions])
        # 4 Jan at 18:41 IST plans the 5 Jan IST edition. The actual default list is empty.
        with patch.object(digest_workflow, "guard_real_run", side_effect=AssertionError("delivery guard")):
            dormant = self.settings("2027-01-04T13:11:00Z", WORKFLOW=TA_WORKFLOW,
                                    EVENT="schedule", SCHEDULE="11 13,16,19 * * *")
        self.assertEqual(dormant["dormant"], "true")
        self.assertEqual(json.loads(dormant["editions"]), [])
        self.assertEqual(dormant["sent_step"], "")
        self.assertEqual(dormant["send_step"], "")

    def test_dry_runs_and_explicit_tests_keep_both_editions(self):
        start = audience.START.isoformat()
        for mode in ({"DRY_RUN": "true"}, {"TEST_MODE": "true"}, {"TEST_TO": "test@example.com"}):
            with self.subTest(mode=mode):
                result = self.settings(f"{audience.START + DAY}T00:00:00Z", INPUT_DATE=start,
                                       RECOVERY="false", **mode)
                self.assertEqual(result["dormant"], "false")
                self.assertEqual(json.loads(result["editions"]), [
                    {"edition": "pt", "report_date": start},
                    {"edition": "ist", "report_date": start},
                ])

    def test_every_callers_digests_move_with_cherian(self):
        for filename in digest_workflow.WORKFLOWS:
            digests = json.loads(workflow(filename)["jobs"]["email"]["with"]["digests"])
            self.assertLessEqual(set(digests), audience.REPORTS, filename)


if __name__ == "__main__":
    unittest.main()
