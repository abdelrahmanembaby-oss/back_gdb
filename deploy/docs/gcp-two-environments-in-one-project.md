# Two Environments In One Project

## Recommended rule

Keep `prod` and `preprod` in the same GCP project only if every resource is explicitly environment-scoped.

## What this deploy stack does

- environment-prefixed service names
- environment-prefixed Cloud SQL and Memorystore instances
- environment-prefixed worker pools
- environment-prefixed buckets
- environment-prefixed secrets
- environment-prefixed runtime and deployer service accounts
- environment-prefixed WIF pools and providers

## Production exception

To preserve the current baseline, `prod` keeps the canonical custom network defaults:

- `griidai-vpc`
- `griidai-private-subnet`

Everything else remains environment-identifiable.

## Operational rule

Never point `preprod` at `prod` secrets, buckets, Redis, or Cloud SQL. The config and secret names in `deploy/env/*/config.env` are intentionally split so those references do not overlap.
