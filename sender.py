"""Send one fixed internship application email, one-to-one, to a small batch of recipients via the Gmail API."""

import argparse
import base64
import csv
import os
import re
import sys
import time
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path

from dotenv import load_dotenv
from email_validator import EmailNotValidError, validate_email
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")

SCOPES = ["https://www.googleapis.com/auth/gmail.send"]
CREDS_FILE = ROOT / os.getenv("GOOGLE_CREDENTIALS_FILE", "credentials.json")
TOKEN_FILE = ROOT / os.getenv("GOOGLE_TOKEN_FILE", "token.json")
CV_FILE = ROOT / os.getenv("CV_PATH", "attachments/cv.pdf")
CSV_FILE = ROOT / os.getenv("RECIPIENTS_CSV", "data/recipients.csv")
TEMPLATE_FILE = ROOT / os.getenv("EMAIL_TEMPLATE", "email_template.txt")
LOG_FILE = ROOT / os.getenv("SENT_LOG", "data/sent_log.csv")
SUBJECT_TEMPLATE = os.getenv("EMAIL_SUBJECT", "Application for Network Systems Internship - {company}")

HARD_MAX_RECIPIENTS = 50
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024  # Gmail caps messages at 25 MB; base64 adds ~33%.
CONFIRMATION_PHRASE = "SEND THESE APPLICATIONS"
LOG_FIELDS = ["timestamp_utc", "company", "email", "status", "gmail_message_id", "error"]

PLACEHOLDER_RE = re.compile(r"\{(company|name)\}")
# Catches leftover template notes such as "[add your phone number]" or "[insert LinkedIn URL]".
UNFILLED_NOTE_RE = re.compile(r"\[(?:add|insert|your|todo)\b[^\]]*\]", re.IGNORECASE)


# ---------------------------------------------------------------- settings

def _int_setting(name, default, minimum, maximum=None):
    raw = (os.getenv(name) or "").strip() or str(default)
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{name} in .env must be a whole number, got {raw!r}.") from None
    if value < minimum or (maximum is not None and value > maximum):
        upper = f" and {maximum}" if maximum is not None else ""
        raise ValueError(f"{name} must be at least {minimum}{upper}; got {value}.")
    return value


def max_recipients():
    return _int_setting("MAX_RECIPIENTS", HARD_MAX_RECIPIENTS, 1, HARD_MAX_RECIPIENTS)


def send_delay():
    return _int_setting("SEND_DELAY_SECONDS", 12, 0)


# ---------------------------------------------------------------- gmail auth

def gmail_service():
    credentials = None
    if TOKEN_FILE.exists():
        try:
            credentials = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)
        except (ValueError, KeyError):
            print(f"Saved token {TOKEN_FILE.name} is unreadable; signing in again.")
            credentials = None

    if credentials and credentials.expired and credentials.refresh_token:
        try:
            credentials.refresh(Request())
            TOKEN_FILE.write_text(credentials.to_json(), encoding="utf-8")
        except RefreshError:
            print("Google rejected the saved token (expired or revoked); signing in again.")
            credentials = None

    if not credentials or not credentials.valid:
        if not CREDS_FILE.exists():
            raise FileNotFoundError(
                f"OAuth credentials missing: {CREDS_FILE}\n"
                "Download a Google OAuth Desktop credentials JSON and save it as credentials.json."
            )
        flow = InstalledAppFlow.from_client_secrets_file(str(CREDS_FILE), SCOPES)
        credentials = flow.run_local_server(port=0)
        TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        TOKEN_FILE.write_text(credentials.to_json(), encoding="utf-8")

    return build("gmail", "v1", credentials=credentials, cache_discovery=False)


# ---------------------------------------------------------------- inputs

def email_key(email):
    return email.strip().casefold()


def load_recipients():
    """Read and validate the recipients CSV. Does not apply the per-run limit (see split_recipients)."""
    if not CSV_FILE.exists():
        raise FileNotFoundError(
            f"Recipients CSV not found: {CSV_FILE}\n"
            "Copy data/recipients.example.csv to data/recipients.csv and edit it."
        )

    try:
        with CSV_FILE.open("r", encoding="utf-8-sig", newline="") as file:
            reader = csv.reader(file)
            header = next(reader, None)
            body = list(reader)
    except UnicodeDecodeError:
        raise ValueError(
            f"{CSV_FILE.name} is not UTF-8. In Excel use 'Save As' -> 'CSV UTF-8 (Comma delimited)'."
        ) from None

    if not header:
        raise ValueError("The recipients CSV is empty.")
    columns = [column.strip().casefold() for column in header]
    if not {"company", "email"}.issubset(columns):
        raise ValueError("The recipients CSV must have a header row with company and email columns (name is optional).")

    clean = []
    seen = {}
    for row_number, values in enumerate(body, start=2):
        row = {column: (value or "").strip() for column, value in zip(columns, values)}
        company, email, name = row.get("company", ""), row.get("email", ""), row.get("name", "")
        if not any(row.values()):
            continue  # blank line, e.g. trailing ",," rows from Excel
        if not company or not email:
            raise ValueError(f"CSV row {row_number}: company and email are required.")
        try:
            email = validate_email(email, check_deliverability=False).normalized
        except EmailNotValidError as error:
            raise ValueError(f"CSV row {row_number}: invalid email address {email!r}: {error}") from None
        key = email_key(email)
        if key in seen:
            raise ValueError(f"CSV row {row_number}: {email} is already listed on row {seen[key]}.")
        seen[key] = row_number
        clean.append({"company": company, "email": email, "name": name})

    if not clean:
        raise ValueError("The recipients CSV has no recipients.")
    return clean


def load_template():
    if not TEMPLATE_FILE.exists():
        raise FileNotFoundError(f"Email template not found: {TEMPLATE_FILE}")
    template = TEMPLATE_FILE.read_text(encoding="utf-8").strip()
    if not template or "{company}" not in template:
        raise ValueError("Email template must be non-empty and contain the {company} placeholder.")
    return template


def template_problems(template):
    """Return template/subject issues that must be fixed before anything is sent."""
    return [
        f"Unfilled note in template: {match.group(0)}"
        for match in UNFILLED_NOTE_RE.finditer(template + "\n" + SUBJECT_TEMPLATE)
    ]


def validate_attachment():
    if not CV_FILE.is_file():
        raise FileNotFoundError(f"CV PDF not found: {CV_FILE}")
    if CV_FILE.suffix.lower() != ".pdf":
        raise ValueError("CV attachment must be a PDF file.")
    size = CV_FILE.stat().st_size
    if size > MAX_ATTACHMENT_BYTES:
        raise ValueError(f"CV is {size / 1_048_576:.1f} MB; keep it under {MAX_ATTACHMENT_BYTES // 1_048_576} MB.")
    with CV_FILE.open("rb") as file:
        if size == 0 or file.read(5) != b"%PDF-":
            raise ValueError(f"CV attachment does not look like a valid PDF: {CV_FILE}")


# ---------------------------------------------------------------- send log

def read_log():
    if not LOG_FILE.exists():
        return []
    with LOG_FILE.open("r", encoding="utf-8", newline="") as file:
        return list(csv.DictReader(file))


def log_state():
    """Return (sent, blocked): email keys confirmed sent, and keys whose latest attempt is unresolved.

    A key is "sent" if it was ever sent, so it is never emailed twice. A key is "blocked" when its
    most recent entry is "uncertain" (Gmail may or may not have accepted it) until resolved with
    the `mark` command. "failed" means Gmail definitely rejected it, so a retry is allowed.
    """
    sent, latest = set(), {}
    for row in read_log():
        key = email_key(row.get("email") or "")
        if not key:
            continue
        status = row.get("status")
        latest[key] = status
        if status == "sent":
            sent.add(key)
    blocked = {key for key, status in latest.items() if status == "uncertain" and key not in sent}
    return sent, blocked


def load_sent_keys():
    return log_state()[0]


def log_result(recipient, status, message_id="", error=""):
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    exists = LOG_FILE.exists() and LOG_FILE.stat().st_size > 0
    with LOG_FILE.open("a", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=LOG_FIELDS)
        if not exists:
            writer.writeheader()
        writer.writerow({
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "company": recipient["company"],
            "email": recipient["email"],
            "status": status,
            "gmail_message_id": message_id,
            "error": error,
        })


def ensure_log_writable():
    """Fail before sending if the log is locked (e.g. open in Excel), rather than after an email has gone out."""
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    try:
        with LOG_FILE.open("a", encoding="utf-8", newline=""):
            pass
    except PermissionError:
        raise PermissionError(f"Cannot write {LOG_FILE}. Close it in Excel or any other program and retry.") from None


def split_recipients(recipients):
    """Split into (pending, already_sent, blocked) and enforce the per-run limit on pending."""
    sent, blocked_keys = log_state()
    pending, already_sent, blocked = [], [], []
    for recipient in recipients:
        key = email_key(recipient["email"])
        if key in sent:
            already_sent.append(recipient)
        elif key in blocked_keys:
            blocked.append(recipient)
        else:
            pending.append(recipient)
    limit = max_recipients()
    if len(pending) > limit:
        raise ValueError(
            f"{len(pending)} unsent recipients, but each run is limited to {limit}. "
            "Move some rows to a later batch."
        )
    return pending, already_sent, blocked


# ---------------------------------------------------------------- messages

def render(text, recipient):
    values = {"company": recipient["company"], "name": recipient["name"] or "Hiring Team"}
    return PLACEHOLDER_RE.sub(lambda match: values[match.group(1)], text)


def render_body(template, recipient):
    return render(template, recipient)


def make_message(recipient, template):
    validate_attachment()
    message = EmailMessage()
    message["To"] = recipient["email"]
    message["Subject"] = render(SUBJECT_TEMPLATE, recipient)
    message.set_content(render_body(template, recipient))
    message.add_attachment(
        CV_FILE.read_bytes(),
        maintype="application",
        subtype="pdf",
        filename=CV_FILE.name,
    )
    return message


def check_message(message):
    attachments = list(message.iter_attachments())
    if len(attachments) != 1 or attachments[0].get_content_type() != "application/pdf":
        raise ValueError("Attachment validation failed.")
    text = message["Subject"] + "\n" + message.get_body().get_content()
    leftover = PLACEHOLDER_RE.search(text)
    if leftover:
        raise ValueError(f"Unexpanded {leftover.group(0)} placeholder remains in message to {message['To']}.")


def prepare(strict):
    """Load and validate everything. With strict=True, template problems are errors instead of warnings."""
    recipients = load_recipients()
    template = load_template()
    validate_attachment()
    problems = template_problems(template)
    if problems and strict:
        raise ValueError(
            "Fix the email template before sending:\n  " + "\n  ".join(problems)
            + f"\n(edit {TEMPLATE_FILE.name}, or remove those lines)"
        )
    for problem in problems:
        print(f"WARNING: {problem}")
    pending, already_sent, blocked = split_recipients(recipients)
    return template, pending, already_sent, blocked


def print_summary(pending, already_sent, blocked):
    print(f"\nRecipients in CSV: {len(pending) + len(already_sent) + len(blocked)}"
          f"  (ready: {len(pending)}, already sent: {len(already_sent)}, needs review: {len(blocked)})")
    for item in pending:
        print(f"  READY         {item['company']} | {item['email']}")
    for item in blocked:
        print(f"  NEEDS REVIEW  {item['company']} | {item['email']}  (last attempt uncertain)")
    for item in already_sent:
        print(f"  ALREADY SENT  {item['company']} | {item['email']}")
    if blocked:
        print("\nFor each NEEDS REVIEW address, check Gmail Sent, then run one of:\n"
              "  python sender.py mark <email> sent       (it was delivered to Sent)\n"
              "  python sender.py mark <email> not-sent   (it is not in Sent; allow a retry)")


# ---------------------------------------------------------------- commands

def preview():
    template, pending, already_sent, blocked = prepare(strict=False)
    print_summary(pending, already_sent, blocked)
    for item in pending:
        message = make_message(item, template)
        print(f"\n--- EMAIL PREVIEW: {item['company']} ---")
        print("To:", item["email"])
        print("Subject:", message["Subject"])
        print(message.get_body().get_content())
        print(f"Attachment: {CV_FILE.name} ({CV_FILE.stat().st_size} bytes)")
    print("\nNo email has been sent.")


def dry_run():
    template, pending, already_sent, blocked = prepare(strict=True)
    for recipient in pending:
        message = make_message(recipient, template)
        check_message(message)
        print(f"DRY RUN OK: {recipient['company']} -> {recipient['email']} | {CV_FILE.name}")
    print(f"Dry run complete: {len(pending)} message(s) validated, {len(already_sent)} already sent, "
          f"{len(blocked)} need review; no email sent.")


def send():
    template, pending, already_sent, blocked = prepare(strict=True)
    delay = send_delay()
    ensure_log_writable()
    print_summary(pending, already_sent, blocked)
    if not pending:
        print("\nNothing to send.")
        return

    # Build every message up front so a bad row fails before anything is sent.
    outgoing = []
    for recipient in pending:
        message = make_message(recipient, template)
        check_message(message)
        outgoing.append((recipient, base64.urlsafe_b64encode(message.as_bytes()).decode("ascii")))

    # Authenticate before confirmation so a sign-in problem never interrupts a batch.
    service = gmail_service()

    print(f"\nThis will send {len(outgoing)} separate emails with {CV_FILE.name} attached, "
          f"{delay} seconds apart. Each recipient sees only their own address.")
    confirmation = input(f"Type {CONFIRMATION_PHRASE} to continue: ")
    if confirmation.strip() != CONFIRMATION_PHRASE:
        print("Cancelled. Nothing was sent.")
        return

    sent_count = 0
    for index, (recipient, raw) in enumerate(outgoing):
        label = f"{recipient['company']} ({recipient['email']})"
        try:
            result = service.users().messages().send(userId="me", body={"raw": raw}).execute()
        except HttpError as error:
            # Gmail answered with an error. 4xx means it refused the message, so nothing was sent.
            # 5xx is ambiguous, so treat it as uncertain.
            status = getattr(error.resp, "status", 0)
            definite = 400 <= int(status) < 500
            log_result(recipient, "failed" if definite else "uncertain", error=f"HTTP {status}: {error}")
            print(f"STOPPED at {label}: Gmail returned HTTP {status}: {error}")
            if int(status) == 429 or "quota" in str(error).lower() or "limit" in str(error).lower():
                print("This looks like a Gmail sending limit. Wait at least 24 hours before sending more.")
            break
        except KeyboardInterrupt:
            log_result(recipient, "uncertain", error="Interrupted by user during send")
            print(f"\nINTERRUPTED while sending to {label}. Check Gmail Sent, then use the 'mark' command.")
            break
        except Exception as error:
            # Network errors can happen after Gmail accepted the message; never assume it is safe to retry.
            log_result(recipient, "uncertain", error=str(error))
            print(f"STOPPED at {label}: {error}")
            print("Check Gmail Sent, then use the 'mark' command before trying again.")
            break

        message_id = result.get("id", "")
        try:
            log_result(recipient, "sent", message_id)
        except OSError as error:
            print(f"SENT to {label} (Gmail id {message_id}) but could NOT record it in {LOG_FILE}: {error}\n"
                  f"Run: python sender.py mark {recipient['email']} sent   before sending again.")
            raise SystemExit(1)
        sent_count += 1
        print(f"SENT {index + 1}/{len(outgoing)}: {label}")

        if index < len(outgoing) - 1:
            try:
                time.sleep(delay)
            except KeyboardInterrupt:
                print("\nStopped between messages. Everything sent so far is recorded; rerun to continue.")
                break

    print(f"\nFinished: {sent_count} of {len(outgoing)} sent. Check {LOG_FILE.name} and your Gmail Sent folder.")


def mark(email, outcome):
    """Record the operator's manual check of an uncertain send."""
    key = email_key(email)
    rows = [row for row in read_log() if email_key(row.get("email") or "") == key]
    if not rows:
        raise ValueError(f"{email} does not appear in {LOG_FILE.name}.")
    recipient = {"company": rows[-1]["company"], "email": rows[-1]["email"]}
    if outcome == "sent":
        log_result(recipient, "sent", error="Manually confirmed in Gmail Sent")
        print(f"Recorded {recipient['email']} as sent; it will not be emailed again.")
    else:
        log_result(recipient, "failed", error="Manually confirmed not sent")
        print(f"Recorded {recipient['email']} as not sent; the next run will retry it.")


def main():
    parser = argparse.ArgumentParser(description="Send a fixed internship application email to a small Gmail batch.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("auth", help="sign in to Gmail and save token.json")
    commands.add_parser("preview", help="show every unsent email (no Gmail connection)")
    commands.add_parser("dry-run", help="validate everything without sending")
    commands.add_parser("send", help="send the batch after confirmation")
    mark_parser = commands.add_parser("mark", help="resolve an uncertain send after checking Gmail Sent")
    mark_parser.add_argument("email")
    mark_parser.add_argument("outcome", choices=["sent", "not-sent"])
    args = parser.parse_args()

    try:
        if args.command == "auth":
            gmail_service()
            print("Gmail OAuth authentication completed.")
        elif args.command == "preview":
            preview()
        elif args.command == "dry-run":
            dry_run()
        elif args.command == "send":
            send()
        elif args.command == "mark":
            mark(args.email, args.outcome)
    except (FileNotFoundError, ValueError, RuntimeError, HttpError, OSError, csv.Error) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        raise SystemExit(1)
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        raise SystemExit(130)


if __name__ == "__main__":
    main()
