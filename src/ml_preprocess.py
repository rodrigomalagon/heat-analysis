#!/usr/bin/env python3
"""Prepare ML-ready rasters from preprocessed run folders.

Expected inputs per run folder:
- feature stack GeoTIFF (multi-band predictors)
- heat risk GeoTIFF (single-band classes: 1/2/3)
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Tuple

import numpy as np
import rasterio
from rasterio.enums import Resampling
from rasterio.warp import reproject


LOGGER_NAME = "ml_preprocess"


# Receives: CLI tokens for preprocessing and output configuration.
# Produces: Parsed argparse namespace with validated option types.
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Prepare ML-ready rasters from preprocessed data.")
    parser.add_argument(
        "--input-root",
        default="data/01_preprocessed",
        help="Root folder containing preprocessed run-id subfolders",
    )
    parser.add_argument("--run-id", default=None, help="Specific run id to process (default: latest by folder name)")
    parser.add_argument("--feature-pattern", default="*feature_stack*.tif", help="Glob pattern for feature stack raster")
    parser.add_argument(
        "--feature-patterns",
        default=None,
        help=(
            "Comma-separated glob patterns for predictor rasters to merge. "
            "When omitted, --feature-pattern is used as fallback."
        ),
    )
    parser.add_argument(
        "--feature-reference-pattern",
        default=None,
        help="Optional glob pattern to choose the reference grid used for reprojection/alignment",
    )
    parser.add_argument("--label-pattern", default="*heat_risk*.tif", help="Glob pattern for heat risk raster")
    parser.add_argument(
        "--exclude-features",
        default="LST_C",
        help="Comma-separated predictor names to exclude (default removes LST_C to avoid leakage)",
    )
    parser.add_argument(
        "--scale-method",
        choices=["none", "zscore", "minmax"],
        default="none",
        help="Optional per-band scaling for predictors",
    )
    parser.add_argument(
        "--merge-mask-strategy",
        choices=["intersection", "union"],
        default="intersection",
        help="How to combine valid-pixel masks across merged feature bands",
    )
    parser.add_argument("--output-root", default="data/02_ml_ready", help="Output root for ML-ready run folders")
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


# Receives: Raw CLI token with comma-separated feature names.
# Produces: Upper-cased list of feature names to exclude.
def parse_excluded_features(raw_value: str) -> List[str]:
    excluded: List[str] = []
    for token in str(raw_value).split(","):
        value = token.strip().upper()
        if value:
            excluded.append(value)
    return excluded


# Receives: Comma-separated feature-patterns argument and fallback single-pattern argument.
# Produces: Ordered list of non-empty glob patterns for predictor raster resolution.
def parse_feature_patterns(raw_patterns: str | None, fallback_pattern: str) -> List[str]:
    if raw_patterns is None:
        return [fallback_pattern]

    patterns: List[str] = []
    for token in str(raw_patterns).split(","):
        value = token.strip()
        if value:
            patterns.append(value)
    if not patterns:
        raise ValueError("--feature-patterns was provided but no valid pattern values were found.")
    return patterns


# Receives: Candidate input root and optional explicit run id.
# Produces: Existing run directory path selected for preprocessing.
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


# Receives: Run directory and search pattern for one expected raster.
# Produces: Unique matched path or raises if none/many are found.
def find_single_file(run_dir: Path, pattern: str, label: str) -> Path:
    matches = sorted(run_dir.glob(pattern))
    if not matches:
        raise FileNotFoundError(f"No {label} files matched pattern '{pattern}' in {run_dir}")
    if len(matches) > 1:
        raise ValueError(f"Multiple {label} files matched pattern '{pattern}' in {run_dir}: {matches}")
    return matches[0]


# Receives: Run directory and feature glob patterns selected by CLI configuration.
# Produces: Ordered unique feature raster paths, each resolved by exactly one match.
def resolve_feature_files(run_dir: Path, patterns: List[str]) -> List[Path]:
    resolved: List[Path] = []
    seen: set[str] = set()
    for pattern in patterns:
        path = find_single_file(run_dir, pattern, "feature source")
        key = str(path.resolve())
        if key in seen:
            continue
        seen.add(key)
        resolved.append(path)
    if not resolved:
        raise FileNotFoundError("No feature source rasters were resolved from configured patterns.")
    return resolved


# Receives: Resolved feature files and optional reference-pattern override.
# Produces: Path to the raster that defines the common alignment grid.
def select_reference_feature_file(feature_files: List[Path], reference_pattern: str | None) -> Path:
    if reference_pattern is None:
        return feature_files[0]

    matches = [path for path in feature_files if path.match(reference_pattern)]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise ValueError(
            "--feature-reference-pattern matched multiple resolved feature files: "
            + ", ".join(str(item) for item in matches)
        )
    raise FileNotFoundError(
        "--feature-reference-pattern did not match any resolved feature files: "
        f"{reference_pattern}"
    )


# Receives: Source band descriptions and declared band count.
# Produces: Stable feature names for all predictor bands.
def resolve_feature_names(descriptions: Tuple[str | None, ...], band_count: int) -> List[str]:
    names: List[str] = []
    for idx in range(band_count):
        description = descriptions[idx] if idx < len(descriptions) else None
        if description and str(description).strip():
            names.append(str(description).strip())
        else:
            names.append(f"band_{idx + 1}")
    return names


# Receives: Source raster metadata profile used as the reference alignment grid.
# Produces: Simplified destination profile and dimensions for merged feature reprojection.
def build_reference_grid_profile(reference_profile: dict) -> dict:
    required_keys = ["crs", "transform", "width", "height"]
    for key in required_keys:
        if key not in reference_profile:
            raise KeyError(f"Reference profile missing required key: {key}")
    return {
        "crs": reference_profile["crs"],
        "transform": reference_profile["transform"],
        "width": int(reference_profile["width"]),
        "height": int(reference_profile["height"]),
    }


# Receives: Source path, reference grid profile, and per-band feature names from source raster.
# Produces: Reprojected feature cube, valid mask cube, and stable output band names.
def reproject_feature_source_to_reference(
    source_path: Path,
    reference_grid: dict,
    band_names: List[str],
) -> Tuple[np.ndarray, np.ndarray, List[str]]:
    with rasterio.open(source_path) as src:
        src_data = src.read().astype(np.float32)
        src_nodata = src.nodata

        dst_shape = (int(src.count), reference_grid["height"], reference_grid["width"])
        dst_data = np.full(dst_shape, np.nan, dtype=np.float32)
        dst_valid = np.zeros(dst_shape, dtype=bool)

        for index in range(int(src.count)):
            source_band = src_data[index]
            source_valid = np.isfinite(source_band)
            if src_nodata is not None:
                source_valid = source_valid & (source_band != src_nodata)

            valid_float = source_valid.astype(np.float32)
            reproject(
                source=source_band,
                destination=dst_data[index],
                src_transform=src.transform,
                src_crs=src.crs,
                dst_transform=reference_grid["transform"],
                dst_crs=reference_grid["crs"],
                src_nodata=src_nodata,
                dst_nodata=np.nan,
                resampling=Resampling.bilinear,
            )
            valid_dst = np.zeros((reference_grid["height"], reference_grid["width"]), dtype=np.float32)
            reproject(
                source=valid_float,
                destination=valid_dst,
                src_transform=src.transform,
                src_crs=src.crs,
                dst_transform=reference_grid["transform"],
                dst_crs=reference_grid["crs"],
                src_nodata=0.0,
                dst_nodata=0.0,
                resampling=Resampling.nearest,
            )
            dst_valid[index] = valid_dst > 0.5

    source_tag = source_path.stem.upper()
    output_names = [f"{source_tag}__{name}" for name in band_names]
    return dst_data, dst_valid, output_names


# Receives: Resolved feature files, exclusion list, reference raster path, and mask strategy.
# Produces: Merged predictors aligned to one grid, output profile, feature names, and source-path list.
def load_and_select_features(
    feature_files: List[Path],
    excluded_features: List[str],
    reference_feature_file: Path,
    merge_mask_strategy: str,
) -> Tuple[np.ndarray, dict, List[str], List[str]]:
    with rasterio.open(reference_feature_file) as ref_src:
        base_profile = ref_src.profile.copy()
    reference_grid = build_reference_grid_profile(base_profile)

    merged_bands: List[np.ndarray] = []
    merged_masks: List[np.ndarray] = []
    merged_names: List[str] = []

    for path in feature_files:
        with rasterio.open(path) as src:
            source_names = resolve_feature_names(src.descriptions, int(src.count))
        source_data, source_valid, source_output_names = reproject_feature_source_to_reference(
            source_path=path,
            reference_grid=reference_grid,
            band_names=source_names,
        )
        merged_bands.append(source_data)
        merged_masks.append(source_valid)
        merged_names.extend(source_output_names)

    if not merged_bands:
        raise ValueError("No predictor bands were loaded from resolved feature sources.")

    raw_features = np.concatenate(merged_bands, axis=0).astype(np.float32)
    valid_masks = np.concatenate(merged_masks, axis=0)

    excluded_set = set(excluded_features)
    selected_indices = [i for i, name in enumerate(merged_names) if name.upper() not in excluded_set]
    if not selected_indices:
        raise ValueError("No predictor bands left after applying --exclude-features.")

    selected_features = raw_features[selected_indices, :, :]
    selected_masks = valid_masks[selected_indices, :, :]
    selected_names = [merged_names[i] for i in selected_indices]

    if merge_mask_strategy == "intersection":
        common_valid = np.all(selected_masks, axis=0)
    else:
        common_valid = np.any(selected_masks, axis=0)
    selected_features[:, ~common_valid] = np.nan

    profile = base_profile.copy()
    profile.update(
        {
            "crs": reference_grid["crs"],
            "transform": reference_grid["transform"],
            "width": reference_grid["width"],
            "height": reference_grid["height"],
        }
    )
    source_paths = [str(path) for path in feature_files]
    return selected_features, profile, selected_names, source_paths


# Receives: Predictor cube and chosen scaling strategy.
# Produces: Scaled cube and per-band parameters for reproducibility.
def scale_features(features: np.ndarray, feature_names: List[str], scale_method: str) -> Tuple[np.ndarray, Dict[str, Dict[str, float]]]:
    scaled = features.copy().astype(np.float32)
    params: Dict[str, Dict[str, float]] = {}

    for idx, name in enumerate(feature_names):
        band = scaled[idx]
        finite_mask = np.isfinite(band)
        if not np.any(finite_mask):
            params[name] = {"method": scale_method, "note": "no_finite_values"}
            continue

        values = band[finite_mask]
        if scale_method == "none":
            params[name] = {"method": "none"}
            continue

        if scale_method == "zscore":
            mean_value = float(np.mean(values))
            std_value = float(np.std(values))
            denom = std_value if std_value > 0 else 1.0
            band[finite_mask] = (values - mean_value) / denom
            params[name] = {
                "method": "zscore",
                "mean": mean_value,
                "std": std_value,
            }
            continue

        min_value = float(np.min(values))
        max_value = float(np.max(values))
        denom = (max_value - min_value) if (max_value - min_value) > 0 else 1.0
        band[finite_mask] = (values - min_value) / denom
        params[name] = {
            "method": "minmax",
            "min": min_value,
            "max": max_value,
        }

    return scaled, params


# Receives: Label raster path for a selected run.
# Produces: Int16 label array where valid classes remain 1/2/3.
def load_labels(label_path: Path) -> np.ndarray:
    with rasterio.open(label_path) as src:
        y_raw = src.read(1)

    if np.issubdtype(y_raw.dtype, np.floating):
        finite_label_mask = np.isfinite(y_raw)
        labels = np.zeros(y_raw.shape, dtype=np.int16)
        labels[finite_label_mask] = y_raw[finite_label_mask].astype(np.int16)
        return labels

    return y_raw.astype(np.int16)


# Receives: Destination run folder and ML-ready feature raster content.
# Produces: Written feature GeoTIFF path with updated band metadata.
def write_feature_raster(output_run_dir: Path, features: np.ndarray, profile: dict, feature_names: List[str]) -> Path:
    feature_output = output_run_dir / "feature_stack_ml_ready.tif"
    output_profile = profile.copy()
    output_profile.update(
        {
            "dtype": "float32",
            "count": int(features.shape[0]),
            "nodata": np.nan,
        }
    )

    with rasterio.open(feature_output, "w", **output_profile) as dst:
        dst.write(features.astype(np.float32))
        for band_index, name in enumerate(feature_names, start=1):
            dst.set_band_description(band_index, name)
    return feature_output


# Receives: Destination run folder, source label raster, and labels array.
# Produces: Written label GeoTIFF path preserving source geospatial profile.
def write_label_raster(output_run_dir: Path, label_path: Path, labels: np.ndarray) -> Path:
    label_output = output_run_dir / "heat_risk_ml_ready.tif"
    with rasterio.open(label_path) as src:
        label_profile = src.profile.copy()

    label_profile.update(
        {
            "dtype": "int16",
            "count": 1,
            "nodata": 0,
        }
    )

    with rasterio.open(label_output, "w", **label_profile) as dst:
        dst.write(labels.astype(np.int16), 1)
        dst.set_band_description(1, "HEAT_RISK")
    return label_output


# Receives: Destination folder and execution metadata for this preparation run.
# Produces: Written JSON manifest path for traceability and reuse.
def write_manifest(
    output_run_dir: Path,
    source_run_dir: Path,
    source_feature_files: List[str],
    reference_feature_file: Path,
    source_label_file: Path,
    output_feature_file: Path,
    output_label_file: Path,
    feature_names: List[str],
    excluded_features: List[str],
    scale_method: str,
    merge_mask_strategy: str,
    scaling_parameters: Dict[str, Dict[str, float]],
) -> Path:
    manifest_path = output_run_dir / "ml_ready_manifest.json"
    payload = {
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "source_run_dir": str(source_run_dir),
        "source_feature_files": source_feature_files,
        "reference_feature_file": str(reference_feature_file),
        "source_label_file": str(source_label_file),
        "output_feature_file": str(output_feature_file),
        "output_label_file": str(output_label_file),
        "feature_count": len(feature_names),
        "feature_names": feature_names,
        "excluded_features": excluded_features,
        "scale_method": scale_method,
        "merge_mask_strategy": merge_mask_strategy,
        "scaling_parameters": scaling_parameters,
    }
    manifest_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return manifest_path


# Receives: CLI configuration for data selection and transformation.
# Produces: ML-ready rasters and manifest written to data/02_ml_ready/<run_id>.
def main() -> None:
    args = parse_args()
    repo_root = Path(__file__).resolve().parents[1]
    execution_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    log_path = configure_logging(repo_root / "logs", execution_id)
    logger = logging.getLogger(LOGGER_NAME)

    logger.info("Starting ML preprocessing run: %s", execution_id)
    logger.info("Input root: %s | Output root: %s", args.input_root, args.output_root)
    logger.info("Scale method: %s | Excluded features: %s", args.scale_method, args.exclude_features)
    logger.info("Local log file: %s", log_path)

    input_root = Path(args.input_root)

    # Keep compatibility with previous folder naming used in workflow_core.
    if args.input_root == "data/01_preprocessed" and not input_root.exists():
        legacy_root = Path("data/01_preprocessed_gee")
        if legacy_root.exists():
            input_root = legacy_root
            logger.info("Using legacy input root: %s", input_root)

    if not input_root.exists():
        raise FileNotFoundError(f"Input root not found: {input_root}")

    run_dir = resolve_run_dir(input_root, args.run_id)
    feature_patterns = parse_feature_patterns(args.feature_patterns, args.feature_pattern)
    feature_files = resolve_feature_files(run_dir, feature_patterns)
    reference_feature_file = select_reference_feature_file(feature_files, args.feature_reference_pattern)
    label_file = find_single_file(run_dir, args.label_pattern, "heat risk label")
    logger.info("Resolved run dir: %s", run_dir)
    logger.info("Feature patterns: %s", feature_patterns)
    logger.info("Resolved feature files: %s", ", ".join(str(path) for path in feature_files))
    logger.info("Reference feature file: %s", reference_feature_file)
    logger.info("Label file: %s", label_file)

    excluded_features = parse_excluded_features(args.exclude_features)
    features, profile, feature_names, source_feature_files = load_and_select_features(
        feature_files=feature_files,
        excluded_features=excluded_features,
        reference_feature_file=reference_feature_file,
        merge_mask_strategy=args.merge_mask_strategy,
    )
    features, scaling_parameters = scale_features(features, feature_names, args.scale_method)
    labels = load_labels(label_file)

    if features.shape[1:] != labels.shape:
        raise ValueError(f"Feature and label rasters differ in shape: {features.shape[1:]} vs {labels.shape}")

    output_root = Path(args.output_root)
    output_run_dir = output_root / run_dir.name
    output_run_dir.mkdir(parents=True, exist_ok=True)

    output_feature_file = write_feature_raster(output_run_dir, features, profile, feature_names)
    output_label_file = write_label_raster(output_run_dir, label_file, labels)
    manifest_path = write_manifest(
        output_run_dir=output_run_dir,
        source_run_dir=run_dir,
        source_feature_files=source_feature_files,
        reference_feature_file=reference_feature_file,
        source_label_file=label_file,
        output_feature_file=output_feature_file,
        output_label_file=output_label_file,
        feature_names=feature_names,
        excluded_features=excluded_features,
        scale_method=args.scale_method,
        merge_mask_strategy=args.merge_mask_strategy,
        scaling_parameters=scaling_parameters,
    )
    logger.info("ML-ready preparation completed.")
    logger.info("Source run dir: %s", run_dir)
    logger.info("Output run dir: %s", output_run_dir)
    logger.info("Features used: %s", ", ".join(feature_names))
    logger.info("Scale method: %s", args.scale_method)
    logger.info("Feature raster: %s", output_feature_file)
    logger.info("Label raster: %s", output_label_file)
    logger.info("Manifest: %s", manifest_path)


if __name__ == "__main__":
    main()
