"""The step names the gate and dedupe match on, and the settings guards."""
import datetime as dt
import json
from pathlib import Path
import tempfile
import unittest

import workflow
import wt_workflow as W

DATE = dt.date(2026, 12, 14)


class StepNames(unittest.TestCase):
    def test_the_gate_marker_is_not_any_site_marker(self):
        # They are matched by exact equality, but a site marker that happened to
        # equal the pair's would let one site's send satisfy the whole day.
        pair = W.SENT_STEP + str(DATE)
        for site in W.SITES:
            self.assertNotEqual(pair, W.site_sent_step(site) + str(DATE))

    def test_each_site_has_its_own_marker(self):
        self.assertNotEqual(W.site_sent_step("marine"), W.site_sent_step("travel"))

    def test_a_test_send_can_never_satisfy_the_gate(self):
        # The gate matches the real prefix; a test run must not look delivered.
        test = workflow.step_name(W.LABEL, "", DATE, "test")
        self.assertNotEqual(test, W.SENT_STEP + str(DATE))
        self.assertFalse(test.startswith(W.SENT_STEP))

    def test_an_unknown_site_has_no_marker(self):
        for bad in ("marine2", "", "MARINE", "../marine"):
            with self.assertRaises(ValueError):
                W.site_sent_step(bad)


class Settings(unittest.TestCase):
    def setUp(self):
        self.env = {"EVENT": "workflow_dispatch", "RECOVERY": "false"}

    def run_settings(self, **extra):
        import os
        old = dict(os.environ)
        os.environ.clear()
        os.environ.update({**self.env, **extra})
        try:
            return W.settings()
        finally:
            os.environ.clear()
            os.environ.update(old)

    def test_a_historical_preview_date_is_allowed(self):
        date, mode, to = self.run_settings(REPORT_DATE="2026-11-02")
        self.assertEqual(date, dt.date(2026, 11, 2))
        self.assertEqual(mode, "test")

    def test_a_future_report_date_is_refused(self):
        # It would report a day that has not happened, then record that date as
        # delivered, which would suppress the real one.
        future = (dt.date.today() + dt.timedelta(days=2)).isoformat()
        with self.assertRaises(ValueError):
            self.run_settings(REPORT_DATE=future)

    def test_a_scheduled_run_cannot_be_redirected(self):
        # The `to` input exists for hand-dispatched tests. A scheduled run that
        # honoured it would send the real email wherever the input happened to
        # say, so it is refused rather than ignored.
        with tempfile.TemporaryDirectory() as d:
            event = Path(d) / "event.json"
            event.write_text(json.dumps({"inputs": {"to": "elsewhere@example.com"}}))
            with self.assertRaises(ValueError):
                self.run_settings(EVENT="schedule", REPORT_DATE="2026-11-02",
                                  GITHUB_EVENT_PATH=str(event))

    def test_a_hand_dispatched_test_may_name_its_recipient(self):
        with tempfile.TemporaryDirectory() as d:
            event = Path(d) / "event.json"
            event.write_text(json.dumps({"inputs": {"to": "qa@example.com"}}))
            date, mode, to = self.run_settings(REPORT_DATE="2026-11-02",
                                               GITHUB_EVENT_PATH=str(event))
            self.assertEqual((mode, to), ("test", "qa@example.com"))

    def test_a_recovery_run_is_a_real_delivery(self):
        date, mode, to = self.run_settings(RECOVERY="true", REPORT_DATE="2026-11-02")
        self.assertEqual(mode, "real")
        self.assertEqual(to, W.TO)

    def test_an_unparsable_date_is_refused(self):
        with self.assertRaises(ValueError):
            self.run_settings(REPORT_DATE="not-a-date")


if __name__ == "__main__":
    unittest.main()
