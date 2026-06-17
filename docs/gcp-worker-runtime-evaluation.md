# GCP Worker Runtime Evaluation

## Question

Should Celery workers move from a private Compute Engine VM to Cloud Run worker pools?

## Short answer

Not as the default for this project today.

Use this recommendation:

- Keep `WORKER_RUNTIME="vm"` as the default production path.
- Use `WORKER_RUNTIME="worker-pools"` only if Celery is stateless or you have already moved `/app/workspace` and `/app/logs` to durable external storage.
- Deploy Flower separately on Cloud Run instead of bundling it with the worker runtime.

## Why the VM is still the safer default

Your current worker deployment mounts local paths for:

- `/app/workspace`
- `/app/logs`
- `/app/celery`

That strongly suggests the workers rely on local filesystem state. Cloud Run worker pools are a better fit when the workload is stateless or when state has been pushed out to managed storage.

## Worker pools: where they help

Advantages:

- no VM patching
- no Docker installation on a VM
- no SSH or IAP operational dependency for worker runtime updates
- simpler image-based rollouts
- separate scaling for light, heavy, and beat processes

Tradeoffs:

- fixed instance counts instead of request-driven autoscaling
- each pool is a separately billed always-on resource while running
- preview feature maturity
- local filesystem assumptions need to be removed or redesigned

## Flower recommendation

Flower is a web UI, not a background worker. It fits Cloud Run service deployment better than a worker pool.

Recommended settings:

- one small Cloud Run service
- `--no-allow-unauthenticated`
- IAM-authenticated access
- VPC egress to reach Memorystore privately

## Scripts added

- [05_deploy_workers.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/05_deploy_workers.sh)
- [05_deploy_workers_vm.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/05_deploy_workers_vm.sh)
- [05_deploy_workers_worker_pools.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/05_deploy_workers_worker_pools.sh)
- [11_deploy_flower_cloud_run.sh](/Users/prem/Documents/code_codex/GriidAi/prod_deployment/scripts/gcp/11_deploy_flower_cloud_run.sh)

## Decision rule

Use the VM if any of these are true:

- tasks write to local workspace or log directories
- you want the most mature and predictable runtime
- you want the lowest operational risk today

Use worker pools if all of these are true:

- workers are stateless between restarts
- local artifacts are stored outside the container
- preview feature risk is acceptable
- manual worker instance counts are acceptable
