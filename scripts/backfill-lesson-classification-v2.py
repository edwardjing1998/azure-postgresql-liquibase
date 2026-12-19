#!/usr/bin/env python3
"""Backfill subject/category/grade for existing admin@example.com lesson authorships.

Default: preview only. Run with --apply only after reviewing the preview.
Requires Python 3, curl and psql; no new application APIs or credentials.
"""
import argparse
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


def primary_category(doc, metadata, subject):
    if subject is None:
        return None

    # Explicit categories take precedence. Older documents often used skill
    # as an identifier; preserve those, but don't turn entire prose objectives
    # such as "Add within 20 using visual strategies" into category codes.
    explicit = normalize_label(doc.get("category"), 150)
    if explicit is not None:
        return explicit
    raw_skill = doc.get("skill")
    skill = canonical_code(raw_skill.strip().lower(), 150) if isinstance(raw_skill, str) else None
    if skill is not None:
        return skill

    # Both math lesson schemas declare a machine-readable problem.operation.
    # Use it for legacy display-only skills, without guessing from the title,
    # lesson ID, or template folder. Explicit specialized categories still win.
    if subject == "mathematics":
        problem = metadata.get("problem")
        if isinstance(problem, dict):
            operation = normalize_label(problem.get("operation"), 150)
            if operation in {"addition", "subtraction", "multiplication", "division"}:
                return operation
    return None


def classification_rows(result):
    if not isinstance(result, dict) or not isinstance(result.get("lessons"), list):
        raise ValueError("The /lessons response does not contain a lessons array.")
    rows = {}
    for item in result["lessons"]:
        lesson_id = item.get("lessonId") if isinstance(item, dict) else None
        if not isinstance(lesson_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", lesson_id):
            raise ValueError("Unexpected lesson ID; refusing database writes.")
        metadata = item.get("metadata")
        doc = metadata.get("lesson") if isinstance(metadata, dict) else None
        subject = category = grade = None
        if not isinstance(doc, dict):
            status = "missing_metadata"
        elif doc.get("lesson_id") != lesson_id:
            status = "id_mismatch"
        elif metadata.get("source") == "html_template" or metadata.get("schema_version") == "html-lesson-v1":
            # In the existing standalone HTML generator, lesson.subject is the
            # storage folder (e.g. databricks), not an academic subject.
            status = "html_template_review"
        else:
            subject = normalize_subject(doc.get("subject"))
            category = primary_category(doc, metadata, subject)
            raw_grade = doc.get("grade")
            grade = raw_grade if type(raw_grade) is int and 0 <= raw_grade <= 12 else None
            status = "structured" if any(v is not None for v in (subject, category, grade)) else "unclassified"
        row = (lesson_id, subject, category, grade, status)
        if lesson_id in rows and rows[lesson_id] != row:
            raise ValueError("Conflicting metadata for a duplicate lesson ID; refusing database writes.")
        rows[lesson_id] = row
    if not rows:
        raise ValueError("No lessons returned by /lessons; nothing to backfill.")
    return [rows[key] for key in sorted(rows)]


def build_sql(rows, apply):
    # All COPY fields come from the restricted format below; no free-form text
    # from lesson content can enter SQL or COPY commands.
    allowed_statuses = {"missing_metadata", "id_mismatch", "html_template_review", "structured", "unclassified"}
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
LIMIT 50;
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Fill missing classification fields. Default is preview.")
    args = parser.parse_args()
    print("Lesson creator:", ADMIN_EMAIL, flush=True)
    print("Mode:", "APPLY" if args.apply else "PREVIEW (no classification changes)", flush=True)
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

    rows = classification_rows(request_json("/lessons", token=token))
    print(f"Retrieved {len(rows)} distinct lessons from the Lessons API.", flush=True)
    print(f"Rows with valid subject, category and grade: {sum(all(v is not None for v in row[1:4]) for row in rows)}", flush=True)
    print(f"Standalone HTML lessons left for manual classification: {sum(row[4]=='html_template_review' for row in rows)}", flush=True)
    if len(rows) >= 1000:
        print("Note: the existing API may cap its list at 1000 lessons.", flush=True)
    if args.apply:
        confirm = input("Confirm the preview was reviewed. Type YES to fill missing classifications: ")
        if confirm != "YES":
            raise SystemExit("Canceled; no classification changes.")
    subprocess.run(
        ["psql", "-X", "-W", "-v", "ON_ERROR_STOP=1",
         "-v", f"owner_email={ADMIN_EMAIL}", "--dbname", DB_CONN],
        input=build_sql(rows, args.apply), text=True, check=True,
    )
    print("Classification backfill committed." if args.apply else "Preview finished; no classification records changed.")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, subprocess.CalledProcessError, FileNotFoundError) as exc:
        print(f"Classification backfill stopped: {exc}", file=sys.stderr)
        raise SystemExit(1)
