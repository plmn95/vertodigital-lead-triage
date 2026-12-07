from html import escape


def hot_alert_payload(inquiry_id, company, reason):
    header = f"Hot lead #{inquiry_id} · {company}"
    if len(header) > 150:
        header = header[:149] + "…"

    return {
        "text": escape(f"{header}\n{reason}", quote=False),
        "mrkdwn": False,
        "blocks": [
            {"type": "header", "text": {"type": "plain_text", "text": header}},
            {"type": "section", "text": {"type": "plain_text", "text": reason}},
        ],
    }
