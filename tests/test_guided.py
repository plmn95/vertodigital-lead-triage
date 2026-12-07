import base64
import csv
import io
import json
import re
import shlex
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from lead_triage.__main__ import FIXTURES, main
from lead_triage.haiku import ModelReply
from lead_triage.models import Inquiry
from lead_triage.service import classify_batch, send_alert
from lead_triage.store import Store


def classification(inquiry):
    return ModelReply(json.dumps({
        "category": "hot" if inquiry.id in {1, 4, 8, 9} else "warm",
        "destination": "sales",
        "reason": "The buyer needs an attribution review.",
    }))


def draft(inquiry, decision):
    return ModelReply(json.dumps({
        "sales_brief": f"Brief for #{inquiry.id}",
        "draft_reply": "Could we discuss on a discovery call?",
    }))


class GuidedTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.db = self.root / "state's file.sqlite"
        self.output = self.db.with_name(self.db.name + ".report.html")
        self.source = self.root / "submissions.json"
        data = json.loads((FIXTURES / "inquiries.json").read_text(encoding="utf-8"))
        self.sample = next(row for row in data if row["id"] == 1)
        next(row for row in data if row["id"] == 8)["company"] = '\u200b \x01=София, "Екип"'
        self.source.write_text(json.dumps(data), encoding="utf-8")

        self.env = {"ANTHROPIC_API_KEY": "stub-key", "SLACK_WEBHOOK_URL": "https://example.test"}
        self.enterContext(patch.dict("os.environ", self.env, clear=True))
        self.enterContext(patch("lead_triage.credentials.LOCAL_FILE", self.root / "stub.env"))
        self.model = self.enterContext(patch("lead_triage.guided.Haiku")).return_value
        self.model.classify.side_effect = classification
        self.model.follow_up.side_effect = draft
        self.post = self.enterContext(patch("lead_triage.service.post_json", side_effect=lambda *args, **kwargs: io.StringIO("ok")))
        self.enterContext(patch("lead_triage.haiku.post_json", side_effect=AssertionError("Unexpected model request")))
        self.stdout = self.enterContext(redirect_stdout(io.StringIO()))
        self.stderr = self.enterContext(redirect_stderr(io.StringIO()))

    def run_cli(self, *args, answers=(), interactive=True):
        with patch("sys.stdin.isatty", return_value=interactive), patch("builtins.input", side_effect=answers) as prompts:
            result = main(["--db", str(self.db), "run", *(args or ("--input", str(self.source)))])
        return result, prompts

    def rows(self):
        store = Store(self.db)
        try:
            return store.rows(1)
        finally:
            store.db.close()

    def test_bad_input_diagnostics_precede_credentials_and_calls(self):
        cases = [
            ("[]", "nonempty JSON array"),
            ("[", "line 1, column 2"),
            (json.dumps([{**self.sample, "email": 42, "SECRET_FIELD": "SECRET_VALUE"}]), "$[0].email"),
            (json.dumps([self.sample, self.sample]), "$[1].id: duplicates $[0].id"),
        ]
        for data, expected in cases:
            with self.subTest(expected=expected), patch("lead_triage.guided.credential") as credentials:
                self.source.write_text(data, encoding="utf-8")
                self.assertEqual(self.run_cli()[0], 1)
                self.assertIn(expected, self.stderr.getvalue())
                self.assertNotIn("SECRET_", self.stderr.getvalue())
                credentials.assert_not_called()
        self.model.classify.assert_not_called()
        self.post.assert_not_called()

    def test_fresh_preflight_and_hidden_setup(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(self.run_cli(interactive=False)[0], 1)
            self.assertIn("ANTHROPIC_API_KEY, SLACK_WEBHOOK_URL", self.stderr.getvalue())
            self.assertFalse(self.db.exists())
            self.model.classify.assert_not_called()
            with patch("lead_triage.credentials.getpass.getpass", side_effect=["stub-key", "https://example.test"]):
                self.assertEqual(self.run_cli(answers=["y", ""])[0], 0)
        self.assertEqual(self.model.classify.call_count, 12)
        self.post.assert_not_called()

    def test_cancelling_hidden_setup_does_not_start_a_batch(self):
        with patch.dict("os.environ", {}, clear=True), patch(
            "lead_triage.credentials.getpass.getpass", side_effect=["stub-key", KeyboardInterrupt()]
        ):
            self.assertEqual(self.run_cli(answers=["y"])[0], 1)
        self.assertIn("No credentials were written", self.stderr.getvalue())
        self.model.classify.assert_not_called()
        self.assertFalse(self.db.exists())
        self.assertFalse((self.root / "stub.env").exists())

    def test_blank_environment_override_explains_how_to_use_local_setup(self):
        with patch.dict("os.environ", {"ANTHROPIC_API_KEY": ""}):
            with patch("lead_triage.credentials.getpass.getpass", side_effect=["stub-key", ""]):
                self.assertEqual(self.run_cli(answers=["y"])[0], 1)
        self.assertIn("unset the blank environment overrides: ANTHROPIC_API_KEY", self.stderr.getvalue())
        self.model.classify.assert_not_called()
        self.assertFalse(self.db.exists())

    def test_invalid_webhook_stops_before_classification(self):
        for url in ("https://[PRIVATE", "https://example.test:PRIVATE/hooks"):
            with self.subTest(url=url), patch.dict("os.environ", {"SLACK_WEBHOOK_URL": url}):
                self.assertEqual(self.run_cli()[0], 1)
        self.assertIn("approved HTTPS webhook", self.stderr.getvalue())
        self.assertNotIn("PRIVATE", self.stderr.getvalue())
        self.model.classify.assert_not_called()
        self.post.assert_not_called()
        self.assertFalse(self.db.exists())

    def test_sample_requires_explicit_opt_in(self):
        with patch("sys.stdin.isatty", return_value=True), patch("builtins.input", return_value=""):
            self.assertEqual(main(["--db", str(self.db), "run"]), 1)
        self.model.classify.assert_not_called()
        with patch("sys.stdin.isatty", return_value=True), patch("builtins.input", side_effect=["sample", ""]):
            self.assertEqual(main(["--db", str(self.db), "run"]), 0)
        self.assertEqual(self.model.classify.call_count, 12)
        self.post.assert_not_called()

    def test_interactive_input_accepts_a_json_path(self):
        with patch("sys.stdin.isatty", return_value=True), patch("builtins.input", side_effect=[str(self.source), ""]):
            self.assertEqual(main(["--db", str(self.db), "run"]), 0)
        self.assertEqual(self.model.classify.call_count, 12)
        self.post.assert_not_called()

    def test_triage_401_blocks_approval_on_run_and_resume(self):
        def reject_one(inquiry):
            if inquiry.id == 4:
                raise HTTPError("https://example.test", 401, "PRIVATE", {}, None)
            return classification(inquiry)

        self.model.classify.side_effect = reject_one
        for args in ((), ("--batch", "1")):
            result, prompts = self.run_cli(*args)
            self.assertEqual(result, 1)
            prompts.assert_not_called()
        self.assertEqual(self.model.classify.call_count, 12)
        self.post.assert_not_called()
        self.assertIn("Update ANTHROPIC_API_KEY", self.stdout.getvalue())
        self.assertNotIn("PRIVATE", self.output.read_text(encoding="utf-8"))
        self.assertEqual(main(["--db", str(self.db), "notify", "--batch", "1", "--id", "1"]), 1)
        self.post.assert_not_called()

    def test_declined_alerts_leave_plans_and_drafts(self):
        result, _ = self.run_cli(answers=["#sales-test", ""])
        self.assertEqual(result, 0)
        self.post.assert_not_called()
        planned = [row for row in self.rows() if row["alert_status"] == "planned"]
        self.assertEqual([row["inquiry_id"] for row in planned], [1, 4, 8])
        self.assertTrue(all(row["follow_up"] for row in planned))

    def test_draft_failure_resume_and_complete_csv(self):
        def fail_four(inquiry, decision):
            if inquiry.id == 4:
                raise RuntimeError("PRIVATE")
            return draft(inquiry, decision)

        self.model.follow_up.side_effect = fail_four
        self.assertEqual(self.run_cli(answers=["#sales-test", "y"])[0], 1)
        self.assertEqual(self.model.classify.call_count, 12)
        self.assertEqual(self.post.call_count, 3)
        html = self.output.read_text(encoding="utf-8")
        self.assertIn("Brief for #8", html)
        self.assertIn("Follow-up error: Haiku follow-up request failed (RuntimeError)", html)
        self.assertNotIn("PRIVATE", html)
        self.assertIn('>Download all results as CSV</a>', html)
        encoded = re.search(r'data:text/csv;charset=utf-8;base64,([^"]+)', html)[1]
        reader = csv.DictReader(io.StringIO(base64.b64decode(encoded).decode("utf-8"), newline=""))
        self.assertEqual(
            reader.fieldnames,
            ["Inquiry ID", "Company", "Category", "Destination", "Slack Status", "Reason or Error"],
        )
        rows = list(reader)
        self.assertEqual([int(row["Inquiry ID"]) for row in rows], list(range(1, 13)))
        self.assertEqual(rows[7]["Company"], '\'\u200b \x01=София, "Екип"')
        self.assertEqual(rows[7]["Slack Status"], "sent")
        resume = next(line.removeprefix("Resume with: ") for line in self.stdout.getvalue().splitlines()
                      if line.startswith("Resume with: "))
        self.assertEqual(shlex.split(resume)[3:], ["--db", str(self.db), "run", "--batch", "1"])
        self.model.follow_up.reset_mock(side_effect=True)
        self.model.follow_up.side_effect = draft
        self.assertEqual(self.run_cli("--batch", "1", interactive=False)[0], 0)
        self.assertEqual([call.args[0].id for call in self.model.follow_up.call_args_list], [4])
        self.assertEqual(self.model.classify.call_count, 12)
        self.assertEqual(self.post.call_count, 3)
        self.assertNotIn("Follow-up error:", self.output.read_text(encoding="utf-8"))

    def test_invalid_draft_usage_is_local_to_one_inquiry(self):
        def invalid_four(inquiry, decision):
            reply = draft(inquiry, decision)
            if inquiry.id == 4:
                return ModelReply(reply.text, input_tokens=None)
            return reply

        self.model.follow_up.side_effect = invalid_four
        self.assertEqual(self.run_cli(answers=[""])[0], 1)
        rows = {row["inquiry_id"]: row for row in self.rows()}
        self.assertIn("invalid follow-up token usage", rows[4]["follow_up_error"])
        self.assertTrue(rows[8]["follow_up"])
        self.post.assert_not_called()

    def test_partial_delivery_failure_keeps_drafts_and_attempts(self):
        self.post.side_effect = [HTTPError("https://example.test", 403, "", {}, None),
                                 TimeoutError(), io.StringIO("ok")]
        self.assertEqual(self.run_cli(answers=["#sales-test", "y"])[0], 1)
        hot = [row for row in self.rows() if row["inquiry_id"] in {1, 4, 8}]
        self.assertEqual([row["alert_status"] for row in hot], ["failed", "unconfirmed", "sent"])
        self.assertTrue(all(row["follow_up"] for row in hot))
        self.assertEqual(self.run_cli("--batch", "1")[0], 0)
        self.assertEqual(self.post.call_count, 3)

    def test_interrupted_send_is_never_retried(self):
        self.post.side_effect = [KeyboardInterrupt(), io.StringIO("ok"), io.StringIO("ok")]
        self.assertEqual(self.run_cli(answers=["#sales-test", "y"])[0], 1)
        self.assertTrue(self.output.is_file())
        self.assertEqual(self.rows()[0]["alert_status"], "unconfirmed")
        self.assertEqual(self.run_cli("--batch", "1", answers=["#sales-test", "y"])[0], 0)
        headers = [call.args[1]["blocks"][0]["text"]["text"] for call in self.post.call_args_list]
        self.assertEqual([header.rsplit("#", 1)[1] for header in headers], ["1", "4", "8"])

    def test_resume_distinguishes_a_resends_original_from_own_delivery_history(self):
        inquiries = {row["id"]: Inquiry.model_validate(row)
                     for row in json.loads(self.source.read_text(encoding="utf-8"))}
        store = Store(self.db)
        self.addCleanup(store.db.close)
        original_batch = classify_batch(store, [inquiries[1]], classification)
        batch = classify_batch(store, [inquiries[4], inquiries[9]], classification)
        history = classify_batch(store, [inquiries[4]], classification)
        self.assertEqual(send_alert(store, original_batch, 1, lambda payload: None), "sent")
        self.assertEqual(send_alert(store, history, 4, lambda payload: None), "sent")
        self.assertEqual(self.run_cli("--batch", str(batch))[0], 0)
        self.assertEqual([call.args[0].id for call in self.model.follow_up.call_args_list], [4])
        self.model.classify.assert_not_called()
        self.post.assert_not_called()
