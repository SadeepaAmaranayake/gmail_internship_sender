import csv
import importlib.util
import os
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import MagicMock, patch

from googleapiclient.errors import HttpError

MODULE_PATH = Path(__file__).resolve().parents[1] / "sender.py"
SPEC = importlib.util.spec_from_file_location("sender", MODULE_PATH)
sender = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sender)


class SenderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.csv_path = self.root / "recipients.csv"
        self.log_path = self.root / "sent_log.csv"
        self.template_path = self.root / "template.txt"
        self.pdf_path = self.root / "cv.pdf"
        self.template_path.write_text("Dear {name}, apply to {company}.", encoding="utf-8")
        self.pdf_path.write_bytes(b"%PDF-1.4\nmock pdf\n%%EOF")
        self.recipient = {"company": "Example Ltd", "email": "jobs@example.com", "name": "Hiring Team"}
        self.patches = [
            patch.object(sender, "CSV_FILE", self.csv_path),
            patch.object(sender, "LOG_FILE", self.log_path),
            patch.object(sender, "TEMPLATE_FILE", self.template_path),
            patch.object(sender, "CV_FILE", self.pdf_path),
            patch.dict(os.environ, {"MAX_RECIPIENTS": "10", "SEND_DELAY_SECONDS": "0"}),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.temp.cleanup()

    def write_csv(self, rows, fieldnames=("company", "email", "name"), encoding="utf-8"):
        with self.csv_path.open("w", encoding=encoding, newline="") as file:
            writer = csv.DictWriter(file, fieldnames=list(fieldnames))
            writer.writeheader()
            writer.writerows(rows)

    def write_log(self, rows):
        with self.log_path.open("w", encoding="utf-8", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=sender.LOG_FIELDS)
            writer.writeheader()
            for row in rows:
                writer.writerow({field: row.get(field, "") for field in sender.LOG_FIELDS})

    # --- CSV loading

    def test_csv_validation_and_normalization(self):
        self.write_csv([self.recipient])
        self.assertEqual(sender.load_recipients()[0]["email"], "jobs@example.com")

        self.write_csv([{"company": "Bad", "email": "not-an-email"}], fieldnames=("company", "email"))
        with self.assertRaisesRegex(ValueError, "invalid email"):
            sender.load_recipients()

    def test_csv_header_case_and_blank_rows_tolerated(self):
        self.csv_path.write_text(" Company ,EMAIL,Name\nAcme,hr@acme.com,\n,,\n", encoding="utf-8")
        self.assertEqual(sender.load_recipients(), [{"company": "Acme", "email": "hr@acme.com", "name": ""}])

    def test_same_email_under_two_companies_rejected(self):
        self.write_csv([
            {"company": "ABC", "email": "hr@abc.com"},
            {"company": "ABC (Pvt) Ltd", "email": "HR@abc.com"},
        ])
        with self.assertRaisesRegex(ValueError, "already listed on row 2"):
            sender.load_recipients()

    def test_non_utf8_csv_gives_helpful_error(self):
        self.write_csv([{"company": "Café Ltd", "email": "a@b.com"}], encoding="cp1252")
        with self.assertRaisesRegex(ValueError, "CSV UTF-8"):
            sender.load_recipients()

    # --- settings

    def test_invalid_settings_rejected(self):
        with patch.dict(os.environ, {"MAX_RECIPIENTS": "51"}):
            with self.assertRaisesRegex(ValueError, "MAX_RECIPIENTS"):
                sender.max_recipients()
        with patch.dict(os.environ, {"SEND_DELAY_SECONDS": "abc"}):
            with self.assertRaisesRegex(ValueError, "whole number"):
                sender.send_delay()

    # --- rendering

    def test_company_placeholder_replaced(self):
        self.assertEqual(sender.render_body("At {company}, {name}", self.recipient), "At Example Ltd, Hiring Team")

    def test_placeholders_not_substituted_twice(self):
        recipient = {"company": "Acme", "email": "a@b.com", "name": "{company} fan"}
        self.assertEqual(sender.render_body("{name} @ {company}", recipient), "{company} fan @ Acme")

    def test_unfilled_template_notes_detected(self):
        problems = sender.template_problems("Hi {company}\nMobile: [add your phone number]\nSee [1]")
        self.assertEqual(len(problems), 1)
        self.assertIn("[add your phone number]", problems[0])
        self.template_path.write_text("At {company}\nMobile: [add your phone number]", encoding="utf-8")
        self.write_csv([self.recipient])
        with self.assertRaisesRegex(ValueError, "Fix the email template"):
            sender.prepare(strict=True)

    # --- send log

    def test_duplicate_detection_from_sent_history_uses_email(self):
        self.write_log([
            {"company": "EXAMPLE LTD", "email": "JOBS@example.com", "status": "sent"},
            {"company": "Other", "email": "x@example.com", "status": "failed"},
        ])
        sent = sender.load_sent_keys()
        self.assertIn("jobs@example.com", sent)
        self.assertNotIn("x@example.com", sent)

        self.write_csv([{"company": "Example (Pvt) Ltd", "email": "jobs@example.com"},
                        {"company": "Other", "email": "x@example.com"}])
        pending, already_sent, blocked = sender.split_recipients(sender.load_recipients())
        self.assertEqual([r["email"] for r in already_sent], ["jobs@example.com"])
        self.assertEqual([r["email"] for r in pending], ["x@example.com"])  # failed = retry allowed
        self.assertEqual(blocked, [])

    def test_uncertain_blocks_until_marked(self):
        self.write_log([{"company": "Acme", "email": "hr@acme.com", "status": "uncertain"}])
        self.write_csv([{"company": "Acme", "email": "hr@acme.com"}])
        self.assertEqual(len(sender.split_recipients(sender.load_recipients())[2]), 1)

        sender.mark("HR@acme.com", "not-sent")
        pending, _, blocked = sender.split_recipients(sender.load_recipients())
        self.assertEqual((len(pending), len(blocked)), (1, 0))

        sender.mark("hr@acme.com", "sent")
        self.assertIn("hr@acme.com", sender.load_sent_keys())

    def test_limit_applies_to_unsent_only(self):
        self.write_log([{"company": f"C{i}", "email": f"a{i}@x.com", "status": "sent"} for i in range(5)])
        self.write_csv([{"company": f"C{i}", "email": f"a{i}@x.com"} for i in range(7)])
        with patch.dict(os.environ, {"MAX_RECIPIENTS": "2"}):
            pending, already_sent, _ = sender.split_recipients(sender.load_recipients())
        self.assertEqual((len(pending), len(already_sent)), (2, 5))
        with patch.dict(os.environ, {"MAX_RECIPIENTS": "1"}):
            with self.assertRaisesRegex(ValueError, "limited to 1"):
                sender.split_recipients(sender.load_recipients())

    # --- attachment

    def test_attachment_is_pdf_and_attached(self):
        sender.validate_attachment()
        message = sender.make_message(self.recipient, "At {company}")
        sender.check_message(message)
        attachment = next(message.iter_attachments())
        self.assertIsInstance(message, EmailMessage)
        self.assertEqual(attachment.get_content_type(), "application/pdf")
        self.assertEqual(attachment.get_filename(), "cv.pdf")
        self.assertEqual(attachment.get_payload(decode=True), self.pdf_path.read_bytes())

    def test_non_pdf_rejected(self):
        self.pdf_path.write_bytes(b"not a pdf")
        with self.assertRaisesRegex(ValueError, "valid PDF"):
            sender.validate_attachment()

    # --- send loop

    def run_send(self, execute_side_effect):
        service = MagicMock()
        service.users().messages().send().execute.side_effect = execute_side_effect
        with patch.object(sender, "gmail_service", return_value=service), \
                patch("builtins.input", return_value=sender.CONFIRMATION_PHRASE), \
                patch("builtins.print"):
            sender.send()
        return {row["email"]: row["status"] for row in sender.read_log()}

    def test_send_logs_each_success(self):
        self.write_csv([{"company": "A", "email": "a@x.com"}, {"company": "B", "email": "b@x.com"}])
        statuses = self.run_send([{"id": "1"}, {"id": "2"}])
        self.assertEqual(statuses, {"a@x.com": "sent", "b@x.com": "sent"})

    def test_send_stops_on_errors_and_classifies_them(self):
        self.write_csv([{"company": "A", "email": "a@x.com"}, {"company": "B", "email": "b@x.com"}])
        rejected = HttpError(MagicMock(status=400), b"bad request")
        statuses = self.run_send([{"id": "1"}, rejected])
        self.assertEqual(statuses, {"a@x.com": "sent", "b@x.com": "failed"})

        self.log_path.unlink()
        statuses = self.run_send([TimeoutError("timed out")])
        self.assertEqual(statuses, {"a@x.com": "uncertain"})

    def test_cancelled_confirmation_sends_nothing(self):
        self.write_csv([self.recipient])
        service = MagicMock()
        with patch.object(sender, "gmail_service", return_value=service), \
                patch("builtins.input", return_value="no"), patch("builtins.print"):
            sender.send()
        service.users().messages().send().execute.assert_not_called()
        self.assertFalse(self.log_path.exists() and sender.read_log())


if __name__ == "__main__":
    unittest.main()
