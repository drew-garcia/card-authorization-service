"""`uv run authz-check-invariants`: check the 7 hard rules, after a run or any time.

Exit codes, as for the simulator: 0 every rule holds, 1 a rule is broken,
2 the check couldn't run (no database, unreadable log, bad flags).
"""

import argparse
import sys
from pathlib import Path

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from authz.checker import db, repo, runlog
from authz.checker.report import Findings
from authz.services.velocity import VelocityLimits


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="authz-check-invariants",
        description=(
            "Check CLAUDE.md's 7 hard rules against the database, a simulator "
            "run log and the repository. Read-only: safe on a live database."
        ),
    )
    p.add_argument("--database-url", help="default: DATABASE_URL (environment or .env)")
    p.add_argument("--log", type=Path, help="a simulator JSONL run log to cross-check")
    p.add_argument(
        "--migrations-base",
        metavar="REF",
        help="commit to compare migration files with (e.g. origin/main); "
        "without it, the 'migrations unchanged' check is skipped",
    )
    p.add_argument(
        "--allow-legacy-rows",
        action="store_true",
        help="the database has rows from before the outbox and holds existed: "
        "require at most one event (and hold) per change, not exactly one",
    )
    p.add_argument("--repo", type=Path, default=Path.cwd(), help="repository root")
    p.add_argument("--json", type=Path, help="also write the report as JSON here")
    return p


def _database_url(arg: str | None) -> str:
    if arg:
        return arg
    from authz.settings import get_settings  # only when needed: it requires the URL

    return get_settings().database_url


def _velocity_limits() -> VelocityLimits | None:
    """The limits the API runs with, from the same settings (environment, .env).

    None when they're turned off, or when the settings can't be read (no
    REDIS_URL, say, with --database-url given): the limit checks are then
    skipped, which the report says.
    """
    from authz.settings import get_settings

    try:
        settings = get_settings()
    except ValueError:
        return None
    if not settings.velocity_enabled:
        return None
    return VelocityLimits.from_settings(settings)


def run_checks(
    engine: Engine,
    *,
    repo_root: Path,
    log: Path | None = None,
    migrations_base: str | None = None,
    strict: bool = True,
    velocity: VelocityLimits | None = None,
) -> Findings:
    """Every check, in rule order where possible. Raises if one can't run.

    velocity: the API's limits, for the fail-open policy checks; None skips
    the limit checks.
    """
    findings = Findings()
    script = repo.migration_script(repo_root)

    db.check_database(engine, findings, strict=strict, velocity=velocity)
    repo.check_balance_writes(repo_root / "src" / "authz", findings)
    repo.check_migration_chain(script, findings)
    repo.check_migrations_unchanged(repo_root, migrations_base, findings)
    db.check_schema_version(engine, script, findings)
    repo.check_no_secrets_in_repo(repo_root, findings)
    repo.check_settings_have_no_secret_defaults(findings)
    if log is None:
        findings.skipped(
            4, "repeats get the original answer (run log)", "no --log given"
        )
    else:
        runlog.check_run_log(log, engine, findings)
    return findings


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    try:
        engine = create_engine(_database_url(args.database_url))
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except (SQLAlchemyError, ValueError) as e:
        # ValueError: pydantic's ValidationError when DATABASE_URL is unset.
        print(f"authz-check-invariants: can't reach the database: {e}", file=sys.stderr)
        sys.exit(2)
    try:
        findings = run_checks(
            engine,
            repo_root=args.repo.resolve(),
            log=args.log,
            migrations_base=args.migrations_base,
            strict=not args.allow_legacy_rows,
            velocity=_velocity_limits(),
        )
    except (runlog.LogError, SQLAlchemyError) as e:
        print(f"authz-check-invariants: {e}", file=sys.stderr)
        sys.exit(2)
    finally:
        engine.dispose()
    print(findings.render())
    if args.json:
        findings.write_json(args.json)
    sys.exit(0 if findings.ok else 1)


if __name__ == "__main__":
    main()
