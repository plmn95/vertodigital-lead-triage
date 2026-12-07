# VertoDigital lead triage

## Start here

### View the demo

Open the [saved demo report](docs/sample-report.html) in a browser to review
all 12 fictional inquiries, their saved alert statuses, and the sales brief
and draft for inquiry #1. The standalone HTML opens offline with no credentials.

### Run it yourself

SQLite results and generated reports default to the ignored `runs/` directory.

1. From a fresh checkout, run these commands from the repository root with
   Python 3.12.

   ```sh
   python3.12 -m venv .venv
   source .venv/bin/activate
   python -m pip install -r requirements.txt
   python -m lead_triage setup
   ```

   Enter your own Anthropic API key at the hidden prompt. Leave the optional
   Slack webhook prompt blank to skip it. Blank input also preserves saved
   values. Setup stores entered values in the Git-ignored, owner-only
   `.env.local`. Environment variables take precedence, so you can also
   supply credentials through your secret manager.

2. Run the eval and open the generated `runs/report.html` in a browser.
   The eval saves results even when it exits with status 1 for mismatches
   or triage errors. Review the saved decisions before continuing.

   ```sh
   python -m lead_triage eval
   python -m lead_triage report
   ```

3. If the saved inquiry #1 is hot, generate its sales follow-up and reopen
   the regenerated report from the same batch.

   ```sh
   python -m lead_triage follow-up 1
   python -m lead_triage report
   ```

### Optional Slack test

Run setup again to enter the webhook for an approved test destination, or
supply `SLACK_WEBHOOK_URL` in your environment. Use the batch number printed
by the eval. The first run in a fresh database is batch 1. Send one planned
hot alert and confirm its receipt before reopening the report.

```sh
python -m lead_triage notify --batch 1 --id 1
python -m lead_triage report --batch 1
```

## Credential-free checks

```sh
python -m unittest discover -s tests -v
```

The **Python tests** PR check runs the same suite on Python 3.12. The suite
uses synthetic responses and a stub webhook. It checks malformed responses,
routing validation, resend handling, durable attempts after timeout and
interruption, payload scope, follow-up validation, and offline report replay.

## Operator demo in English

1. Say, “We sent one structured Haiku request per inquiry. The eval scored five
   reference labels after all 12 results were saved.” Show the agreement,
   mismatches, planned notifications, suppressions, triage token totals and
   estimated cost. The eval exits with status 1 for mismatches or triage errors
   and still saves its results for inspection.
2. Open `runs/report.html` in a browser. Review all 12 reasons and routes.
   Try the warm filter, show the actual SEO request in #7 and the original
   Bulgarian text in #8, and show how #9 links to #1. Explain any deviations
   from the expected routing or alert plan before proceeding.
3. After generating the follow-up for a saved, validated hot #1, say, “Sales
   can review the brief and draft before contacting the prospect.”
   Confirm both address the upcoming EMEA launch, doubled LinkedIn cost per lead,
   and campaign-to-pipeline attribution gap. Confirm the draft proposes a
   discovery call and neither output adds facts or promises. Follow-up usage is
   displayed separately.
4. If you ran the optional Slack demo, show the recorded outcome. The Slack
   header identifies the hot inquiry and company, and the section contains the
   saved reason. If delivery fails or is unconfirmed, check the destination
   manually. The CLI blocks repeat attempts.

Use an explicit saved batch to notify by inquiry ID or send all eligible
planned hot alerts in that batch. Replace `N` with the saved batch number.
These commands send to the configured webhook.

```sh
python -m lead_triage notify --batch N --id 4
python -m lead_triage notify --batch N --all
```

Bulk mode skips ineligible and previously attempted alerts. It prints each
attempt's outcome and exits with status 1 if any delivery fails or is
unconfirmed. A bulk run with no eligible planned alerts exits successfully
with zero sends.

Use `python -m lead_triage triage` for classification and alert planning
without scoring or sending. `triage --input PATH` accepts a JSON array with the
same fields as the fixtures. Inquiry IDs are stable within a database and
ordered by submission time. Use the same database throughout a demo to retain
the attempt history. For a different dataset, use
`python -m lead_triage --db runs/other.sqlite triage --input PATH`.
`report`, `follow-up`, and `demo-alert` use the latest completed batch by default.
Pass `--batch N` to replay the same saved batch after another run. Use
`report --output PATH` to choose another HTML path.

## Limits and checks before using real inquiries

- The triage rubric weighs service fit, client fit, and buying intent separately.
  The ideal client is a B2B technology or SaaS company with roughly 100–2,000
  employees or Series B funding or later. It sells into the US, UK, or EU, and
  the contact typically leads marketing, growth, or RevOps. Size and funding
  are alternative signals, and missing signals do not automatically disqualify
  an inquiry. A request for an offered service can still be warm or cold. All
  three buyer categories route to Sales, and only hot leads qualify for an alert.
- The demo pins Claude Haiku 4.5. The estimate applies the published rates of
  $1 per million input tokens and $5 per million output tokens to usage returned
  by Haiku. Failed requests may have unreported usage. [Anthropic model and pricing](https://platform.claude.com/docs/en/models/haiku-4-5/overview)
- Five reference labels and a small set of synthetic examples provide limited
  coverage. Verify the fit rubric, multilingual cases, routing and reasons with
  representative reviewed inputs. Pydantic checks the output shape and route
  consistency. English phrasing, factual grounding and prompt-injection
  resistance need human review.
- Resend detection uses explicit English wording plus normalized name and
  email domain. Review ambiguous matches and confirmed failures manually.
  A previous batch's planned alert gives no evidence that a send happened.
  Keep the database to preserve evidence of attempted delivery. A successful
  HTTP response records webhook acceptance, and the operator verifies receipt.
- Before processing real submissions, validate access, consent and retention for
  provider calls and local reports. Establish a process for reviewing uncertain
  deliveries and evaluate the classifier before using it for operational routing.
