"""The invariant checker's repository checks: migrations, secrets, balance writes.

Secrets in this file are built at runtime ("whsec_" + "Q" * 32) so the file
itself never contains one; the checker scans it too.
"""

import subprocess
from pathlib import Path

import pytest

from authz.checker import repo
from authz.checker.leaks import find_leaks
from authz.checker.report import Findings, Status

REPO_ROOT = Path(__file__).resolve().parents[2]


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


@pytest.fixture
def git_repo(tmp_path: Path) -> tuple[Path, str]:
    """A repo with one committed migration; returns (path, that commit)."""
    _git(tmp_path, "init", "-q")
    versions = tmp_path / "migration" / "versions"
    versions.mkdir(parents=True)
    (versions / "001_first.py").write_text("revision = '001'\n")
    (tmp_path / ".gitignore").write_text(".env\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "first")
    return tmp_path, _git(tmp_path, "rev-parse", "HEAD")


def _only(findings: Findings) -> tuple[Status, list[str], str | None]:
    [check] = findings.checks
    return check.status, check.messages, check.skipped


# Rule 6


def test_adding_a_migration_is_fine(git_repo: tuple[Path, str]) -> None:
    path, base = git_repo
    (path / "migration/versions/002_second.py").write_text("revision = '002'\n")
    _git(path, "add", ".")
    _git(path, "commit", "-q", "-m", "second")
    findings = Findings()
    repo.check_migrations_unchanged(path, base, findings)
    assert _only(findings)[0] == Status.PASS


@pytest.mark.parametrize("commit", [True, False], ids=["committed", "uncommitted"])
def test_editing_an_applied_migration_is_caught(
    git_repo: tuple[Path, str], commit: bool
) -> None:
    path, base = git_repo
    (path / "migration/versions/001_first.py").write_text(
        "revision = '001'  # edited\n"
    )
    if commit:
        _git(path, "commit", "-qam", "edit")
    findings = Findings()
    repo.check_migrations_unchanged(path, base, findings)
    status, messages, _ = _only(findings)
    assert status == Status.FAIL
    assert messages == ["M migration/versions/001_first.py"]


def test_deleting_or_renaming_an_applied_migration_is_caught(
    git_repo: tuple[Path, str],
) -> None:
    path, base = git_repo
    _git(
        path,
        "mv",
        "migration/versions/001_first.py",
        "migration/versions/001_renamed.py",
    )
    findings = Findings()
    repo.check_migrations_unchanged(path, base, findings)
    status, messages, _ = _only(findings)
    assert status == Status.FAIL
    assert messages[0].startswith("R migration/versions/001_first.py ->")


@pytest.mark.parametrize("base", [None, "", repo.NULL_SHA])
def test_no_base_skips_the_check(git_repo: tuple[Path, str], base: str | None) -> None:
    findings = Findings()
    repo.check_migrations_unchanged(git_repo[0], base, findings)
    assert _only(findings)[0] == Status.SKIP


def test_a_base_that_is_not_there_fails_rather_than_passing(
    git_repo: tuple[Path, str],
) -> None:
    findings = Findings()
    repo.check_migrations_unchanged(git_repo[0], "origin/nope", findings)
    status, messages, _ = _only(findings)
    assert status == Status.FAIL
    assert "not a commit" in messages[0]


def test_the_real_migrations_form_one_chain() -> None:
    findings = Findings()
    repo.check_migration_chain(repo.migration_script(REPO_ROOT), findings)
    assert findings.ok, findings.render()


# Rule 7


def test_find_leaks_knows_each_kind() -> None:
    samples = {
        "webhook signing secret": "whsec_" + "Q" * 32,
        "private key": "-----BEGIN RSA " + "PRIVATE KEY-----",
        "AWS access key id": "AKIA" + "Q" * 16,
        "GitHub token": "ghp_" + "a" * 36,
        "Anthropic API key": "sk-ant-" + "a" * 30,
        "Slack token": "xoxb-" + "1" * 12,
        "password in a URL": "postgresql://app:" + "hunter2" + "@db/prod",
    }
    for kind, sample in samples.items():
        assert find_leaks(f"value = {sample!r}") == [kind], kind


def test_find_leaks_allows_dummies_placeholders_and_the_pragma() -> None:
    url = "postgresql+psycopg://authz:" + "{}@localhost/authz"
    for password in ("authz", "pass", "${DB_PASSWORD}", "<password>", "***"):
        assert find_leaks(url.format(password)) == [], password
    assert find_leaks("whsec_" + "Q" * 32 + "  # secret-scan: allow") == []


def _scan(path: Path) -> Findings:
    findings = Findings()
    repo.check_no_secrets_in_repo(path, findings)
    return findings


def _failed(findings: Findings) -> dict[str, list[str]]:
    return {c.name: c.messages for c in findings.checks if c.status == Status.FAIL}


def test_a_committed_secret_is_caught(git_repo: tuple[Path, str]) -> None:
    path, _ = git_repo
    (path / "config.py").write_text(f"SECRET = {'whsec_' + 'Q' * 32!r}\n")
    _git(path, "add", "config.py")
    failed = _failed(_scan(path))
    assert failed == {
        "no secrets in tracked files": ["config.py:1: webhook signing secret"]
    }


def test_untracked_files_are_not_scanned(git_repo: tuple[Path, str]) -> None:
    path, _ = git_repo
    (path / "scratch.py").write_text(f"SECRET = {'whsec_' + 'Q' * 32!r}\n")
    assert _scan(path).ok


def test_the_pragma_on_the_line_before_allows_a_known_example(
    git_repo: tuple[Path, str],
) -> None:
    path, _ = git_repo
    (path / "test_vector.py").write_text(
        "# The spec's published example. secret-scan: allow\n"
        f"SECRET = {'whsec_' + 'Q' * 32!r}\n"
        f"OTHER = {'whsec_' + 'R' * 32!r}\n"
    )
    _git(path, "add", ".")
    failed = _failed(_scan(path))
    # Only the next line is allowed, not the rest of the file.
    assert failed == {
        "no secrets in tracked files": ["test_vector.py:3: webhook signing secret"]
    }


def test_a_tracked_env_file_is_caught(git_repo: tuple[Path, str]) -> None:
    path, _ = git_repo
    (path / ".env").write_text("DATABASE_URL=x\n")
    (path / ".env.example").write_text("DATABASE_URL=x\n")
    _git(path, "add", "-f", ".env", ".env.example")
    assert _failed(_scan(path)) == {
        ".env is untracked and ignored": [".env is tracked"]
    }


def test_env_missing_from_gitignore_is_caught(git_repo: tuple[Path, str]) -> None:
    path, _ = git_repo
    (path / ".gitignore").write_text("")
    assert _failed(_scan(path)) == {
        ".env is untracked and ignored": [".env is not in .gitignore"]
    }


def test_this_repository_has_no_secrets() -> None:
    findings = _scan(REPO_ROOT)
    repo.check_settings_have_no_secret_defaults(findings)
    assert findings.ok, findings.render()


# Rule 3: the static scan


@pytest.mark.parametrize(
    ("source", "why"),
    [
        ("card.available_cents = new_balance", "assigns .available_cents in Python"),
        ("card.available_cents -= amount", "assigns .available_cents in Python"),
        (
            "s.exec(update(CardRow).where(CardRow.id == i).values(available_cents=balance - amount))",
            "not computed from the column",
        ),
        (
            (
                "s.exec(update(CardRow).where(CardRow.id == i)"
                ".values(available_cents=col(CardRow.available_cents) - amount))"
            ),
            "no WHERE guard",
        ),
        (
            's.exec(text("UPDATE cards SET available_cents = :balance WHERE id = :id"))',
            "raw SQL",
        ),
    ],
)
def test_read_then_write_balance_updates_are_flagged(source: str, why: str) -> None:
    [problem] = repo.scan_balance_writes(source, "bad.py")
    assert problem.startswith("bad.py:1:") and why in problem


@pytest.mark.parametrize(
    "source",
    [
        # The shipped debit: relative, guarded in the same statement.
        (
            "update(CardRow).where(CardRow.id == i, col(CardRow.available_cents) >= a)"
            ".values(available_cents=col(CardRow.available_cents) - a).returning(x)"
        ),
        # The guard may come after .values().
        (
            "update(CardRow).values(available_cents=CardRow.available_cents - a)"
            ".where(CardRow.available_cents >= a)"
        ),
        # A release only adds, so it needs no guard.
        "update(CardRow).where(CardRow.id == i).values(available_cents=col(CardRow.available_cents) + r)",
        'text("UPDATE cards SET available_cents = available_cents + :released")',
        # A new card has no balance to lose.
        "CardRow(limit_cents=b, available_cents=b)",
    ],
)
def test_atomic_balance_updates_are_not_flagged(source: str) -> None:
    assert repo.scan_balance_writes(source, "ok.py") == []


UNGUARDED_DEBIT = (
    "def {name}():\n"
    "    update(CardRow).where(CardRow.id == i)"
    ".values(available_cents=col(CardRow.available_cents) - a)\n"
)


def test_only_the_stand_in_debit_may_skip_the_balance_guard() -> None:
    allowed = UNGUARDED_DEBIT.format(name="_debit")
    assert repo.scan_balance_writes(allowed, "src/authz/services/advices.py") == []
    # The same code anywhere else, or in another function, is still flagged.
    for source, filename in [
        (allowed, "src/authz/services/authorizations.py"),
        (UNGUARDED_DEBIT.format(name="_other"), "src/authz/services/advices.py"),
    ]:
        [problem] = repo.scan_balance_writes(source, filename)
        assert "no WHERE guard" in problem


def test_the_stand_in_debit_must_still_be_relative_to_the_column() -> None:
    source = "def _debit():\n    update(CardRow).values(available_cents=balance - a)\n"
    [problem] = repo.scan_balance_writes(source, "src/authz/services/advices.py")
    assert "not computed from the column" in problem


def test_the_service_code_passes_the_scan() -> None:
    findings = Findings()
    repo.check_balance_writes(REPO_ROOT / "src" / "authz", findings)
    assert findings.ok, findings.render()
