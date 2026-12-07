import csv
import io
import unicodedata
from base64 import b64encode
from html import escape
from pathlib import Path

from .models import Decision, FollowUp, Inquiry


def report_fields(row):
    inquiry = Inquiry.model_validate_json(row["inquiry"])
    decision = Decision.model_validate_json(row["decision"]) if row["decision"] else None
    category = decision.category if decision else "error"
    reason = decision.reason if decision else row["error"]
    route = decision.destination if decision else "Unassigned"
    return inquiry, category, route, reason


def csv_cell(value):
    if not isinstance(value, str):
        return value
    for character in unicodedata.normalize("NFKC", value):
        if character in "=+-@\t\r\n":
            return "'" + value
        if not (character.isspace() or unicodedata.category(character) in {"Cc", "Cf"}):
            break
    return value


def csv_download(records):
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(("Inquiry ID", "Company", "Category", "Destination", "Slack Status", "Reason or Error"))
    for row, (inquiry, category, route, reason) in records:
        values = (inquiry.id, inquiry.company, category, route, row["alert_status"], reason)
        writer.writerow(csv_cell(value) for value in values)
    return b64encode(output.getvalue().encode("utf-8")).decode("ascii")


def render_row(row, fields):
    inquiry, category, route, reason = fields
    status = row["alert_status"]
    original = row["original_id"]
    resend = ""
    if original is not None:
        label = f"#{original}"
        if row["original_in_batch"] is not None:
            label = f'<a href="#inquiry-{original}">{label}</a>'
        resend = f"<p>Resend of {label}</p>"
    review = " ".join(filter(None, (row["review_note"], row["delivery_detail"])))
    follow = ""
    if row["follow_up"]:
        record = FollowUp.model_validate_json(row["follow_up"])
        follow = f"""
        <h3>Sales brief</h3><p class="message">{escape(record.sales_brief)}</p>
        <h3>Draft reply</h3><p class="message">{escape(record.draft_reply)}</p>"""
    elif row["follow_up_error"]:
        follow = f'<p class="review">Follow-up error: {escape(row["follow_up_error"])}</p>'
    fields = [inquiry.company, inquiry.job_title, inquiry.company_size, inquiry.country, inquiry.email]
    metadata = " · ".join(escape(field) for field in fields if field)
    return f"""
    <article id="inquiry-{inquiry.id}" data-category="{escape(category)}">
      <h2>#{inquiry.id} {escape(inquiry.name)}</h2>
      <p class="metadata">{metadata}</p>
      <blockquote class="message">{escape(inquiry.message)}</blockquote>
      <dl>
        <div><dt>Category</dt><dd>{escape(category if row["decision"] else "Triage error")}</dd></div>
        <div><dt>Destination</dt><dd>{escape(route)}</dd></div>
        <div><dt>Alert</dt><dd>{escape(status)}</dd></div>
      </dl>
      <p>{escape(reason)}</p>
      {resend}
      <p class="review">{escape(review)}</p>
      {follow}
    </article>"""


def write_report(store, batch, path):
    records = [(row, report_fields(row)) for row in store.rows(batch)]
    cards = "\n".join(render_row(row, fields) for row, fields in records)
    download = csv_download(records)
    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>VertoDigital lead review</title>
<style>
  body {{ margin: 0; background: #f5f7fa; color: #17243b; font: 1rem/1.55 system-ui, sans-serif; }}
  main {{ max-width: 52rem; margin: auto; padding: 2rem 1rem; }}
  h1, h2, h3, p {{ margin: 0 0 .6rem; }}
  article {{ background: white; border: 1px solid #d5dce7; padding: 1.25rem;
             border-radius: .75rem; margin: 1rem 0; overflow-wrap: anywhere; }}
  .metadata {{ color: #485770; }}
  .message {{ white-space: pre-wrap; }}
  blockquote {{ margin: 1rem 0; padding: .5rem 1rem; border-inline-start: .2rem solid #48668e; }}
  dl {{ display: flex; flex-wrap: wrap; gap: .75rem 1.5rem; }}
  dt {{ font-weight: 650; }}
  dd {{ margin: 0; }}
  .review {{ color: #834509; }}
  .review:empty {{ display: none; }}
  select {{ font: inherit; margin-inline-start: .5rem; }}
  .controls {{ display: flex; flex-wrap: wrap; align-items: center; gap: .5rem 1rem; }}
  .controls a {{ color: #284f80; text-underline-offset: .15em; }}
  .controls :focus-visible {{ outline: 2px solid #284f80; outline-offset: 3px; }}
</style>
</head>
<body>
<main>
<h1>VertoDigital lead review</h1>
<p>Batch {batch}</p>
<div class="controls">
  <div>
    <label for="category">Category</label>
    <select id="category">
      <option value="">All inquiries</option><option>hot</option><option>warm</option>
      <option>cold</option><option>not a lead</option><option value="error">Triage errors</option>
    </select>
  </div>
  <a download="batch-{batch}-results.csv" href="data:text/csv;charset=utf-8;base64,{download}">Download all results as CSV</a>
</div>
{cards}
</main>
<script>
  const category = document.getElementById("category");
  category.addEventListener("change", () => {{
    for (const inquiry of document.querySelectorAll("article[data-category]")) {{
      inquiry.hidden = Boolean(category.value && inquiry.dataset.category !== category.value);
    }}
  }});
</script>
</body>
</html>
""", encoding="utf-8")
