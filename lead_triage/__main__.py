import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from .credentials import credential, setup
from .guided import DEFAULT_DB, FIXTURES, run_guided
from .haiku import Haiku
from .models import Decision, Inquiry
from .report import write_report
from .service import AlertSkipped, classify_batch, create_follow_up, saved_hot, send_alert, webhook_sender
from .store import Store

def summarize(store, batch, *, evaluate=False):
    rows = store.rows(batch)
    print(f"Batch {batch}: {len(rows)} inquiries")
    for status in ("planned", "suppressed", "manual review", "sent", "unconfirmed", "failed"):
        ids = ", ".join(f"#{row['inquiry_id']}" for row in rows if row["alert_status"] == status)
        print(f"{status.title()} notifications: {ids or 'none'}")
    errors = [row["inquiry_id"] for row in rows if row["error"]]
    print(f"Triage errors: {errors or 'none'}")
    if not evaluate:
        return bool(errors)

    # Reference labels are eval-only and are read after the batch is saved.
    labels = json.loads((FIXTURES / "reference-labels.json").read_text(encoding="utf-8"))
    categories = {
        str(row["inquiry_id"]): Decision.model_validate_json(row["decision"]).category
        for row in rows if row["decision"]
    }
    mismatches = 0
    for inquiry_id, expected in labels.items():
        actual = categories.get(inquiry_id, "triage error or missing")
        if actual != expected:
            mismatches += 1
            print(f"Mismatch #{inquiry_id}: expected {expected}, got {actual}")
    print(f"Reference agreement: {len(labels) - mismatches}/{len(labels)}")
    if not mismatches:
        print("Mismatches: none")
    tokens_in = sum(row["input_tokens"] for row in rows)
    tokens_out = sum(row["output_tokens"] for row in rows)
    cost = (tokens_in + 5 * tokens_out) / 1_000_000 * 100 / len(rows)
    print(f"Measured triage tokens: {tokens_in} input, {tokens_out} output")
    print(f"Estimated measured triage cost per 100 submissions: ${cost:.4f} USD")
    if errors:
        print("Requests without reported usage are excluded from measured tokens.")
    return bool(mismatches or errors)


def parse_args(argv):
    parser = argparse.ArgumentParser(description="Review VertoDigital contact-form inquiries")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("setup", help="Configure credentials in the local .env.local file")
    guided = commands.add_parser("run", help="Guide triage, alert approval, drafts, and reporting")
    source = guided.add_mutually_exclusive_group()
    source.add_argument("--input", type=Path, help="JSON array of inquiries, like fixtures/inquiries.json")
    source.add_argument("--batch", type=int, help="Resume a completed batch")
    triage = commands.add_parser("triage", help="Classify a batch and plan alerts without sending")
    triage.add_argument("--input", type=Path, default=FIXTURES / "inquiries.json")
    commands.add_parser("eval", help="Classify all 12 fixtures and score the reference labels")
    report = commands.add_parser("report", help="Generate HTML from saved results")
    report.add_argument("--output", type=Path, default=Path("runs/report.html"))
    follow = commands.add_parser("follow-up", help="Generate and save one sales follow-up")
    follow.add_argument("id", type=int)
    demo = commands.add_parser("demo-alert", help="Send one explicit alert for saved inquiry #1")
    notify = commands.add_parser("notify", help="Send eligible hot alerts from a saved batch")
    notify.add_argument("--batch", type=int, required=True)
    mode = notify.add_mutually_exclusive_group(required=True)
    mode.add_argument("--id", type=int, help="Send one alert by inquiry ID")
    mode.add_argument("--all", action="store_true", help="Send all eligible alerts")
    for command in (report, follow, demo):
        command.add_argument("--batch", type=int, help="Defaults to the latest completed batch")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        if args.command == "setup":
            return setup()
        if args.command == "run":
            return run_guided(args.db, args.input, args.batch)
        store = Store(args.db)
        with closing(store.db):
            return run(args, store)
    except ValidationError:
        print("Input or saved data failed validation.", file=sys.stderr)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
    except (OSError, sqlite3.Error) as exc:
        print(f"Local operation failed ({type(exc).__name__}).", file=sys.stderr)
    return 1


def run(args, store):
    if args.command in {"triage", "eval"}:
        evaluate = args.command == "eval"
        source = FIXTURES / "inquiries.json" if evaluate else args.input
        inquiries = TypeAdapter(list[Inquiry]).validate_json(source.read_bytes())
        batch = classify_batch(store, inquiries, Haiku().classify)
        return int(summarize(store, batch, evaluate=evaluate))

    batch = store.resolve_batch(args.batch)
    if args.command == "report":
        write_report(store, batch, args.output)
        print(f"Report for batch {batch}: {args.output}")
    elif args.command == "follow-up":
        saved_hot(store, batch, args.id)
        tokens_in, tokens_out = create_follow_up(store, batch, args.id, Haiku().follow_up)
        print(f"Saved follow-up for #{args.id}: {tokens_in} input, {tokens_out} output tokens")
    elif args.command == "demo-alert":
        return notify_alerts(store, batch, [1])
    elif args.all:
        inquiry_ids = [
            row["inquiry_id"] for row in store.rows(batch)
            if row["plan"] == row["alert_status"] == "planned"
        ]
        return notify_alerts(store, batch, inquiry_ids, bulk=True)
    else:
        return notify_alerts(store, batch, [args.id])
    return 0


def notify_alerts(store, batch, inquiry_ids, *, bulk=False):
    if not inquiry_ids:
        print(f"No eligible planned alerts in batch {batch}.")
        return 0

    deliver = webhook_sender(credential("SLACK_WEBHOOK_URL"))
    unsuccessful = False
    for inquiry_id in inquiry_ids:
        try:
            status = send_alert(store, batch, inquiry_id, deliver)
        except AlertSkipped as exc:
            print(f"Skipped #{inquiry_id}: {exc}")
            unsuccessful |= not bulk
        else:
            print(f"Alert for #{inquiry_id}: {status}")
            unsuccessful |= status != "sent"
    return int(unsuccessful)


if __name__ == "__main__":
    sys.exit(main())
