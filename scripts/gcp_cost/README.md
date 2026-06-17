# GCP Cost Tooling

This folder contains a standalone workflow for:

- generating a cost-oriented list of GCP resources from the `deploy/` environment configs
- inspecting the actual deployed resource configuration with `gcloud`
- exporting a CSV that includes baseline and max-capacity `24x7` estimates

## Folder layout

- `main.py`: CLI entry point
- `configuration.py`: resolves `config.env` values and generates the resource manifest
- `pricing.py`: pricing-provider layer for `static` and live `api` modes
- `pricebook.py`: static fallback pricebook with source/date annotations for every checked-in rate
- `create_venv.sh`: helper to create a dedicated Python virtual environment in this folder
- `.gitignore`: ignores `.venv`, generated CSV files, and local output

## Recommended setup

The tooling is written against Python standard library modules only. It does not currently require any third-party pip packages, but it is still a good idea to isolate it in a dedicated virtual environment inside this folder.

### Create a dedicated virtual environment

From the repo root:

```bash
bash scripts/gcp_cost/create_venv.sh
```

Or manually:

```bash
cd scripts/gcp_cost
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip setuptools wheel
cd ../..
```

If you want the environment to live exactly inside `scripts/gcp_cost`, keep the default `.venv` location. That keeps the tooling self-contained and avoids mixing this workflow with the application's main Python environment.

### Activate and run

```bash
source scripts/gcp_cost/.venv/bin/activate
python -m scripts.gcp_cost --help
```

When you are done:

```bash
deactivate
```

### Optional local output folder

If you want a predictable place for manifests and reports, create an output folder once:

```bash
mkdir -p scripts/gcp_cost/output
```

## Prerequisites

You need:

- a working `gcloud` CLI installation
- `gcloud auth login` or an equivalent authenticated session
- permission to describe the target resources in the target project
- network access from your machine so `gcloud` can refresh tokens and call Google Cloud APIs
- for `--pricing-source api`, either:
  - a working `gcloud auth print-access-token` path, or
  - a public Google Pricing API key passed with `--pricing-api-key`

The estimator uses the active `gcloud` identity already on your machine. It does not implement a separate auth stack.

## What it reads

- `deploy/env/<environment>/config.env`
- the deployed resources in the target GCP project through `gcloud`

## What it writes

- a manifest CSV of cost-relevant resources
- a cost report CSV with normalized configuration details and price estimates

## Typical usage

### Quick mental model

Think of the workflow as two separate stages:

1. `generate-manifest`
   - builds a CSV list of resources from your deploy config
   - this is usually needed only when the infrastructure shape changes
2. `estimate`
   - reads an existing manifest CSV
   - inspects live deployed resources with `gcloud`
   - fetches prices from either `static` rates or the live Google Pricing API
   - writes the final cost report CSV

The `report` command is just a convenience wrapper around both stages.

- `report` without `--resume-manifest`
  - regenerate manifest now
  - then estimate cost
- `report --resume-manifest`
  - if the manifest file already exists, reuse it
  - otherwise create it once and then estimate cost

## Which command should I use?

Use `generate-manifest` when:

- you changed `deploy/env/<env>/config.env`
- you changed deployment scripts
- you created a new environment
- you want to refresh the resource inventory itself

Use `estimate` when:

- you already have a manifest CSV
- you only want to regenerate the cost report
- you want to switch between `--pricing-source static` and `--pricing-source api`
- you want the fastest and clearest rerun path

Use `report` when:

- you want one command that can do everything
- you are fine with regenerating the manifest every time

Use `report --resume-manifest` when:

- you want one command for repeated use
- you want it to reuse the existing manifest automatically
- you still want it to create the manifest the first time if it does not exist

## Recommended command for reusing an existing manifest with live Google pricing

If your manifest file already exists and you want to generate costs using the Google Pricing API, this is the recommended command:

```bash
python -m scripts.gcp_cost estimate \
  --input scripts/gcp_cost/output/preprod-resource-manifest.csv \
  --pricing-source api \
  --output scripts/gcp_cost/output/preprod-cost-report.csv
```

Why this is recommended:

- it is the simplest command
- it does not touch or regenerate the manifest
- it clearly means: "use this existing manifest and build a new cost report from it"

If you prefer a single reusable command that can create the manifest on the first run and reuse it later, use:

```bash
python -m scripts.gcp_cost report \
  --config preprod \
  --manifest-output scripts/gcp_cost/output/preprod-resource-manifest.csv \
  --resume-manifest \
  --pricing-source api \
  --output scripts/gcp_cost/output/preprod-cost-report.csv
```

How that behaves:

- first run:
  - if `scripts/gcp_cost/output/preprod-resource-manifest.csv` does not exist, it will be created from `--config preprod`
  - then the cost report is generated
- later runs:
  - the same manifest file is reused
  - only the cost report is regenerated

In short:

- for an already existing manifest, use `estimate`
- for "create once, then reuse automatically", use `report --resume-manifest`

### 1. Generate only the resource manifest

Use this when you want to inspect or hand-edit the resource list before estimating cost.

```bash
python -m scripts.gcp_cost generate-manifest \
  --config preprod \
  --output scripts/gcp_cost/output/preprod-resource-manifest.csv
```

### 2. Estimate cost from an existing manifest

Use this when you already have a manifest CSV and want to run the live inspection + estimate step only.

```bash
python -m scripts.gcp_cost estimate \
  --input scripts/gcp_cost/output/preprod-resource-manifest.csv \
  --pricing-source static \
  --output scripts/gcp_cost/output/preprod-cost-report.csv
```

This is already the fastest path if the manifest was generated earlier. You do **not** need to regenerate the manifest every time you want a fresh cost report.

To reuse the existing manifest with live Google pricing instead of static pricing, change only the pricing source:

```bash
python -m scripts.gcp_cost estimate \
  --input scripts/gcp_cost/output/preprod-resource-manifest.csv \
  --pricing-source api \
  --output scripts/gcp_cost/output/preprod-cost-report.csv
```

### 3. Run the full flow directly from environment config

This is the most common path.

```bash
python -m scripts.gcp_cost report \
  --config prod \
  --pricing-source api \
  --manifest-output scripts/gcp_cost/output/prod-resource-manifest.csv \
  --output scripts/gcp_cost/output/prod-cost-report.csv
```

### 3a. Reuse a saved manifest automatically from `report`

If you want the convenience of the `report` command but do not want to regenerate the manifest every run, use `--resume-manifest` with `--manifest-output`.

First run:

```bash
python -m scripts.gcp_cost report \
  --config preprod \
  --manifest-output scripts/gcp_cost/output/preprod-resource-manifest.csv \
  --resume-manifest \
  --pricing-source api \
  --output scripts/gcp_cost/output/preprod-cost-report.csv
```

Later runs:

```bash
python -m scripts.gcp_cost report \
  --manifest-output scripts/gcp_cost/output/preprod-resource-manifest.csv \
  --resume-manifest \
  --pricing-source api \
  --output scripts/gcp_cost/output/preprod-cost-report.csv
```

Behavior:

- if the manifest file already exists, the tool reuses it
- if the manifest file does not exist yet, the tool generates it once from `--config` and saves it
- this is useful when your deployment shape is stable but you want refreshed live pricing or refreshed live resource inspection

Important:

- `estimate` is better when the manifest definitely already exists
- `report --resume-manifest` is better when you want one command that works both before and after the manifest exists

### 4. Compare preprod and prod side by side

```bash
python -m scripts.gcp_cost report \
  --config preprod \
  --pricing-source api \
  --manifest-output scripts/gcp_cost/output/preprod-resource-manifest.csv \
  --output scripts/gcp_cost/output/preprod-cost-report.csv

python -m scripts.gcp_cost report \
  --config prod \
  --pricing-source api \
  --manifest-output scripts/gcp_cost/output/prod-resource-manifest.csv \
  --output scripts/gcp_cost/output/prod-cost-report.csv
```

You can then open both CSV files in Sheets or Excel and compare:

- total baseline platform cost
- max-capacity `24x7` cost
- per-resource deltas between preprod and prod
- cost-per-user assumptions using your own business metrics

### 5. Force the Pricing API with an explicit API key

```bash
python -m scripts.gcp_cost report \
  --config prod \
  --pricing-source api \
  --pricing-api-key "${GCP_PRICING_API_KEY}" \
  --manifest-output scripts/gcp_cost/output/prod-resource-manifest.csv \
  --output scripts/gcp_cost/output/prod-cost-report.csv
```

### Pricing source modes

- `--pricing-source static`
  - uses the checked-in `pricebook.py`
  - best when you want repeatable offline-ish behavior
  - every constant in `pricebook.py` is now annotated with its Google source URL and the verification date
- `--pricing-source api`
  - fetches live public SKU prices from the Google Cloud Billing Catalog API
  - best when you want the estimate to track current public list pricing more closely
  - still keeps a few non-price modeling assumptions such as `730` hours per month and the Artifact Registry free allowance

### Which command to use

- `generate-manifest`
  - create or refresh the manifest only
- `estimate`
  - use an existing manifest only
  - best when you already know the manifest is valid and just want the cost CSV
  - this is the recommended command for reusing an existing manifest with `--pricing-source api`
- `report`
  - full end-to-end flow from deploy config to final report
- `report --resume-manifest`
  - same as `report`, but reuses the saved manifest file when available
  - best when you want one command for repeated reruns

### Supported config selectors

The `--config` argument accepts:

- an environment name such as `preprod`, `prod`, or `dev`
- an environment directory such as `deploy/env/preprod`
- a full config path such as `deploy/env/prod/config.env`

## What the solution does technically

### Step 1. Load and expand deployment config

`configuration.py` loads the selected `config.env` by sourcing it through `bash`, so shell-style variable interpolation such as:

```bash
RESOURCE_PREFIX="${APP_NAME}-${ENVIRONMENT}"
```

is resolved exactly the same way as the deployment scripts.

### Step 2. Generate a cost-oriented resource manifest

The tool maps the environment config to the resources that the deploy scripts are expected to create, including:

- deployment bucket
- Artifact Registry repo
- Cloud SQL
- Memorystore
- Cloud Run services for API, web, Flower, vector tiles, raster tiles
- Cloud Run worker pools or worker VM
- optional observability VM
- optional global edge forwarding rules
- Secret Manager secrets
- optional Cloud Run job templates for the dynamic runner tiers

This manifest is intentionally narrower than a full infrastructure inventory. It focuses on the resources that materially affect platform cost.

Each row also carries enough metadata for the next phase to know which `gcloud` command to run and how to interpret the result.

### Step 3. Inspect actual deployed configuration

`main.py` calls `gcloud ... describe` for each manifest entry and normalizes the live configuration into a common shape, for example:

- CPU and memory
- min/max instances
- worker-pool instance counts
- Cloud SQL disk size and tier
- bucket size
- Artifact Registry stored bytes
- Secret Manager active version counts

This means the cost CSV is driven by what is actually deployed, not only what is written in `config.env`.

If a resource is missing, the output keeps that row and marks it clearly. That is useful when a deploy config references optional infrastructure that has not been created yet.

### Step 4. Estimate cost

The estimator combines:

- live resource configuration fetched from `gcloud`
- deployment-derived context such as billing mode and source deploy script
- either:
  - checked-in static prices from `pricebook.py`, or
  - live SKU prices from Google Cloud Billing Catalog API via `pricing.py`

For each resource it computes:

- `hourly_baseline_usd`
- `monthly_baseline_usd`
- `hourly_max_capacity_24x7_usd`
- `monthly_max_capacity_24x7_usd`

The baseline is the retained floor. The max-capacity figure is a deliberately conservative `if this configured capacity stayed active 24x7` estimate.

The implementation separates resource discovery from pricing so you can later improve the pricing engine without changing how infrastructure is detected.

### Step 5. Record pricing provenance

Each output row now includes:

- `pricing_source`
- `pricing_basis`
- `pricing_reference`

That makes it easier to audit whether a row came from the static pricebook or a live Google SKU lookup.

## How to interpret the numbers

### Baseline

`monthly_baseline_usd` is the closest approximation to your fixed monthly floor.

Examples:

- Cloud SQL and Redis are fixed baseline resources
- Cloud Run services with `min instances > 0` have a baseline
- worker pools with manual instances have a baseline
- Secret Manager active versions, Artifact Registry storage, and bucket storage have retained-data baseline

### Max capacity 24x7

`monthly_max_capacity_24x7_usd` is not a forecast of likely spend. It is an upper-bound style estimate using the current deployed configuration.

Examples:

- a Cloud Run service with `max_instances=12` is priced as if all 12 instances stayed fully active all month
- a Cloud Run job template is priced as if it were executing continuously at its configured parallelism
- usage-only resources can show `0` baseline and a non-zero max-capacity estimate

## Output columns

The main cost report CSV includes:

- resource identity and source deploy script
- whether the resource was found
- normalized live config such as CPU, memory, min/max instances, storage, and active secret versions
- `pricing_source`
- `pricing_basis`
- `pricing_reference`
- `monthly_baseline_usd`
- `monthly_max_capacity_24x7_usd`
- notes and raw normalized config snapshot

## Authenticity and comparison to Google official pricing

This tool should be treated as an engineering estimate, not an official Google Cloud bill or a perfect mirror of the web pricing calculator.

### What is authentic about it

- It uses the real deployed resource names and real deployed configuration from `gcloud`, so the sizing inputs are grounded in your actual environment rather than guessed values.
- In `api` mode, the estimator resolves live public SKU prices from Google Cloud Billing Catalog API rather than relying only on checked-in constants.
- In `static` mode, every checked-in constant is annotated with the Google source page and the verification date so drift is easier to audit.
- The output is usually much more trustworthy than a spreadsheet estimate built only from memory because it first inspects what is actually deployed.

### Why it is not identical to the official pricing calculator

- `api` mode uses public SKU prices, not your invoice export, so it still does not automatically include taxes, negotiated contract pricing, or billing-account-specific discounts.
- `static` mode can still drift if Google changes a price after the verification date recorded in `pricebook.py`.
- The Google Cloud pricing calculator and Billing APIs can still reflect region/product nuances and account-specific details that are outside the current estimator model.
- Some costs are intentionally excluded or only partially modeled:
  - request counts
  - egress and CDN traffic
  - Cloud NAT processed GiB
  - log ingestion and monitoring ingestion
  - backup growth and retained backup storage beyond the simple assumptions
  - free-tier effects
  - committed use discounts
  - taxes and currency conversion

### Practical guidance

Use this tool as:

- a repeatable infrastructure cost baseline generator
- a cost-per-user model input
- a preprod vs prod comparison tool
- a sanity-check companion to the Google pricing calculator

Do **not** use it as:

- an invoice-grade financial system
- a replacement for Billing Export, Pricing API, or the official calculator

## Current pricing fidelity

Right now the fidelity is best described as:

- **high confidence** for resource discovery and deployed sizing
- **higher confidence** for price inputs when you run with `--pricing-source api`
- **medium confidence** for baseline platform estimation even in `api` mode, because the tool still makes modeling assumptions on top of raw SKU rates
- **lower confidence** for usage-driven products and edge/network-heavy workloads

## Known limitations

- The tool depends on successful `gcloud` access to the target project.
- If your local environment blocks token refresh or outbound DNS, live inspection will fail.
- If Google changes product prices, `static` mode can drift until `pricebook.py` is updated.
- `api` mode depends on successful access to `cloudbilling.googleapis.com`.
- Some deploy-time resources are intentionally omitted if they do not materially affect recurring cost.
- Some pricing matches in `api` mode rely on SKU description matching. If Google renames a SKU, that lookup might need a small matcher update.

## Suggested workflow for your team

For a repeatable process, the cleanest team workflow is:

1. Activate the dedicated virtual environment in `scripts/gcp_cost/.venv`.
2. Run `report` for `preprod` with `--pricing-source api`.
3. Run `report` for `prod` with `--pricing-source api`.
4. Sum `monthly_baseline_usd` and `monthly_max_capacity_24x7_usd` in each CSV.
5. Join those totals with your user counts or workload metrics to derive cost-per-user or cost-per-job numbers.

That gives you a stable engineering estimate that can be refreshed any time the deployment scripts or live resource sizes change.
