"""Coordinate the operator-approved workflow over a saved batch."""

import json
import os
import shlex
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from pydantic import ValidationError

from .credentials import NAMES, credential, setup
from .haiku import Haiku
from .models import Inquiry
from .report import write_report
from .service import (
    AlertSkipped,
    FollowUpError,
    alert_payload,
    classify_batch,
    create_follow_up,
    send_alert,
    triage_credential_rejected,
    webhook_sender,
)
from .store import Store

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"
DEFAULT_DB = Path("runs/triage.sqlite")
DEFAULT_REPORT = Path("runs/report.html")


def load_inquiries(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        raise ValueError(f"{str(path)!r}: cannot read input file.") from None
    except UnicodeError:
        raise ValueError(f"{str(path)!r}: save the input as UTF-8.") from None
    except json.JSONDecodeError as exc:
        raise ValueError(f"{str(path)!r}: invalid JSON at line {exc.lineno}, column {exc.colno}.") from None
    except (ValueError, RecursionError):
        raise ValueError(f"{str(path)!r}: JSON contains an oversized number or excessive nesting.") from None

    example = "See fixtures/inquiries.json for the expected fields."
    if not isinstance(data, list) or not data:
        raise ValueError(f"{str(path)!r}: expected a nonempty JSON array. {example}")

    inquiries = []
    first_index = {}
    errors = []
    for index, row in enumerate(data):
        location = f"$[{index}]"
        try:
            inquiry = Inquiry.model_validate(row)
        except ValidationError as exc:
            for problem in exc.errors(include_input=False, include_context=False, include_url=False):
                field = next(iter(problem["loc"]), None)
                label = f"{location}.{field}" if field in Inquiry.model_fields else location
                errors.append(f"{label}: {problem['type']}")
            continue
        if not -(2**63) <= inquiry.id < 2**63:
            errors.append(f"{location}.id: expected a signed 64-bit integer")
        if inquiry.id in first_index:
            errors.append(f"{location}.id: duplicates $[{first_index[inquiry.id]}].id")
        first_index.setdefault(inquiry.id, index)
        for field in Inquiry.model_fields:
            if field == "id":
                continue
            try:
                getattr(inquiry, field).encode("utf-8")
            except UnicodeError:
                errors.append(f"{location}.{field}: invalid Unicode text")
        inquiries.append(inquiry)
    if errors:
        raise ValueError(f"{str(path)!r}:\n" + "\n".join(errors) + f"\n{example}")
    return inquiries


def prompt(message):
    if not sys.stdin.isatty():
        return ""
    try:
        return input(message).strip()
    except EOFError:
        return ""


def credentials_for(*names):
    values = {name: credential(name) for name in names}
    missing = [name for name, value in values.items() if not (value or "").strip()]
    if missing and prompt(f"Missing {', '.join(missing)}. Open hidden setup? [y/N] ").lower() == "y":
        setup()
        values = {name: credential(name) for name in names}
        missing = [name for name, value in values.items() if not (value or "").strip()]
    if missing:
        blank = [name for name in missing if name in os.environ]
        advice = (f" Replace or unset the blank environment overrides: {', '.join(blank)}."
                  if blank else "")
        raise ValueError(
            f"Set {', '.join(missing)} in the environment or run python -m lead_triage setup." + advice
        )
    return values


def approved_delivery(store, batch, rows, deliver):
    planned = []
    unsuccessful = False
    for row in rows:
        if row["plan"] == row["alert_status"] == "planned":
            inquiry_id = row["inquiry_id"]
            try:
                alert_payload(store, batch, inquiry_id)
            except AlertSkipped as exc:
                print(f"Skipped #{inquiry_id}: {exc}")
                unsuccessful = True
            else:
                planned.append(inquiry_id)

    ids = ", ".join(f"#{inquiry_id}" for inquiry_id in planned)
    print(f"Batch {batch}: {len(planned)} planned hot alerts" + (f" ({ids})." if ids else "."))
    if not planned:
        return unsuccessful
    channel = prompt("Enter the webhook's intended Slack channel (blank to skip): ")
    if not channel:
        print("Slack sends declined.")
        return unsuccessful

    try:
        deliver = deliver or configured_webhook(credentials_for("SLACK_WEBHOOK_URL"))
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return True
    except OSError:
        print("Could not read or save Slack credentials. Check local setup and resume.",
              file=sys.stderr)
        return True
    if prompt(f"Confirm the webhook points to the channel you entered and approve "
              f"{len(planned)} sends ({ids})? [y/N] ").lower() != "y":
        print("Slack sends declined.")
        return unsuccessful
    for inquiry_id in planned:
        try:
            status = send_alert(store, batch, inquiry_id, deliver)
        except AlertSkipped as exc:
            print(f"Skipped #{inquiry_id}: {exc}")
            unsuccessful = True
        else:
            print(f"Alert for #{inquiry_id}: {status}")
            unsuccessful |= status != "sent"
    return unsuccessful


def configured_webhook(values):
    try:
        return webhook_sender(values["SLACK_WEBHOOK_URL"])
    except ValueError:
        raise ValueError("Set SLACK_WEBHOOK_URL to the approved HTTPS webhook.") from None


def save_drafts(store, batch, model):
    # The row's own delivery status is independent of follow-up eligibility.
    # A resend can become suppressed when its original is attempted later.
    pending = [
        row["inquiry_id"] for row in store.rows(batch)
        if row["plan"] == "planned" and not row["original_delivery"] and not row["follow_up"]
    ]
    if not pending:
        return False
    if model is None:
        credentials_for("ANTHROPIC_API_KEY")
        model = Haiku()
    unsuccessful = False
    for inquiry_id in pending:
        try:
            create_follow_up(store, batch, inquiry_id, model.follow_up)
        except FollowUpError as exc:
            error = str(exc)
        except sqlite3.Error:
            error = "Could not save sales follow-up."
        else:
            print(f"Saved follow-up for #{inquiry_id}.")
            continue
        store.save_follow_up_error(batch, inquiry_id, error)
        print(f"Follow-up for #{inquiry_id}: {error}")
        unsuccessful = True
    return unsuccessful


def input_source(source):
    if source is not None:
        return source
    print("Schema example: fixtures/inquiries.json")
    answer = prompt("Enter a JSON file path, or type 'sample' to use the fictional inquiries: ")
    if answer == "sample":
        return FIXTURES / "inquiries.json"
    if answer:
        try:
            return Path(answer).expanduser()
        except RuntimeError:
            raise ValueError("Could not expand the input path. Enter a full path or pass --input PATH.") from None
    raise ValueError("No inquiry file selected. Pass --input PATH or choose the fictional sample.")


def finish_batch(store, db, batch, model, deliver):
    try:
        rows = store.rows(batch)
        unsuccessful = any(row["error"] for row in rows)
        if triage_credential_rejected(store, batch):
            print("Anthropic rejected the triage credential (HTTP 401). Update ANTHROPIC_API_KEY "
                  "in the environment or run python -m lead_triage setup. "
                  "Slack sends are blocked for this batch.")
        else:
            unsuccessful |= approved_delivery(store, batch, rows, deliver)
        unsuccessful |= save_drafts(store, batch, model)
        return int(unsuccessful)
    finally:
        report_name = DEFAULT_REPORT.name if db.name == DEFAULT_DB.name else f"{db.name}.report.html"
        output = db.with_name(report_name)
        resume = shlex.join(["python", "-m", "lead_triage", "--db", str(db.absolute()),
                             "run", "--batch", str(batch)])
        print(f"Resume with: {resume}")
        write_report(store, batch, output)
        print(f"Report for batch {batch}: {output}")


def run_guided(db, source, batch):
    model = deliver = None
    try:
        if batch is None:
            inquiries = load_inquiries(input_source(source))
            deliver = configured_webhook(credentials_for(*NAMES))
            model = Haiku()
        elif not db.is_file():
            raise ValueError("No saved batch database. Pass the original database path with --db.")

        store = Store(db)
        with closing(store.db):
            if batch is None:
                batch = classify_batch(store, inquiries, model.classify)
            else:
                batch = store.resolve_batch(batch)
            return finish_batch(store, db, batch, model, deliver)
    except KeyboardInterrupt:
        print("Run cancelled.", file=sys.stderr)
        return 1
