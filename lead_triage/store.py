import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .models import Inquiry

SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
    id INTEGER PRIMARY KEY,
    finished INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS inquiries (
    id INTEGER PRIMARY KEY,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS results (
    batch INTEGER NOT NULL REFERENCES batches(id),
    inquiry_id INTEGER NOT NULL REFERENCES inquiries(id),
    decision TEXT,
    error TEXT,
    original_id INTEGER REFERENCES inquiries(id),
    plan TEXT NOT NULL,
    review TEXT NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    PRIMARY KEY (batch, inquiry_id)
);
CREATE TABLE IF NOT EXISTS deliveries (
    inquiry_id INTEGER PRIMARY KEY REFERENCES inquiries(id),
    batch INTEGER NOT NULL REFERENCES batches(id),
    status TEXT NOT NULL,
    detail TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS follow_ups (
    batch INTEGER NOT NULL,
    inquiry_id INTEGER NOT NULL,
    data TEXT NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    PRIMARY KEY (batch, inquiry_id),
    FOREIGN KEY (batch, inquiry_id) REFERENCES results(batch, inquiry_id)
);
CREATE TABLE IF NOT EXISTS follow_up_errors (
    batch INTEGER NOT NULL,
    inquiry_id INTEGER NOT NULL,
    error TEXT NOT NULL,
    PRIMARY KEY (batch, inquiry_id),
    FOREIGN KEY (batch, inquiry_id) REFERENCES results(batch, inquiry_id)
);
"""

RESEND = re.compile(r"\b(resend(?:ing)?|re-sending|sent (?:it )?again|submitting again)\b", re.I)


def email_domain(email):
    local, separator, domain = email.strip().rpartition("@")
    return domain.casefold() if local and separator and domain else ""


class Store:
    def __init__(self, path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript(SCHEMA)

    @contextmanager
    def write(self):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            yield

    def start_batch(self, inquiries):
        with self.write():
            for inquiry in inquiries:
                existing = self.db.execute(
                    "SELECT data FROM inquiries WHERE id = ?", (inquiry.id,)
                ).fetchone()
                if existing and Inquiry.model_validate_json(existing["data"]) != inquiry:
                    raise ValueError(f"Inquiry #{inquiry.id} already identifies different data")
                self.db.execute(
                    "INSERT OR IGNORE INTO inquiries VALUES (?, ?)",
                    (inquiry.id, inquiry.model_dump_json()),
                )
            return self.db.execute("INSERT INTO batches DEFAULT VALUES").lastrowid

    def finish_batch(self, batch):
        with self.write():
            self.db.execute("UPDATE batches SET finished = 1 WHERE id = ?", (batch,))

    def resolve_batch(self, batch):
        if batch is None:
            row = self.db.execute("SELECT max(id) FROM batches WHERE finished = 1").fetchone()
            batch = row[0]
        if not self.db.execute("SELECT 1 FROM batches WHERE id = ? AND finished = 1", (batch,)).fetchone():
            raise ValueError("No matching completed batch")
        return batch

    def delivery(self, inquiry_id):
        row = self.db.execute(
            "SELECT status FROM deliveries WHERE inquiry_id = ?", (inquiry_id,)
        ).fetchone()
        return row["status"] if row else None

    def related_delivery(self, inquiry_id):
        return self.db.execute(
            """SELECT d.inquiry_id, d.status FROM deliveries d WHERE
               d.inquiry_id IN (SELECT original_id FROM results WHERE inquiry_id = ?)
               OR d.inquiry_id IN (SELECT inquiry_id FROM results WHERE original_id = ?)""",
            (inquiry_id, inquiry_id),
        ).fetchone()

    def original(self, inquiry):
        if not RESEND.search(inquiry.message):
            return None, ""
        name = " ".join(inquiry.name.casefold().split())
        domain = email_domain(inquiry.email)
        earlier = self.db.execute("SELECT data FROM inquiries WHERE id < ?", (inquiry.id,))
        matches = []
        for row in earlier:
            candidate = Inquiry.model_validate_json(row["data"])
            if name and domain and name == " ".join(candidate.name.casefold().split()):
                if domain == email_domain(candidate.email):
                    matches.append(candidate.id)
        if len(matches) == 1:
            return matches[0], ""
        detail = ", ".join(f"#{item}" for item in matches) or "no matching original"
        return None, f"Resend requires manual review ({detail})."

    def record_result(self, batch, inquiry, decision, error, usage):
        with self.write():
            original, review = self.original(inquiry)
            plan = "not eligible"
            if decision and decision.category == "hot":
                plan = "manual review" if review else "planned"
                if original is not None:
                    original_delivery = self.delivery(original)
                    prior = self.db.execute(
                        "SELECT plan FROM results WHERE batch = ? AND inquiry_id = ?",
                        (batch, original),
                    ).fetchone()
                    if original_delivery in {"sent", "unconfirmed"} or (
                        prior and prior["plan"] == "planned"
                    ):
                        plan = "suppressed"
                    if original_delivery == "failed":
                        plan = "manual review"
                        review = f"Original #{original} has a confirmed delivery failure."
            self.db.execute(
                "INSERT INTO results VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (batch, inquiry.id, decision.model_dump_json() if decision else None,
                 error, original, plan, review, *usage),
            )

    def has_triage_error(self, batch, error):
        return self.db.execute(
            "SELECT 1 FROM results WHERE batch = ? AND error = ? LIMIT 1", (batch, error)
        ).fetchone() is not None

    def rows(self, batch):
        return self.db.execute(
            """SELECT r.*, i.data AS inquiry,
                      CASE
                        WHEN d.batch = r.batch THEN d.detail
                        WHEN d.batch IS NOT NULL THEN
                            'Delivery from batch ' || d.batch || ': ' || d.status || '. ' || d.detail
                      END AS delivery_detail,
                      CASE
                        WHEN d.batch = r.batch THEN d.status
                        WHEN r.plan IN ('planned', 'suppressed')
                             AND (d.status = 'failed' OR original.status = 'failed')
                            THEN 'manual review'
                        WHEN r.plan = 'planned'
                             AND (d.status IN ('sent', 'unconfirmed') OR original.status IN ('sent', 'unconfirmed'))
                            THEN 'suppressed'
                        ELSE r.plan
                      END AS alert_status,
                      CASE WHEN original.status = 'failed' AND r.plan IN ('planned', 'suppressed')
                           THEN 'Original #' || r.original_id || ' has a confirmed delivery failure.'
                           ELSE r.review END AS review_note,
                      f.data AS follow_up, e.error AS follow_up_error,
                      original.status AS original_delivery,
                      original_result.inquiry_id AS original_in_batch
               FROM results r JOIN inquiries i ON i.id = r.inquiry_id
               LEFT JOIN deliveries d ON d.inquiry_id = r.inquiry_id
               LEFT JOIN results original_result
                    ON original_result.batch = r.batch AND original_result.inquiry_id = r.original_id
               LEFT JOIN deliveries original ON original.inquiry_id = r.original_id
               LEFT JOIN follow_ups f ON f.batch = r.batch AND f.inquiry_id = r.inquiry_id
               LEFT JOIN follow_up_errors e ON e.batch = r.batch AND e.inquiry_id = r.inquiry_id
               WHERE r.batch = ? ORDER BY r.inquiry_id""",
            (batch,),
        ).fetchall()

    def save_follow_up(self, batch, inquiry_id, follow_up, usage):
        with self.write():
            self.db.execute(
                "INSERT OR REPLACE INTO follow_ups VALUES (?, ?, ?, ?, ?)",
                (batch, inquiry_id, follow_up.model_dump_json(), *usage),
            )
            self.db.execute(
                "DELETE FROM follow_up_errors WHERE batch = ? AND inquiry_id = ?", (batch, inquiry_id)
            )

    def save_follow_up_error(self, batch, inquiry_id, error):
        with self.write():
            self.db.execute(
                """INSERT OR REPLACE INTO follow_up_errors
                   SELECT ?, ?, ? WHERE NOT EXISTS (
                       SELECT 1 FROM follow_ups WHERE batch = ? AND inquiry_id = ?
                   )""",
                (batch, inquiry_id, error, batch, inquiry_id),
            )
