# heat-analysis
Study of heat distribution and the heat island effect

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
