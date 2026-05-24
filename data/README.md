# Data Layout

This project keeps geospatial outputs in staged folders.

- `00_inbox/`: Raw files downloaded from Google Drive or GCS by run id.
- `01_preprocessed_gee/`: Curated GEE outputs after manual/QA checks.
- `02_ml_ready/`: Inputs approved for ML pipelines.
- `qc/`: Quicklook plots and validation artifacts.

Recommended flow:
1. Export from Earth Engine to Drive or GCS.
2. Run workflow with `--download-drive` or `--download-gcs` to ingest into `00_inbox/<run_id>/`.
3. Inspect in GIS and promote selected files to `01_preprocessed_gee/`.
4. Build normalized training inputs in `02_ml_ready/`.
