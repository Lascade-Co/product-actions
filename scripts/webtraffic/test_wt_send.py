"""The sender's guards. Nothing here touches the network."""
import datetime as dt
import json
from pathlib import Path
import tempfile
import unittest

import wt_send as S

DATE = dt.date(2026, 12, 14)


def built(dirpath, site="marine", subject="MarineRadar - flat"):
    out = Path(dirpath)
    (out / f"email-{site}.subject").write_text(subject)
    (out / f"email-{site}.html").write_text("<html>body</html>")
    (out / f"email-{site}.txt").write_text("body")
    return out


class Recipient(unittest.TestCase):
    def test_a_scheduled_send_cannot_be_redirected(self):
        with self.assertRaises(ValueError):
            S.recipient("schedule", to="someone-else@example.com")

    def test_a_hand_dispatched_test_may_name_its_own_recipient(self):
        self.assertEqual(S.recipient("workflow_dispatch", to="qa@example.com"),
                         "qa@example.com")

    def test_a_recovery_run_is_not_a_test(self):
        # Recovery re-sends the real email, so it keeps the real recipient.
        with self.assertRaises(ValueError):
            S.recipient("workflow_dispatch", recovery=True, to="qa@example.com")

    def test_a_malformed_address_is_refused(self):
        for bad in ("not-an-address", "a@b", "a@b.c,d@e.f", "a b@c.de", "<a@b.cd>"):
            with self.assertRaises(ValueError):
                S.recipient("workflow_dispatch", to=bad)

    def test_no_recipient_given_means_the_usual_one(self):
        # An empty --to is "not supplied", not "send nowhere": it falls back to
        # the one address this email has, which is the safe direction to fail.
        self.assertEqual(S.recipient("workflow_dispatch", to=""), S.TO)
        self.assertEqual(S.recipient("schedule"), S.TO)


class Keys(unittest.TestCase):
    def test_each_site_has_its_own_key_so_one_cannot_swallow_the_other(self):
        a = S.send_key("marine", DATE, "schedule", "1")
        b = S.send_key("travel", DATE, "schedule", "1")
        self.assertNotEqual(a, b)

    def test_a_scheduled_retry_reuses_the_key_and_cannot_send_twice(self):
        self.assertEqual(S.send_key("marine", DATE, "schedule", "1"),
                         S.send_key("marine", DATE, "schedule", "2"))

    def test_two_tests_on_one_day_are_not_collapsed_into_one(self):
        # Test and production share an address here, so a shared key would make
        # the first test of a day silently swallow every later one.
        self.assertNotEqual(S.send_key("marine", DATE, "workflow_dispatch", "1"),
                            S.send_key("marine", DATE, "workflow_dispatch", "2"))

    def test_a_test_key_is_never_the_scheduled_key(self):
        self.assertNotEqual(S.send_key("marine", DATE, "workflow_dispatch", "1"),
                            S.send_key("marine", DATE, "schedule", "1"))

    def test_an_injected_site_is_refused(self):
        for bad in ("../marine", "marine/..", "Marine", "", "marine key"):
            with self.assertRaises(ValueError):
                S.send_key(bad, DATE, "schedule", "1")

    def test_an_injected_run_id_is_refused_wherever_it_is_used(self):
        # A scheduled key does not contain the run id, so it cannot be injected
        # through one; a test key does, and the frozen file's name always does.
        with self.assertRaises(ValueError):
            S.send_key("marine", DATE, "workflow_dispatch", "1; rm -rf /")
        with self.assertRaises(ValueError):
            S.safe_suffix("../../etc/passwd")


class Payload(unittest.TestCase):
    def test_it_reads_the_three_files_the_build_wrote(self):
        with tempfile.TemporaryDirectory() as d:
            out = built(d)
            body = S.build_payload(out, "marine", "99", "schedule")
            self.assertEqual(body["to"], [S.TO])
            self.assertEqual(body["subject"], "MarineRadar - flat")
            self.assertIn("<html>", body["html"])

    def test_a_site_that_failed_to_build_is_never_sent(self):
        with tempfile.TemporaryDirectory() as d:
            built(d, site="marine")
            with self.assertRaises(ValueError):
                S.build_payload(d, "travel", "99", "schedule")

    def test_an_empty_subject_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            out = built(d, subject="   ")
            with self.assertRaises(ValueError):
                S.build_payload(out, "marine", "99", "schedule")

    def test_a_test_send_is_marked_in_the_subject(self):
        with tempfile.TemporaryDirectory() as d:
            out = built(d)
            body = S.build_payload(out, "marine", "77", "workflow_dispatch")
            self.assertTrue(body["subject"].startswith("[Test 77] "))

    def test_a_scheduled_send_is_not_marked(self):
        with tempfile.TemporaryDirectory() as d:
            out = built(d)
            body = S.build_payload(out, "marine", "77", "schedule")
            self.assertFalse(body["subject"].startswith("[Test"))


if __name__ == "__main__":
    unittest.main()


class FrozenEnvelope(unittest.TestCase):
    """An envelope already on disk is posted byte for byte, so it is checked."""

    def freeze(self, out, key, to):
        path = Path(out) / "frozen.json"
        body = {"from": S.FROM, "to": [to], "subject": "s", "html": "h", "text": "t"}
        path.write_text(json.dumps({"key": key, "body": json.dumps(body)}))
        return path

    def test_an_envelope_for_another_recipient_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            path = self.freeze(d, "web-traffic-marine-2026-12-14", "qa@example.com")
            with self.assertRaises(ValueError):
                S.check_frozen(path, "web-traffic-marine-2026-12-14", S.TO)

    def test_an_envelope_under_another_key_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            path = self.freeze(d, "web-traffic-marine-2026-12-14-manual-9", S.TO)
            with self.assertRaises(ValueError):
                S.check_frozen(path, "web-traffic-marine-2026-12-14", S.TO)

    def test_a_matching_envelope_passes(self):
        with tempfile.TemporaryDirectory() as d:
            path = self.freeze(d, "web-traffic-marine-2026-12-14", S.TO)
            S.check_frozen(path, "web-traffic-marine-2026-12-14", S.TO)
