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
import io
import json
import logging
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Tuple

import google.auth
from google.cloud import storage
from google.auth.exceptions import DefaultCredentialsError
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload
from workflow_core import (
    WorkflowConfig,
    build_aoi,
    build_coastal_land_aoi,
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
    "feature_stack": "feature_stack",
    "stack": "feature_stack",
}

DEFAULT_EXPORT_ORDER = ["s2_composite", "ndvi", "ndbi", "ndwi", "lst_c", "heat_risk", "feature_stack"]

LOGGER_NAME = "heat_analysis"
DEFAULT_DRIVE_FOLDER = "gee_exports"
DEFAULT_GCS_PREFIX = "gee_exports"
TERMINAL_TASK_STATES = {"COMPLETED", "FAILED", "CANCELLED"}


# Receives: Function inputs declared in the signature for save_manifest.
# Produces: Return value and side effects defined by save_manifest.
def save_manifest(manifest_path: Path, run_manifest: dict) -> None:
    # Keep manifest writes centralized to avoid divergence during long runs.
    manifest_path.write_text(json.dumps(run_manifest, indent=2), encoding="utf-8")


# Receives: Function inputs declared in the signature for ensure_data_structure.
# Produces: Return value and side effects defined by ensure_data_structure.
def ensure_data_structure(repo_root: Path) -> Dict[str, Path]:
    # Create a consistent local data layout for inspection and downstream ML.
    data_root = repo_root / "data"
    structure = {
        "data_root": data_root,
        "inbox_root": data_root / "00_inbox",
        "preprocessed_root": data_root / "01_preprocessed_gee",
        "ml_ready_root": data_root / "02_ml_ready",
        "qc_root": data_root / "qc",
    }
    for path in structure.values():
        path.mkdir(parents=True, exist_ok=True)
    return structure


# Receives: Function inputs declared in the signature for wait_for_export_tasks.
# Produces: Return value and side effects defined by wait_for_export_tasks.
def wait_for_export_tasks(tasks: List[object], poll_seconds: int, timeout_minutes: int, logger: logging.Logger) -> List[dict]:
    # Poll Earth Engine export tasks until all finish or timeout is reached.
    start = time.monotonic()
    timeout_seconds = timeout_minutes * 60

    while True:
        statuses: List[dict] = []
        state_counts: Dict[str, int] = {}
        for task in tasks:
            status = task.status() or {}
            statuses.append(status)
            state = str(status.get("state", "UNKNOWN"))
            state_counts[state] = state_counts.get(state, 0) + 1

        logger.info("Export task states: %s", state_counts)
        if all(str(status.get("state", "UNKNOWN")) in TERMINAL_TASK_STATES for status in statuses):
            return statuses

        elapsed = time.monotonic() - start
        if elapsed > timeout_seconds:
            raise TimeoutError(
                f"Timed out after {timeout_minutes} minutes while waiting for Earth Engine export tasks."
            )

        time.sleep(max(5, poll_seconds))


# Receives: Function inputs declared in the signature for build_drive_service.
# Produces: Return value and side effects defined by build_drive_service.
def build_drive_service() -> object:
    # Use ADC so the script can access Drive without embedding secrets in the repo.
    try:
        credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/drive.readonly"])
    except DefaultCredentialsError as exc:
        raise RuntimeError(
            "Google Drive credentials not found. Run 'gcloud auth application-default login' "
            "or configure GOOGLE_APPLICATION_CREDENTIALS for a service account with Drive read access."
        ) from exc
    return build("drive", "v3", credentials=credentials, cache_discovery=False)


# Receives: Function inputs declared in the signature for build_storage_client.
# Produces: Return value and side effects defined by build_storage_client.
def build_storage_client(project_id: str | None) -> object:
    # Use ADC so the script can access GCS without embedding secrets in the repo.
    try:
        credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/devstorage.read_only"])
    except DefaultCredentialsError as exc:
        raise RuntimeError(
            "Google Cloud Storage credentials not found. Run 'gcloud auth application-default login' "
            "or configure GOOGLE_APPLICATION_CREDENTIALS for a service account with Storage read access."
        ) from exc
    return storage.Client(project=project_id, credentials=credentials)


# Receives: Function inputs declared in the signature for resolve_drive_folder_id.
# Produces: Return value and side effects defined by resolve_drive_folder_id.
def resolve_drive_folder_id(drive_service: object, folder_name: str) -> str:
    # Pick the most recently modified folder with the configured name.
    response = drive_service.files().list(
        q=(
            "mimeType='application/vnd.google-apps.folder' "
            f"and trashed=false and name='{folder_name}'"
        ),
        fields="files(id,name,modifiedTime)",
        orderBy="modifiedTime desc",
        pageSize=20,
    ).execute()
    folders = response.get("files", [])
    if not folders:
        raise RuntimeError(f"Drive folder '{folder_name}' was not found.")
    return str(folders[0]["id"])


# Receives: Function inputs declared in the signature for list_drive_files_for_prefix.
# Produces: Return value and side effects defined by list_drive_files_for_prefix.
def list_drive_files_for_prefix(drive_service: object, folder_id: str, file_prefix: str) -> List[dict]:
    # Collect all tiles/files emitted for one export prefix.
    query = f"'{folder_id}' in parents and trashed=false and name contains '{file_prefix}'"
    page_token = None
    files: List[dict] = []
    while True:
        response = drive_service.files().list(
            q=query,
            fields="nextPageToken,files(id,name,size,md5Checksum,modifiedTime,mimeType)",
            pageSize=1000,
            orderBy="name asc",
            pageToken=page_token,
        ).execute()
        files.extend(response.get("files", []))
        page_token = response.get("nextPageToken")
        if not page_token:
            break
    return [item for item in files if item.get("mimeType") != "application/vnd.google-apps.folder"]


# Receives: Function inputs declared in the signature for download_drive_file.
# Produces: Return value and side effects defined by download_drive_file.
def download_drive_file(drive_service: object, file_id: str, destination: Path) -> None:
    # Stream file bytes to disk to support large GeoTIFF exports.
    request = drive_service.files().get_media(fileId=file_id)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("wb") as handle:
        downloader = MediaIoBaseDownload(handle, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()


# Receives: Function inputs declared in the signature for download_exported_files_from_drive.
# Produces: Return value and side effects defined by download_exported_files_from_drive.
def download_exported_files_from_drive(
    drive_folder_name: str,
    export_descriptions: List[str],
    destination_dir: Path,
    poll_seconds: int,
    timeout_minutes: int,
    logger: logging.Logger,
) -> List[dict]:
    # Download only files associated with the specific export prefixes from this run.
    drive_service = build_drive_service()
    folder_id = resolve_drive_folder_id(drive_service, drive_folder_name)
    logger.info("Resolved Drive folder '%s' to id %s", drive_folder_name, folder_id)

    downloaded: List[dict] = []
    for description in export_descriptions:
        # EE task completion can precede Drive file visibility by a short delay.
        start = time.monotonic()
        timeout_seconds = timeout_minutes * 60
        matched_files: List[dict] = []
        while True:
            matched_files = list_drive_files_for_prefix(drive_service, folder_id, description)
            if matched_files:
                break
            elapsed = time.monotonic() - start
            if elapsed > timeout_seconds:
                raise TimeoutError(
                    f"Drive files for export prefix '{description}' did not appear within {timeout_minutes} minutes."
                )
            logger.info(
                "Waiting for Drive files for prefix '%s' (elapsed %.0fs)",
                description,
                elapsed,
            )
            time.sleep(max(5, poll_seconds))

        for item in matched_files:
            filename = str(item.get("name", "unnamed_file"))
            destination = destination_dir / filename
            download_drive_file(drive_service, str(item["id"]), destination)
            downloaded.append(
                {
                    "export_prefix": description,
                    "file_id": item.get("id"),
                    "name": filename,
                    "size": item.get("size"),
                    "md5": item.get("md5Checksum"),
                    "modified_time": item.get("modifiedTime"),
                    "local_path": str(destination),
                }
            )
            logger.info("Downloaded Drive file: %s", destination)

    return downloaded


# Receives: Function inputs declared in the signature for build_gcs_object_prefix.
# Produces: Return value and side effects defined by build_gcs_object_prefix.
def build_gcs_object_prefix(base_prefix: str, description: str) -> str:
    # Keep object prefixes normalized to avoid accidental double-slashes.
    normalized = base_prefix.strip("/")
    if not normalized:
        return description
    return f"{normalized}/{description}"


# Receives: Function inputs declared in the signature for list_gcs_blobs_for_prefix.
# Produces: Return value and side effects defined by list_gcs_blobs_for_prefix.
def list_gcs_blobs_for_prefix(storage_client: object, bucket_name: str, object_prefix: str) -> List[object]:
    # Collect all files emitted for one export object prefix.
    blobs = storage_client.list_blobs(bucket_name, prefix=object_prefix)
    return [blob for blob in blobs if not str(blob.name).endswith("/")]


# Receives: Function inputs declared in the signature for download_exported_files_from_gcs.
# Produces: Return value and side effects defined by download_exported_files_from_gcs.
def download_exported_files_from_gcs(
    bucket_name: str,
    project_id: str | None,
    export_object_prefixes: List[str],
    destination_dir: Path,
    poll_seconds: int,
    timeout_minutes: int,
    logger: logging.Logger,
) -> List[dict]:
    # Download only files associated with the specific export prefixes from this run.
    storage_client = build_storage_client(project_id)
    downloaded: List[dict] = []

    for object_prefix in export_object_prefixes:
        # EE task completion can precede object listing visibility by a short delay.
        start = time.monotonic()
        timeout_seconds = timeout_minutes * 60
        matched_blobs: List[object] = []
        while True:
            matched_blobs = list_gcs_blobs_for_prefix(storage_client, bucket_name, object_prefix)
            if matched_blobs:
                break
            elapsed = time.monotonic() - start
            if elapsed > timeout_seconds:
                raise TimeoutError(
                    f"GCS objects for export prefix '{object_prefix}' did not appear within {timeout_minutes} minutes."
                )
            logger.info(
                "Waiting for GCS objects for prefix '%s' (elapsed %.0fs)",
                object_prefix,
                elapsed,
            )
            time.sleep(max(5, poll_seconds))

        for blob in matched_blobs:
            filename = Path(str(blob.name)).name
            destination = destination_dir / filename
            destination.parent.mkdir(parents=True, exist_ok=True)
            blob.download_to_filename(str(destination))
            downloaded.append(
                {
                    "export_prefix": object_prefix,
                    "bucket": bucket_name,
                    "object_name": blob.name,
                    "name": filename,
                    "size": blob.size,
                    "md5": blob.md5_hash,
                    "updated": blob.updated.isoformat() if blob.updated else None,
                    "local_path": str(destination),
                }
            )
            logger.info("Downloaded GCS object: gs://%s/%s -> %s", bucket_name, blob.name, destination)

    return downloaded


# Receives: Function inputs declared in the signature for start_export_tasks.
# Produces: Return value and side effects defined by start_export_tasks.
def start_export_tasks(
    args: argparse.Namespace,
    aoi: object,
    export_targets: List[str],
    export_payload: Dict[str, Tuple[object, int, str]],
    repo_tag: str,
    date_tag: str,
) -> Tuple[List[object], List[str], List[str]]:
    # Build and start EE export tasks for the selected destination backend.
    tasks: List[object] = []
    export_descriptions: List[str] = []
    export_object_prefixes: List[str] = []

    for target in export_targets:
        image, scale, suffix = export_payload[target]
        description = f"{repo_tag}_{suffix}_{date_tag}"
        export_descriptions.append(description)

        if args.export_destination == "gcs":
            object_prefix = build_gcs_object_prefix(args.gcs_prefix, description)
            export_object_prefixes.append(object_prefix)
            task = export_image_to_cloud_storage(
                image,
                aoi,
                description,
                scale=scale,
                bucket=args.gcs_bucket,
                file_name_prefix=object_prefix,
            )
        else:
            task = export_image_to_drive(
                image=image,
                aoi=aoi,
                description=description,
                scale=scale,
                drive_folder=args.drive_folder,
            )

        tasks.append(task)

    return tasks, export_descriptions, export_object_prefixes


# Receives: Function inputs declared in the signature for download_exports_by_destination.
# Produces: Return value and side effects defined by download_exports_by_destination.
def download_exports_by_destination(
    args: argparse.Namespace,
    export_descriptions: List[str],
    export_object_prefixes: List[str],
    destination_dir: Path,
    logger: logging.Logger,
) -> List[dict]:
    # Route post-export download through the destination-specific implementation.
    if args.download_gcs:
        print_step("Export - Download from Google Cloud Storage")
        return download_exported_files_from_gcs(
            bucket_name=args.gcs_bucket,
            project_id=args.ee_project_id,
            export_object_prefixes=export_object_prefixes,
            destination_dir=destination_dir,
            poll_seconds=args.gcs_file_poll_seconds,
            timeout_minutes=args.gcs_file_timeout_minutes,
            logger=logger,
        )
    else:
        print_step("Export - Download from Google Drive")
        return download_exported_files_from_drive(
            drive_folder_name=args.drive_folder,
            export_descriptions=export_descriptions,
            destination_dir=destination_dir,
            poll_seconds=args.drive_file_poll_seconds,
            timeout_minutes=args.drive_file_timeout_minutes,
            logger=logger,
        )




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

    print_step("Export - Wait for task completion")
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
        help="ISO-3 country code used when --aoi-clip-mode coastal_land (for example ESP)",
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
            "s2|s2_composite, ndvi, ndbi, ndwi, lst|lst_c, stack|feature_stack. "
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


# Receives: Function inputs declared in the signature for configure_logging.
# Produces: Return value and side effects defined by configure_logging.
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


# Receives: Function inputs declared in the signature for main.
# Produces: Return value and side effects defined by main.
def main() -> None:
    # Load default EE project ID from local environment.
    env_project_id = load_default_project_id()
    args = parse_args(env_project_id)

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

    repo_root = Path(__file__).resolve().parents[1]
    data_paths = ensure_data_structure(repo_root)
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
    manifest_path = log_path.with_suffix(".json")
    save_manifest(manifest_path, run_manifest)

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
    logger.info("AOI clip mode: %s | country iso3: %s", args.aoi_clip_mode, args.aoi_country_iso3.upper())
    logger.info("Local log file: %s", log_path)
    if args.export:
        logger.info("Export targets: %s", ", ".join(export_targets))
        logger.info("Export destination: %s", args.export_destination)

    # Initialize EE session and build AOI geometry.
    print_step("Task 2/8 - Initialize Earth Engine and AOI")
    init_ee(args.ee_project_id)
    aoi = build_aoi(config)
    analysis_aoi = aoi
    if args.aoi_clip_mode == "coastal_land":
        analysis_aoi = build_coastal_land_aoi(aoi, country_iso3=args.aoi_country_iso3)

    # Retrieve imagery collections for optical and thermal streams.
    print_step("Task 3/8 - Retrieve Collections")
    s2 = get_sentinel_collection(analysis_aoi, config)
    lx = get_landsat_collection(analysis_aoi, config)
    print_collection_summary("Sentinel-2", s2)
    print_collection_summary("Landsat 8/9 L2", lx)

    # Build seasonal composites and derive explanatory layers.
    print_step("Task 4/8 - Build Seasonal Composites")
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

    print_step("Task 5/8 - Derive Indices and LST")
    indices = compute_indices(s2_composite)
    lst_raw_c = compute_lst_celsius(lx_composite)
    print_lst_outlier_fraction(lst_raw_c, analysis_aoi, scale=30, min_c=args.lst_min_c, max_c=args.lst_max_c)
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
        analysis_aoi,
        target_scale=args.target_scale,
        low_percentile=args.heat_risk_low_percentile,
        high_percentile=args.heat_risk_high_percentile,
    )
    run_manifest["heat_risk_thresholds"] = heat_risk_thresholds
    save_manifest(manifest_path, run_manifest)
    logger.info("Heat-risk thresholds: %s", heat_risk_thresholds)
    logger.info(
        "Heat-risk thresholds (C): low_p%s=%s | high_p%s=%s",
        args.heat_risk_low_percentile,
        heat_risk_thresholds["low_threshold_c"],
        args.heat_risk_high_percentile,
        heat_risk_thresholds["high_threshold_c"],
    )
    print_class_distribution(heat_risk, analysis_aoi, scale=args.target_scale, label="HEAT_RISK")

    # Print key summary stats for validation before deeper analysis.
    print_step("Task 8/8 - Validation Statistics")
    print_band_stats(indices["NDVI"], analysis_aoi, scale=10, label="NDVI")
    print_band_stats(indices["NDBI"], analysis_aoi, scale=20, label="NDBI")
    print_band_stats(indices["NDWI"], analysis_aoi, scale=10, label="NDWI")
    print_band_stats(lst_c, analysis_aoi, scale=30, label="LST_C")
    print_valid_pixel_fraction(indices["NDVI"], analysis_aoi, scale=10, label="NDVI")
    print_valid_pixel_fraction(indices["NDBI"], analysis_aoi, scale=20, label="NDBI")
    print_valid_pixel_fraction(indices["NDWI"], analysis_aoi, scale=10, label="NDWI")
    print_valid_pixel_fraction(lst_c, analysis_aoi, scale=30, label="LST_C")
    print_valid_pixel_fraction(feature_stack.select("NDVI"), analysis_aoi, scale=args.target_scale, label="FEATURE_STACK")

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
