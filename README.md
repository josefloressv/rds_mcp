# rds-mcp

A read-only [MCP](https://modelcontextprotocol.io) server for investigating
MySQL and MariaDB databases from an AI assistant.

It exists for the moment when a query starts timing out and the answer is
somewhere in the process list, the lock waits, the slow-query digests, and the
index definitions — four different places, each with SQL you half-remember.
This server turns those into tools, so the investigation happens in the
conversation instead of across four editor tabs.

**It never writes.** When the investigation concludes that a change is needed,
it hands you the SQL to run yourself.

## Safety model

Writes are prevented at five independent layers, so no single bug is enough to
let one through:

1. **Statement gate.** Only `SELECT`, `WITH … SELECT`, `SHOW`, `DESCRIBE`, and
   `EXPLAIN` are accepted. Multi-statement input, MySQL executable comments
   (`/*! … */`), `INTO OUTFILE`, `LOAD_FILE`, `FOR UPDATE`, `GET_LOCK`,
   `SLEEP`, `BENCHMARK`, and `SET GLOBAL` are all rejected.
2. **Protocol.** The connection is opened without `CLIENT_MULTI_STATEMENTS`, so
   the server itself refuses stacked statements.
3. **Session.** `SET SESSION TRANSACTION READ ONLY`, plus a statement timeout
   and a short lock-wait timeout.
4. **Transaction.** Every tool runs inside `START TRANSACTION READ ONLY` and
   always ends in `ROLLBACK`.
5. **Output budget.** Row and character caps, so a careless query cannot flood
   the conversation.

> **The statement gate is not the security boundary — a read-only database user
> is.** The layers above turn mistakes into clear errors; only database
> privileges make writes actually impossible. Run
> `suggest_statement(kind="create_readonly_user")` to generate the grants.

### Explaining a slow write

Diagnosing a slow `UPDATE` or `DELETE` is often the whole investigation, but
this server never sends one to the database. Prefixing it with `EXPLAIN` does
not help either: the server refuses to plan DML inside a read-only transaction,
and `EXPLAIN UPDATE` requires the `UPDATE` privilege — which is exactly what a
read-only user does not have.

So `explain_query` rewrites the statement into the `SELECT` with the same access
path (`UPDATE team SET … WHERE x = 1` becomes `SELECT * FROM team WHERE x = 1`)
and plans that instead. The output says so explicitly. When the rewrite cannot
be made faithfully — a multi-table `UPDATE`, for instance — the tool refuses
rather than reporting a plan for a different query.

MariaDB's `ANALYZE UPDATE` genuinely executes the statement, so `ANALYZE`-prefixed
DML is rejected outright and never rewritten.

## Install

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone <this repo>
cd rds-mcp
uv sync
```

## Configure

Copy the example config to `~/.config/rds-mcp/profiles.yaml` (or point
`RDS_MCP_CONFIG` elsewhere) and edit it:

```bash
mkdir -p ~/.config/rds-mcp
cp profiles.example.yaml ~/.config/rds-mcp/profiles.yaml
```

A profile describes how to reach one database. It contains **no secrets** — the
`password_ref` field is a reference resolved at connect time:

| Scheme | Example | Notes |
| --- | --- | --- |
| `op://` | `op://Private/prod-db/password` | 1Password CLI. Needs `op` installed and signed in. Nothing on disk. |
| `env:` | `env:PROD_DB_PASSWORD` | Environment variable of the server process. |
| `dotenv:` | `dotenv:LOCAL_DB_PASSWORD` | A `.env` file in the working directory. Plaintext — development only. |

Resolved credentials are cached in memory for ten minutes, never logged, and
never returned by any tool. `list_profiles` shows the reference, not the value.

Keep the config outside the repository. `.gitignore` excludes `profiles.yaml`
and `.env` anyway, but the file describes your infrastructure and does not
belong in version control.

## Reaching a private database

Managed databases usually sit in a private subnet, reached through a bastion
host. This server does not know about SSH, cloud providers, or credentials
vaults — it only ever connects to a local port. Forward one first:

```sshconfig
# ~/.ssh/config
Host my-prod-tunnel
    HostName <bastion-address>
    User <bastion-user>
    IdentityFile ~/.ssh/<key>
    LocalForward 3309 <database-endpoint>:3306
```

```bash
ssh -f -N my-prod-tunnel
```

Then point the profile at `127.0.0.1:3309` and record that command as
`tunnel_hint`. When the port is closed, tools fail with the command to run
rather than a socket traceback.

Note that certificate verification through a tunnel verifies the chain but not
the hostname: the client connects to `127.0.0.1` while the certificate names the
real endpoint, so a name check could never pass.

## Register with Claude Code

```bash
claude mcp add rds -- uv run --directory /path/to/rds-mcp rds-mcp
```

Or in `.mcp.json`:

```json
{
  "mcpServers": {
    "rds": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/rds-mcp", "rds-mcp"],
      "env": { "RDS_MCP_CONFIG": "~/.config/rds-mcp/profiles.yaml" }
    }
  }
}
```

All tools take an optional `profile` argument; without it, `default_profile` is
used.

## Tools

| Tool | Answers |
| --- | --- |
| `list_profiles` | What can I connect to, and is the tunnel up? |
| `check_connection` | What version is this, and what can it be asked? |
| `reload_config` | Pick up config edits without restarting. |
| `list_databases` | What databases exist, and how big are they? |
| `list_tables` | What tables and views are in here? |
| `describe_table` | Columns, indexes, foreign keys, DDL — or a view's algorithm. |
| `index_check` | Is there an index that can serve a lookup on these columns? |
| `run_query` | Arbitrary read-only SQL. |
| `explain_query` | What access path does the optimiser choose? |
| `active_queries` | What is running right now, and for how long? |
| `blocking_locks` | Who is waiting on a lock, and who holds it? |
| `slow_queries` | What has been slow, by total or average time? |
| `table_stats` | How big is this table really? |
| `index_report` | Which indexes are never read or redundant? |
| `server_status` | Buffer pool hit rate, connections, temp tables, lock waits. |
| `replication_status` | Is the replica healthy, and how far behind? |
| `suggest_statement` | Give me the SQL to fix this — to run myself. |

### Worked example

A statement times out while the server sits near-idle on CPU. That combination
points at a full table scan on an unindexed column, not at resource exhaustion —
but it is worth confirming rather than assuming:

1. `active_queries(min_seconds=5)` — is it actually running long?
2. `blocking_locks` — rule out lock contention.
3. `index_check(table="team", columns=["marked_for_drop"])` — is the predicate
   indexed at all?
4. `explain_query("UPDATE team SET … WHERE marked_for_drop = 1")` — confirm
   `type: ALL` and rows examined ≈ table size.
5. `table_stats` — how many rows is that scan crossing?
6. `suggest_statement(kind="add_index", …)` — the DDL to apply yourself.

If the slow statement queries a *view*, run `describe_table` on it. A
`TEMPTABLE` view is materialised before the outer query runs, so the base
tables' indexes cannot help — a `COUNT(*)` against it pays for the whole view
every time.

## Capability differences

MariaDB and MySQL diverge in exactly the areas this server inspects: MariaDB has
no `sys` schema, dropped `INNODB_LOCK_WAITS` in 10.6, and in 10.5 both renamed
`SHOW SLAVE STATUS` and split `REPLICATION CLIENT` into `BINLOG MONITOR` and
`SLAVE MONITOR` — keeping the old name as an alias for the first of those, so a
user granted `REPLICATION CLIENT` on 10.5+ still cannot read replica status.
`performance_schema` is frequently off, and a restricted user may lack `PROCESS`.

Rather than assume, the server probes each connection once and every tool
reports what is unavailable and why. Run `check_connection` to see the whole
picture before an investigation.

## Local development

```bash
docker compose up -d          # MariaDB 11 on 127.0.0.1:3307
uv run pytest                 # unit tests need no database
uv run pytest -m integration  # these use the container
```

The integration tests generate their own profile pointing at the container, so
they need neither a `.env` nor a `profiles.yaml`. Without the container running
they skip rather than fail.

The seed schema deliberately includes an unindexed predicate column, a redundant
index, a `MERGE` view, and a `TEMPTABLE` view, so the worked example above is
reproducible offline.

## Troubleshooting

| Symptom | Cause |
| --- | --- |
| `nothing is listening on 127.0.0.1:<port>` | The SSH tunnel is down. Run the `tunnel_hint` command. |
| `could not read op://… (vault is locked)` | Run `op signin`. |
| Process list shows only your own connections | The user lacks `PROCESS`. |
| `performance_schema is OFF` | Enable the parameter; it needs a restart. |
| `you need (at least one of) the SLAVE MONITOR privilege(s)` | On MariaDB 10.5+, `REPLICATION CLIENT` is not enough for replica status. Grant `SLAVE MONITOR`. |
| `slow_query_log writes to FILE` | SQL cannot read it. Set `log_output=TABLE`, or fetch the file from your provider — on RDS, `aws rds download-db-log-file-portion`. |
| `Access denied` on connect | Check the credential reference and that the user may connect from the bastion's address. |

## Adding another engine

`engines/base.py` defines the seam. A new engine implements `probe()` and the
statement builders; `tools/` contains no engine-specific SQL.

## License

MIT
