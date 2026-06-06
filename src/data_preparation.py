#!/usr/bin/env python3
"""Production workflow for CastellÃ³ urban heat analysis.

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
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Tuple

from data_preparation_core import (
    WorkflowConfig,
    build_aoi,
    build_coastal_land_aoi,
    compute_distance_to_coast,
    download_exports_by_destination,
    ensure_data_structure,
    save_manifest,
    start_export_tasks,
    wait_for_export_tasks,
    build_heat_risk_classes,
    build_feature_stack,
    build_seasonal_composite,
    compute_indices,
    compute_lst_celsius,
    export_image_to_cloud_storage,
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
    "dist": "dist_coast",
    "dist_coast": "dist_coast",
    "distance_to_coast": "dist_coast",
    "feature_stack": "feature_stack",
    "stack": "feature_stack",
    "satellite_stack": "feature_stack",
    "satellite_features": "feature_stack",
}

DEFAULT_EXPORT_ORDER = ["s2_composite", "ndvi", "ndbi", "ndwi", "lst_c", "dist_coast", "heat_risk", "feature_stack"]

LOGGER_NAME = "data_preparation"
DEFAULT_DRIVE_FOLDER = "gee_exports"
DEFAULT_GCS_PREFIX = "gee_exports"
TERMINAL_TASK_STATES = {"COMPLETED", "FAILED", "CANCELLED"}


# Receives: Function inputs declared in the signature for run_exports.
# Produces: Return value and side effects defined by run_exports.
def run_exports(
    args: argparse.Namespace,
    aoi: object,
    export_targets: List[str],
    export_payload: Dict[str, Tuple[object, int, str]],
    data_paths: Dict[str, Path],
    run_id: str,
    run_manifest: dict,
    manifest_path: Path,
    logger: logging.Logger,
    repo_tag: str,
    date_tag: str,
) -> None:
    # Orchestrate export task start, completion waiting, and optional download.
    tasks, export_descriptions, export_object_prefixes = start_export_tasks(
        args=args,
        aoi=aoi,
        export_targets=export_targets,
        export_payload=export_payload,
        repo_tag=repo_tag,
        date_tag=date_tag,
    )

    run_manifest["export_task_descriptions"] = export_descriptions
    if args.export_destination == "gcs":
        run_manifest["export_object_prefixes"] = export_object_prefixes
    run_manifest["export_task_ids"] = [task.id for task in tasks]
    save_manifest(manifest_path, run_manifest)

    for task in tasks:
        logger.info("Started export task: %s", task.id)

    if not (args.download_drive or args.download_gcs):
        return

    print_step("Export - Wait for task completion", logger)
    statuses = wait_for_export_tasks(tasks, args.task_poll_seconds, args.task_timeout_minutes, logger)
    run_manifest["export_task_statuses"] = statuses
    save_manifest(manifest_path, run_manifest)

    failed = [status for status in statuses if str(status.get("state")) != "COMPLETED"]
    if failed:
        raise RuntimeError(f"Some export tasks did not complete successfully: {failed}")

    inbox_run_dir = data_paths["inbox_root"] / run_id
    downloaded = download_exports_by_destination(
        args=args,
        export_descriptions=export_descriptions,
        export_object_prefixes=export_object_prefixes,
        destination_dir=inbox_run_dir,
        logger=logger,
    )
    run_manifest["downloaded_files"] = downloaded
    run_manifest["downloaded_file_count"] = len(downloaded)
    save_manifest(manifest_path, run_manifest)


# Receives: Function inputs declared in the signature for parse_args.
# Produces: Return value and side effects defined by parse_args.
def parse_args(default_project_id: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run production workflow steps 1-6 for CastellÃ³.")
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
    parser.add_argument(
        "--validate-statistics",
        action="store_true",
        help="Enable validation statistics",
    )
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
    parser.add_argument(
        "--aoi-clip-mode",
        choices=["coastal_land", "none"],
        default="coastal_land",
        help="AOI geometry clip mode. 'coastal_land' removes sea by clipping bbox to country coastal land geometry",
    )
    parser.add_argument(
        "--aoi-country-iso3",
        default="ESP",
        help="ISO-3 country code used when --aoi-clip-mode coastal_land (for example ESP for Spain). Ignored when --aoi-clip-mode is none.",
    )
    parser.add_argument("--export", action="store_true", help="Export composite and derived layers to configured destination")
    parser.add_argument(
        "--export-destination",
        choices=["drive", "gcs"],
        default="gcs",
        help="Export destination backend",
    )
    parser.add_argument(
        "--export-targets",
        nargs="+",
        default=None,
        metavar="TARGET",
        help=(
            "Optional list of outputs to export. Supported aliases: "
            "s2|s2_composite, ndvi, ndbi, ndwi, lst|lst_c, "
            "dist|dist_coast|distance_to_coast, "
            "stack|feature_stack|satellite_stack|satellite_features, heat_risk. "
            "You can pass space-separated or comma-separated values."
        ),
    )
    parser.add_argument(
        "--download-drive",
        action="store_true",
        help="Wait for export tasks and download exported files from Google Drive into data/00_inbox/<run_id>",
    )
    parser.add_argument(
        "--download-gcs",
        action="store_true",
        help="Wait for export tasks and download exported files from Google Cloud Storage into data/00_inbox/<run_id>",
    )
    parser.add_argument(
        "--drive-folder",
        default=DEFAULT_DRIVE_FOLDER,
        help="Google Drive folder that receives EE exports",
    )
    parser.add_argument(
        "--gcs-bucket",
        default=None,
        help="Google Cloud Storage bucket that receives EE exports when --export-destination gcs",
    )
    parser.add_argument(
        "--gcs-prefix",
        default=DEFAULT_GCS_PREFIX,
        help="Object prefix inside the GCS bucket for EE exports",
    )
    parser.add_argument(
        "--task-poll-seconds",
        type=int,
        default=30,
        help="Polling interval in seconds while waiting for Earth Engine export tasks",
    )
    parser.add_argument(
        "--task-timeout-minutes",
        type=int,
        default=180,
        help="Maximum time to wait for Earth Engine export tasks before aborting",
    )
    parser.add_argument(
        "--drive-file-poll-seconds",
        type=int,
        default=15,
        help="Polling interval in seconds while waiting for exported files to appear in Drive",
    )
    parser.add_argument(
        "--drive-file-timeout-minutes",
        type=int,
        default=20,
        help="Maximum time to wait for each export prefix to appear in Drive",
    )
    parser.add_argument(
        "--gcs-file-poll-seconds",
        type=int,
        default=15,
        help="Polling interval in seconds while waiting for exported objects to appear in GCS",
    )
    parser.add_argument(
        "--gcs-file-timeout-minutes",
        type=int,
        default=20,
        help="Maximum time to wait for each export prefix to appear in GCS",
    )
    return parser.parse_args()


# Receives: Function inputs declared in the signature for _flatten_export_targets.
# Produces: Return value and side effects defined by _flatten_export_targets.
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


# Receives: Function inputs declared in the signature for resolve_export_targets.
# Produces: Return value and side effects defined by resolve_export_targets.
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


# Receives: Directory for logs and the run ID used to name the log file.
# Produces: Tuple with log file path and configured logger writing to file/stdout.
def configure_logging(log_dir: Path, run_id: str) -> tuple[Path, logging.Logger]:
    # Write a timestamped run log locally so each execution is auditable.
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

    return log_path, logger


# Receives: Function inputs declared in the signature for validate_runtime_args.
# Produces: Return value and side effects defined by validate_runtime_args.
def validate_runtime_args(args: argparse.Namespace) -> None:
    # Enforce CLI-level constraints before any external side effects occur.
    if args.composite_method == "percentile" and not (0 <= args.seasonal_percentile <= 100):
        raise ValueError("--seasonal-percentile must be between 0 and 100.")
    if args.aoi_clip_mode == "coastal_land" and len(args.aoi_country_iso3.strip()) != 3:
        raise ValueError("--aoi-country-iso3 must be a 3-letter ISO code (for example ESP).")
    if args.lst_min_c >= args.lst_max_c:
        raise ValueError("--lst-min-c must be lower than --lst-max-c.")
    if not (0 <= args.heat_risk_low_percentile < args.heat_risk_high_percentile <= 100):
        raise ValueError("Heat-risk percentiles must satisfy 0 <= low < high <= 100.")

    if not args.ee_project_id:
        raise ValueError("Missing Earth Engine project ID. Set EE_PROJECT_ID in .env or pass --ee-project-id.")
    if args.download_drive and not args.export:
        raise ValueError("--download-drive requires --export so the run has known export targets.")
    if args.download_gcs and not args.export:
        raise ValueError("--download-gcs requires --export so the run has known export targets.")
    if args.download_drive and args.export_destination != "drive":
        raise ValueError("--download-drive requires --export-destination drive.")
    if args.download_gcs and args.export_destination != "gcs":
        raise ValueError("--download-gcs requires --export-destination gcs.")
    if args.export and args.export_destination == "gcs" and not args.gcs_bucket:
        raise ValueError("--gcs-bucket is required when --export-destination gcs.")


# Receives: Function inputs declared in the signature for build_initial_run_manifest.
# Produces: Return value and side effects defined by build_initial_run_manifest.
def build_initial_run_manifest(
    args: argparse.Namespace,
    config: WorkflowConfig,
    run_id: str,
    log_path: Path,
    data_paths: Dict[str, Path],
    export_targets: List[str],
) -> dict:
    # Prepare stable run metadata so downstream outputs are fully traceable.
    return {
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
        "aoi_clip_mode": args.aoi_clip_mode,
        "aoi_country_iso3": args.aoi_country_iso3.upper(),
        "export": args.export,
        "export_destination": args.export_destination if args.export else None,
        "export_targets": export_targets if args.export else [],
        "download_drive": args.download_drive,
        "download_gcs": args.download_gcs,
        "drive_folder": args.drive_folder if (args.export and args.export_destination == "drive") else None,
        "gcs_bucket": args.gcs_bucket if (args.export and args.export_destination == "gcs") else None,
        "gcs_prefix": args.gcs_prefix if (args.export and args.export_destination == "gcs") else None,
        "log_path": str(log_path),
        "inbox_run_dir": str((data_paths["inbox_root"] / run_id).resolve()) if (args.download_drive or args.download_gcs) else None,
    }


# Receives: Function inputs declared in the signature for log_run_configuration.
# Produces: Return value and side effects defined by log_run_configuration.
def log_run_configuration(
    args: argparse.Namespace,
    config: WorkflowConfig,
    log_path: Path,
    export_targets: List[str],
    logger: logging.Logger,
) -> None:
    # Emit a compact run summary before expensive Earth Engine operations.
    print_step("Task 1/9 - Run Configuration", logger)
    logger.info("Date range: %s -> %s", args.start_date, args.end_date)
    logger.info("Composite method: %s | Percentile: %s", args.composite_method, args.seasonal_percentile)
    logger.info("LST bounds (C): [%s, %s] | Target scale (m): %s", args.lst_min_c, args.lst_max_c, args.target_scale)
    logger.info(
        "Heat-risk percentiles: [%s, %s]",
        args.heat_risk_low_percentile,
        args.heat_risk_high_percentile,
    )
    logger.info("AOI bbox: %s", list(config.bbox))
    logger.info("AOI clip mode: %s | country iso3: %s", args.aoi_clip_mode, args.aoi_country_iso3.upper())
    logger.info("Local log file: %s", log_path)
    if args.export:
        logger.info("Export targets: %s", ", ".join(export_targets))
        logger.info("Export destination: %s", args.export_destination)


# Receives: Runtime arguments, workflow config, and configured workflow logger.
# Produces: AOI geometry (optionally coastal-land clipped) and logs the step banner.
def build_analysis_aoi(args: argparse.Namespace, config: WorkflowConfig, logger: logging.Logger) -> object:
    # Build base AOI and optionally clip coastal sea while preserving inland waters.
    print_step("Task 2/9 - Initialize Earth Engine and AOI", logger)
    init_ee(args.ee_project_id)
    base_aoi = build_aoi(config)
    if args.aoi_clip_mode == "coastal_land":
        return build_coastal_land_aoi(base_aoi, country_iso3=args.aoi_country_iso3)
    return base_aoi


# Receives: Function inputs declared in the signature for compute_workflow_products.
# Produces: Return value and side effects defined by compute_workflow_products.
def compute_workflow_products(
    args: argparse.Namespace,
    config: WorkflowConfig,
    analysis_aoi: object,
    logger: logging.Logger,
) -> Dict[str, object]:
    # Execute the full scientific pipeline from collections to heat-risk outputs.
    print_step("Task 3/9 - Retrieve Collections", logger)
    s2 = get_sentinel_collection(analysis_aoi, config)
    lx = get_landsat_collection(analysis_aoi, config)
    print_collection_summary("Sentinel-2", s2)
    print_collection_summary("Landsat 8/9 L2", lx)

    print_step("Task 4/9 - Build Seasonal Composites", logger)
    s2_composite = build_seasonal_composite(s2, analysis_aoi, args.composite_method, args.seasonal_percentile)
    lx_composite = build_seasonal_composite(lx, analysis_aoi, args.composite_method, args.seasonal_percentile)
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

    print_step("Task 5/9 - Derive Indices and LST", logger)
    indices = compute_indices(s2_composite)
    lst_raw_c = compute_lst_celsius(lx_composite)
    print_lst_outlier_fraction(lst_raw_c, analysis_aoi, scale=args.target_scale, min_c=args.lst_min_c, max_c=args.lst_max_c)
    lst_c = screen_lst_outliers(lst_raw_c, min_c=args.lst_min_c, max_c=args.lst_max_c)
    lst_target_proj = lst_c.projection().atScale(args.target_scale)
    lst_c = lst_c.reproject(lst_target_proj).toFloat()

    print_step("Task 6/9 - Harmonize and Build Feature Stack", logger)
    
    # Compute distance to coast from the full bbox so all-land pixels get a valid distance.
    # Using the raw bbox (not the coastal-land clip) ensures the sea region is always present
    # inside the bbox, which is required for the distance kernel to produce non-null values.
    bbox_aoi = build_aoi(config)
    dist_coast = compute_distance_to_coast(
        bbox_aoi,
        target_scale=args.target_scale,
        output_projection=lst_target_proj,
    )
    # Enforce the same explicit AOI crop used by categorical outputs before export.
    feature_stack = build_feature_stack(
        s2_composite, indices, lst_c, target_scale=args.target_scale, aoi=analysis_aoi
    )
    lst_proj = lst_c.projection()
    lst_proj_info = lst_proj.getInfo() or {}
    logger.info(
        "LST_C harmonized projection: crs=%s | nominal_scale_m=%s | transform=%s",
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

    print_step("Task 7/9 - Define Heat-Risk Classes", logger)
    heat_risk, heat_risk_thresholds = build_heat_risk_classes(
        lst_c,
        analysis_aoi,
        target_scale=args.target_scale,
        low_percentile=args.heat_risk_low_percentile,
        high_percentile=args.heat_risk_high_percentile,
    )
    logger.info("Heat-risk thresholds: %s", heat_risk_thresholds)
    logger.info(
        "Heat-risk thresholds (C): low_p%s=%s | high_p%s=%s",
        args.heat_risk_low_percentile,
        heat_risk_thresholds["low_threshold_c"],
        args.heat_risk_high_percentile,
        heat_risk_thresholds["high_threshold_c"],
    )
    print_class_distribution(heat_risk, analysis_aoi, scale=args.target_scale, label="HEAT_RISK")

    return {
        "analysis_aoi": analysis_aoi,
        "indices": indices,
        "lst_c": lst_c,
        "dist_coast": dist_coast,
        "feature_stack": feature_stack,
        "heat_risk": heat_risk,
        "heat_risk_thresholds": heat_risk_thresholds,
        "s2_composite": s2_composite,
    }


# Receives: Runtime args, products, AOI, and logger used for run progress banners.
# Produces: Validation stats logs/prints when enabled; otherwise emits skipped message.
def run_validation_statistics(
    args: argparse.Namespace,
    analysis_aoi: object,
    indices: Dict[str, object],
    lst_c: object,
    feature_stack: object,
    logger: logging.Logger,
) -> None:
    # Emit summary quality checks for indices, temperature, and valid-data support.
    print_step("Task 8/9 - Validation Statistics", logger)
    if args.validate_statistics:
        print_band_stats(indices["NDVI"], analysis_aoi, scale=10, label="NDVI")
        print_band_stats(indices["NDBI"], analysis_aoi, scale=20, label="NDBI")
        print_band_stats(indices["NDWI"], analysis_aoi, scale=10, label="NDWI")
        print_band_stats(lst_c, analysis_aoi, scale=args.target_scale, label="LST_C")
        print_valid_pixel_fraction(indices["NDVI"], analysis_aoi, scale=10, label="NDVI")
        print_valid_pixel_fraction(indices["NDBI"], analysis_aoi, scale=20, label="NDBI")
        print_valid_pixel_fraction(indices["NDWI"], analysis_aoi, scale=10, label="NDWI")
        print_valid_pixel_fraction(lst_c, analysis_aoi, scale=args.target_scale, label="LST_C")
        print_valid_pixel_fraction(feature_stack.select("NDVI"), analysis_aoi, scale=args.target_scale, label="FEATURE_STACK")
    else:
        print("Validation statistics skipped (use --validate-statistics to enable).")


# Receives: Function inputs declared in the signature for main.
# Produces: Return value and side effects defined by main.
def main() -> None:
    # Load default EE project ID from local environment.
    env_project_id = load_default_project_id()
    args = parse_args(env_project_id)

    export_targets = resolve_export_targets(args.export_targets)
    if args.export_targets and not args.export:
        # If specific targets are requested, export mode is implied.
        args.export = True
    validate_runtime_args(args)

    repo_root = Path(__file__).resolve().parents[1]
    data_paths = ensure_data_structure(repo_root)
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    log_path, logger = configure_logging(repo_root / "logs", run_id)

    config = WorkflowConfig(
        start_date=args.start_date,
        end_date=args.end_date,
        sentinel_cloud_max=args.sentinel_cloud_max,
        landsat_cloud_max=args.landsat_cloud_max,
        bbox=tuple(args.bbox),
    )

    run_manifest = build_initial_run_manifest(
        args=args,
        config=config,
        run_id=run_id,
        log_path=log_path,
        data_paths=data_paths,
        export_targets=export_targets,
    )
    manifest_path = log_path.with_suffix(".json")
    save_manifest(manifest_path, run_manifest)

    logger.info("Run manifest saved to %s", manifest_path)
    logger.info("Run configuration: %s", run_manifest)
    log_run_configuration(args=args, config=config, log_path=log_path, export_targets=export_targets, logger=logger)

    analysis_aoi = build_analysis_aoi(args=args, config=config, logger=logger)
    products = compute_workflow_products(args=args, config=config, analysis_aoi=analysis_aoi, logger=logger)

    run_manifest["heat_risk_thresholds"] = products["heat_risk_thresholds"]
    save_manifest(manifest_path, run_manifest)

    run_validation_statistics(
        args=args,
        analysis_aoi=analysis_aoi,
        indices=products["indices"],
        lst_c=products["lst_c"],
        feature_stack=products["feature_stack"],
        logger=logger,
    )

    print_step("Task 8/9 - End data preparation process or export data", logger)
    # Use optional argument --export to control whether to start export tasks, and --export-targets to specify which outputs to export.
    if args.export:
        # Include date range in task names for traceability across runs.
        print_step("Export - Start Earth Engine Tasks", logger)
        date_tag = f"{args.start_date}_to_{args.end_date}".replace("-", "")
        repo_tag = Path(__file__).resolve().parents[1].name
        export_payload: Dict[str, Tuple[object, int, str]] = {
            "s2_composite": (products["s2_composite"], 10, "s2_composite"),
            "ndvi": (products["indices"]["NDVI"], 10, "ndvi"),
            "ndbi": (products["indices"]["NDBI"], 20, "ndbi"),
            "ndwi": (products["indices"]["NDWI"], 10, "ndwi"),
            "lst_c": (products["lst_c"], args.target_scale, "lst_c"),
            "dist_coast": (products["dist_coast"], args.target_scale, "dist_coast"),
            "heat_risk": (products["heat_risk"], args.target_scale, "heat_risk"),
            "feature_stack": (products["feature_stack"], args.target_scale, "feature_stack"),
        }
        run_exports(
            args=args,
            aoi=analysis_aoi,
            export_targets=export_targets,
            export_payload=export_payload,
            data_paths=data_paths,
            run_id=run_id,
            run_manifest=run_manifest,
            manifest_path=manifest_path,
            logger=logger,
            repo_tag=repo_tag,
            date_tag=date_tag,
        )


if __name__ == "__main__":
    main()
