# Admin Job Issue

## Problem Statement

The Cloud Run admin job (`griidai-admin-job`) failed during the migration step even though:

- the container started correctly
- the DB connectivity precheck succeeded
- the same `griidai-runner` image worked for normal Cloud Run worker execution

The initial failure looked like this:

```text
ModuleNotFoundError: No module named 'alembic.config'
```

After fixing that, the next failure was:

```text
ModuleNotFoundError: No module named 'psycopg2'
```

This document records what was happening and what was changed.

## Where It Failed

Admin job flow:

1. `scripts/deploy/run-admin-job.sh`
2. deploys `griidai-admin-job` using the `griidai-runner:<sha>` image
3. runs `/app/scripts/bootstrap/admin_entrypoint.sh`
4. entrypoint checks DB connectivity
5. entrypoint runs Alembic migrations
6. then runs seed scripts

The failure happened at step 5.

## Root Cause 1: Alembic Package Name Collision

The repo contains a local directory:

```text
/app/alembic
```

The image also contains the installed third-party Alembic package:

```text
/usr/local/lib/python3.12/dist-packages/alembic
```

Inside the Cloud Run runner image, Python import resolution showed:

- `/app` appears before `dist-packages` in `sys.path`
- `alembic` resolved to `/app/alembic/__init__.py`
- `alembic.config` was not found

So when the CLI script `/usr/local/bin/alembic` executed:

```python
from alembic.config import main
```

Python imported the repo directory first instead of the installed Alembic package.

### Why This Happened

The container/runtime environment put `/app` early on `sys.path`:

- `PYTHONPATH=/app:/app/scripts:/app`
- worker/admin execution also ran with `/app`-based imports available

That made the repo’s `alembic` directory shadow the installed package.

## Root Cause 2: DB URL Driver Mismatch

After fixing the package collision, Alembic started correctly but then failed while creating the SQLAlchemy engine:

```text
ModuleNotFoundError: No module named 'psycopg2'
```

Reason:

- deployment scripts generate `POSTGRES_URL` as `postgresql://...`
- SQLAlchemy sync engine treats plain `postgresql://...` as the default PostgreSQL dialect
- that default path expects `psycopg2`
- the Cloud Run image uses `psycopg`, not `psycopg2`

Important architectural detail:

- app async DB path already normalizes the URL to `postgresql+asyncpg://...`
- psycopg pool path separately normalizes for `psycopg`
- Alembic sync path originally used the raw URL without normalization

So FastAPI/runtime DB access worked, but Alembic did not.

## Debugging We Did

To inspect the real runtime environment inside the deployed runner image, a probe script was added:

- `scripts/manual/remote_runner_probe.py`

That probe confirmed:

- installed Alembic package exists in `dist-packages`
- repo-local `/app/alembic` exists
- Python resolves `alembic` to `/app/alembic`
- `alembic.config` is therefore missing from the imported module

This proved the problem was not “Alembic missing from the image”; it was import shadowing.

## Changes Made

### 1. Admin/service migration command path hardened

Updated:

- `scripts/bootstrap/admin_entrypoint.sh`
- `scripts/bootstrap/entrypoint.sh`

Migration command now runs from `/tmp` and forces site-packages ahead of `/app`:

```sh
cd /tmp
PYTHONPATH="/usr/local/lib/python3.12/dist-packages:/usr/lib/python3/dist-packages:/app:/app/scripts" \
alembic -c /app/alembic.ini upgrade head
```

This is a practical workaround for the `alembic` name collision.

### 2. Alembic config path cleanup

Updated:

- `alembic.ini`

Changed:

```ini
prepend_sys_path = %(here)s
```

This makes Alembic prepend the config directory explicitly instead of relying on `.` semantics.

### 3. Alembic DB URL normalization

Updated:

- `alembic/env.py`

Added logic so Alembic converts:

```text
postgresql://...
```

to:

```text
postgresql+psycopg://...
```

before creating the SQLAlchemy sync engine.

This avoids the implicit `psycopg2` requirement.

### 4. Whitebox removed from Cloud Run image

Updated:

- `Dockerfile.cloudrun`
- `pyproject.cloudrun.toml`

Removed:

- WhiteboxTools prebake/install block
- Whitebox runtime chmod/temp directory setup
- `whitebox` dependency from the Cloud Run image dependency set

This was not the Alembic root cause, but it was removed as part of image cleanup during debugging.

## Current Understanding

There were two real issues:

1. import shadowing:
   - repo-local `alembic/` shadowed the installed Alembic package
2. driver mismatch:
   - raw `postgresql://...` worked for some code paths but caused sync SQLAlchemy/Alembic to look for `psycopg2`

## Temporary Fix vs Long-Term Fix

### Temporary / MVP-safe fixes now in place

- force `dist-packages` ahead of `/app` for the migration command
- normalize Alembic DB URL to `postgresql+psycopg://...`

These are acceptable operational fixes for the current MVP stage.

### Proper long-term fix for collision

Rename the repo migration directory so it does not collide with the third-party `alembic` package, for example:

```text
alembic/ -> db_migrations/
```

Then update `alembic.ini`:

```ini
script_location = %(here)s/db_migrations
```

After that, the `PYTHONPATH` ordering workaround in the bootstrap scripts can be removed.

### Proper long-term fix for DB URL consistency

Centralize DB URL normalization in one shared helper and use it in:

- async SQLAlchemy engine creation
- psycopg pool creation
- Alembic sync engine creation

This avoids different DB code paths silently interpreting the same `POSTGRES_URL` differently.

## Files Touched During This Fix

- `scripts/bootstrap/admin_entrypoint.sh`
- `scripts/bootstrap/entrypoint.sh`
- `alembic.ini`
- `alembic/env.py`
- `scripts/manual/remote_runner_probe.py`
- `Dockerfile.cloudrun`
- `pyproject.cloudrun.toml`

## Recommended Next Step

If the goal is stability without broader refactor:

1. keep the current Alembic URL normalization
2. keep the migration-command `PYTHONPATH` workaround
3. rebuild the runner image
4. rerun the admin job

If the goal is proper cleanup later:

1. rename the repo-local `alembic/` directory
2. centralize DB URL normalization across all DB access layers
