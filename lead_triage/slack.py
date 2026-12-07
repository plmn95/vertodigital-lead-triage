from html import escape


def hot_alert_payload(inquiry_id, company, reason):
    suffix = f" · Hot lead · Inquiry #{inquiry_id}"
    company_limit = 150 - len(suffix)
    if len(company) > company_limit:
        company = company[:company_limit - 1] + "…"
    header = company + suffix

    return {
        "text": escape(f"{header}\n{reason}", quote=False),
        "mrkdwn": False,
        "blocks": [
            {"type": "header", "text": {"type": "plain_text", "text": header}},
            {"type": "section", "text": {"type": "plain_text", "text": reason}},
        ],
    }
