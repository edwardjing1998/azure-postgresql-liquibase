#!/usr/bin/env python3
"""Associate lessons returned by GET /lessons with admin@example.com.

Default: preview only. Run with --apply after confirming the creator.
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


def lesson_ids(result):
    if not isinstance(result, dict) or not isinstance(result.get("lessons"), list):
        raise ValueError("The /lessons response does not contain a lessons array.")
    ids = set()
    for item in result["lessons"]:
        value = item.get("lessonId") if isinstance(item, dict) else None
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value):
            raise ValueError("Unexpected lesson ID; refusing to insert any records.")
        ids.add(value)
    if not ids:
        raise ValueError("No lessons returned by /lessons; nothing to backfill.")
    return sorted(ids)


def build_sql(ids, apply):
    # COPY input is safe because each value has been validated against the API's ID format.
    if not ids or any(not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value) for value in ids):
        raise ValueError("Invalid lesson ID list.")
    sql = """BEGIN;

CREATE TEMP TABLE backfill_lesson_ids (
    lesson_id VARCHAR(100) PRIMARY KEY
) ON COMMIT DROP;

COPY backfill_lesson_ids (lesson_id) FROM STDIN;
""" + "\n".join(sorted(set(ids))) + "\n\\.\n" + """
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

SELECT current_database() AS database_name,
       current_user AS database_user;
SELECT id AS creator_user_id, email AS creator_email
FROM backfill_target;

SELECT COUNT(*) AS lessons_returned,
       COUNT(*) FILTER (WHERE a.lesson_id IS NULL) AS missing_authorship,
       COUNT(*) FILTER (
           WHERE a.created_by_user_id = t.id
       ) AS already_assigned_to_admin,
       COUNT(*) FILTER (
           WHERE a.lesson_id IS NOT NULL AND a.created_by_user_id <> t.id
       ) AS existing_other_creators
FROM backfill_lesson_ids l
CROSS JOIN backfill_target t
LEFT JOIN learning.lesson_authorship a ON a.lesson_id = l.lesson_id;
"""
    if apply:
        sql += """
WITH inserted AS (
    INSERT INTO learning.lesson_authorship (
        lesson_id,
        created_by_user_id,
        created_at,
        attribution_source,
        recorded_by_user_id
    )
    SELECT l.lesson_id, t.id, NULL,
           'legacy_backfill', t.id
    FROM backfill_lesson_ids l
    CROSS JOIN backfill_target t
    WHERE TRUE
    ON CONFLICT (lesson_id) DO NOTHING
    RETURNING lesson_id
)
SELECT COUNT(*) AS inserted_records
FROM inserted;

SELECT u.email AS creator_email, COUNT(*) AS associated_lessons
FROM learning.lesson_authorship a
JOIN backfill_lesson_ids l ON l.lesson_id = a.lesson_id
JOIN public.app_users u ON u.id = a.created_by_user_id
GROUP BY u.email
ORDER BY u.email;

COMMIT;
"""
    else:
        sql += "\nROLLBACK;\n"
    return sql


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Commit missing authorships; default is preview.")
    args = parser.parse_args()

    print("Lesson creator:", ADMIN_EMAIL, flush=True)
    print("Mode:", "APPLY" if args.apply else "PREVIEW (no authorship changes)", flush=True)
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

    ids = lesson_ids(request_json("/lessons", token=token))
    print(f"Retrieved {len(ids)} distinct lesson IDs from the Lessons API.", flush=True)
    if len(ids) >= 1000:
        print("Note: the existing API may cap its list at 1000 lessons.", flush=True)
    if args.apply:
        confirm = input(f"Confirm these existing lessons were created by {ADMIN_EMAIL}. Type YES to insert missing authorships: ")
        if confirm != "YES":
            raise SystemExit("Canceled; no authorship changes.")

    # psql prompts separately for the PostgreSQL password. Credentials and
    # API tokens are never included in the SQL or command arguments.
    sql = build_sql(ids, args.apply)
    subprocess.run(
        ["psql", "-X", "-W", "-v", "ON_ERROR_STOP=1",
         "-v", f"owner_email={ADMIN_EMAIL}", "--dbname", DB_CONN],
        input=sql, text=True, check=True,
    )
    print("Backfill committed." if args.apply else "Preview finished; no records were inserted.")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, subprocess.CalledProcessError, FileNotFoundError) as exc:
        print(f"Backfill stopped: {exc}", file=sys.stderr)
        raise SystemExit(1)
