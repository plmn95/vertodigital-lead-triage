# VertoDigital lead triage

A Python tool that classifies contact-form inquiries with Claude Haiku, alerts Sales in Slack about hot leads, and prepares sales briefs and draft replies. Results are saved in SQLite and presented in a standalone HTML report.

## Start here

### View the saved demo

After cloning or downloading the repository, open [docs/sample-report.html](docs/sample-report.html) from your local files. The report opens offline without credentials. It contains all 12 fictional inquiries, recorded Slack outcomes, and reviewed follow-ups for the three hot leads. Select **Download all results as CSV** to export the complete batch.

### Run the workflow

Use Python 3.12 from the repository root.

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m lead_triage run
```

1. Type `sample` to use the 12 fictional inquiries, or enter a path to your inquiry JSON file. When prompted, enter your Anthropic API key and a Slack incoming webhook for your test channel. The credential prompts hide input.
2. Review the planned hot alerts. Enter the intended Slack channel and approve the send. Confirm the alerts arrived in that channel. Leave either confirmation prompt blank to save the results without sending.
3. Open the HTML path printed by the tool. Review the decisions, delivery outcomes, sales briefs, and draft replies. Use **Download all results as CSV** to export all inquiries, including when a filter is active.

The tool saves the replies as drafts for Sales review. It prints a resume command if you need to reopen the saved batch. Resume reuses saved triage and completed follow-ups. Check failed or unconfirmed Slack deliveries at the destination before taking further action.

## Input and credentials

Use a nonempty UTF-8 JSON array shaped like [fixtures/inquiries.json](fixtures/inquiries.json). Each inquiry requires a unique signed 64-bit integer `id` and these string fields: `name`, `email`, `company`, `job_title`, `company_size`, `country`, and `message`. Use an empty string for unknown text fields. Invalid input is rejected before any model or Slack calls.

Use `run --input PATH` to supply the file directly. Inquiry IDs must identify the same inquiry across batches in a database. Use `--db runs/other.sqlite` before the command to keep unrelated datasets separate.

`ANTHROPIC_API_KEY` and `SLACK_WEBHOOK_URL` from your environment take precedence over the ignored, owner-only `.env.local`. Use `python -m lead_triage setup` to configure the values separately. Before processing real inquiries, confirm consent, data access, and retention for the model calls and local reports. Review what Slack alerts disclose.

## Command reference

Run each subcommand with `python -m lead_triage`.

| Command | What it does |
| --- | --- |
| `run --batch N` | Resume the saved batch and retry incomplete follow-ups. Eligible alerts still require approval. |
| `eval` | Score the five reference labels on the fictional sample and report model cost. Saves results and sends no Slack alerts. |
| `triage --input PATH` | Save decisions and plan alerts without sending or drafting. |
| `report --batch N` | Generate HTML from a saved batch. Use `--output PATH` for a different file. |
| `follow-up ID --batch N` | Prepare a brief and draft for one saved hot inquiry. |
| `notify --batch N --id ID` | Send one eligible planned alert through the configured webhook. |
| `notify --batch N --all` | Send all eligible planned alerts in the batch. |

The full run and eval use the same rubric. The five reference cases provide a limited check of the classifier. Review reasons and drafts against the original inquiries. Validate multilingual cases, ambiguous resends, routing, and the ideal-client criteria with representative inputs before using the workflow on real leads.

The demo uses Claude Haiku 4.5. Cost estimates apply the published model rates to reported triage token usage. Follow-up usage is tracked separately. Failed requests may have unreported usage. [Anthropic model and pricing](https://platform.claude.com/docs/en/models/haiku-4-5/overview)

## Run the tests

```sh
python -m unittest discover -s tests -v
```

The Python 3.12 CI check uses stubbed model and webhook responses to test validation, failure handling, alert suppression, resume, and offline report export.
