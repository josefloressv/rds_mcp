# Working on rds-mcp

Context for agents editing this repository. User-facing docs are in `README.md`.

## The invariant

This server must never write to a database. That is the product, not a
precaution.

- New tools **must** go through `guard.check()` for any caller-supplied SQL and
  execute via `connection.run()` or `connection.read_only_cursor()`. Never open a
  bare cursor: those helpers own the read-only transaction and the rollback.
- Anything that would modify a database belongs in `tools/advise.py`, which
  returns SQL as text. Append `advise.NEVER_EXECUTED` to the output.
- `guard.py` changes need matching cases in `tests/test_guard.py`, on both sides
  — what must pass and what must fail. Widening the allowlist without a test is
  how a write eventually gets through.

## This repository is public

No employer names, real hostnames, IP addresses, account IDs, database
endpoints, or credentials anywhere — including tests, fixtures, comments, and
commit messages. Examples use `127.0.0.1` and placeholders like
`<your-tunnel-alias>`.

## Structure

- `engines/` owns all engine-specific SQL. `tools/` must stay dialect-agnostic;
  if you find yourself writing `if mariadb` in a tool, the branch belongs in the
  engine.
- Diagnostics must degrade through `Capabilities` rather than raising raw SQL
  errors. MariaDB and MySQL differ in which views exist, `performance_schema` is
  often off, and users are often missing `PROCESS`. Probe, then explain what is
  unavailable and what would enable it.
- Tool output is read by a model with a limited context window. Route results
  through `formatting.render()` so the row and character budgets apply, and make
  truncation visible.

## Conventions

- Errors reaching the user should say what to do next, not just what failed —
  compare `connection.preflight()`, which names the tunnel command.
- Never log or return a resolved credential. `secrets.describe_ref()` returns the
  reference, which is safe.
- Prefer parameterised SQL (`%s`) over interpolation everywhere. Schema and
  table names cannot be parameterised — backtick those instead.
- Backtick every column alias. `AS reads` and `AS rows` are reserved words that
  fail only at runtime, on the server, in whichever tool you forgot to exercise.

## Before calling a change done

```bash
uv run pytest                 # unit tests, no database required
docker compose up -d          # MariaDB 11 on 127.0.0.1:3307
uv run pytest -m integration  # against the container
```

The seed schema in `tests/fixtures/seed.sql` deliberately contains an unindexed
predicate column, a redundant index, and both a `MERGE` and a `TEMPTABLE` view.
Keep those pathologies: the integration tests assert on them.
