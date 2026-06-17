# Admin Job

A Cloud Run Job that runs DB migrations and seeds on every deploy. Uses the same `griidai-runner` image already built for the Cloud Run worker — no separate image required.

## Why a Cloud Run Job

The Cloud Run Service removed seeding from its startup to avoid slow cold starts and autoscaling delays. Cloud Run Services also have no SSH/exec access, so a Cloud Run **Job** is the correct primitive for one-off admin operations.

## What It Does

Runs in order, every time:

| Step | Script |
|---|---|
| Migrate | `alembic upgrade head` |
| Seed roles | `app.cli.seed_admin --roles-only` |
| Seed admin user | `app.cli.seed_admin` (skipped if `ADMIN_EMAIL`/`ADMIN_PASSWORD` not set) |
| Seed job templates | `scripts.bootstrap.seed_jobs` |
| Seed system tools | `scripts.bootstrap.seed_system_tools` |
| Seed dependency registry | `scripts.bootstrap.seed_dependencies` |
| Seed system configs | `scripts.bootstrap.seed_system_configs` |

All steps are idempotent — safe to run on every deploy.

## Files

```
scripts/bootstrap/admin_entrypoint.sh   # job entrypoint — runs migrate + all seeds
scripts/deploy/run-admin-job.sh         # deploys the job definition and executes it
```

## Running It

```bash
# Uses :latest (last-built image) — safe default
./scripts/deploy/run-admin-job.sh

# Pin to a specific image tag
./scripts/deploy/run-admin-job.sh abc1234
```

## One-Off Scripts

Two patterns depending on whether the script needs direct database access.

### Pattern 1 — No DB access (GCS, GIS, SDK tools)

Use `run_remote_oneoff.py` to dispatch any local Python function to the Cloud Run worker. The worker has GCS access, all GIS libraries, and the full SDK — but **no direct Postgres connection**.

```bash
.venv/bin/python scripts/manual/run_remote_oneoff.py \
  --file scripts/manual/some_script.py \
  --function some_function \
  --args '{"example": "value"}'
```

How it works:
- reads the local `.py` file from disk
- sends its source to the Cloud Run worker as inline code
- worker calls `some_function(**args)` and streams back the result

**Your function must accept kwargs** matching the `--args` dict. It should return a `ToolResult` or a plain dict.

```python
# scripts/manual/my_script.py
def run(asset_id: str, dry_run: bool = True):
    ...
    return {"status": "ok"}
```

```bash
.venv/bin/python scripts/manual/run_remote_oneoff.py \
  --file scripts/manual/my_script.py \
  --function run \
  --args '{"asset_id": "abc123", "dry_run": false}'
```

Optional flags:

| Flag | Default | Description |
|---|---|---|
| `--tier` | `cloudrun_m` | Worker tier (`cloudrun_s`, `cloudrun_m`, `cloudrun_l`, `cloudrun_xl`) |
| `--location` | `us-east1` | Cloud Run region |
| `--tool-name` | function name | Label shown in Cloud Run logs |
| `--workspace-prefix` | `remote-oneoff` | Prefix for the temp workspace path |

---

### Pattern 2 — Needs direct DB access (Postgres)

Use the admin job environment for DB scripts that are already in the image. In
this repo, the current admin entrypoint always runs the LLM usage backfill after
the normal migration and seed steps.

Run the normal admin job and set optional env vars when needed:

```bash
./scripts/deploy/run-admin-job.sh
BACKFILL_LLM_USAGE_APPLY=1 ./scripts/deploy/run-admin-job.sh abc1234
BACKFILL_LLM_USAGE_BEFORE=2026-05-01T00:00:00+00:00 ./scripts/deploy/run-admin-job.sh
BACKFILL_LLM_USAGE_LIMIT=500 ./scripts/deploy/run-admin-job.sh
```

**Script requirements:**
- Must live under `scripts/` so it is copied into the runner image
- Must be importable as a Python module
- Should use `argparse` for CLI flags
- Should connect with `psycopg.connect(os.getenv("POSTGRES_URL"))`

**Operational note:** the backfill script performs application-level duplicate
checks and now dedupes staged rows within a single run, but it does not have a
database uniqueness constraint. Treat it as a single-operator job and avoid
overlapping executions.

---

### Which pattern to use?

| Need | Pattern |
|---|---|
| GCS, GIS processing, SDK tools | Pattern 1 — `run_remote_oneoff.py` |
| Direct Postgres read/write | Pattern 2 — admin entrypoint backfill |
| Both | Pattern 2 (worker has no Postgres) |

### Required env vars (`.env` or shell)

| Var | Description |
|---|---|
| `SQL_INSTANCE_CONNECTION_NAME` | e.g. `assetrx-slr:us-east1:griidaidb` |
| `POSTGRES_URL` | Unix socket format: `postgresql://user:pass@/dbname?host=/cloudsql/PROJECT:REGION:INSTANCE` |
| `ADMIN_EMAIL` | (optional) seeds admin user if set |
| `ADMIN_PASSWORD` | (optional) seeds admin user if set |

## Infrastructure

- **Image:** `us-east1-docker.pkg.dev/assetrx-slr/griidai-docker/griidai-runner:<tag>` (defaults to `:latest`; pass a SHA to pin)
- **Service account:** `griidai-backend-sa@assetrx-slr.iam.gserviceaccount.com`
- **DB connection:** Cloud SQL connector via `--add-cloudsql-instances` (no VPC required)
- **Max retries:** 1
- **Timeout:** 600s

## Deploy Pipeline Order

```
1. Build + push griidai-runner image
2. ./scripts/deploy/run-admin-job.sh     ← migrate + seed
3. Deploy Cloud Run Service (API)
```
