#!/usr/bin/env python3
"""Train a local ML model from exported GEE rasters.

Expected inputs in one run folder:
- feature stack GeoTIFF (multi-band predictors)
- heat risk GeoTIFF (single-band classes: 1/2/3)
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Tuple

import joblib
import numpy as np
import rasterio
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import accuracy_score, balanced_accuracy_score, classification_report, confusion_matrix
from sklearn.model_selection import train_test_split

# Spatial CV import
from spatial_cv import spatial_cross_validate


LOGGER_NAME = "train_model"


# Receives: Function inputs declared in the signature for parse_args.
# Produces: Return value and side effects defined by parse_args.
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Train Random Forest from feature_stack and heat_risk rasters.")
    parser.add_argument("--input-root", default="data/02_ml_ready", help="Root folder containing run-id subfolders")
    parser.add_argument("--run-id", default=None, help="Specific run id to use (default: latest by folder name)")
    parser.add_argument("--feature-pattern", default="*feature_stack*.tif", help="Glob pattern for feature stack raster")
    parser.add_argument("--label-pattern", default="*heat_risk*.tif", help="Glob pattern for label raster")
    parser.add_argument("--sample-size", type=int, default=300000, help="Max pixel samples to train/evaluate")
    parser.add_argument("--test-size", type=float, default=0.2, help="Fraction reserved for test split")
    parser.add_argument("--random-state", type=int, default=42, help="Random seed")
    parser.add_argument("--n-estimators", type=int, default=300, help="RandomForest number of trees")
    parser.add_argument("--max-depth", type=int, default=20, help="RandomForest max depth")
    parser.add_argument("--output-dir", default="artifacts/ml", help="Output directory for model and metrics")
    parser.add_argument(
        "--validation-mode",
        choices=["spatial_cv", "holdout"],
        default="spatial_cv",
        help="Validation strategy (default: spatial_cv)",
    )
    parser.add_argument("--cv-folds", type=int, default=5, help="Number of folds for spatial cross-validation")
    return parser.parse_args()


# Receives: Log destination directory and execution id for current script run.
# Produces: Path to local run log file after attaching file and stdout handlers.
def configure_logging(log_dir: Path, run_id: str) -> Path:
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{LOGGER_NAME}_{run_id}.log"

    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    logger.propagate = False

    formatter = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")

    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)

    return log_path


# Receives: Raster band descriptions and numeric band count from a feature stack.
# Produces: Stable per-band feature names for model training and reporting.
def resolve_feature_names(descriptions: Tuple[str | None, ...], band_count: int) -> List[str]:
    names: List[str] = []
    for idx in range(band_count):
        description = descriptions[idx] if idx < len(descriptions) else None
        if description and str(description).strip():
            names.append(str(description).strip())
        else:
            names.append(f"band_{idx + 1}")
    return names


# Receives: Function inputs declared in the signature for resolve_run_dir.
# Produces: Return value and side effects defined by resolve_run_dir.
def resolve_run_dir(input_root: Path, run_id: str | None) -> Path:
    if run_id:
        run_dir = input_root / run_id
        if not run_dir.exists():
            raise FileNotFoundError(f"Run folder not found: {run_dir}")
        return run_dir

    candidates = sorted([p for p in input_root.iterdir() if p.is_dir()])
    if not candidates:
        raise FileNotFoundError(f"No run folders found under: {input_root}")
    return candidates[-1]


# Receives: Function inputs declared in the signature for find_single_file.
# Produces: Return value and side effects defined by find_single_file.
def find_single_file(run_dir: Path, pattern: str, label: str) -> Path:
    matches = sorted(run_dir.glob(pattern))
    if not matches:
        raise FileNotFoundError(f"No {label} files matched pattern '{pattern}' in {run_dir}")
    if len(matches) > 1:
        raise ValueError(f"Multiple {label} files matched pattern '{pattern}' in {run_dir}: {matches}")
    return matches[0]


# Receives: Feature/label raster paths from one prepared ML-ready run.
# Produces: Aligned valid arrays and predictor names for model training.
def load_training_arrays(
    feature_path: Path,
    label_path: Path,
) -> Tuple[np.ndarray, np.ndarray, List[str], np.ndarray]:

    with rasterio.open(feature_path) as src_x:
        x_arr = src_x.read().astype(np.float32)
        band_count = int(src_x.count)
        feature_names = resolve_feature_names(src_x.descriptions, band_count)
        # Get coordinates for each pixel (row, col)
        height, width = src_x.height, src_x.width
        transform = src_x.transform
        rows, cols = np.indices((height, width))
        xs, ys = rasterio.transform.xy(transform, rows, cols)
        coords = np.stack([np.array(xs).flatten(), np.array(ys).flatten()], axis=1)

    with rasterio.open(label_path) as src_y:
        y_raw = src_y.read(1)

    # Prevent casting NaN/NoData floats directly to integer classes.
    if np.issubdtype(y_raw.dtype, np.floating):
        finite_label_mask = np.isfinite(y_raw)
        y_arr = np.zeros(y_raw.shape, dtype=np.int16)
        y_arr[finite_label_mask] = y_raw[finite_label_mask].astype(np.int16)
    else:
        y_arr = y_raw.astype(np.int16)

    if x_arr.shape[1:] != y_arr.shape:
        raise ValueError(f"Feature and label rasters differ in shape: {x_arr.shape[1:]} vs {y_arr.shape}")

    x_flat = np.moveaxis(x_arr, 0, -1).reshape(-1, band_count)
    y_flat = y_arr.reshape(-1)
    coords_flat = coords.reshape(-1, 2)

    finite_mask = np.isfinite(x_flat).all(axis=1)
    class_mask = np.isin(y_flat, [1, 2, 3])
    valid_mask = finite_mask & class_mask

    return x_flat[valid_mask], y_flat[valid_mask], feature_names, coords_flat[valid_mask]


# Receives: Feature matrix, labels, coordinates, and downsampling controls.
# Produces: Aligned sampled features/labels/coordinates with identical row indexing.
def maybe_downsample(
    x: np.ndarray,
    y: np.ndarray,
    coords: np.ndarray,
    sample_size: int,
    random_state: int,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    if len(y) <= sample_size:
        return x, y, coords

    rng = np.random.default_rng(random_state)
    idx = rng.choice(len(y), size=sample_size, replace=False)
    return x[idx], y[idx], coords[idx]


# Receives: Function inputs declared in the signature for train_and_evaluate.
# Produces: Return value and side effects defined by train_and_evaluate.
def train_and_evaluate(
    x: np.ndarray,
    y: np.ndarray,
    test_size: float,
    random_state: int,
    n_estimators: int,
    max_depth: int,
) -> Tuple[RandomForestClassifier, Dict[str, object]]:
    x_train, x_test, y_train, y_test = train_test_split(
        x,
        y,
        test_size=test_size,
        random_state=random_state,
        stratify=y,
    )

    model = RandomForestClassifier(
        n_estimators=n_estimators,
        max_depth=max_depth,
        random_state=random_state,
        n_jobs=-1,
        class_weight="balanced_subsample",
    )
    model.fit(x_train, y_train)

    y_pred = model.predict(x_test)

    metrics: Dict[str, object] = {
        "accuracy": float(accuracy_score(y_test, y_pred)),
        "balanced_accuracy": float(balanced_accuracy_score(y_test, y_pred)),
        "confusion_matrix": confusion_matrix(y_test, y_pred, labels=[1, 2, 3]).tolist(),
        "classification_report": classification_report(y_test, y_pred, labels=[1, 2, 3], output_dict=True),
        "train_samples": int(len(y_train)),
        "test_samples": int(len(y_test)),
        "class_distribution_train": {
            str(int(k)): int(v) for k, v in zip(*np.unique(y_train, return_counts=True))
        },
        "class_distribution_test": {
            str(int(k)): int(v) for k, v in zip(*np.unique(y_test, return_counts=True))
        },
    }
    return model, metrics


# Receives: Function inputs declared in the signature for save_outputs.
# Produces: Return value and side effects defined by save_outputs.
def save_outputs(
    output_dir: Path,
    run_id: str,
    feature_file: Path,
    label_file: Path,
    feature_names: List[str],
    model: RandomForestClassifier,
    metrics: Dict[str, object],
) -> Dict[str, str]:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = output_dir / run_id / timestamp
    out_dir.mkdir(parents=True, exist_ok=True)

    model_path = out_dir / "random_forest.joblib"
    metrics_path = out_dir / "metrics.json"
    importances_path = out_dir / "feature_importance.csv"

    joblib.dump(model, model_path)

    payload = {
        "run_id": run_id,
        "feature_file": str(feature_file),
        "label_file": str(label_file),
        "band_count": len(feature_names),
        "feature_names": feature_names,
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "metrics": metrics,
    }
    metrics_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    with importances_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["feature", "importance"])
        for name, value in zip(feature_names, model.feature_importances_):
            writer.writerow([name, float(value)])

    return {
        "model_path": str(model_path),
        "metrics_path": str(metrics_path),
        "feature_importance_path": str(importances_path),
    }


# Receives: Function inputs declared in the signature for main.
# Produces: Return value and side effects defined by main.
def main() -> None:
    args = parse_args()
    repo_root = Path(__file__).resolve().parents[1]
    execution_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    log_path = configure_logging(repo_root / "logs", execution_id)
    logger = logging.getLogger(LOGGER_NAME)

    logger.info("Starting model training run: %s", execution_id)
    logger.info("Validation mode: %s | cv_folds: %s", args.validation_mode, args.cv_folds)
    logger.info("Input root: %s | Output dir: %s", args.input_root, args.output_dir)
    logger.info("Local log file: %s", log_path)

    input_root = Path(args.input_root)
    output_dir = Path(args.output_dir)

    run_dir = resolve_run_dir(input_root, args.run_id)
    feature_file = find_single_file(run_dir, args.feature_pattern, "feature stack")
    label_file = find_single_file(run_dir, args.label_pattern, "heat risk label")
    logger.info("Resolved run dir: %s", run_dir)
    logger.info("Feature file: %s", feature_file)
    logger.info("Label file: %s", label_file)


    x, y, feature_names, coords = load_training_arrays(
        feature_file,
        label_file,
    )
    if len(y) < 1000:
        raise ValueError(f"Too few valid samples after masking/alignment: {len(y)}")

    x, y, coords = maybe_downsample(
        x,
        y,
        coords,
        sample_size=args.sample_size,
        random_state=args.random_state,
    )

    if args.validation_mode == "spatial_cv":
        logger.info("Running spatial cross-validation with %s folds", args.cv_folds)
        metrics_list, _ = spatial_cross_validate(
            x, y, coords,
            n_splits=args.cv_folds,
            n_estimators=args.n_estimators,
            max_depth=args.max_depth,
            random_state=args.random_state,
            logger=logger,
        )
        # Save results
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        out_dir = output_dir / run_dir.name / timestamp
        out_dir.mkdir(parents=True, exist_ok=True)
        cv_metrics_path = out_dir / "spatial_cv_metrics.json"
        summary_payload = {
            "run_id": run_dir.name,
            "execution_id": execution_id,
            "log_path": str(log_path),
            "feature_file": str(feature_file),
            "label_file": str(label_file),
            "validation_mode": "spatial_cv",
            "cv_folds": int(args.cv_folds),
            "created_utc": datetime.now(timezone.utc).isoformat(),
            "mean_accuracy": float(np.mean([m["accuracy"] for m in metrics_list])),
            "mean_balanced_accuracy": float(np.mean([m["balanced_accuracy"] for m in metrics_list])),
            "fold_metrics": metrics_list,
        }
        cv_metrics_path.write_text(json.dumps(summary_payload, indent=2), encoding="utf-8")
        logger.info("Spatial CV metrics saved: %s", cv_metrics_path)
        logger.info("Mean accuracy: %.4f", summary_payload["mean_accuracy"])
        logger.info("Mean balanced accuracy: %.4f", summary_payload["mean_balanced_accuracy"])
        return

    # Standard train/test split
    model, metrics = train_and_evaluate(
        x=x,
        y=y,
        test_size=args.test_size,
        random_state=args.random_state,
        n_estimators=args.n_estimators,
        max_depth=args.max_depth,
    )

    artifacts = save_outputs(
        output_dir=output_dir,
        run_id=run_dir.name,
        feature_file=feature_file,
        label_file=label_file,
        feature_names=feature_names,
        model=model,
        metrics=metrics,
    )

    logger.info("Training completed.")
    logger.info("Run dir: %s", run_dir)
    logger.info("Valid samples used: %s", len(y))
    logger.info("Predictors used: %s", ", ".join(feature_names))
    logger.info("Accuracy: %.4f", metrics["accuracy"])
    logger.info("Balanced accuracy: %.4f", metrics["balanced_accuracy"])
    logger.info("Model: %s", artifacts["model_path"])
    logger.info("Metrics: %s", artifacts["metrics_path"])
    logger.info("Importances: %s", artifacts["feature_importance_path"])


if __name__ == "__main__":
    main()
