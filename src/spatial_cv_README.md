# Spatial cross-validation (adaptive)

Usage:
- Default spatial CV: `python src/train_model.py --cv-folds 5`
- Optional holdout mode: `python src/train_model.py --validation-mode holdout`

How adaptive CV works:
1. Pixel coordinates are normalized to [0, 1].
2. Samples are grouped into spatial grid cells.
3. Grid size grows automatically until there are enough unique groups for requested folds (or max grid is reached).
4. Effective folds are `min(requested_folds, unique_groups)`.

Outputs:
- Metrics: `artifacts/ml/<run_id>/<timestamp>/spatial_cv_metrics.json`
- Logs: `logs/train_model_<execution_id>.log`

Implementation details are in `src/spatial_cv.py`.
