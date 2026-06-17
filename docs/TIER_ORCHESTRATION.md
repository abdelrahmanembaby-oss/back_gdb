# Tier Orchestration & Resource Allocation

`TierOrchestrator` (`app/core/execution/tier_orchestrator.py`) is the source of truth for compute sizing.
The design principle is **Optimistic Execution with Graceful Escalation** — pick a safe bucket, let OOM retry handle edge cases.

---

## Tier Hierarchy

**Cloud Run** (preferred; used unless forced to Batch):

| Name | vCPU | RAM |
|---|---|---|
| `cloudrun_xs` | 1 | 2 GB |
| `cloudrun_s` | 2 | 4 GB |
| `cloudrun_m` | 4 | 8 GB |
| `cloudrun_l` | 4 | 16 GB |
| `cloudrun_xl` | 6 | 24 GB |
| `cloudrun_xxl` | 8 | 32 GB |

**Batch** (used for large raw inputs or high RAM targets):

| Name | vCPU | RAM |
|---|---|---|
| `batch_s` | 4 | 16 GB |
| `batch_m` | 8 | 32 GB |
| `batch_l` | 16 | 64 GB |

**Platform routing rules:**

- Batch is **forced** when: `r_target > 32 GB` OR `raw_size_gb >= 5 GB`
- `r_target` is hard-capped at `64 GB` before final selection
- If Cloud Run cannot satisfy the requirement, selector falls through to Batch

---

## Resolution Flow

`resolve_task_tier()` runs through these steps in order, stopping at the first match:

1. **Explicit override** — `job_id` or `job_name` provided → use it directly
2. **`download_file`** — probe URL size via `url_probe`, run T-shirt sizing on result
3. **Static tier override** — known external acquisition tools use prebuilt tiers first
4. **Auto-size assets** — collect footprint from all `auto_size_args`, run task-specific sizing
5. **`run_python` fallback** — no referred assets → hint-driven sizing (downloads, unknown floor)
6. **Global fallback** — `cloudrun_m`

Why static override comes before auto-size for acquisition tools:
- Some tools accept a tiny AOI or boundary `AssetID` only as a selector.
- That boundary footprint is often not representative of the real workload.
- The actual cost is dominated by remote raster/tile download, merge, clip, and preprocessing.
- For those tools, static tiers are a safer first approximation than generic `AssetID` sizing.

---

## General Task Sizing — T-Shirt Buckets

For all tasks **except** `run_python`, sizing is a simple two-step lookup:

**Step 1 — Expanded size:**
```
expanded_gb = (raw_disk_gb × expansion_factor) + 2.0
```

Expansion factors:
| Format group | Expansion |
|---|---|
| All vector formats (GeoJSON, CSV, GeoParquet, GPKG, SHP, etc.) | 4.5× |
| Raster (COG, TIFF, etc.) | 3.2× |

**Step 2 — Bucket lookup:**
```
expanded_gb < 1 GB   →  4 GB RAM,  2 CPU
expanded_gb < 4 GB   →  8 GB RAM,  2 CPU
expanded_gb < 12 GB  → 16 GB RAM,  4 CPU
expanded_gb < 20 GB  → 24 GB RAM,  6 CPU
expanded_gb >= 20 GB → 32 GB RAM,  8 CPU
```

---

## `run_python` Sizing

`run_python` uses a simplified **Safe Floor + Linear Expansion** model. This accounts for the high memory overhead of geospatial libraries, intermediate file storage, and RAM expansion in one clean formula.

### Memory model

```
# Core Formula
raw_ram = 4.0 GB (Baseline) + (RasterGB * 5.0 + VectorGB * 10.0) * WorkingMult + DownloadGB
```

- **System Baseline (4GB)**: Covers OS, Python runtime, GDAL buffers, and base system overhead.
- **Machine Floor (8GB)**: Minimum provisioned hardware regardless of file size.

- **Raster Multiplier (5x)**: Covers Input file, Intermediate Tiff, Final COG, and the in-memory NumPy array.
- **Vector Multiplier (10x)**: Covers high GeoPandas RAM expansion (4.5x), Output file, and PMTiles generation.

### Hints & Multipliers

The `WorkingMult` starts at **1.0** and is adjusted by `run_python` hints.
All hints are **LLM-owned** — set by the analyst before code generation. No code-pattern inference is used for memory or download sizing.

| Hint | Effect | When to set |
|---|---|---|
| `memory_profile: "light"` | `WorkingMult = max(WorkingMult, 1.0)` and `RAM floor = 8 GB` | Block-window / streaming raster work, GDAL Warp/Translate, simple attribute work, small GeoPandas reads, no full-raster stacks |
| `memory_profile: "medium"` | `WorkingMult = max(WorkingMult, 2.0)` and `RAM floor = 16 GB` | 2–4 simultaneous arrays, multi-band composites, zonal stats, moderate joins, small scene stacks, simple mixed raster/vector workflows |
| `memory_profile: "heavy"` | `WorkingMult = max(WorkingMult, 3.5)` and `RAM floor = 16 GB` | Full-array raster reads, multi-scene composites, rasterize/mask/reproject loops, large vector joins, vector rasterization, large dissolve/overlay, or 5–8 concurrent arrays |
| `memory_profile: "very_high"` | `WorkingMult = max(WorkingMult, 5.0)` and `RAM floor = 24 GB` | Watershed/iterative propagation, graph pixel algorithms, ML inference, many-scene stacks, 10+ band stacking, RGBA or multi-output raster expansion, or 8+ concurrent arrays |
| `downloads_data: true` | Apply a conservative fixed download uplift | Use when the script fetches remote/external data but exact size is not known |
| `download_gb: N` | `DownloadGB = N × 6.0` (max expansion) | Optional exact total GB of external data fetched at runtime; takes precedence over the boolean-only default |

### Tier snap

`raw_ram` is snapped to the smallest step in: `[4, 8, 16, 24, 32, 64]`  
Final floor: `max(raw_ram, 8 GB, memory_profile_floor)`. Unknown inputs default to **16 GB**.

If `downloads_data=true` and `download_gb` is absent, `run_python` uses a conservative default download uplift instead of assuming zero.
If `memory_profile` is absent entirely, the orchestrator falls back to `medium`.

---

## Disk provisioning — Auto-COG (two-pass)

During the conversion step, the Input, Intermediate GTiff, and Final COG all coexist on disk (**Triple Footprint**). To ensure sufficient headroom, Batch jobs for rasters provision SSDs using:

```
peak_disk_gb = raw_input_size_gb × 3.2
```

If `peak_disk_gb` exceeds the `80 GB` boot disk headroom, the orchestrator automatically attaches high-speed Local SSDs in pairs.

---

## OOM Escalation

`get_next_tier(current_job, available_jobs)` returns the next active tier with strictly higher RAM.

**Escalation is lane-aware:**
- From `batch` → escalate within Batch tiers only.
- From `cloud_run` → escalate within Cloud Run first; if exhausted, hand off to a Batch tier at **equal or higher RAM** (Cloud Run OOM can be `/tmp` pressure, not pure RAM).

---

## Constants Reference

| Constant | Value | Notes |
|---|---|---|
| `RUN_PYTHON_MIN_RAM_GB` | 8.0 GB | Minimum RAM for any Python task |
| `MEMORY_PROFILE_MIN_RAM_GB` | `light=8`, `medium=16`, `heavy=16`, `very_high=24` GB | Semantic per-profile RAM floor for `run_python` |
| `RUN_PYTHON_DEFAULT_DOWNLOAD_BUMP_GB` | 8.0 GB | Default RAM uplift when remote download intent is declared without an exact size estimate |
| `RUN_PYTHON_RASTER_MULT` | 5.0× | File-size to RAM multiplier for rasters |
| `RUN_PYTHON_VECTOR_MULT` | 10.0× | File-size to RAM multiplier for vectors |
| `RASTER_EXPANSION` | 3.2× | General task expansion factor (Triple Footprint) |
| `VECTOR_EXPANSION` | 4.5× | General task expansion factor (GeoPandas) |
| `TWOPASS_DISK_PEAK_MULTIPLIER` | 3.2× | Disk headroom for Auto-COG conversion |
| `BATCH_BOOT_DISK_USABLE_GB` | 80.0 GB | Usable headroom on 100GB boot disk |
| `RUN_PYTHON_TIER_STEPS` | [4,8,16,24,32,64] | Snap-to tiers |
| `BATCH_TRIGGER_RAW_GB` | 5.0 GB | Force Batch above this raw input size |
