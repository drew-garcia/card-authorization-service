"""Checks on the repository itself: rules 3 (code scan), 6 and 7.

These don't need a database. They read git and the source tree, so they
work the same locally and in CI.
"""

import ast
import re
import subprocess
from pathlib import Path

from alembic.script import ScriptDirectory
from alembic.script.revision import RevisionError
from alembic.util import CommandError

from authz.checker.leaks import ALLOW_PRAGMA, find_leaks
from authz.checker.report import Findings
from authz.settings import Settings

MIGRATIONS_DIR = "migration/versions"
# A push that creates a branch has no "before" commit; GitHub sends all zeros.
NULL_SHA = "0" * 40
# Text files bigger than this aren't scanned (lockfiles, logs).
MAX_SCAN_BYTES = 1_000_000
# Settings fields with names like these hold credentials: no default allowed.
CREDENTIAL_FIELD = re.compile(r"(^|_)(url|dsn|secret|password|passwd|token|key)$")
BALANCE_COLUMN = "available_cents"


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=False
    )


# Rule 6 ---------------------------------------------------------------------


def check_migrations_unchanged(
    repo: Path, base: str | None, findings: Findings
) -> None:
    """No migration that existed at `base` was modified, deleted or renamed.

    `base` is the commit the change is measured from: the PR's base commit,
    or the commit before a push. Migrations there have been (or will be)
    applied somewhere, so only additions are allowed. `git diff <base>`
    compares with the working tree, so uncommitted edits count too.
    """
    name = f"migrations that exist at the base are unchanged ({MIGRATIONS_DIR})"
    if not base or base == NULL_SHA:
        findings.skipped(6, name, "no base commit given (--migrations-base)")
        return
    if _git(repo, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}").returncode:
        # A base was asked for but isn't there (e.g. a shallow clone in CI).
        # Failing beats silently checking nothing.
        findings.ran(6, name, [f"base {base!r} is not a commit in this clone"])
        return
    diff = _git(repo, "diff", "--name-status", "-M", base, "--", MIGRATIONS_DIR)
    if diff.returncode:
        findings.ran(6, name, [f"git diff failed: {diff.stderr.strip()}"])
        return
    problems: list[str] = []
    for line in diff.stdout.splitlines():
        status, *paths = line.split("\t")
        # A: added. Anything else (M, D, R, T, C) touched an existing file.
        if status != "A":
            problems.append(f"{status[0]} {' -> '.join(paths)}")
    findings.ran(6, name, problems)


def migration_script(repo: Path) -> ScriptDirectory:
    return ScriptDirectory(str(repo / "migration"))


def check_migration_chain(script: ScriptDirectory, findings: Findings) -> None:
    """The migrations form one line: a single head, every parent present."""
    problems: list[str] = []
    try:
        heads = script.get_heads()
        # Walking from head to base raises if a down_revision is missing.
        revisions = list(script.walk_revisions())
    except (RevisionError, CommandError) as e:
        findings.ran(6, "migrations form a single chain", [f"{type(e).__name__}: {e}"])
        return
    if len(heads) != 1:
        problems.append(f"{len(heads)} heads: {sorted(heads)} (merge them)")
    if not revisions:
        problems.append("no migrations found")
    findings.ran(6, "migrations form a single chain", problems)


# Rule 7 ---------------------------------------------------------------------


def check_no_secrets_in_repo(repo: Path, findings: Findings) -> None:
    files = _git(repo, "ls-files", "-z")
    if files.returncode:
        findings.skipped(7, "no secrets in tracked files", "not a git repository")
        findings.skipped(7, ".env is untracked and ignored", "not a git repository")
        return
    tracked = [p for p in files.stdout.split("\0") if p]

    env_problems = [
        f"{p} is tracked"
        for p in tracked
        if re.fullmatch(r"(.*/)?\.env(\..+)?", p) and not p.endswith(".env.example")
    ]
    # check-ignore matches the path against .gitignore whether or not it exists.
    if _git(repo, "check-ignore", "--quiet", "--no-index", ".env").returncode:
        env_problems.append(".env is not in .gitignore")
    findings.ran(7, ".env is untracked and ignored", env_problems)

    problems: list[str] = []
    for rel in tracked:
        path = repo / rel
        try:
            if path.stat().st_size > MAX_SCAN_BYTES:
                continue
            data = path.read_bytes()
        except OSError:
            continue  # deleted in the working tree
        if b"\0" in data:
            continue  # binary
        text = data.decode("utf-8", errors="replace")
        previous = ""
        for number, line in enumerate(text.splitlines(), start=1):
            # find_leaks skips a line carrying the pragma; this also skips
            # the line after one, for when the pragma needs its own line.
            allowed = ALLOW_PRAGMA in previous
            previous = line
            if allowed:
                continue
            for kind in find_leaks(line):
                problems.append(f"{rel}:{number}: {kind}")
    findings.ran(7, "no secrets in tracked files", problems)


def check_settings_have_no_secret_defaults(findings: Findings) -> None:
    """Credential-like settings must come from the environment, never a default."""
    problems = [
        f"Settings.{name} has a default"
        for name, field in Settings.model_fields.items()
        if CREDENTIAL_FIELD.search(name) and not field.is_required()
    ]
    findings.ran(7, "credential settings have no default", problems)


# Rule 3 ---------------------------------------------------------------------


def _mentions_balance(node: ast.AST) -> bool:
    """True if `node` reads the balance column, e.g. col(CardRow.available_cents)."""
    return any(
        isinstance(n, ast.Attribute) and n.attr == BALANCE_COLUMN
        for n in ast.walk(node)
    )


def _chain(call: ast.Call) -> list[ast.Call]:
    """The calls of a method chain, outermost first.

    update(CardRow).where(...).values(...) is a Call whose func is
    Attribute(value=Call(...), attr="values"), and so on down.
    """
    calls: list[ast.Call] = []
    node: ast.AST = call
    while isinstance(node, ast.Call):
        calls.append(node)
        func = node.func
        node = func.value if isinstance(func, ast.Attribute) else func
    return calls


def _method(call: ast.Call) -> str | None:
    return call.func.attr if isinstance(call.func, ast.Attribute) else None


def _has_balance_guard(chain: list[ast.Call]) -> bool:
    """A .where(...) in the chain compares the balance with >=, > or <=, <."""
    for call in chain:
        if _method(call) != "where":
            continue
        for arg in call.args:
            for n in ast.walk(arg):
                if (
                    isinstance(n, ast.Compare)
                    and any(
                        isinstance(op, ast.GtE | ast.Gt | ast.LtE | ast.Lt)
                        for op in n.ops
                    )
                    and _mentions_balance(n)
                ):
                    return True
    return False


# The only functions allowed to subtract from the balance with no WHERE guard:
# (file path ending, function name). A stand-in advice records a debit the
# network has already approved, so it may take the card below zero
# (design-notes/stand-in-advices.md). It must still be relative to the
# column; only the guard is waived, and only here.
UNGUARDED_DEBITS_ALLOWED = {("services/advices.py", "_debit")}


def _enclosing_functions(tree: ast.AST) -> dict[int, str]:
    """id(node) -> name of the innermost function it is in."""
    owner: dict[int, str] = {}

    def visit(node: ast.AST, current: str | None) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            current = node.name
        if current is not None:
            owner[id(node)] = current
        for child in ast.iter_child_nodes(node):
            visit(child, current)

    visit(tree, None)
    return owner


def _unguarded_debit_allowed(filename: str, function: str | None) -> bool:
    path = filename.replace("\\", "/")
    return any(
        path.endswith(suffix) and function == name
        for suffix, name in UNGUARDED_DEBITS_ALLOWED
    )


# SET available_cents = :param (an absolute value computed in Python).
RAW_ABSOLUTE_SET = re.compile(r"SET\s+available_cents\s*=\s*:\w+", re.IGNORECASE)


def scan_balance_writes(source: str, filename: str) -> list[str]:
    """Flag balance writes that could be read-then-write in Python (heuristic).

    Allowed: UPDATE ... SET available_cents = available_cents +/- x, and a
    debit (minus) only with a WHERE that compares the balance, such as
    available_cents >= :amount. Flagged:
    - assigning to .available_cents on an object (ORM read-modify-write)
    - .values(available_cents=...) not computed from the column itself
    - a .values(available_cents=available_cents - x) with no balance guard
    - raw SQL setting available_cents to a bound parameter
    Building a new row (CardRow(available_cents=...)) is fine: there's no
    existing balance to lose.
    """
    tree = ast.parse(source, filename=filename)
    problems: list[str] = []
    functions = _enclosing_functions(tree)

    def flag(node: ast.AST, why: str) -> None:
        problems.append(f"{filename}:{getattr(node, 'lineno', '?')}: {why}")

    # Only whole chains: skip a Call that is itself the inside of a longer chain.
    inner: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            inner.update(id(c) for c in _chain(node)[1:])

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign | ast.AugAssign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Attribute) and target.attr == BALANCE_COLUMN:
                    flag(node, f"assigns .{BALANCE_COLUMN} in Python")
        elif isinstance(node, ast.Call) and id(node) not in inner:
            chain = _chain(node)
            for call in chain:
                if _method(call) != "values":
                    continue
                for kw in call.keywords:
                    if kw.arg != BALANCE_COLUMN:
                        continue
                    value = kw.value
                    if not (isinstance(value, ast.BinOp) and _mentions_balance(value)):
                        flag(
                            call,
                            f"sets {BALANCE_COLUMN} to a value not computed from the column",
                        )
                    elif (
                        isinstance(value.op, ast.Sub)
                        and not _has_balance_guard(chain)
                        and not _unguarded_debit_allowed(
                            filename, functions.get(id(call))
                        )
                    ):
                        flag(
                            call,
                            f"subtracts from {BALANCE_COLUMN} with no WHERE guard on it",
                        )
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and RAW_ABSOLUTE_SET.search(node.value)
        ):
            flag(node, f"raw SQL sets {BALANCE_COLUMN} to a parameter")
    return problems


def check_balance_writes(source_root: Path, findings: Findings) -> None:
    problems: list[str] = []
    for path in sorted(source_root.rglob("*.py")):
        problems.extend(scan_balance_writes(path.read_text(), str(path)))
    findings.ran(
        3, "code changes balances only relative to the column (static scan)", problems
    )
