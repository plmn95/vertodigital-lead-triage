import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from pydantic import TypeAdapter, ValidationError

from lead_triage.__main__ import FIXTURES, main
from lead_triage.haiku import MODEL, Haiku, ModelReply
from lead_triage.models import Decision, FollowUp, Inquiry
from lead_triage.service import classify_batch, create_follow_up, send_alert
from lead_triage.store import Store


def decision(category="hot", destination="sales", reason="The buyer has a concrete project."):
    return ModelReply(json.dumps(dict(category=category, destination=destination, reason=reason)), 100, 20)


class DemoTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.store = Store(self.root / "state.sqlite")
        self.addCleanup(self.store.db.close)
        self.inquiries = TypeAdapter(list[Inquiry]).validate_json(
            (FIXTURES / "inquiries.json").read_bytes()
        )
        self.original = self.inquiries[0]
        self.resend = self.inquiries[8]
        self.deliver = Mock()

    def classify(self, *inquiries, reply=None):
        classify = Mock(side_effect=reply or (lambda inquiry: decision()))
        batch = classify_batch(self.store, inquiries, classify)
        self.assertEqual(classify.call_count, len(inquiries))
        self.deliver.assert_not_called()
        return batch

    def statuses(self, batch):
        return [row["alert_status"] for row in self.store.rows(batch)]

    def test_batch_keeps_both_and_suppresses_resend(self):
        batch = self.classify(self.resend, self.original)
        original, resend = self.store.rows(batch)
        self.assertEqual(self.statuses(batch), ["planned", "suppressed"])
        self.assertEqual(resend["original_id"], original["inquiry_id"])
        self.assertIsNotNone(resend["decision"])
        with self.assertRaisesRegex(ValueError, "suppressed"):
            send_alert(self.store, batch, 9, self.deliver)
        self.deliver.assert_not_called()

    def test_prior_dry_run_does_not_suppress_new_batch(self):
        self.classify(self.original)
        later = self.classify(self.resend)
        self.assertEqual(self.statuses(later), ["planned"])

    def test_non_hot_original_and_invalid_original_allow_resend(self):
        for bad in (ModelReply("not JSON", 120, 10), decision("warm")):
            with self.subTest(bad=bad):
                batch = self.classify(self.original, self.resend, reply=lambda inquiry: (
                    bad if inquiry.id == 1 else decision()
                ))
                self.assertEqual(self.statuses(batch), ["not eligible", "planned"])
                with self.assertRaisesRegex(ValueError, "validated hot"):
                    send_alert(self.store, batch, 1, self.deliver)
                self.deliver.assert_not_called()
        error_batch = self.store.rows(1)[0]
        self.assertIsNone(error_batch["decision"])
        self.assertIn("invalid", error_batch["error"])
        self.assertEqual(error_batch["input_tokens"], 120)

    def test_bad_route_is_invalid(self):
        batch = self.classify(self.original, reply=lambda inquiry: decision("hot", "HR"))
        self.assertIsNotNone(self.store.rows(batch)[0]["error"])

    def test_inconsistent_cold_route_records_safe_error_and_no_alert(self):
        batch = self.classify(
            self.inquiries[4],
            reply=lambda inquiry: decision("cold", "nowhere", "The budget is below scope."),
        )
        row = self.store.rows(batch)[0]
        self.assertIsNone(row["decision"])
        self.assertIn("category/destination: triage_route", row["error"])
        self.assertNotIn("The budget is below scope.", row["error"])
        self.assertEqual(row["alert_status"], "not eligible")
        self.deliver.assert_not_called()

    def test_decision_accepts_dotted_initialism_in_one_sentence(self):
        reason = "The U.S. SaaS buyer has a concrete attribution project."
        self.assertEqual(Decision(category="hot", destination="sales", reason=reason).reason, reason)
        with self.assertRaises(ValidationError):
            Decision(
                category="hot", destination="sales",
                reason="The buyer has a project. They requested an attribution audit.",
            )

    def test_confirmed_webhook_failure_visible_without_resend(self):
        batch = self.classify(self.original, self.resend)
        self.deliver.side_effect = HTTPError("https://example.test", 403, "", {}, None)
        self.assertEqual(send_alert(self.store, batch, 1, self.deliver), "failed")
        self.assertEqual(self.statuses(batch), ["failed", "manual review"])
        self.assertIn("HTTP 403", self.store.rows(batch)[0]["delivery_detail"])
        with self.assertRaisesRegex(ValueError, "manual review"):
            send_alert(self.store, batch, 9, self.deliver)
        self.deliver.assert_called_once()

    def test_timeout_and_interruption_keep_unconfirmed_attempt(self):
        for failure in (TimeoutError, KeyboardInterrupt):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "attempt.sqlite"
                store = Store(path)
                self.addCleanup(store.db.close)
                batch = classify_batch(store, [self.original], lambda inquiry: decision())

                def deliver(payload):
                    observer = Store(path)
                    try:
                        self.assertEqual(observer.delivery(1), "unconfirmed")
                        self.assertEqual(self.statuses_from(observer, batch), ["unconfirmed"])
                    finally:
                        observer.db.close()
                    raise failure()

                if failure is KeyboardInterrupt:
                    with self.assertRaises(KeyboardInterrupt):
                        send_alert(store, batch, 1, deliver)
                else:
                    self.assertEqual(send_alert(store, batch, 1, deliver), "unconfirmed")
                reopened = Store(path)
                self.addCleanup(reopened.db.close)
                resend_batch = classify_batch(reopened, [self.resend], lambda inquiry: decision())
                self.assertEqual(self.statuses_from(reopened, resend_batch), ["suppressed"])
                for batch_id, inquiry_id in ((batch, 1), (resend_batch, 9)):
                    with self.assertRaises(ValueError):
                        send_alert(reopened, batch_id, inquiry_id, self.deliver)
                self.deliver.assert_not_called()

    @staticmethod
    def statuses_from(store, batch):
        return [row["alert_status"] for row in store.rows(batch)]

    def test_ambiguous_match_retained_for_manual_review(self):
        second = self.original.model_copy(update={"id": 6})
        batch = self.classify(self.original, second, self.resend)
        self.assertEqual(self.statuses(batch)[-1], "manual review")
        self.assertIn("#1, #6", self.store.rows(batch)[-1]["review_note"])
        self.assertIsNone(self.store.rows(batch)[-1]["original_id"])

    def test_success_payload_and_no_second_send(self):
        batch = self.classify(self.original)
        self.assertEqual(send_alert(self.store, batch, 1, self.deliver), "sent")
        self.deliver.assert_called_once_with({
            "text": "Fernbrook Analytics · Hot lead · Inquiry #1\nThe buyer has a concrete project.",
            "mrkdwn": False,
            "blocks": [
                {"type": "header", "text": {"type": "plain_text", "text": "Fernbrook Analytics · Hot lead · Inquiry #1"}},
                {"type": "section", "text": {"type": "plain_text", "text": "The buyer has a concrete project."}},
            ],
        })
        with self.assertRaisesRegex(ValueError, "sent"):
            send_alert(self.store, batch, 1, self.deliver)
        self.deliver.assert_called_once()

    def rehearsal_batch(self):
        return self.classify(*self.inquiries, reply=lambda inquiry: decision(
            "hot" if inquiry.id in {1, 4, 8, 9} else "warm"
        ))

    def test_notify_requires_batch_and_exactly_one_mode(self):
        for options in (["--all"], ["--batch", "1"], ["--batch", "1", "--all", "--id", "4"]):
            with self.subTest(options=options), patch("sys.stderr", new_callable=io.StringIO):
                with self.assertRaises(SystemExit) as exc:
                    main(["notify", *options])
                self.assertEqual(exc.exception.code, 2)

    def test_notify_single_sends_only_selected_inquiry_and_skips_repeats(self):
        batch = self.rehearsal_batch()
        flags = ["--db", str(self.root / "state.sqlite"), "notify", "--batch", str(batch), "--id"]
        draft = FollowUp(sales_brief="Private sales brief", draft_reply="Private reply draft")
        self.store.save_follow_up(batch, 4, draft, (0, 0))
        inquiry = next(inquiry for inquiry in self.inquiries if inquiry.id == 4)
        with patch("lead_triage.__main__.webhook_sender", return_value=self.deliver):
            self.assertEqual(main(flags + ["4"]), 0)
            for inquiry_id in ("4", "9", "2", "999"):
                self.assertEqual(main(flags + [inquiry_id]), 1)

        self.deliver.assert_called_once()
        payload = self.deliver.call_args.args[0]
        self.assertEqual(payload["blocks"][0]["text"]["text"], f"{inquiry.company} · Hot lead · Inquiry #4")
        for private in (inquiry.email, inquiry.message, draft.sales_brief, draft.draft_reply):
            self.assertNotIn(private, json.dumps(payload, ensure_ascii=False))

    def test_notify_all_reports_mixed_outcomes_and_never_resends(self):
        batch = self.rehearsal_batch()
        flags = ["--db", str(self.root / "state.sqlite"), "notify", "--batch", str(batch), "--all"]
        stdout = io.StringIO()
        with patch.dict("os.environ", {"SLACK_WEBHOOK_URL": "https://example.test"}), patch(
            "lead_triage.service.post_json",
            side_effect=[io.StringIO("ok"), HTTPError("https://example.test", 403, "", {}, None), TimeoutError()],
        ) as post, redirect_stdout(stdout):
            self.assertEqual(main(flags), 1)
            self.assertEqual(main(flags), 0)
        headers = [call.args[1]["blocks"][0]["text"]["text"] for call in post.call_args_list]
        self.assertEqual(headers, [
            f"{item.company} · Hot lead · Inquiry #{item.id}" for item in self.inquiries if item.id in {1, 4, 8}
        ])
        for inquiry_id, status in ((1, "sent"), (4, "failed"), (8, "unconfirmed")):
            self.assertIn(f"Alert for #{inquiry_id}: {status}", stdout.getvalue())
            self.assertEqual(self.store.delivery(inquiry_id), status)
        self.assertIn("No eligible planned alerts", stdout.getvalue())
        self.assertIsNone(self.store.delivery(9))

    def test_alert_header_truncates_to_slack_limit(self):
        inquiry = self.original.model_copy(update={"company": "A" * 200})
        batch = self.classify(inquiry, reply=lambda item: decision(reason="The buyer requested A & B."))
        self.assertEqual(send_alert(self.store, batch, 1, self.deliver), "sent")
        payload = self.deliver.call_args.args[0]
        header = "A" * 125 + "… · Hot lead · Inquiry #1"
        self.assertEqual(len(header), 150)
        self.assertEqual(payload["blocks"][0]["text"]["text"], header)
        self.assertEqual(payload["blocks"][1]["text"]["text"], "The buyer requested A & B.")
        self.assertEqual(payload["text"], f"{header}\nThe buyer requested A &amp; B.")

    def test_notify_all_skips_original_if_related_resend_was_sent(self):
        original_batch = self.classify(self.original)
        resend_batch = self.classify(self.resend)
        self.assertEqual(send_alert(self.store, resend_batch, 9, Mock()), "sent")
        flags = ["--db", str(self.root / "state.sqlite"), "notify", "--batch", str(original_batch), "--all"]
        stdout = io.StringIO()
        with patch("lead_triage.__main__.webhook_sender", return_value=self.deliver), redirect_stdout(stdout):
            self.assertEqual(main(flags), 0)
        self.assertIn("Related alert #9 is sent", stdout.getvalue())
        self.assertIsNone(self.store.delivery(1))
        self.deliver.assert_not_called()

    def test_alert_blocks_a_verbatim_sentence_from_a_longer_inquiry(self):
        inquiry = self.original.model_copy(update={
            "message": "Our launch is confidential. We need attribution help.",
        })
        batch = self.classify(inquiry, reply=lambda item: decision(reason="Our launch is confidential."))
        with self.assertRaisesRegex(ValueError, "local inquiry text"):
            send_alert(self.store, batch, 1, self.deliver)
        self.assertIsNone(self.store.delivery(1))
        self.deliver.assert_not_called()

    def test_delivery_is_attributed_to_the_batch_that_sent_it(self):
        first = self.classify(self.original)
        sender = Mock()
        self.assertEqual(send_alert(self.store, first, 1, sender), "sent")
        failed_triage = self.classify(self.original, reply=lambda inquiry: ModelReply("broken"))
        later_hot = self.classify(self.original)
        self.assertEqual(self.statuses(first), ["sent"])
        self.assertEqual(self.statuses(failed_triage), ["not eligible"])
        self.assertEqual(self.statuses(later_hot), ["suppressed"])

        flags = ["--db", str(self.root / "state.sqlite")]
        report = self.root / "later.html"
        self.assertEqual(main(flags + ["report", "--batch", str(failed_triage), "--output", str(report)]), 0)
        markup = report.read_text(encoding="utf-8")
        self.assertIn(f"Delivery from batch {first}: sent.", markup)
        self.assertIn("<dd>not eligible</dd>", markup)
        with self.assertRaisesRegex(ValueError, "suppressed"):
            send_alert(self.store, later_hot, 1, sender)
        sender.assert_called_once()

    def test_alert_blocks_sender_email_or_original_message_before_attempt(self):
        inquiry = self.original.model_copy(update={"message": "I need attribution help"})
        for private_text in (inquiry.email, inquiry.message, "other@example.test"):
            with self.subTest(private_text=private_text):
                result = decision(reason=f"Form evidence: {private_text}")
                batch = self.classify(inquiry, reply=lambda inquiry: result)
                self.assertEqual(self.statuses(batch), ["planned"])
                with self.assertRaisesRegex(ValueError, "local inquiry text"):
                    send_alert(self.store, batch, 1, self.deliver)
                self.assertIsNone(self.store.delivery(1))
                self.deliver.assert_not_called()

    def test_saved_follow_up_and_report_escaping(self):
        inquiry = self.original.model_copy(update={"message": self.original.message + " <script>bad</script>"})
        batch = self.classify(inquiry, self.inquiries[7], reply=lambda item: decision(
            reason="This <tag> describes a concrete project."
        ))
        saved = self.store.rows(batch)[0]
        fake_follow_up = {
            "sales_brief": "Upcoming EMEA launch, doubled LinkedIn cost per lead, and a campaign-to-pipeline attribution gap.",
            "draft_reply": (
                "I saw your upcoming EMEA launch, the increase in LinkedIn cost per lead, and the gap "
                "in campaign-to-pipeline attribution. Could we discuss them on a discovery call <date>?"
            ),
        }
        generator = Mock(return_value=ModelReply(json.dumps(fake_follow_up), 200, 80))
        self.assertEqual(create_follow_up(self.store, batch, 1, generator), (200, 80))
        generator.assert_called_once_with(inquiry, Decision.model_validate_json(saved["decision"]))
        before = dict(saved)
        after = dict(self.store.rows(batch)[0])
        before.pop("follow_up")
        after.pop("follow_up")
        self.assertEqual(before, after)
        output = self.root / "report.html"
        with patch("lead_triage.__main__.Haiku") as model, patch("lead_triage.__main__.webhook_sender") as webhook:
            self.assertEqual(main(["--db", str(self.root / "state.sqlite"), "report", "--output", str(output)]), 0)
            model.assert_not_called()
            webhook.assert_not_called()
        markup = output.read_text(encoding="utf-8")
        for text in ("&lt;script&gt;bad", "&lt;tag&gt;", "Георги Петров", "<option>warm</option>",
                     fake_follow_up["sales_brief"], "discovery call &lt;date&gt;"):
            self.assertIn(text, markup)
        self.assertNotIn("<script>bad", markup)
        self.deliver.assert_not_called()

    def test_cli_follow_up_and_demo_alert_share_saved_batch(self):
        batch = self.classify(self.original, self.resend)
        flags = ["--db", str(self.root / "state.sqlite")]
        with patch("lead_triage.__main__.Haiku") as model, patch(
            "lead_triage.__main__.webhook_sender", return_value=self.deliver
        ) as webhook, patch.dict("os.environ", {"SLACK_WEBHOOK_URL": "https://example.test"}):
            model.return_value.follow_up.return_value = ModelReply(
                '{"sales_brief":"Review the launch plan.","draft_reply":"Can we schedule a call?"}', 9, 6
            )
            self.assertEqual(main(flags + ["follow-up", "1"]), 0)
            webhook.assert_not_called()
            self.assertEqual(main(flags + ["demo-alert", "--batch", str(batch)]), 0)
            webhook.assert_called_once_with("https://example.test")
            model.return_value.follow_up.assert_called_once()
            model.return_value.classify.assert_not_called()
            self.deliver.assert_called_once()
        self.assertEqual(self.statuses(batch), ["sent", "suppressed"])

    def test_invalid_follow_up_changes_nothing(self):
        batch = self.classify(self.original)
        invalid = Mock(return_value=ModelReply('{"sales_brief":"A brief","draft_reply":" "}', 20, 10))
        with self.assertRaisesRegex(ValueError, "invalid sales follow-up"):
            create_follow_up(self.store, batch, 1, invalid)
        self.assertIsNone(self.store.rows(batch)[0]["follow_up"])
        self.assertEqual(self.statuses(batch), ["planned"])

    def test_eval_is_single_pass_and_webhook_free(self):
        categories = {1: "hot", 2: "not a lead", 4: "hot", 5: "cold", 11: "warm"}
        def classify(inquiry):
            category = categories.get(inquiry.id, "hot")
            return decision(category, "nowhere" if category == "not a lead" else "sales")

        stdout = io.StringIO()
        with patch("lead_triage.__main__.Haiku") as model, patch(
            "lead_triage.__main__.webhook_sender"
        ) as webhook, redirect_stdout(stdout):
            model.return_value.classify.side_effect = classify
            self.assertEqual(main(["--db", str(self.root / "state.sqlite"), "eval"]), 1)
            self.assertEqual(model.return_value.classify.call_count, 12)
            webhook.assert_not_called()
        self.assertIn("Mismatch #11: expected cold, got warm", stdout.getvalue())
        self.assertIn("Suppressed notifications: #9", stdout.getvalue())
        self.assertIn("1200 input, 240 output", stdout.getvalue())
        self.assertIn("$0.0200 USD", stdout.getvalue())

    def test_haiku_transport_uses_one_structured_request(self):
        response = {
            "stop_reason": "end_turn", "content": [{"type": "text", "text": decision().text}],
            "usage": {"input_tokens": 23, "output_tokens": 12},
        }
        with patch.dict("os.environ", {"ANTHROPIC_API_KEY": "test-key"}), patch(
            "lead_triage.haiku.post_json", return_value=io.StringIO(json.dumps(response))
        ) as post:
            reply = Haiku().classify(self.inquiries[6])
        post.assert_called_once()
        url, payload = post.call_args.args
        self.assertEqual(url, "https://api.anthropic.com/v1/messages")
        self.assertEqual(payload["model"], MODEL)
        self.assertEqual(payload["output_config"]["format"]["schema"], Decision.model_json_schema())
        self.assertEqual(
            json.loads(payload["messages"][0]["content"]),
            self.inquiries[6].model_dump(exclude={"email"}),
        )
        self.assertEqual((reply.input_tokens, reply.output_tokens), (23, 12))

    def test_haiku_follow_up_request_uses_only_saved_case_data(self):
        saved = Decision.model_validate_json(decision().text)
        inquiry = self.inquiries[7]
        output = {"sales_brief": "UK LinkedIn ABM inquiry.", "draft_reply": "Кой ден е удобен за разговор?"}
        response = {
            "stop_reason": "end_turn", "content": [{"type": "text", "text": json.dumps(output)}],
            "usage": {"input_tokens": 23, "output_tokens": 12},
        }
        with patch.dict("os.environ", {"ANTHROPIC_API_KEY": "test-key"}), patch(
            "lead_triage.haiku.post_json", return_value=io.StringIO(json.dumps(response))
        ) as post:
            reply = Haiku().follow_up(inquiry, saved)
        post.assert_called_once()
        _, payload = post.call_args.args
        self.assertEqual(payload["model"], MODEL)
        self.assertIn("English sales brief", payload["system"])
        self.assertIn("primary language of the inquiry message", payload["system"])
        self.assertEqual(payload["output_config"]["format"]["schema"], FollowUp.model_json_schema())
        self.assertEqual(len(payload["messages"]), 1)
        self.assertEqual(payload["messages"][0]["role"], "user")
        self.assertEqual(json.loads(payload["messages"][0]["content"]), {
            "inquiry": inquiry.model_dump(), "decision": saved.model_dump(),
        })
        self.assertNotIn("tools", payload)
        self.assertEqual(FollowUp.model_validate_json(reply.text).model_dump(), output)
