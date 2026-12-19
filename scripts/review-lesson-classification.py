#!/usr/bin/env python3
"""Export and apply reviewed classifications for existing admin@example.com lessons.

Default: export an editable CSV. Preview and apply approved rows only.
Requires Python 3, curl and psql; no new application APIs or credentials.
"""
import argparse
import csv
import io
from collections import Counter
from pathlib import Path
import getpass
import json
import re
import subprocess
import sys

API_BASE = "https://jira-api-edward-jing-dev.apps.rm1.0a51.p1.openshiftapps.com"
ADMIN_EMAIL = "admin@example.com"
DB_CONN = (
    "host=pg-elearning-dev-cj2026.postgres.database.azure.com "
    "port=5432 dbname=postgres user=edward1998 sslmode=require"
)


def request_json(path, *, payload=None, token=None):
    # Use the same HTTPS client as the Mac terminal's existing API commands.
    # -q ignores personal curl config, and TLS verification remains enabled.
    # No redirects are followed. Credentials are sent through stdin, not argv.
    command = [
        "curl", "-q", "--silent", "--show-error", "--proto", "=https",
        "--connect-timeout", "15", "--max-time", "300",
        "--write-out", "\\n%{http_code}",
        "--header", "Accept: application/json",
        "--url", API_BASE + path,
    ]
    body = ""
    if payload is not None:
        if token is not None:
            raise ValueError("Unexpected token on the login request.")
        command += ["--request", "POST", "--header", "Content-Type: application/json",
                    "--data-binary", "@-"]
        body = json.dumps(payload)
    elif token is not None:
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", token):
            raise ValueError("Invalid API authentication token.")
        command += ["--header", "@-"]
        body = "Authorization: Bearer " + token + "\n"

    result = subprocess.run(
        command, input=body, capture_output=True, text=True,
        encoding="utf-8", errors="replace",
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or "No additional curl error message."
        # Never print a credential, even if the transport reports it.
        for secret in (token, payload.get("password") if isinstance(payload, dict) else None):
            if secret:
                detail = detail.replace(secret, "[redacted]")
        raise SystemExit(
            f"{path}: curl exit {result.returncode}: {detail}; no backfill started."
        )
    content, separator, status = result.stdout.rpartition("\n")
    if not separator or not re.fullmatch(r"[0-9]{3}", status):
        raise SystemExit(f"{path}: could not determine HTTP status; no backfill started.")
    if not 200 <= int(status) < 300:
        raise SystemExit(f"{path}: HTTP {status}; no backfill started.")
    try:
        data = json.loads(content)
    except ValueError:
        # Avoid printing a potentially confidential HTML error or login response.
        raise SystemExit(
            f"{path}: HTTP {status}, but response is not valid JSON; no backfill started."
        ) from None
    print(f"{path}: HTTP {status}", flush=True)
    return data


def canonical_code(value, max_length):
    # Use stable metadata codes, not display labels or guesses from folder names.
    if isinstance(value, str) and len(value) <= max_length and re.fullmatch(r"[a-z][a-z0-9_]*", value):
        return value
    return None


def normalize_label(value, max_length):
    # Convert explicit display identifiers to stable snake_case codes.
    # Validation remains separate so arbitrary text cannot enter SQL COPY.
    if not isinstance(value, str):
        return None
    normalized = re.sub(r"[ -]+", "_", value.strip().lower())
    return canonical_code(normalized, max_length)


def normalize_subject(value):
    subject = normalize_label(value, 100)
    # Compatibility with older names; new subject codes remain data-driven.
    return {"math": "mathematics", "maths": "mathematics"}.get(subject, subject)


def build_sql(rows, apply):
    # All COPY fields come from the restricted format below; no free-form text
    # from lesson content can enter SQL or COPY commands.
    allowed_statuses = {"missing_metadata", "id_mismatch", "html_template_review", "structured", "unclassified", "reviewed_csv"}
    if not rows:
        raise ValueError("No classification rows.")
    lines = []
    seen = set()
    for lesson_id, subject, category, grade, status in rows:
        if (not isinstance(lesson_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", lesson_id)
                or lesson_id in seen
                or (subject is not None and canonical_code(subject, 100) is None)
                or (category is not None and canonical_code(category, 150) is None)
                or (category is not None and subject is None)
                or (grade is not None and (type(grade) is not int or not 0 <= grade <= 12))
                or status not in allowed_statuses):
            raise ValueError("Invalid classification row.")
        seen.add(lesson_id)
        lines.append("\t".join(r"\N" if v is None else str(v) for v in (lesson_id, subject, category, grade, status)))

    sql = """BEGIN;

CREATE TEMP TABLE backfill_classification (
    lesson_id VARCHAR(100) PRIMARY KEY,
    subject VARCHAR(100),
    category VARCHAR(150),
    grade INTEGER,
    metadata_status TEXT NOT NULL
) ON COMMIT DROP;

COPY backfill_classification
    (lesson_id, subject, category, grade, metadata_status)
FROM STDIN;
""" + "\n".join(lines) + "\n\\.\n" + """
CREATE TEMP TABLE backfill_target ON COMMIT DROP AS
SELECT id, email
FROM public.app_users
WHERE LOWER(email) = LOWER(:'owner_email')
  AND role = 'ADMIN';

DO $$
BEGIN
    IF (SELECT COUNT(*) FROM backfill_target) <> 1 THEN
        RAISE EXCEPTION 'Expected exactly one matching ADMIN account';
    END IF;
END $$;

SELECT current_database() AS database_name, current_user AS database_user;
SELECT id AS creator_user_id, email AS creator_email FROM backfill_target;

CREATE TEMP TABLE backfill_classification_plan ON COMMIT DROP AS
SELECT l.*, CASE
    WHEN a.lesson_id IS NULL THEN 'no_authorship'
    WHEN a.created_by_user_id <> t.id THEN 'other_creator'
    WHEN (a.subject IS NOT NULL AND l.subject IS NOT NULL AND a.subject <> l.subject)
      OR (a.category IS NOT NULL AND l.category IS NOT NULL AND a.category <> l.category)
      OR (a.grade IS NOT NULL AND l.grade IS NOT NULL AND a.grade <> l.grade)
        THEN 'existing_value_conflict'
    WHEN l.subject IS NULL AND l.category IS NULL AND l.grade IS NULL
        THEN 'needs_metadata_review'
    WHEN (a.subject IS NULL AND l.subject IS NOT NULL)
      OR (a.category IS NULL AND l.category IS NOT NULL)
      OR (a.grade IS NULL AND l.grade IS NOT NULL)
        THEN 'fill_missing'
    ELSE 'unchanged'
END AS action
FROM backfill_classification l
CROSS JOIN backfill_target t
LEFT JOIN learning.lesson_authorship a ON a.lesson_id = l.lesson_id;

SELECT metadata_status, action, COUNT(*) AS lessons
FROM backfill_classification_plan
GROUP BY metadata_status, action
ORDER BY metadata_status, action;

SELECT subject, category, grade, COUNT(*) AS lessons_to_update
FROM backfill_classification_plan
WHERE action = 'fill_missing'
GROUP BY subject, category, grade
ORDER BY subject, category, grade;

-- Show a sample of records that still lack information or conflict with it.
SELECT lesson_id, subject, category, grade, metadata_status, action
FROM backfill_classification_plan
WHERE action NOT IN ('fill_missing', 'unchanged')
   OR subject IS NULL OR category IS NULL OR grade IS NULL
ORDER BY lesson_id
;
"""
    if apply:
        sql += """
WITH updated AS (
    UPDATE learning.lesson_authorship a
    SET subject = COALESCE(a.subject, l.subject),
        category = COALESCE(a.category, l.category),
        grade = COALESCE(a.grade, l.grade),
        updated_at = CURRENT_TIMESTAMP
    FROM backfill_classification l
    CROSS JOIN backfill_target t
    WHERE a.lesson_id = l.lesson_id
      AND a.created_by_user_id = t.id
      AND (a.subject IS NULL OR l.subject IS NULL OR a.subject = l.subject)
      AND (a.category IS NULL OR l.category IS NULL OR a.category = l.category)
      AND (a.grade IS NULL OR l.grade IS NULL OR a.grade = l.grade)
      AND (
           (a.subject IS NULL AND l.subject IS NOT NULL)
        OR (a.category IS NULL AND l.category IS NOT NULL)
        OR (a.grade IS NULL AND l.grade IS NOT NULL)
      )
    RETURNING a.lesson_id
)
SELECT COUNT(*) AS updated_records FROM updated;

SELECT a.subject, a.category, a.grade, COUNT(*) AS lessons
FROM learning.lesson_authorship a
JOIN backfill_target t ON t.id = a.created_by_user_id
GROUP BY a.subject, a.category, a.grade
ORDER BY a.subject, a.category, a.grade;

COMMIT;
"""
    else:
        sql += "\nROLLBACK;\n"
    return sql


CSV_FIELDS = [
    "lesson_id", "title", "template_folder", "template", "schema_version",
    "source", "original_subject", "original_skill", "original_grade",
    "api_status", "current_subject", "current_category", "current_grade",
    "new_subject", "new_category", "new_grade", "approved",
]


def login_and_list():
    password = getpass.getpass(f"Login password for {ADMIN_EMAIL}: ")
    login = request_json("/authentication/login", payload={"email": ADMIN_EMAIL, "password": password})
    del password
    token = login.get("authToken") if isinstance(login, dict) else None
    if not isinstance(token, str) or not token.strip():
        raise SystemExit("Login did not return a Jira authToken.")
    account = request_json("/currentUser", token=token)
    user = account.get("currentUser") if isinstance(account, dict) else None
    if (not isinstance(user, dict) or account.get("role") != "ADMIN"
            or not isinstance(user.get("email"), str)
            or user["email"].lower() != ADMIN_EMAIL.lower()):
        raise SystemExit("The signed-in Jira account is not the requested administrator.")
    response = request_json("/lessons", token=token)
    return index_lessons(response)


def index_lessons(result):
    if not isinstance(result, dict) or not isinstance(result.get("lessons"), list):
        raise ValueError("The /lessons response does not contain a lessons array.")
    index = {}
    for item in result["lessons"]:
        lesson_id = item.get("lessonId") if isinstance(item, dict) else None
        if not isinstance(lesson_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", lesson_id):
            raise ValueError("Unexpected lesson ID.")
        metadata = item.get("metadata")
        if lesson_id in index and index[lesson_id] != metadata:
            raise ValueError("Conflicting metadata for a duplicate lesson ID.")
        index[lesson_id] = metadata
    if not index:
        raise ValueError("No lessons returned by /lessons.")
    return index


def psql_command(quiet=False):
    args = ["psql", "-X", "-W", "-v", "ON_ERROR_STOP=1",
            "-v", f"owner_email={ADMIN_EMAIL}", "--dbname", DB_CONN]
    if quiet:
        args.append("-q")
    return args


def read_incomplete():
    # COPY TO STDOUT produces a machine-readable CSV without changing any
    # persistent records. The target table is temporary and rolled back.
    sql = """BEGIN;
CREATE TEMP TABLE review_target ON COMMIT DROP AS
SELECT id
FROM public.app_users
WHERE LOWER(email) = LOWER(:'owner_email') AND role = 'ADMIN';
DO $$
BEGIN
    IF (SELECT COUNT(*) FROM review_target) <> 1 THEN
        RAISE EXCEPTION 'Expected exactly one matching ADMIN account';
    END IF;
END $$;
COPY (
    SELECT a.lesson_id, a.subject, a.category, a.grade
    FROM learning.lesson_authorship a
    JOIN review_target t ON t.id = a.created_by_user_id
    WHERE a.subject IS NULL OR a.category IS NULL OR a.grade IS NULL
    ORDER BY a.lesson_id
) TO STDOUT WITH (FORMAT CSV, HEADER TRUE);
ROLLBACK;
"""
    # The PostgreSQL password prompt and notices remain visible on stderr.
    result = subprocess.run(
        psql_command(quiet=True), input=sql, stdout=subprocess.PIPE,
        text=True, encoding="utf-8", check=True,
    )
    reader = csv.DictReader(io.StringIO(result.stdout))
    if reader.fieldnames != ["lesson_id", "subject", "category", "grade"]:
        raise ValueError("Unexpected PostgreSQL export format; no CSV was written.")
    rows = list(reader)
    seen = set()
    for row in rows:
        lesson_id = row.get("lesson_id")
        if (not isinstance(lesson_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", lesson_id)
                or lesson_id in seen or None in row or any(v is None for v in row.values())):
            raise ValueError("Invalid row in PostgreSQL export.")
        seen.add(lesson_id)
    return rows


def safe_cell(value):
    # Treat metadata as data, not spreadsheet formulas.
    if value is None or not isinstance(value, (str, int, float)):
        return ""
    text = str(value)
    if text.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + text
    return text


def make_review_rows(db_rows, index):
    rows = []
    folder_counts = Counter()
    for current in db_rows:
        lesson_id = current["lesson_id"]
        metadata = index.get(lesson_id)
        doc = metadata.get("lesson") if isinstance(metadata, dict) else None
        status = "returned" if isinstance(doc, dict) and doc.get("lesson_id") == lesson_id else (
            "not_returned" if lesson_id not in index else "metadata_needs_review")
        if status != "returned":
            metadata, doc = {}, {}
        # The standalone generator's top-level category is a storage folder;
        # it is displayed for grouping, never automatically used as a subject.
        folder = metadata.get("category")
        if not isinstance(folder, str) or not folder.strip():
            folder = None
        folder_counts[folder or "(no folder)"] += 1
        values = {
            "lesson_id": lesson_id,
            "title": doc.get("title"),
            "template_folder": folder,
            "template": metadata.get("template"),
            "schema_version": metadata.get("schema_version"),
            "source": metadata.get("source"),
            "original_subject": doc.get("subject"),
            "original_skill": doc.get("skill"),
            "original_grade": doc.get("grade"),
            "api_status": status,
            "current_subject": current["subject"],
            "current_category": current["category"],
            "current_grade": current["grade"],
            # Prepopulate only existing classifications. Never invent a grade.
            "new_subject": current["subject"],
            "new_category": current["category"],
            "new_grade": current["grade"],
            "approved": "no",
        }
        rows.append({k: safe_cell(values[k]) for k in CSV_FIELDS})
    return rows, folder_counts


def export_csv(path, index):
    if path.exists():
        raise FileExistsError(f"{path} already exists. Choose a different --csv filename to preserve your review.")
    rows, counts = make_review_rows(read_incomplete(), index)
    with path.open("x", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    print(f"Exported {len(rows)} lessons with missing classification fields to: {path}", flush=True)
    print("Template folder summary (not proposed subject/category assignments):")
    for folder, count in sorted(counts.items(), key=lambda x: (-x[1], x[0])):
        print(f"  {json.dumps(folder, ensure_ascii=False)}: {count}")
    print("No permanent database changes. Edit only new_subject, new_category, new_grade, and approved.")


def reviewed_rows(path, index):
    rows = []
    seen = set()
    with path.open("r", encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file)
        fields = reader.fieldnames or []
        if len(set(fields)) != len(fields) or not set(CSV_FIELDS).issubset(fields):
            raise ValueError("The reviewed CSV must retain its original column names.")
        for line_number, row in enumerate(reader, 2):
            if None in row or any(row.get(k) is None for k in CSV_FIELDS):
                raise ValueError(f"Malformed CSV row {line_number}.")
            lesson_id = row["lesson_id"].strip()
            # Undo the spreadsheet text escape for a valid ID starting with '-'.
            if lesson_id.startswith("'-"):
                lesson_id = lesson_id[1:]
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", lesson_id) or lesson_id in seen:
                raise ValueError(f"Invalid or duplicate lesson ID on row {line_number}.")
            seen.add(lesson_id)
            approved = row["approved"].strip().lower()
            if approved in ("", "no"):
                continue
            if approved != "yes":
                raise ValueError(f"Row {line_number}: approved must be yes or no.")
            if lesson_id not in index:
                raise ValueError(f"Row {line_number}: approved lesson is not in the current published Lessons API list.")
            subject = normalize_subject(row["new_subject"])
            category = normalize_label(row["new_category"], 150)
            if subject is None or category is None:
                raise ValueError(f"Row {line_number}: approved rows require valid subject and category codes.")
            grade_text = row["new_grade"].strip()
            if grade_text and not re.fullmatch(r"(?:[0-9]|1[0-2])", grade_text):
                raise ValueError(f"Row {line_number}: grade must be 0-12 or blank.")
            grade = int(grade_text) if grade_text else None
            rows.append((lesson_id, subject, category, grade, "reviewed_csv"))
    if not rows:
        raise ValueError("No approved rows. Set approved=yes on lessons you have reviewed.")
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--export", action="store_true", help="Export all incomplete lessons (default).")
    mode.add_argument("--preview", action="store_true", help="Preview approved CSV classifications with no permanent writes.")
    mode.add_argument("--apply", action="store_true", help="Apply approved classifications, filling only missing values.")
    parser.add_argument("--csv", type=Path, default=Path("lesson-classification-review.csv"),
                        help="Review CSV path (default: lesson-classification-review.csv).")
    args = parser.parse_args()
    print("Lesson creator:", ADMIN_EMAIL, flush=True)
    print("Mode:", "APPLY" if args.apply else "PREVIEW" if args.preview else "EXPORT", flush=True)
    index = login_and_list()
    print(f"Retrieved {len(index)} distinct lessons from the Lessons API.", flush=True)
    if len(index) >= 1000:
        print("Note: the existing API may cap its list at 1000 lessons.", flush=True)
    if not args.preview and not args.apply:
        export_csv(args.csv, index)
        return
    rows = reviewed_rows(args.csv, index)
    print(f"Prepared {len(rows)} approved lessons.", flush=True)
    if args.apply and input("Confirm the reviewed classifications. Type YES to fill missing values: ") != "YES":
        raise SystemExit("Canceled; no classification changes.")
    subprocess.run(psql_command(), input=build_sql(rows, args.apply), text=True, check=True)
    print("Reviewed classifications committed." if args.apply else "Preview finished; no classification records changed.")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, subprocess.CalledProcessError, OSError) as exc:
        print(f"Classification review stopped: {exc}", file=sys.stderr)
        raise SystemExit(1)
