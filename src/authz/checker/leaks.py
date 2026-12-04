"""Patterns that recognise a leaked credential (hard rule 7).

High-confidence patterns only: each one matches a credential format with a
fixed prefix, so a match is almost never a false alarm. They are used on
tracked files, the run log, and database text (outbox payloads, delivery
errors), so they stick to regex syntax Python and Postgres share: no \\b
(in Postgres that's a backspace).

Only a pattern's label (such as "webhook signing secret") ever reaches the
report, never the matched text, so the checker's output can't leak what it
finds.
"""

import re

LEAK_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    # Our own webhook signing secrets (services/signing.py).
    ("webhook signing secret", re.compile(r"whsec_[A-Za-z0-9+/]{20,}")),
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("AWS access key id", re.compile(r"(AKIA|ASIA)[0-9A-Z]{16}")),
    (
        "GitHub token",
        re.compile(
            r"(ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{22,}"
        ),
    ),
    ("Anthropic API key", re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}")),
    ("Slack token", re.compile(r"xox[abprs]-[A-Za-z0-9-]{10,}")),
]

# user:password@ in a URL. Repo files only: the password is checked against
# ALLOWED_URL_PASSWORDS below.
URL_CREDENTIALS = re.compile(r"[a-z][a-z0-9+.-]*://([^\s:/@'\"]+):([^\s@/'\"]+)@")

# "authz" is the documented throwaway password of the local docker-compose
# database and CI's service container (see docker-compose.yml, ci.yml). The
# rest are obvious dummies used by tests.
ALLOWED_URL_PASSWORDS = {"authz", "pass", "pw", "password", "test"}

# A line containing this, or following a line containing it, is not scanned
# (for deliberate examples such as a spec's published test vector).
ALLOW_PRAGMA = "secret-scan: allow"


def find_leaks(line: str) -> list[str]:
    """Labels of the credential kinds found in one line (never the text)."""
    if ALLOW_PRAGMA in line:
        return []
    found = [name for name, pattern in LEAK_PATTERNS if pattern.search(line)]
    for match in URL_CREDENTIALS.finditer(line):
        password = match.group(2)
        # Placeholders like ${DB_PASSWORD}, <password> or *** aren't secrets.
        if password in ALLOWED_URL_PASSWORDS or password[0] in "${<*":
            continue
        found.append("password in a URL")
    return found
