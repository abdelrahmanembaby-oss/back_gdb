# What Is Alembic

Alembic is a database migration tool designed to manage schema changes for relational
databases.
It works alongside SQLAlchemy and tracks how a database schema evolves over time.

Alembic does not decide what your schema should look like.
It only records and applies the steps required to move from one known state to another.

# Why Alembic Exists

Relational databases require explicit, ordered changes to schema.
Unlike schemaless systems, tables, columns, constraints, and indexes must be created,
altered, or removed deliberately.

Alembic provides:

- A history of schema changes
- A repeatable way to apply those changes
- A safety mechanism that prevents unknown states from being used silently

# Core Components of Alembic

Alembic consists of three core parts:

1. Migration scripts — Python files describing schema changes
2. The alembic_version table — records the current revision in the database
3. The migration runner — applies scripts in strict order

Together, these form a contract between code and database.

# How Alembic Works Internally

When Alembic runs, it:

- Reads the current revision from the database
- Builds a path of migrations to reach the target revision
- Executes each migration in order
- Updates the alembic_version table

If any step fails, execution stops.


# Alembic and SQLAlchemy Models

SQLAlchemy models represent the desired schema state.
Alembic migrations represent how to reach that state.

Autogeneration compares models to the database and proposes changes,
but the developer is always responsible for reviewing migrations.

# What Alembic Does Not Do

Alembic does not:

- Automatically fix schema drift
- Protect data from destructive migrations
- Infer intent such as renames
- Make unsafe guesses

Strictness is intentional.


# Purpose of This Document

This document explains why production systems should run only `alembic upgrade head`
during application startup or deployment, and why additional branching logic such as
automatic `alembic stamp head` is unsafe.

It is intended for backend and DevOps engineers responsible for deployment safety.

# Core Principle

Alembic is a strict migration system. It assumes that:

- All schema changes are expressed as migrations
- The database schema history is authoritative
- Unknown or inconsistent states must fail loudly

Any automation that attempts to guess or repair database state violates this design.

# Why `alembic upgrade head` Exists

`alembic upgrade head` means:
“Apply all known migrations from the database’s current revision to the latest revision.”

It performs real schema changes and only succeeds if:

- The database state is known
- The migration history is consistent
- The schema is safe to advance

# Why `alembic stamp head` Is Not Automated

`alembic stamp head` does not change schema.
It only updates Alembic’s internal version marker.

Automating this command can:

- Hide missing tables or columns
- Allow the application to start against an incompatible schema
- Permanently mask schema drift

Stamping is a manual, one-time operation when Alembic is first introduced.


# All Possible Database States

There are only five meaningful database states relevant to Alembic:

1. Empty database
2. Database already at latest revision
3. Database behind latest revision
4. Database with schema but no Alembic history
5. Database with schema drift

There are no additional safe permutations.

# Case 1: Empty Database

State:

- No tables
- No alembic_version table

Result:
`alembic upgrade head` creates all tables and history.

This is safe and correct.

# Case 2: Database Already Up To Date

State:

- Schema matches migrations
- alembic_version is at head

Result:
`alembic upgrade head` performs no changes.

This is safe and expected.

# Case 3: Database Behind

State:

- Schema is older
- alembic_version points to an older revision

Result:


`alembic upgrade head` applies pending migrations.

This is the normal deployment case.

# Case 4: Existing Schema Without Alembic

State:

- Tables exist
- alembic_version table missing

Result:
`alembic upgrade head` fails intentionally.

Correct action:
Manual `alembic stamp head` once, after verification.
Automation here is unsafe.

# Case 5: Schema Drift

State:

- alembic_version claims one revision
- actual schema differs

Result:
`alembic upgrade head` may fail or behave unpredictably.

This must fail to force human investigation.

# Why Failures Are Required

A failing migration prevents the application from starting with an invalid schema.

Silent success is more dangerous than a blocked deployment.

# Correct Docker Entrypoint Pattern

set -e
alembic upgrade head || exit 1
exec uvicorn app.main:app

Explanation:


- `set -e` stops execution on error
- `|| exit 1` ensures container fails if migration fails
- Application never starts on broken schema

# Why Extra Logic Is Harmful

Conditionally running stamp or attempting to detect drift at startup:

- Cannot be made reliable
- Hides production issues
- Creates non-reproducible states

Strict failure is safer than clever recovery.

# Conclusion

Using only `alembic upgrade head` is not a shortcut.
It is the intentional, safe, industry-standard approach.

If migrations are written correctly, it works every time.
If it fails, deployment must stop.


# Case 4 Addendum: Safety, Failure, and Recovery

# What Case 4 Actually Means

Case 4 means the database schema exists but Alembic has no historical record of how it was
created.
Alembic cannot safely assume correctness and therefore refuses to proceed automatically.

# How to Ensure It Is Safe to Run `alembic stamp head`

Before stamping, you must prove the existing schema exactly matches the schema produced
by running all migrations from an empty database.

# Method A: Compare Against a Fresh Database

1. Create a fresh empty database.
2. Run `alembic upgrade head` on it.
3. Dump the schema from the fresh database.
4. Dump the schema from production.
5. Compare tables, columns, types, defaults, indexes, and constraints.

If they match exactly, stamping is safe.

# What Happens If You Stamp Incorrectly

If you stamp when the schema is not correct:

- Alembic permanently believes all migrations ran
- Missing objects are never created
- Schema problems are hidden until runtime

# Concrete Failure Examples

- Missing column → runtime SQL errors
- Missing index → silent performance issues
- Wrong nullability → data corruption
- Missing table → application crash


# How to Detect a Bad Stamp Later

- Application errors referencing missing columns
- Migrations failing unexpectedly later
- Schema comparison revealing differences

# How to Fix a Wrongly Stamped Database

The correct fix is to move forward by writing a corrective migration.
History is never rewritten.

# Corrective Migration Example

```
alembic revision -m "fix missing is_active column"
def upgrade():
op.add_column(
"users", sa.Column("is_active", sa.Boolean(), nullable=False, server_default="true")
)
def downgrade():
op.drop_column("users", "is_active")
```
# Corrective Migration Workflow

1. Identify the schema difference.
2. Write a new migration locally.
3. Commit the migration.
4. Deploy normally.
5. Run `alembic upgrade head` in production.

# Production-Safe Migration Patterns

This section focuses on safe patterns for common schema changes in production.

## Add Column (Nullable)

Use when a new field can start as optional.

1. Add the column as nullable.
2. Deploy code that can handle nulls.
3. Backfill in a separate job if needed.
4. Optional: add NOT NULL later.

```python
op.add_column("assets", sa.Column("foo", sa.String(), nullable=True))
```

## Add Column (NOT NULL)

Use a multi-step approach to avoid downtime.

1. Add nullable column with server_default.
2. Backfill existing rows in batches.
3. Drop default if not needed for new rows.
4. Add NOT NULL constraint.

```python
op.add_column("users", sa.Column("is_active", sa.Boolean(), nullable=True, server_default="true"))
# Backfill separately
op.alter_column("users", "is_active", nullable=False)
```

## Rename Column

Avoid direct rename in production when code still references the old name.

1. Add the new column (nullable).
2. Backfill from old to new.
3. Deploy code reading new, with fallback to old.
4. Remove old column later.

```python
op.add_column("task", sa.Column("new_name", sa.String(), nullable=True))
```

## Drop Column

Always wait for a stability window.

1. Stop using it in code.
2. Leave it for one or more releases.
3. Drop only after confirming no reads.

```python
op.drop_column("task", "old_name")
```

## Change Column Type

Prefer additive migration with backfill.

1. Add a new column with the new type.
2. Backfill using SQL cast or application job.
3. Switch reads/writes to new column.
4. Drop old column later.

## Add Index

For large tables, use concurrent indexes in Postgres.

```python
op.create_index("ix_task_status", "task", ["status"], postgresql_concurrently=True)
```

Important: concurrent indexes must run outside a transaction. Configure Alembic with `transaction_per_migration = True` or use `op.execute("COMMIT")` before concurrent index creation.

## Drop Index

```python
op.drop_index("ix_task_status", table_name="task", postgresql_concurrently=True)
```

## Add Foreign Key

On large tables, add the column first, backfill, then add the FK.

```python
op.add_column("asset_files", sa.Column("asset_id", sa.UUID(), nullable=True))
op.create_foreign_key("fk_asset_files_asset", "asset_files", "assets", ["asset_id"], ["id"])
```

## JSONB Changes

Schema changes inside JSONB are application-level.

1. Write code that can read both old and new keys.
2. Backfill JSONB in batches if needed.
3. Drop old keys later.

## Large Table Backfills

Never update millions of rows in a single transaction.

1. Run backfill in batches (outside Alembic or with `op.execute` + LIMIT/OFFSET).
2. Use a background job or script if it can take minutes.
3. Measure lock time and run off-peak.

## Safety Checklist

1. Migration is reversible or has a forward-only plan.
2. Code can handle old and new schemas during rollout.
3. Long-running data backfills are not in the Alembic transaction.
4. Index changes use concurrent ops on large tables.
5. Validate row counts and nullability after backfill.
