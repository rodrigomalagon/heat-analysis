# Heat analysis workflow

Data pipeline focused on the study of heat distribution and the heat island effect using satellite thermal and optical data.

This repository implements a preprocessing pipeline that:
- Retrieves Sentinel-2 and Landsat 8/9 imagery from Google Earth Engine.
- Applies per-pixel QA masking to remove clouds, shadows, and contaminated pixels.
- Builds seasonal composites using median or percentile reduction.
- Derives spectral indices (NDVI, NDBI, NDWI) and land surface temperature (LST).
- Screens LST outliers and harmonizes all predictors to a common spatial grid.
- Generates a multiband satellite feature stack with shared validity mask for downstream ML.

See [SCIENTIFIC_WORKFLOW.md](SCIENTIFIC_WORKFLOW.md) for detailed methodology, scientific rationale, and data references.

## Sections

- [Critical Setup](#critical-setup)
- [Python Workflow](#python-workflow)
- [ML Workflow](#ml-workflow)
- [GCS and Drive Exports](#gcs-and-drive-exports)
- [Data Folder Structure](#data-folder-structure)
- [GEE Sync Workflow](#gee-sync-workflow)

## Critical Setup

These steps are required for the repository to work end-to-end.

### 1) Local project configuration

Copy environment template:

```powershell
Copy-Item .env.example .env
```

Set required key in `.env`:

```powershell
EE_PROJECT_ID=your-google-cloud-project-id
```

### 2) Python environment and dependencies

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 3) Earth Engine authentication

```powershell
earthengine authenticate
```

### 4) Google Cloud SDK + ADC (required for Drive/GCS operations)

Install Google Cloud SDK on Windows:

```powershell
winget install Google.CloudSDK
```

Close and reopen PowerShell, then verify:

```powershell
gcloud --version
```

Authenticate ADC:

```powershell
gcloud auth application-default login
```

Set quota project for ADC (recommended to avoid warning and quota ambiguity):

```powershell
gcloud config set project <your-project-id>
gcloud auth application-default set-quota-project <your-project-id>
```

Verify active and quota project:

```powershell
gcloud config get-value project
Get-Content "$env:APPDATA\gcloud\application_default_credentials.json" -Raw | ConvertFrom-Json | Select-Object quota_project_id
```

### 5) GCS project consistency note

- Recommended: use the same project for Earth Engine and GCS bucket for operational simplicity.
- Not required: bucket can be in another project if IAM is configured correctly.
- If using different projects, keep `--ee-project-id` pointing to the Earth Engine project and grant cross-project IAM on the bucket.

## Python Workflow

### Run with defaults (summer 2025)

```powershell
python .\src\data_preparation.py
```

### Run with custom parameters

```powershell
python .\src\data_preparation.py --start-date 2025-06-01 --end-date 2025-09-30 --sentinel-cloud-max 20 --landsat-cloud-max 20 --bbox -0.25 39.7 0.15 40.10
```

### Run with percentile composite and custom LST screening

```powershell
python .\src\data_preparation.py --composite-method percentile --seasonal-percentile 60 --lst-min-c 8 --lst-max-c 55 --target-scale 30
```

### Run and export outputs (default destination: GCS)

```powershell
python .\src\data_preparation.py --export
```

### Python CLI parameters

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `--start-date` | str | `2025-06-01` | Start date in `YYYY-MM-DD`. |
| `--end-date` | str | `2025-09-30` | End date in `YYYY-MM-DD`. |
| `--ee-project-id` | str | from `.env` (`EE_PROJECT_ID`) | Google Cloud project for Earth Engine initialization. |
| `--sentinel-cloud-max` | int | `20` | Max `CLOUDY_PIXEL_PERCENTAGE` for Sentinel-2 pre-filter. |
| `--landsat-cloud-max` | int | `20` | Max `CLOUD_COVER` for Landsat pre-filter. |
| `--composite-method` | enum | `median` | Seasonal compositing method: `median` or `percentile`. |
| `--seasonal-percentile` | int | `50` | Percentile used when `--composite-method percentile` (0-100). |
| `--target-scale` | int | `30` | Target pixel size (meters) for harmonized feature stack. |
| `--lst-min-c` | float | `5.0` | Lower plausible LST bound for outlier screening (C). |
| `--lst-max-c` | float | `60.0` | Upper plausible LST bound for outlier screening (C). |
| `--validate-statistics` | flag | off | Run optional validation statistics when the flag is present. |
| `--heat-risk-low-percentile` | int | `33` | Lower percentile break for heat-risk classes. |
| `--heat-risk-high-percentile` | int | `66` | Upper percentile break for heat-risk classes. |
| `--bbox MIN_LON MIN_LAT MAX_LON MAX_LAT` | float x4 | `-0.25 39.7 0.15 40.10` | AOI bounding box coordinates. |
| `--aoi-clip-mode` | enum | `coastal_land` | AOI clip mode: `coastal_land` removes sea by clipping bbox to coastal land geometry, `none` keeps full bbox. |
| `--aoi-country-iso3` | str | `ESP` | ISO-3 country code used by `--aoi-clip-mode coastal_land` (for example `ESP`). |
| `--export` | flag | `False` | Enable export of derived outputs. |
| `--export-destination` | enum | `gcs` | Export backend: `drive` or `gcs`. |
| `--export-targets TARGET [TARGET ...]` | list[str] | all supported targets | Export subset. Aliases: `s2|s2_composite`, `ndvi`, `ndbi`, `ndwi`, `lst|lst_c`, `dist|dist_coast|distance_to_coast`, `stack|feature_stack|satellite_stack|satellite_features`, `heat_risk`. |
| `--download-drive` | flag | `False` | Wait for tasks and download matching exports from Drive. |
| `--download-gcs` | flag | `False` | Wait for tasks and download matching exports from GCS. |
| `--drive-folder` | str | `gee_exports` | Drive folder that receives Earth Engine exports. |
| `--gcs-bucket` | str | `None` | GCS bucket for exports when destination is `gcs` (required for GCS export). |
| `--gcs-prefix` | str | `gee_exports` | Object prefix inside GCS bucket for exports. |
| `--task-poll-seconds` | int | `30` | Polling interval while waiting for Earth Engine task completion. |
| `--task-timeout-minutes` | int | `180` | Timeout while waiting for Earth Engine task completion. |
| `--drive-file-poll-seconds` | int | `15` | Polling interval while waiting for Drive files to appear. |
| `--drive-file-timeout-minutes` | int | `20` | Timeout while waiting per Drive export prefix. |
| `--gcs-file-poll-seconds` | int | `15` | Polling interval while waiting for GCS objects to appear. |
| `--gcs-file-timeout-minutes` | int | `20` | Timeout while waiting per GCS export prefix. |

Rules and interactions:
- `--download-drive` requires `--export` and `--export-destination drive`.
- `--download-gcs` requires `--export` and `--export-destination gcs`.
- `--gcs-bucket` is required when exporting to GCS.
- Default `--aoi-clip-mode coastal_land` is recommended for coastal AOIs to avoid sea influence on LST thresholds and stats while keeping inland waters.
- Passing `--export-targets` implies export mode, even if `--export` is omitted.

### Python workflow notes

- The script loads `EE_PROJECT_ID` from `.env` automatically.
- You can override project at runtime with `--ee-project-id`.
- You can switch seasonal reducer with `--composite-method` and `--seasonal-percentile`.
- You can switch AOI clipping with `--aoi-clip-mode` (`coastal_land` or `none`) and set country context with `--aoi-country-iso3`.
- LST outlier bounds are configurable with `--lst-min-c` and `--lst-max-c`.
- Feature stack grid is configurable with `--target-scale`.
- `feature_stack` contains Sentinel bands + NDVI/NDBI/NDWI + LST_C (distance-to-coast is exported separately as `dist_coast`).
- Export tasks are asynchronous Earth Engine tasks and appear in EE Tasks panel.

## ML Workflow

`src/data_preparation.py` is dedicated to data generation/export/download.
`src/ml_preprocess.py` transforms preprocessed rasters into ML-ready inputs.
`src/train_model.py` is dedicated to local model training from already downloaded rasters.
`src/spatial_cv.py` provides spatial cross-validation utilities for robust model evaluation.

This step reads from `data/01_preprocessed` (or legacy `data/01_preprocessed_gee`) and writes to `data/02_ml_ready/<run_id>/`.

### ML-ready preprocessing command table

| Scenario | Command |
|---|---|
| Default latest-run preprocessing | `python .\src\ml_preprocess.py` |
| Specific run id | `python .\src\ml_preprocess.py --run-id 20260524T180838Z` |
| Merge satellite stack + distance-to-coast | `python .\src\ml_preprocess.py --feature-patterns "*feature_stack*.tif,*dist_coast*.tif"` |
| Merge stack + distance with explicit run id | `python .\src\ml_preprocess.py --run-id 20260524T180838Z --feature-patterns "*feature_stack*.tif,*dist_coast*.tif"` |
| Exclude both LST_C and DIST_COAST | `python .\src\ml_preprocess.py --run-id 20260524T180838Z --feature-patterns "*feature_stack*.tif,*dist_coast*.tif" --exclude-features LST_C,DIST_COAST` |
| Union mask + z-score scaling | `python .\src\ml_preprocess.py --run-id 20260524T180838Z --feature-patterns "*feature_stack*.tif,*dist_coast*.tif" --merge-mask-strategy union --scale-method zscore` |

### Model training command table

| Scenario | Command |
|---|---|
| Train latest downloaded run (default spatial CV) | `python .\src\train_model.py` |
| Train a specific run id | `python .\src\train_model.py --run-id 20260524T122424Z` |
| Force holdout validation | `python .\src\train_model.py --validation-mode holdout` |

Use holdout only when you explicitly need classic train/test split metrics.
See `src/spatial_cv.py` for implementation details.

### Main ML CLI parameters

| Parameter | Default | Description |
|-----------|---------|-------------|
| `--input-root` | `data/02_ml_ready` | Root folder with run-id subfolders. |
| `--run-id` | latest run folder | Specific run id to train from. |
| `--feature-pattern` | `*feature_stack*.tif` | Pattern to find predictor raster. |
| `--label-pattern` | `*heat_risk*.tif` | Pattern to find class-label raster. |
| `--sample-size` | `300000` | Maximum valid pixels used for train/test. |
| `--test-size` | `0.2` | Test fraction for evaluation split (used only in holdout mode). |
| `--random-state` | `42` | Seed for reproducibility. |
| `--n-estimators` | `300` | RandomForest number of trees. |
| `--max-depth` | `20` | RandomForest max tree depth. |
| `--output-dir` | `artifacts/ml` | Output root for model and metrics artifacts. |
| `--validation-mode` | `spatial_cv` | Validation strategy: `spatial_cv` (default) or `holdout`. |
| `--cv-folds` | 5 | Number of folds for spatial cross-validation. |

Artifacts are written under `artifacts/ml/<run_id>/<timestamp>/`.

In default `spatial_cv` mode:
- `spatial_cv_metrics.json`

In `holdout` mode:
- `random_forest.joblib`
- `metrics.json`
- `feature_importance.csv`

Feature exclusion to prevent leakage (for example removing `LST_C`) is configured in `src/ml_preprocess.py` via `--exclude-features`.

### ML-ready preparation CLI parameters

| Parameter | Default | Description |
|-----------|---------|-------------|
| `--input-root` | `data/01_preprocessed` | Root folder with preprocessed run-id subfolders. |
| `--run-id` | latest run folder | Specific run id to prepare. |
| `--feature-pattern` | `*feature_stack*.tif` | Fallback single-pattern predictor search (used when `--feature-patterns` is omitted). |
| `--feature-patterns` | `None` | Comma-separated patterns for multiple predictor rasters to merge (for example satellite stack + distance raster). |
| `--feature-reference-pattern` | `None` | Optional pattern to pick which resolved feature raster defines the common alignment grid. |
| `--label-pattern` | `*heat_risk*.tif` | Pattern to find class-label raster. |
| `--exclude-features` | `LST_C` | Comma-separated predictors to remove before ML output. |
| `--scale-method` | `none` | Optional per-band scaling (`none`, `zscore`, `minmax`). |
| `--merge-mask-strategy` | `intersection` | Valid-data mask merge policy across feature bands (`intersection` or `union`). |
| `--output-root` | `data/02_ml_ready` | Output root for ML-ready run folders. |

## GCS and Drive Exports

### Export to Google Cloud Storage

```powershell
python .\src\data_preparation.py --export --export-destination gcs --gcs-bucket your-bucket-name
```

### Export and download from GCS

```powershell
python .\src\data_preparation.py --export --export-destination gcs --gcs-bucket your-bucket-name --download-gcs
```

### Export and download from Drive

```powershell
python .\src\data_preparation.py --export --download-drive
```

Downloaded files are saved under `data/00_inbox/<run_id>/`.

### Export only selected outputs

Space-separated:

```powershell
python .\src\data_preparation.py --export --export-targets ndvi lst stack
```

Comma-separated:

```powershell
python .\src\data_preparation.py --export --export-targets ndvi,lst,feature_stack
```

With Drive download:

```powershell
python .\src\data_preparation.py --export --export-targets stack --download-drive
```

With GCS download:

```powershell
python .\src\data_preparation.py --export --export-destination gcs --gcs-bucket your-bucket-name --export-targets stack --download-gcs
```

Satellite naming alias (equivalent to `stack`/`feature_stack`):

```powershell
python .\src\data_preparation.py --export --export-targets satellite_features dist --download-gcs
```

### Export operational notes

- Local ADC is required for Drive download and GCS operations.
- If ADC is missing, the workflow stops with a credentials error.
- `--download-drive` polls task status, waits for completion, then downloads matching files from configured Drive folder (default `gee_exports`).
- `--download-gcs` polls task status, waits for completion, then downloads matching objects from configured GCS bucket/prefix.
- Polling is configurable with `--task-poll-seconds` and `--task-timeout-minutes`.
- Drive file appearance latency tuning: `--drive-file-poll-seconds`, `--drive-file-timeout-minutes`.
- GCS object appearance latency tuning: `--gcs-file-poll-seconds`, `--gcs-file-timeout-minutes`.

## Data Folder Structure

- `data/00_inbox/`: raw downloaded exports from Drive or GCS, organized per run id.
- `data/01_preprocessed_gee/`: curated GEE outputs accepted after QC.
- `data/02_ml_ready/`: final files used by the ML phase.
- `data/qc/`: visual checks and QA artifacts.

## GEE Sync Workflow

This repository keeps GEE scripts in local folder `gee/` as regular files.

Use the sync script to publish `gee/` content to the Earth Engine Git repo without turning `gee/` into a submodule.

### First-time setup

```powershell
Copy-Item .env.example .env
```

Then edit `.env` with your local values.

### Configure remote URL in `.env` (recommended)

```powershell
HEAT_GEE_REMOTE_URL=https://earthengine.googlesource.com/users/rodrigomalagon/heat-analysis
```

### Dry run (preview only)

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\sync-gee-to-earthengine.ps1 -Action push -DryRun
```

### Sync and push to Earth Engine

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\sync-gee-to-earthengine.ps1 -Action push -Branch master -CommitMessage "sync(gee): update scripts"
```

### Pull from Earth Engine into local gee folder

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\sync-gee-to-earthengine.ps1 -Action pull -Branch master
```

Optional direct override in a single run:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\sync-gee-to-earthengine.ps1 -RemoteUrl "https://earthengine.googlesource.com/users/rodrigomalagon/heat-analysis" -Branch master
```

### Notes

- The script clones Earth Engine repo into a temporary folder under `%TEMP%`.
- Local source of truth is `gee/` in this main repo.
- The script loads `.env` automatically and reads `HEAT_GEE_REMOTE_URL` when `-RemoteUrl` is not passed.
- Credentials are handled by Git Credential Manager or your configured Earth Engine auth.
- Repository URLs are not secrets by themselves; tokens/passwords must never be stored in files.
