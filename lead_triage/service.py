import re
from urllib.error import HTTPError
from urllib.parse import urlsplit

from pydantic import ValidationError

from .http import post_json
from .models import Decision, FollowUp, Inquiry
from .slack import hot_alert_payload

EMAIL_ADDRESS = re.compile(r"[\w.!#$%&'*+/=?^`{|}~-]+@[\w-]+(?:\.[\w-]+)+")


class AlertSkipped(ValueError):
    """The saved alert cannot be sent."""


def validation_summary(exc):
    details = []
    for problem in exc.errors(include_url=False, include_context=False, include_input=False):
        location = problem["loc"]
        field = location[0] if location and location[0] in Decision.model_fields else "decision"
        error_type = problem["type"]
        if error_type == "triage_route":
            field = "category/destination"
        details.append(f"{field}: {error_type}")
    return ", ".join(dict.fromkeys(details))


def classify_batch(store, inquiries, classify):
    if not inquiries or len({inquiry.id for inquiry in inquiries}) != len(inquiries):
        raise ValueError("Supply at least one inquiry with unique IDs")
    batch = store.start_batch(inquiries)
    for inquiry in sorted(inquiries, key=lambda item: item.id):
        decision = error = None
        usage = (0, 0)
        try:
            reply = classify(inquiry)
            usage = (reply.input_tokens, reply.output_tokens)
            decision = Decision.model_validate_json(reply.text)
        except ValidationError as exc:
            error = f"Haiku returned an invalid triage decision ({validation_summary(exc)})."
        except HTTPError as exc:
            error = f"Haiku request returned HTTP {exc.code}."
        except Exception as exc:
            error = f"Haiku request or response failed ({type(exc).__name__})."
        store.record_result(batch, inquiry, decision, error, usage)
    store.finish_batch(batch)
    return batch


def saved_hot(store, batch, inquiry_id):
    row = next((row for row in store.rows(batch) if row["inquiry_id"] == inquiry_id), None)
    if row and row["decision"] and not row["error"]:
        decision = Decision.model_validate_json(row["decision"])
        if decision.category == "hot":
            return row, Inquiry.model_validate_json(row["inquiry"]), decision
    raise ValueError(f"Inquiry #{inquiry_id} requires a saved, validated hot decision")


def create_follow_up(store, batch, inquiry_id, generate):
    _, inquiry, decision = saved_hot(store, batch, inquiry_id)
    try:
        reply = generate(inquiry, decision)
        follow_up = FollowUp.model_validate_json(reply.text)
    except ValidationError:
        raise ValueError("Haiku returned an invalid sales follow-up") from None
    except Exception as exc:
        raise ValueError(f"Haiku follow-up request failed ({type(exc).__name__})") from None
    usage = (reply.input_tokens, reply.output_tokens)
    store.save_follow_up(batch, inquiry_id, follow_up, usage)
    return usage


def send_alert(store, batch, inquiry_id, deliver):
    with store.write():
        try:
            row, inquiry, decision = saved_hot(store, batch, inquiry_id)
        except ValidationError:
            raise AlertSkipped(f"Inquiry #{inquiry_id} has invalid saved data") from None
        except ValueError as exc:
            raise AlertSkipped(str(exc)) from None
        if row["plan"] != "planned" or row["alert_status"] != "planned":
            raise AlertSkipped(f"Alert for #{inquiry_id} is {row['alert_status']}")
        related = store.db.execute(
            """SELECT d.inquiry_id, d.status FROM deliveries d WHERE
               d.inquiry_id IN (SELECT original_id FROM results WHERE inquiry_id = ?)
               OR d.inquiry_id IN (SELECT inquiry_id FROM results WHERE original_id = ?)""",
            (inquiry_id, inquiry_id),
        ).fetchone()
        if related:
            raise AlertSkipped(f"Related alert #{related['inquiry_id']} is {related['status']}")
        outbound = f"{inquiry.company} {decision.reason}"
        normalized = " ".join(outbound.casefold().split())
        sentences = re.split(r"(?<=[.!?])\s+|\n+", inquiry.message)
        local_values = (
            " ".join(value.casefold().split())
            for value in (inquiry.email, inquiry.message, *sentences)
        )
        if EMAIL_ADDRESS.search(outbound) or any(value and value in normalized for value in local_values):
            raise AlertSkipped("Alert contains local inquiry text. Review the saved decision before sending.")
        payload = hot_alert_payload(inquiry.id, inquiry.company, decision.reason)
        store.db.execute(
            "INSERT INTO deliveries VALUES (?, ?, 'unconfirmed', ?)",
            (inquiry_id, batch, "Delivery was started. Confirm receipt before further action."),
        )

    # This commit precedes network I/O. Interruption leaves the durable unconfirmed row.
    try:
        deliver(payload)
    except HTTPError as exc:
        # A redirect, timeout, or server error can leave delivery uncertain.
        confirmed_rejection = 400 <= exc.code < 500 and exc.code != 408
        status = "failed" if confirmed_rejection else "unconfirmed"
        detail = f"Webhook returned HTTP {exc.code}. Manual review required."
    except Exception as exc:
        status = "unconfirmed"
        detail = f"Webhook outcome unknown ({type(exc).__name__}). Manual review required."
    else:
        status = "sent"
        detail = "Webhook accepted the alert."
    with store.write():
        store.db.execute(
            "UPDATE deliveries SET status = ?, detail = ? WHERE inquiry_id = ?",
            (status, detail, inquiry_id),
        )
    return status


def webhook_sender(url):
    parsed = urlsplit(url or "")
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Set SLACK_WEBHOOK_URL to the approved HTTPS webhook")
    # Only one POST, with redirects disabled by post_json.
    def deliver(payload):
        with post_json(url, payload, timeout=10):
            pass

    return deliver
