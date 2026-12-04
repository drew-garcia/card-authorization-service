"""The invariant checker: checks CLAUDE.md's 7 hard rules after a run.

`uv run authz-check-invariants` (see cli.py). The checks come from three places:

- db.py: the database, read in one consistent snapshot (rules 1-7).
- runlog.py: a network simulator JSONL log, cross-checked with the database
  (rules 1, 4 and 7).
- repo.py: the repository itself: migrations, secrets, and a scan of the
  code for read-then-write balance updates (rules 3, 6 and 7).

Every check only reads. report.py collects the results per rule.
"""
