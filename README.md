# heat-analysis

Study of heat distribution and the heat island effect using satellite thermal and optical data.

This repository implements a preprocessing pipeline that:
- Retrieves Sentinel-2 and Landsat 8/9 imagery from Google Earth Engine.
- Applies per-pixel QA masking to remove clouds, shadows, and contaminated pixels.
- Builds seasonal composites using median or percentile reduction.
- Derives spectral indices (NDVI, NDBI, NDWI) and land surface temperature (LST).
- Screens LST outliers and harmonizes all predictors to a common spatial grid.
- Generates a multiband feature stack with shared validity mask for downstream ML.

See [SCIENTIFIC_WORKFLOW.md](SCIENTIFIC_WORKFLOW.md) for detailed methodology, scientific rationale, and data references.

## Python Workflow

### First-time setup

```powershell
Copy-Item .env.example .env
```

Add this key to `.env`:

```powershell
EE_PROJECT_ID=your-google-cloud-project-id
```

Create/activate virtual environment and install dependencies:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### Earth Engine authentication (one-time per environment)

```powershell
earthengine authenticate
```

### Run with defaults (summer 2025)

```powershell
python .\src\heat_workflow.py
```

### Run with custom parameters

```powershell
python .\src\heat_workflow.py --start-date 2025-06-01 --end-date 2025-09-30 --sentinel-cloud-max 20 --landsat-cloud-max 20 --bbox -0.25 39.7 0.15 40.10
```

### Run with percentile composite and custom LST screening

```powershell
python .\src\heat_workflow.py --composite-method percentile --seasonal-percentile 60 --lst-min-c 8 --lst-max-c 55 --target-scale 30
```

### Run and export outputs to Google Drive

```powershell
python .\src\heat_workflow.py --export
```

### Run, wait for task completion, and download exported files from Drive

```powershell
python .\src\heat_workflow.py --export --download-drive
```

Downloaded files are saved under `data/00_inbox/<run_id>/`.

### Run and export only selected outputs

```powershell
python .\src\heat_workflow.py --export-targets ndvi lst stack
```

This can be combined with Drive download. For example, if only `stack` is exported,
only the stack export files are downloaded:

```powershell
python .\src\heat_workflow.py --export --export-targets stack --download-drive
```

You can also pass comma-separated values, for example:

```powershell
python .\src\heat_workflow.py --export --export-targets ndvi,lst,feature_stack
```

### Python workflow notes

- The script loads `EE_PROJECT_ID` from `.env` automatically.
- You can override the project at runtime with `--ee-project-id`.
- You can switch seasonal reducer with `--composite-method` and `--seasonal-percentile`.
- LST outlier bounds are configurable with `--lst-min-c` and `--lst-max-c`.
- Feature stack grid is configurable with `--target-scale`.
- Export tasks are asynchronous Earth Engine tasks and will appear in your EE Tasks panel.
- With `--download-drive`, the script polls export task status, waits until tasks complete, then downloads matching files from the configured Drive folder (default `gee_exports`).
- Drive download uses Google Application Default Credentials (ADC). Configure once with:

```powershell
gcloud auth application-default login
```

- Polling is configurable with `--task-poll-seconds` and `--task-timeout-minutes`.
- Drive file appearance latency is handled by polling; tune with `--drive-file-poll-seconds` and `--drive-file-timeout-minutes`.

## Data Folder Structure

- `data/00_inbox/`: raw downloaded exports from Drive, organized per run id.
- `data/01_preprocessed_gee/`: curated GEE outputs accepted after QC.
- `data/02_ml_ready/`: final files used by the ML phase.
- `data/qc/`: visual checks and QA artifacts.


## GEE Sync Workflow

This repository keeps GEE scripts in the local folder `gee/` as regular files.

Use the sync script to publish `gee/` content to the Earth Engine Git repo without turning `gee/` into a submodule.

### First-time setup

```powershell
Copy-Item .env.example .env
```

Then edit `.env` with your local values.

### Dry run (preview only)

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\sync-gee-to-earthengine.ps1 -Action push -DryRun
```

### Configure remote URL in `.env` (recommended)

Add this key to `.env`:

```powershell
HEAT_GEE_REMOTE_URL=https://earthengine.googlesource.com/users/rodrigomalagon/heat-analysis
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
- Credentials are handled by Git Credential Manager / your configured Earth Engine auth.
- Repository URLs are not secrets by themselves; tokens/passwords must never be stored in files.