#!/usr/bin/env python3
"""Production workflow for Castelló urban heat analysis.

This script runs:
1) AOI setup
2) Sentinel-2 retrieval and composite
3) NDVI, NDBI, NDWI generation
4) Landsat thermal retrieval and composite
5) Preliminary LST generation in Celsius
6) Feature stack build for modeling (NDVI, NDBI, NDWI, LST)
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Tuple
from workflow_core import (
    WorkflowConfig,
    build_aoi,
    build_heat_risk_classes,
    build_feature_stack,
    build_seasonal_composite,
    compute_indices,
    compute_lst_celsius,
    export_image_to_drive,
    get_landsat_collection,
    get_sentinel_collection,
    init_ee,
    load_default_project_id,
    print_band_stats,
    print_class_distribution,
    print_collection_summary,
    print_lst_outlier_fraction,
    print_step,
    print_valid_pixel_fraction,
    screen_lst_outliers,
)


SUPPORTED_EXPORT_TARGETS = {
    "s2": "s2_composite",
    "s2_composite": "s2_composite",
    "sentinel": "s2_composite",
    "sentinel_composite": "s2_composite",
    "ndvi": "ndvi",
    "ndbi": "ndbi",
    "ndwi": "ndwi",
    "lst": "lst_c",
    "lst_c": "lst_c",
    "heat_risk": "heat_risk",
    "risk": "heat_risk",
    "labels": "heat_risk",
    "feature_stack": "feature_stack",
    "stack": "feature_stack",
}

DEFAULT_EXPORT_ORDER = ["s2_composite", "ndvi", "ndbi", "ndwi", "lst_c", "heat_risk", "feature_stack"]

LOGGER_NAME = "heat_analysis"


def parse_args(default_project_id: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run production workflow steps 1-6 for Castelló.")
    parser.add_argument("--start-date", default="2025-06-01", help="Start date (YYYY-MM-DD)")
    parser.add_argument("--end-date", default="2025-09-30", help="End date (YYYY-MM-DD)")
    parser.add_argument("--ee-project-id", default=default_project_id, help="Google Cloud Project ID for Earth Engine")
    parser.add_argument("--sentinel-cloud-max", type=int, default=20, help="Max CLOUDY_PIXEL_PERCENTAGE for Sentinel-2")
    parser.add_argument("--landsat-cloud-max", type=int, default=20, help="Max CLOUD_COVER for Landsat")
    parser.add_argument(
        "--composite-method",
        choices=["median", "percentile"],
        default="median",
        help="Seasonal compositing method",
    )
    parser.add_argument(
        "--seasonal-percentile",
        type=int,
        default=50,
        help="Percentile to use when --composite-method percentile",
    )
    parser.add_argument("--target-scale", type=int, default=30, help="Target pixel size (meters) for feature stack")
    parser.add_argument("--lst-min-c", type=float, default=5.0, help="Lower plausible bound for LST screening (C)")
    parser.add_argument("--lst-max-c", type=float, default=60.0, help="Upper plausible bound for LST screening (C)")
    parser.add_argument("--heat-risk-low-percentile", type=int, default=33, help="Lower percentile break for heat-risk classes")
    parser.add_argument("--heat-risk-high-percentile", type=int, default=66, help="Upper percentile break for heat-risk classes")
    parser.add_argument(
        "--bbox",
        nargs=4,
        type=float,
        default=[-0.25, 39.7, 0.15, 40.10],
        metavar=("MIN_LON", "MIN_LAT", "MAX_LON", "MAX_LAT"),
        help="AOI bounding box coordinates",
    )
    parser.add_argument("--export", action="store_true", help="Export composite and derived layers to Google Drive")
    parser.add_argument(
        "--export-targets",
        nargs="+",
        default=None,
        metavar="TARGET",
        help=(
            "Optional list of outputs to export. Supported aliases: "
            "s2|s2_composite, ndvi, ndbi, ndwi, lst|lst_c, stack|feature_stack. "
            "You can pass space-separated or comma-separated values."
        ),
    )
    return parser.parse_args()


def _flatten_export_targets(raw_targets: Iterable[str] | None) -> List[str]:
    # Allow both comma-separated and space-separated target lists.
    if not raw_targets:
        return []
    flattened: List[str] = []
    for raw in raw_targets:
        for token in raw.split(","):
            value = token.strip().lower()
            if value:
                flattened.append(value)
    return flattened


def resolve_export_targets(raw_targets: Iterable[str] | None) -> List[str]:
    # Validate aliases and preserve first occurrence order.
    flattened = _flatten_export_targets(raw_targets)
    if not flattened:
        return DEFAULT_EXPORT_ORDER.copy()

    resolved: List[str] = []
    seen = set()
    invalid: List[str] = []
    for target in flattened:
        canonical = SUPPORTED_EXPORT_TARGETS.get(target)
        if not canonical:
            invalid.append(target)
            continue
        if canonical not in seen:
            seen.add(canonical)
            resolved.append(canonical)

    if invalid:
        allowed = ", ".join(sorted(SUPPORTED_EXPORT_TARGETS.keys()))
        invalid_str = ", ".join(invalid)
        raise ValueError(f"Unsupported --export-targets value(s): {invalid_str}. Allowed: {allowed}")

    return resolved


def configure_logging(log_dir: Path, run_id: str) -> Path:
    # Write a timestamped run log locally so each execution is auditable.
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"heat_analysis_{run_id}.log"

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


def main() -> None:
    # Load default EE project ID from local environment.
    env_project_id = load_default_project_id()
    args = parse_args(env_project_id)

    if args.composite_method == "percentile" and not (0 <= args.seasonal_percentile <= 100):
        raise ValueError("--seasonal-percentile must be between 0 and 100.")
    if args.lst_min_c >= args.lst_max_c:
        raise ValueError("--lst-min-c must be lower than --lst-max-c.")
    if not (0 <= args.heat_risk_low_percentile < args.heat_risk_high_percentile <= 100):
        raise ValueError("Heat-risk percentiles must satisfy 0 <= low < high <= 100.")

    if not args.ee_project_id:
        raise ValueError("Missing Earth Engine project ID. Set EE_PROJECT_ID in .env or pass --ee-project-id.")

    repo_root = Path(__file__).resolve().parents[1]
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    log_path = configure_logging(repo_root / "logs", run_id)
    logger = logging.getLogger(LOGGER_NAME)

    export_targets = resolve_export_targets(args.export_targets)
    if args.export_targets and not args.export:
        # If specific targets are requested, export mode is implied.
        args.export = True

    config = WorkflowConfig(
        start_date=args.start_date,
        end_date=args.end_date,
        sentinel_cloud_max=args.sentinel_cloud_max,
        landsat_cloud_max=args.landsat_cloud_max,
        bbox=tuple(args.bbox),
    )

    run_manifest = {
        "run_id": run_id,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "ee_project_id": args.ee_project_id,
        "start_date": args.start_date,
        "end_date": args.end_date,
        "sentinel_cloud_max": args.sentinel_cloud_max,
        "landsat_cloud_max": args.landsat_cloud_max,
        "composite_method": args.composite_method,
        "seasonal_percentile": args.seasonal_percentile,
        "lst_min_c": args.lst_min_c,
        "lst_max_c": args.lst_max_c,
        "heat_risk_low_percentile": args.heat_risk_low_percentile,
        "heat_risk_high_percentile": args.heat_risk_high_percentile,
        "target_scale": args.target_scale,
        "bbox": list(config.bbox),
        "export": args.export,
        "export_targets": export_targets if args.export else [],
        "log_path": str(log_path),
    }
    manifest_path = log_path.with_suffix(".json")
    manifest_path.write_text(json.dumps(run_manifest, indent=2), encoding="utf-8")

    logger.info("Run manifest saved to %s", manifest_path)
    logger.info("Run configuration: %s", run_manifest)

    print_step("Task 1/8 - Run Configuration")
    logger.info("Date range: %s -> %s", args.start_date, args.end_date)
    logger.info("Composite method: %s | Percentile: %s", args.composite_method, args.seasonal_percentile)
    logger.info("LST bounds (C): [%s, %s] | Target scale (m): %s", args.lst_min_c, args.lst_max_c, args.target_scale)
    logger.info(
        "Heat-risk percentiles: [%s, %s]",
        args.heat_risk_low_percentile,
        args.heat_risk_high_percentile,
    )
    logger.info("AOI bbox: %s", list(config.bbox))
    logger.info("Local log file: %s", log_path)
    if args.export:
        logger.info("Export targets: %s", ", ".join(export_targets))

    # Initialize EE session and build AOI geometry.
    print_step("Task 2/8 - Initialize Earth Engine and AOI")
    init_ee(args.ee_project_id)
    aoi = build_aoi(config)

    # Retrieve imagery collections for optical and thermal streams.
    print_step("Task 3/8 - Retrieve Collections")
    s2 = get_sentinel_collection(aoi, config)
    lx = get_landsat_collection(aoi, config)
    print_collection_summary("Sentinel-2", s2)
    print_collection_summary("Landsat 8/9 L2", lx)

    # Build seasonal composites and derive explanatory layers.
    print_step("Task 4/8 - Build Seasonal Composites")
    s2_composite = build_seasonal_composite(s2, aoi, args.composite_method, args.seasonal_percentile)
    lx_composite = build_seasonal_composite(lx, aoi, args.composite_method, args.seasonal_percentile)
    s2_proj = s2_composite.select("B4").projection()
    s2_proj_info = s2_proj.getInfo() or {}
    logger.info(
        "S2 composite (B4) projection: crs=%s | nominal_scale_m=%s | transform=%s",
        s2_proj_info.get("crs"),
        s2_proj.nominalScale().getInfo(),
        s2_proj_info.get("transform"),
    )
    lx_proj = lx_composite.select("ST_B10").projection()
    lx_proj_info = lx_proj.getInfo() or {}
    logger.info(
        "Landsat composite (ST_B10) projection: crs=%s | nominal_scale_m=%s | transform=%s",
        lx_proj_info.get("crs"),
        lx_proj.nominalScale().getInfo(),
        lx_proj_info.get("transform"),
    )

    print_step("Task 5/8 - Derive Indices and LST")
    indices = compute_indices(s2_composite)
    lst_raw_c = compute_lst_celsius(lx_composite)
    print_lst_outlier_fraction(lst_raw_c, aoi, scale=30, min_c=args.lst_min_c, max_c=args.lst_max_c)
    lst_c = screen_lst_outliers(lst_raw_c, min_c=args.lst_min_c, max_c=args.lst_max_c)

    # Stack all Sentinel spectral bands, indices, and LST into a single multi-band image for modeling.
    # This handles reprojection and resampling to the target scale.
    print_step("Task 6/8 - Harmonize and Build Feature Stack")
    feature_stack = build_feature_stack(s2_composite, indices, lst_c, target_scale=args.target_scale)
    lst_proj = lst_c.projection()
    lst_proj_info = lst_proj.getInfo() or {}
    logger.info(
        "LST_C before harmonization projection: crs=%s | nominal_scale_m=%s | transform=%s",
        lst_proj_info.get("crs"),
        lst_proj.nominalScale().getInfo(),
        lst_proj_info.get("transform"),
    )
    stack_proj = feature_stack.select("LST_C").projection()
    stack_proj_info = stack_proj.getInfo() or {}
    logger.info(
        "Feature stack (LST_C band) projection: crs=%s | nominal_scale_m=%s | transform=%s",
        stack_proj_info.get("crs"),
        stack_proj.nominalScale().getInfo(),
        stack_proj_info.get("transform"),
    )

    # Deduce heat-risk classes based on the distribution of LST values within the AOI, using specified percentile thresholds. 
    print_step("Task 7/8 - Define Heat-Risk Classes")
    heat_risk, heat_risk_thresholds = build_heat_risk_classes(
        lst_c,
        aoi,
        target_scale=args.target_scale,
        low_percentile=args.heat_risk_low_percentile,
        high_percentile=args.heat_risk_high_percentile,
    )
    run_manifest["heat_risk_thresholds"] = heat_risk_thresholds
    manifest_path.write_text(json.dumps(run_manifest, indent=2), encoding="utf-8")
    logger.info("Heat-risk thresholds: %s", heat_risk_thresholds)
    logger.info(
        "Heat-risk thresholds (C): low_p%s=%s | high_p%s=%s",
        args.heat_risk_low_percentile,
        heat_risk_thresholds["low_threshold_c"],
        args.heat_risk_high_percentile,
        heat_risk_thresholds["high_threshold_c"],
    )
    print_class_distribution(heat_risk, aoi, scale=args.target_scale, label="HEAT_RISK")

    # Print key summary stats for validation before deeper analysis.
    print_step("Task 8/8 - Validation Statistics")
    print_band_stats(indices["NDVI"], aoi, scale=10, label="NDVI")
    print_band_stats(indices["NDBI"], aoi, scale=20, label="NDBI")
    print_band_stats(indices["NDWI"], aoi, scale=10, label="NDWI")
    print_band_stats(lst_c, aoi, scale=30, label="LST_C")
    print_valid_pixel_fraction(indices["NDVI"], aoi, scale=10, label="NDVI")
    print_valid_pixel_fraction(indices["NDBI"], aoi, scale=20, label="NDBI")
    print_valid_pixel_fraction(indices["NDWI"], aoi, scale=10, label="NDWI")
    print_valid_pixel_fraction(lst_c, aoi, scale=30, label="LST_C")
    print_valid_pixel_fraction(feature_stack.select("NDVI"), aoi, scale=args.target_scale, label="FEATURE_STACK")

    # Use optional argument --export to control whether to start export tasks, and --export-targets to specify which outputs to export.
    if args.export:
        # Include date range in task names for traceability across runs.
        print_step("Export - Start Earth Engine Tasks")
        date_tag = f"{args.start_date}_to_{args.end_date}".replace("-", "")
        repo_tag = Path(__file__).resolve().parents[1].name
        export_payload: Dict[str, Tuple[object, int, str]] = {
            "s2_composite": (s2_composite, 10, "s2_composite"),
            "ndvi": (indices["NDVI"], 10, "ndvi"),
            "ndbi": (indices["NDBI"], 20, "ndbi"),
            "ndwi": (indices["NDWI"], 10, "ndwi"),
            "lst_c": (lst_c, 30, "lst_c"),
            "heat_risk": (heat_risk, args.target_scale, "heat_risk"),
            "feature_stack": (feature_stack, args.target_scale, "feature_stack"),
        }

        tasks = []
        for target in export_targets:
            image, scale, suffix = export_payload[target]
            tasks.append(export_image_to_drive(image, aoi, f"{repo_tag}_{suffix}_{date_tag}", scale=scale))

        for task in tasks:
            logger.info("Started export task: %s", task.id)


if __name__ == "__main__":
    main()
