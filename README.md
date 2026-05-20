# heat-analysis

Study of heat distribution and the heat island effect

## Python Workflow

This repository also includes a Python workflow for steps 1-5 of the heat analysis:

- AOI setup
- Sentinel-2 retrieval and composite
- NDVI, NDBI, NDWI generation
- Landsat thermal retrieval and composite
- Preliminary LST generation in Celsius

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

### Run and export outputs to Google Drive

```powershell
python .\src\heat_workflow.py --export
```

### Python workflow notes

- The script loads `EE_PROJECT_ID` from `.env` automatically.
- You can override the project at runtime with `--ee-project-id`.
- Export tasks are asynchronous Earth Engine tasks and will appear in your EE Tasks panel.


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