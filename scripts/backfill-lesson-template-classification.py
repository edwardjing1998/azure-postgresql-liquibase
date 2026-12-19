#!/usr/bin/env python3
"""Classify existing lessons using explicitly approved template folder mappings.

Default: preview; --apply commits missing subject/category values only.
Requires Python 3, curl and psql. Does not assign grades or change authorship.
"""
import argparse
from collections import Counter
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


# Explicit mappings requested by the lesson owner. No inference from titles.
FOLDER_MAPPING = {
    "geometry": ("mathematics", "geometry"),
    "united_healthcare": ("computer_science", "united_healthcare"),
    "winsurf_devin": ("computer_science", "winsurf_devin"),
    "computer_science": ("computer_science", "computer_science"),
    "databricks": ("computer_science", "databricks"),
}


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


def mapped_rows(index):
    rows = []
    rejected = []
    for lesson_id, metadata in sorted(index.items()):
        if not isinstance(metadata, dict):
            continue
        folder = metadata.get("category")
        if not isinstance(folder, str) or folder not in FOLDER_MAPPING:
            continue
        doc = metadata.get("lesson")
        if not isinstance(doc, dict) or doc.get("lesson_id") != lesson_id:
            rejected.append(lesson_id)
            continue
        subject, category = FOLDER_MAPPING[folder]
        rows.append((lesson_id, folder, subject, category))
    return rows, rejected


def build_sql(rows, apply=False):
    if not rows:
        raise ValueError("No lessons match the approved template folder mappings.")
    seen = set()
    lines = []
    for lesson_id, folder, subject, category in rows:
        if (not isinstance(lesson_id, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", lesson_id)
                or lesson_id in seen
                or FOLDER_MAPPING.get(folder) != (subject, category)
                or not all(re.fullmatch(r"[a-z][a-z0-9_]*", value)
                           for value in (folder, subject, category))):
            raise ValueError("Invalid row: classification does not match the approved mapping.")
        seen.add(lesson_id)
        lines.append("\t".join((lesson_id, folder, subject, category)))

    sql = """BEGIN;

CREATE TEMP TABLE classification_candidates (
    lesson_id VARCHAR(100) PRIMARY KEY,
    template_folder VARCHAR(150) NOT NULL,
    subject VARCHAR(100) NOT NULL,
    category VARCHAR(150) NOT NULL
) ON COMMIT DROP;

COPY classification_candidates
    (lesson_id, template_folder, subject, category)
FROM STDIN;
""" + "\n".join(lines) + "\n\\.\n" + """
CREATE TEMP TABLE classification_owner ON COMMIT DROP AS
SELECT id, email
FROM public.app_users
WHERE LOWER(email) = LOWER(:'owner_email')
  AND role = 'ADMIN';

DO $$
BEGIN
    IF (SELECT COUNT(*) FROM classification_owner) <> 1 THEN
        RAISE EXCEPTION 'Expected exactly one matching ADMIN account';
    END IF;
END $$;

SELECT current_database() AS database_name, current_user AS database_user;
SELECT id AS creator_user_id, email AS creator_email FROM classification_owner;

-- Only existing lessons of the requested owner are eligible.
-- Classifications that already exist must agree with the approved mapping.
CREATE TEMP TABLE classification_plan ON COMMIT DROP AS
SELECT c.*, a.subject AS current_subject,
       a.category AS current_category, a.grade AS current_grade,
       CASE
           WHEN a.lesson_id IS NULL THEN 'no_authorship'
           WHEN a.created_by_user_id IS DISTINCT FROM o.id THEN 'other_creator'
           WHEN (a.subject IS NOT NULL AND a.subject <> c.subject)
             OR (a.category IS NOT NULL AND a.category <> c.category)
               THEN 'existing_value_conflict'
           WHEN a.subject IS NULL OR a.category IS NULL THEN 'fill_missing'
           ELSE 'unchanged'
       END AS action
FROM classification_candidates c
CROSS JOIN classification_owner o
LEFT JOIN learning.lesson_authorship a ON a.lesson_id = c.lesson_id;

SELECT template_folder, subject, category, action, COUNT(*) AS lessons
FROM classification_plan
GROUP BY template_folder, subject, category, action
ORDER BY template_folder, action;

SELECT lesson_id, template_folder, current_subject, current_category,
       current_grade, subject AS proposed_subject, category AS proposed_category,
       action
FROM classification_plan
WHERE action <> 'unchanged'
ORDER BY template_folder, lesson_id;

SELECT COUNT(*) FILTER (WHERE action = 'fill_missing') AS lessons_to_update,
       COUNT(*) FILTER (WHERE action = 'existing_value_conflict') AS conflicts,
       COUNT(*) FILTER (WHERE action = 'unchanged') AS already_classified
FROM classification_plan;

SELECT a.lesson_id, a.subject, a.category, a.grade
FROM learning.lesson_authorship a
JOIN classification_owner o ON o.id = a.created_by_user_id
LEFT JOIN classification_candidates c ON c.lesson_id = a.lesson_id
WHERE (a.subject IS NULL OR a.category IS NULL)
  AND c.lesson_id IS NULL
ORDER BY a.lesson_id;
"""
    if apply:
        sql += """
-- Repeat eligibility checks at update time for concurrent changes.
WITH updated AS (
    UPDATE learning.lesson_authorship a
    SET subject = COALESCE(a.subject, p.subject),
        category = COALESCE(a.category, p.category),
        updated_at = CURRENT_TIMESTAMP
    FROM classification_plan p
    CROSS JOIN classification_owner o
    WHERE a.lesson_id = p.lesson_id
      AND a.created_by_user_id = o.id
      AND p.action = 'fill_missing'
      AND (a.subject IS NULL OR a.subject = p.subject)
      AND (a.category IS NULL OR a.category = p.category)
      AND (a.subject IS NULL OR a.category IS NULL)
    RETURNING a.lesson_id, a.subject, a.category
)
SELECT subject, category, COUNT(*) AS updated_records
FROM updated
GROUP BY subject, category
ORDER BY subject, category;
"""
    sql += """
SELECT COUNT(*) AS total_lessons,
       COUNT(*) FILTER (WHERE a.subject IS NULL) AS missing_subject,
       COUNT(*) FILTER (WHERE a.category IS NULL) AS missing_category,
       COUNT(*) FILTER (WHERE a.grade IS NULL) AS missing_grade
FROM learning.lesson_authorship a
JOIN classification_owner o ON o.id = a.created_by_user_id;
"""
    sql += "\nCOMMIT;\n" if apply else "\nROLLBACK;\n"
    return sql


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--preview", action="store_true", help="Preview only (default).")
    mode.add_argument("--apply", action="store_true", help="Commit approved subject/category mappings.")
    args = parser.parse_args()
    print("Lesson creator:", ADMIN_EMAIL, flush=True)
    print("Mode:", "APPLY" if args.apply else "PREVIEW (no changes)", flush=True)
    print("Grade: unchanged for all lessons.", flush=True)
    index = login_and_list()
    print(f"Retrieved {len(index)} distinct lessons from the Lessons API.", flush=True)
    if len(index) >= 1000:
        print("Note: the Lessons API may cap its list at 1000 lessons.", flush=True)
    rows, rejected = mapped_rows(index)
    if rejected:
        print("Skipped lessons with missing or mismatched metadata IDs:", ", ".join(rejected))
    if not rows:
        raise SystemExit("No matching template folders were found. No changes made.")
    print("API candidates (including lessons already classified):")
    for folder, count in sorted(Counter(row[1] for row in rows).items()):
        subject, category = FOLDER_MAPPING[folder]
        print(f"  {folder}: {count} -> {subject} / {category}")
    if args.apply and input("Confirm you reviewed the preview. Type YES to update missing values: ") != "YES":
        raise SystemExit("Canceled. No changes made.")
    # Same database login as the earlier successful backfill.
    subprocess.run(psql_command(), input=build_sql(rows, args.apply), text=True, check=True)
    print("Classification changes committed." if args.apply else
          "Preview finished; no classifications were changed.")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, subprocess.CalledProcessError, OSError) as exc:
        print(f"Classification stopped: {exc}", file=sys.stderr)
        raise SystemExit(1)
