# Gmail Internship Application Sender

This version does **not** use AI. You write one fixed email, add recipients (up to 50 unsent per run) to a CSV, attach one CV PDF, then run the sender.

## 1. Requirements
- Windows + Python 3.12
- Gmail account
- Google Cloud OAuth Desktop credentials for Gmail API
- Your CV as a PDF

## 2. Install
Open PowerShell in this folder:

```powershell
py -3.12 -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

## 3. Enable Gmail API and create OAuth credentials
1. Open https://console.cloud.google.com/
2. Create/select a Google Cloud project.
3. Enable **Gmail API**.
4. Configure the OAuth consent screen / Google Auth Platform. Choose **External** for a personal Gmail account (if prompted), keep **Publishing status** as Testing while developing, and add the exact Google account you will authorize as a **Test user**.
5. Create an OAuth Client ID and choose **Desktop app**.
6. Download the JSON file and save it in this folder as `credentials.json`.
7. If you get `Error 403: access_denied` saying only developer-approved testers can use the app, your signed-in account is not in the OAuth app's test-user list (or you signed into a different Google account). In Google Cloud Console, open Google Auth Platform → Audience → Test users, add the account, save, wait briefly for the change to propagate, then retry. Do not try to bypass Google's restriction.
8. Run `python sender.py auth` and sign in with that same test account.

Official Google guide: https://developers.google.com/workspace/gmail/api/quickstart/python

The app requests only the Gmail `gmail.send` permission. Keep `credentials.json`, `token.json`, and `.env` private; they are excluded by `.gitignore`. The token may include a refresh token and should be treated like a password. If credentials or tokens are exposed, delete/revoke them in Google Account security and Google Cloud, then create fresh credentials and authenticate again. Gmail's `gmail.send` is a restricted scope; production deployment or broad use may require Google verification. This personal local app does not claim verified production status.

## 4. Add your CV
Put your PDF here:

`attachments/cv.pdf`

## 5. Write the fixed email
Edit `email_template.txt`. You can use these placeholders:
- `{name}` recipient name, if supplied
- `{company}` company name

Example:
`Dear {name},`
If no name is supplied, the program uses `Dear Hiring Team,`.

The subject line is set by `EMAIL_SUBJECT` in `.env` and supports the same placeholders.

Fill in every `[add ...]` note (phone, email, LinkedIn) or delete that line. `dry-run` and `send` refuse to run while any are left; `preview` shows a warning.

## 6. Add recipients
Copy `data/recipients.example.csv` to `data/recipients.csv` and edit it. Example:

```csv
company,email,name
Example Company,careers@example.com,Recruitment Team
Another Company,hr@example.com,
```

You can keep adding rows to the same file: addresses already sent to are skipped, and the 50 limit only counts unsent rows. Each email address may appear only once. If Excel is used, save as **CSV UTF-8**.

Use only verified, publicly listed recruitment contacts or addresses that have invited applications. Do not guess addresses. Check whether the organisation requires applications through an online portal instead.

## 7. Preview before sending
```powershell
python sender.py preview
```
Preview shows each recipient's status (ready / already sent / needs review) and every unsent message and the CV filename. It does not connect to Gmail.

## 8. Run local dry-run checks
```powershell
python -m unittest discover -s tests -v
python sender.py dry-run
```
These commands do not send email. Dry-run checks the CSV, duplicate history, template placeholders and `[add ...]` notes, and that the attached file is a PDF. The tests use a temporary mock PDF.

## 9. Send
```powershell
python sender.py send
```

The program shows the recipient list and asks you to type exactly:

`SEND THESE APPLICATIONS`

It signs in to Gmail and builds every message before asking, so problems show up before anything is sent. It then sends separate one-to-one emails, each with the same CV attachment. It does not expose the other recipients to each other.

Close `data/sent_log.csv` in Excel before sending; the sender refuses to start while the log is locked. Press Ctrl+C to stop; messages already sent stay recorded.

## 10. Prevent duplicate sending
Every attempt is recorded in `data/sent_log.csv`. On later runs, any email address that was sent to before is skipped, even when it is listed under a different company name. Do not delete this file unless you intentionally want to reset the history.

The batch stops at the first error:
- `failed`: Gmail rejected the message, so nothing was sent. The next run retries it.
- `uncertain`: a network error or interruption, so the message may have gone out. That address shows as **NEEDS REVIEW** until you check Gmail Sent and record the result:

```powershell
python sender.py mark hr@example.com sent       # it is in Gmail Sent
python sender.py mark hr@example.com not-sent   # it is not; allow a retry
```

## Important
- At most 50 unsent recipients per run. Set `MAX_RECIPIENTS` in `.env` to a value from 1 to 50; values above 50 are rejected.
- It waits `SEND_DELAY_SECONDS` (default 12) between messages.
- Gmail sending limits and anti-abuse checks still apply. Do not use this to evade limits or send unsolicited repeated messages.
- If Gmail reports a quota, spam, or abuse warning, stop.
- A successful Gmail API response means Gmail accepted the message for sending; it does not guarantee the recipient received or read it.
