"""Offline end-to-end builds use the requested edition/date and safe logs."""
import base64
import contextlib
from datetime import date, datetime, timedelta
import importlib
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import Mock, patch

from dates import long_date
import workflow

ROOT = Path(__file__).resolve().parents[2]


class MainBuildTests(unittest.TestCase):
    def _load(self, name):
        try:
            return importlib.import_module(f"{name}_main")
        except ModuleNotFoundError as exc:
            self.fail(f"Main must be importable without network SDKs: {exc.name}")

    def _read_preview(self, digest, edition):
        directory = Path("out")
        self.assertEqual(sorted(p.name for p in directory.iterdir()),
                         [f"{digest}-{edition}.html", f"{digest}-{edition}.subject.txt"])
        html = (directory / f"{digest}-{edition}.html").read_text()
        subject = (directory / f"{digest}-{edition}.subject.txt").read_text()
        self.assertIn("Wednesday, 21 October 2026", html)
        self.assertIn(" · Wed, Oct 21 — ", subject)
        return subject, html

    def test_credit_snapshot_tracks_product_contents_at_the_same_path(self):
        main = self._load("container_credits")
        packs = json.loads((ROOT / "data/container_credits.json").read_text())
        env = {"ADAPTY_KEY_MARINERADAR": "fixture-api-key"}
        with tempfile.TemporaryDirectory(dir=ROOT / "scripts/container_credits") as tmp, \
                contextlib.chdir(tmp), patch.dict(os.environ, env, clear=True), \
                patch.object(main, "fetch_credit_revenue") as fetch, \
                patch.object(main, "write_preview") as preview:
            # On the first of the month the day and MTD share one fetch.
            fetch.side_effect = [{"total_revenue": 3}, {"total_revenue": 5}]
            for pack, amount in [(packs[0], 3), (packs[1], 5), (packs[0], 3)]:
                Path("packs.json").write_text(json.dumps([pack]))
                main.main(["--report-date", "2026-12-02", "--products", "packs.json",
                           "--snapshot-dir", "snapshots", "--dry-run"])
                self.assertIn(f"${amount}.00 net revenue", preview.call_args.args[3])
                self.assertIn(pack["name"], preview.call_args.args[3])
            self.assertEqual(fetch.call_count, 2)
            snapshots = list(Path("snapshots").glob("*.json"))
            self.assertEqual(len(snapshots), 2)
            for path in snapshots:
                self.assertNotIn("fixture-api-key", path.name + path.read_text())

    def test_conversion_snapshot_tracks_lookback_and_apps(self):
        main = self._load("conversion")
        apps = json.loads((ROOT / "data/conversion_apps.json").read_text())
        env = {app["api_key_env"]: "fixture" for app in apps}
        with tempfile.TemporaryDirectory(dir=ROOT / "scripts/conversion") as tmp, \
                contextlib.chdir(tmp), patch.dict(os.environ, env, clear=True), \
                patch.object(main, "fetch_install_to_paid", return_value={"cohorts": []}) as fetch, \
                patch.object(main, "write_preview") as preview:
            for app, days in [(apps[0], 14), (apps[0], 7), (apps[1], 7), (apps[0], 14)]:
                Path("apps.json").write_text(json.dumps([app]))
                main.main(["--report-date", "2026-12-02", "--apps", "apps.json",
                           "--lookback", str(days), "--snapshot-dir", "snapshots", "--dry-run"])
                self.assertIn(f"({days} days)", preview.call_args.args[3])
                self.assertIn(app["name"], preview.call_args.args[3])
            self.assertEqual(fetch.call_count, 3)

    def test_snapshot_file_is_owner_only_in_existing_shared_directory(self):
        with tempfile.TemporaryDirectory(dir=ROOT / "scripts/conversion") as tmp:
            directory = Path(tmp)
            directory.chmod(0o755)
            previous = os.umask(0o022)
            try:
                workflow.frozen_model(directory, "conversion", date(2027, 1, 3),
                                      lambda day: {"total_paid": 1}, mode="dry")
            finally:
                os.umask(previous)
            snapshot, = directory.glob("*.json")
            self.assertEqual(stat.S_IMODE(snapshot.stat().st_mode), 0o600)

    def test_direct_preview_and_send_use_separate_snapshots(self):
        for digest in ("conversion", "container_credits"):
            main = self._load(digest)
            with self.subTest(digest=digest), \
                    tempfile.TemporaryDirectory(dir=ROOT / "scripts" / digest) as tmp, \
                    patch.dict(os.environ, {"ADAPTY_KEY_MARINERADAR": "fixture"}, clear=True), \
                    patch.object(main, "_build", side_effect=[{"read": 1}, {"read": 2}]) as build, \
                    patch.object(main, "render", side_effect=lambda m: ("summary", str(m["read"]))), \
                    patch.object(main, "write_preview") as preview, patch.object(main, "send_digest") as send:
                args = ["--snapshot-dir", tmp, "--report-date", "2027-01-04"]
                main.main([*args, "--dry-run"])
                main.main(args)
                self.assertEqual(preview.call_args.args[3], "1")
                self.assertEqual(send.call_args.args[3], "2")
                self.assertEqual(build.call_count, 2)

    def test_revenue_uses_report_window_and_same_month_upper_bound(self):
        main = self._load("revenue")
        calls = []
        def fetch(key, start, end):
            calls.append((start, end))
            return [{"amount_cents": 41200, "currency": "usd", "created": start, "metadata": {}}]
        output = io.StringIO()
        with tempfile.TemporaryDirectory(dir=ROOT) as directory, contextlib.chdir(directory), patch.dict(os.environ, {"STRIPE_API_KEY": "secret", "GITHUB_ACTIONS": "false"}), patch.object(main, "fetch_charges", side_effect=fetch), patch.object(main, "fetch_refunds", return_value=[]), patch.object(main, "send_digest", side_effect=AssertionError("dry run must not send")), contextlib.redirect_stdout(output):
            main.main(["--edition", "ist", "--report-date", "2026-10-21", "--dry-run"])
            subject, _ = self._read_preview("revenue", "ist")
        self.assertTrue(subject.startswith("MarineRadar web revenue · Wed, Oct 21 — $412.00"))
        self.assertEqual(calls, [(1792452600, 1792539000), (1790793000, 1792539000)])
        self.assertNotIn(subject, output.getvalue())
        self.assertNotIn("$412", output.getvalue())

    def test_reviews_use_pt_report_window(self):
        main = self._load("reviews")
        calls = []
        def fetch(app, start, *credentials, until_dt):
            calls.append((start.isoformat(), until_dt.isoformat()))
            return [], "ok"
        with tempfile.TemporaryDirectory(dir=ROOT) as directory, contextlib.chdir(directory), patch.dict(os.environ, {"ASC_KEY_ID": "key", "ASC_ISSUER_ID": "issuer", "ASC_PRIVATE_KEY": "pem", "GOOGLE_SA_KEY": "", "GITHUB_ACTIONS": "false"}), patch.object(main, "fetch_appstore_reviews", side_effect=fetch), patch.object(main, "send_digest", side_effect=AssertionError("dry run must not send")), contextlib.redirect_stdout(io.StringIO()):
            main.main(["--edition", "pt", "--report-date", "2026-10-21", "--dry-run"])
            subject, _ = self._read_preview("reviews", "pt")
        self.assertTrue(subject.startswith("App reviews · Wed, Oct 21"))
        self.assertTrue(calls)
        self.assertEqual(set(calls), {("2026-10-20T05:00:00-07:00", "2026-10-21T05:00:00-07:00")})

    def test_both_survey_products_write_digest_specific_filenames(self):
        main = self._load("survey")
        for digest, head in (("survey_marine", "MarineRadar surveys"), ("survey_measure", "Smart Ruler surveys")):
            with self.subTest(digest=digest), tempfile.TemporaryDirectory(dir=ROOT) as directory, contextlib.chdir(directory), patch.dict(os.environ, {"GOOGLE_SA_KEY": base64.b64encode(b"{}").decode(), "GOOGLE_API_KEY": "", "GITHUB_ACTIONS": "false", "SURVEY_MARINE_SHEET_ID": "fixture", "SURVEY_MEASURE_SHEET_ID": "fixture"}), patch.object(main, "fetch_sheet_tab", return_value=[]), patch.object(main, "send_digest", side_effect=AssertionError("dry run must not send")), contextlib.redirect_stdout(io.StringIO()):
                main.main(["--digest", digest, "--edition", "ist", "--report-date", "2026-10-21", "--dry-run"])
                subject, _ = self._read_preview(digest, "ist")
                self.assertTrue(subject.startswith(head + " · Wed, Oct 21"))

    def test_conversion_requests_previous_day_as_upper_bound(self):
        main = self._load("conversion")
        calls = []
        def fetch(api_key, date_from, date_to, tz):
            calls.append((date_from, date_to, tz))
            return {"overall_rate": 10.0, "total_installs": 10, "total_paid": 1,
                    "cohorts": [{"date": "2026-10-20", "installs": 10, "paid": 1, "rate": 10.0}]}
        with tempfile.TemporaryDirectory(dir=ROOT) as directory, contextlib.chdir(directory), patch.dict(os.environ, {"ADAPTY_KEY_MARINERADAR": "key", "ADAPTY_KEY_SMARTRULER": "key", "ADAPTY_KEY_GEOANIMATOR": "key", "GITHUB_ACTIONS": "false"}), patch.object(main, "fetch_install_to_paid", side_effect=fetch), patch.object(main, "send_digest", side_effect=AssertionError("dry run must not send")), contextlib.redirect_stdout(io.StringIO()):
            main.main(["--edition", "ist", "--report-date", "2026-10-21", "--dry-run"])
            subject, _ = self._read_preview("conversion", "ist")
        self.assertTrue(subject.startswith("Install → Paid · Wed, Oct 21"))
        self.assertTrue(calls)
        self.assertEqual(set(calls), {("2026-10-07", "2026-10-20", "Asia/Dubai")})

    def test_dubai_editions_share_one_read_and_keep_delivery_day(self):
        # Run the real argument builder and both --dry-run mains. Each fixture
        # response changes if requested again, as payments to date can do.
        both = ("pt", "ist")
        cases = [
            ("schedule", "2026-12-19", both),
            ("schedule", "2026-12-20", ("ist",)),
            ("manual", "2026-12-20", both),  # dry previews include silenced PT
            ("recovery", "2026-12-01", both),
            ("manual", "2027-01-01", both),
            ("recovery", "2027-01-03", ("ist",)),
            ("manual", "2027-01-03", both),
            ("schedule", "2027-01-04", both),  # PT handover
            ("recovery", "2027-01-04", both),
        ]
        env = {"ADAPTY_KEY_MARINERADAR": "fixture", "GITHUB_ACTIONS": "false"}
        for kind, delivery, expected in cases:
            for digest in ("conversion", "container_credits"):
                with self.subTest(kind=kind, delivery=delivery, digest=digest), \
                        tempfile.TemporaryDirectory(dir=ROOT / "scripts" / "conversion") as tmp, \
                        contextlib.chdir(tmp), patch.dict(os.environ, env, clear=True):
                    self._check_editions(kind, delivery, digest, expected)

    def _check_editions(self, kind, delivery, digest, expected):
        main = self._load(digest)
        day = date.fromisoformat(delivery) - timedelta(days=1)
        filename = workflow.workflow_for(digest)
        products = json.loads((ROOT / "data/container_credits.json").read_text())
        reads = []

        def post(url, *, headers, json, timeout):
            self.assertEqual(headers["Adapty-Tz"], "Asia/Dubai")
            reads.append(json["filters"]["date"])
            if digest == "conversion":
                paid = len(reads)
                point = {"x": day.isoformat(), "value_from": 100, "value_to": paid, "y": paid}
                body = {"data": [{"type": "total", "value_from": 100, "value_to": paid,
                                  "value": paid, "values": [point]}]}
            else:
                field = "net_revenue" if json["chart_id"] == "revenue" else "common"
                rows = [{"title": p["name"], "value": len(reads)} for p in products]
                rows.append({"title": "Other product", "value": 1000})
                body = {"data": {field: {"data": rows}}}
            return Mock(status_code=200, **{"json.return_value": body})

        previews = {}
        # Cron gates one edition per run. Dispatch can return multiple jobs.
        for requested in (("ist", "pt") if kind == "schedule" else ("both",)):
            now = datetime.fromisoformat(delivery + "T14:00:00+00:00")
            env = {"WORKFLOW": filename, "INPUT_EDITION": requested, "GITHUB_RUN_ATTEMPT": "1",
                   "GITHUB_REF": "refs/heads/main"}
            if kind == "schedule":
                pt, ist, _ = workflow.WORKFLOWS[filename]
                env.update(EVENT="schedule", SCHEDULE=(f"{pt} 3,6,9 * * *" if requested == "pt"
                                                       else f"{ist} 13,16,19 * * *"))
                now -= timedelta(hours=10 if requested == "pt" else 18)
            elif kind == "recovery":
                env.update(RECOVERY="true", INPUT_DATE=delivery)
                now += timedelta(days=4)
            else:
                env.update(DRY_RUN="true")
            env["RUN_CREATED_AT"] = now.isoformat()
            gate = workflow.settings(env, now)
            matrix = json.loads(gate["editions"])
            self.assertEqual(matrix, [{"edition": e, "report_date": delivery}
                                      for e in expected if requested in ("both", e)])
            self.assertEqual(gate["dormant"], "false" if matrix else "true")
            self.assertEqual(gate["mode"], "dry" if kind == "manual" else "real")
            if kind == "schedule":
                self.assertEqual(gate["report_date"], delivery if matrix else "")
            for row in matrix:
                edition = row["edition"]
                job = workflow.settings(dict(env, DIGEST=digest, INPUT_EDITION=edition,
                                             REPORT_DATE=row["report_date"]), now)
                self.assertEqual(job["dormant"], "false")
                self.assertEqual(json.loads(job["editions"]), [row])
                argv = workflow.digest_args(digest, job)[2:]
                self.assertIn("--dry-run", argv)
                self.assertEqual(argv[argv.index("--workflow-mode") + 1], gate["mode"])
                self.assertEqual(argv[argv.index("--report-date") + 1], delivery)
                self.assertEqual(argv[argv.index("--data-date") + 1], day.isoformat())
                with patch("requests.post", side_effect=post), patch.object(main, "send_digest") as send:
                    main.main([str(ROOT / a) if a.startswith("data/") else a for a in argv])
                    send.assert_not_called()
                previews[edition] = (Path("out") / f"{digest}-{edition}.html").read_text()
        self.assertEqual(set(previews), set(expected))
        if "pt" in expected:
            self.assertEqual(previews["ist"], previews["pt"])
        if digest == "conversion":
            self.assertEqual(reads, [[(day - timedelta(days=13)).isoformat(), day.isoformat()]])
            self.assertIn("1 paid to date", previews["ist"])
        else:
            self.assertEqual(reads, [[day.isoformat(), day.isoformat()]] * 2
                             + [[day.replace(day=1).isoformat(), day.isoformat()]] * 2)
            self.assertIn("$3.00 net revenue", previews["ist"])
            self.assertIn(f"{long_date(day)} · Dubai calendar day", previews["ist"])


if __name__ == "__main__":
    unittest.main()
