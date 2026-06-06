#!/usr/bin/env python3
"""Shared Earth Engine helpers for CastellÃ³ heat workflows."""

from __future__ import annotations

import argparse
import io
import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Tuple

import ee
import google.auth
from google.auth.exceptions import DefaultCredentialsError
from google.cloud import storage
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload
from dotenv import load_dotenv

# Set LOGGER to module-level logger so it can be used in all functions without passing as an argument.
LOGGER = logging.getLogger("data_preparation")




@dataclass(frozen=True)
class WorkflowConfig:
    # Date range used for one execution run.
    start_date: str
    end_date: str
    # Cloud thresholds used in collection filtering.
    sentinel_cloud_max: int
    landsat_cloud_max: int
    # AOI bounding box as [min_lon, min_lat, max_lon, max_lat].
    bbox: tuple[float, float, float, float]


# Receives: Function inputs declared in the signature for load_default_project_id.
# Produces: Return value and side effects defined by load_default_project_id.
def load_default_project_id() -> str:
    # Load local environment variables and normalize project ID value.
    load_dotenv()
    return os.getenv("EE_PROJECT_ID", "").strip().strip('"').strip("'")


# Receives: Function inputs declared in the signature for init_ee.
# Produces: Return value and side effects defined by init_ee.
def init_ee(project_id: str) -> None:
    """Initialize Earth Engine for the provided Cloud project."""
    try:
        ee.Initialize(project=project_id)
    except Exception:
        ee.Authenticate()
        ee.Initialize(project=project_id)


# Receives: Function inputs declared in the signature for build_aoi.
# Produces: Return value and side effects defined by build_aoi.
def build_aoi(config: WorkflowConfig) -> ee.Geometry:
    # Build AOI geometry from configured bbox.
    return ee.Geometry.Rectangle(list(config.bbox))


# Receives: Function inputs declared in the signature for build_coastal_land_aoi.
# Produces: Return value and side effects defined by build_coastal_land_aoi.
def build_coastal_land_aoi(aoi: ee.Geometry, country_iso3: str = "ESP") -> ee.Geometry:
    # Clip AOI to coastal land geometry so sea is excluded while inland waters remain.
    # Prefer ISO lookup when possible, but safely fall back to countries that intersect AOI.
    source = ee.FeatureCollection("USDOS/LSIB_SIMPLE/2017")
    by_iso = source.filter(ee.Filter.eq("iso_alpha3", country_iso3.upper()))
    by_bounds = source.filterBounds(aoi)

    by_iso_count = int(by_iso.size().getInfo() or 0)
    by_bounds_count = int(by_bounds.size().getInfo() or 0)

    if by_iso_count > 0:
        land_geometry = by_iso.geometry()
    elif by_bounds_count > 0:
        land_geometry = by_bounds.geometry()
    else:
        # Last-resort fallback keeps workflow running if source lookup fails.
        return aoi

    return aoi.intersection(land_geometry, ee.ErrorMargin(1))


# Receives: Function inputs declared in the signature for get_sentinel_collection.
# Produces: Return value and side effects defined by get_sentinel_collection.
def get_sentinel_collection(aoi: ee.Geometry, config: WorkflowConfig) -> ee.ImageCollection:
    # Retrieve Sentinel-2 SR scenes constrained by AOI, dates, and cloudiness.
    # Apply per-pixel masking to reduce cloud/shadow contamination before compositing.
    return (
        ee.ImageCollection("COPERNICUS/S2_SR_HARMONIZED")
        .filterBounds(aoi)
        .filterDate(config.start_date, config.end_date)
        .filter(ee.Filter.lt("CLOUDY_PIXEL_PERCENTAGE", config.sentinel_cloud_max))
        .map(mask_sentinel2_sr)
    )


# Receives: Function inputs declared in the signature for get_landsat_collection.
# Produces: Return value and side effects defined by get_landsat_collection.
def get_landsat_collection(aoi: ee.Geometry, config: WorkflowConfig) -> ee.ImageCollection:
    # Merge Landsat 8 and 9 L2 collections for broader thermal coverage.
    l8 = (
        ee.ImageCollection("LANDSAT/LC08/C02/T1_L2")
        .filterBounds(aoi)
        .filterDate(config.start_date, config.end_date)
        .filter(ee.Filter.lt("CLOUD_COVER", config.landsat_cloud_max))
        .map(mask_landsat_l2)
    )
    l9 = (
        ee.ImageCollection("LANDSAT/LC09/C02/T1_L2")
        .filterBounds(aoi)
        .filterDate(config.start_date, config.end_date)
        .filter(ee.Filter.lt("CLOUD_COVER", config.landsat_cloud_max))
        .map(mask_landsat_l2)
    )
    return l8.merge(l9).sort("system:time_start")


# Receives: Function inputs declared in the signature for mask_sentinel2_sr.
# Produces: Return value and side effects defined by mask_sentinel2_sr.
def mask_sentinel2_sr(image: ee.Image) -> ee.Image:
    # Mask cloud/shadow/cirrus/snow using Scene Classification Layer (SCL).
    # Full class references: SCIENTIFIC_WORKFLOW.md
    scl = image.select("SCL")
    valid = (
        scl.neq(0)  # no data
        .And(scl.neq(1))  # saturated/defective
        .And(scl.neq(3))  # cloud shadow
        .And(scl.neq(8))  # cloud medium probability
        .And(scl.neq(9))  # cloud high probability
        .And(scl.neq(10))  # thin cirrus
        .And(scl.neq(11))  # snow/ice
    )
    return image.updateMask(valid)


# Receives: Function inputs declared in the signature for mask_landsat_l2.
# Produces: Return value and side effects defined by mask_landsat_l2.
def mask_landsat_l2(image: ee.Image) -> ee.Image:
    # Mask fill, cloud, cloud shadow, cirrus, snow, and radiometric saturation.
    # Full bit references: SCIENTIFIC_WORKFLOW.md
    qa_pixel = image.select("QA_PIXEL")
    clear = (
        qa_pixel.bitwiseAnd(1 << 0).eq(0)  # fill
        .And(qa_pixel.bitwiseAnd(1 << 1).eq(0))  # dilated cloud
        .And(qa_pixel.bitwiseAnd(1 << 2).eq(0))  # cirrus
        .And(qa_pixel.bitwiseAnd(1 << 3).eq(0))  # cloud
        .And(qa_pixel.bitwiseAnd(1 << 4).eq(0))  # cloud shadow
        .And(qa_pixel.bitwiseAnd(1 << 5).eq(0))  # snow
    )
    nonsaturated = image.select("QA_RADSAT").eq(0)
    return image.updateMask(clear).updateMask(nonsaturated)


# Receives: Function inputs declared in the signature for build_median_composite.
# Produces: Return value and side effects defined by build_median_composite.
def build_median_composite(collection: ee.ImageCollection, aoi: ee.Geometry) -> ee.Image:
    # Use median reduction to suppress outliers and clip to AOI.
    return collection.median().clip(aoi)


# Receives: Function inputs declared in the signature for build_percentile_composite.
# Produces: Return value and side effects defined by build_percentile_composite.
def build_percentile_composite(collection: ee.ImageCollection, aoi: ee.Geometry, percentile: int) -> ee.Image:
    # Seasonal percentile composite is robust to residual haze/cloud artifacts.
    reduced = collection.reduce(ee.Reducer.percentile([percentile]))
    source_bands = ee.Image(collection.first()).bandNames()
    pct_bands = source_bands.map(lambda b: ee.String(b).cat("_p").cat(ee.Number(percentile).format()))
    return reduced.select(pct_bands, source_bands).clip(aoi)


# Receives: Function inputs declared in the signature for build_seasonal_composite.
# Produces: Return value and side effects defined by build_seasonal_composite.
def build_seasonal_composite(
    collection: ee.ImageCollection,
    aoi: ee.Geometry,
    method: str = "median",
    percentile: int = 50,
) -> ee.Image:
    # Support two seasonal reducers for reproducible experiments.
    if method == "median":
        return build_median_composite(collection, aoi)
    if method == "percentile":
        return build_percentile_composite(collection, aoi, percentile)
    raise ValueError(f"Unsupported composite method: {method}")


# Receives: Function inputs declared in the signature for compute_indices.
# Produces: Return value and side effects defined by compute_indices.
def compute_indices(s2_composite: ee.Image) -> Dict[str, ee.Image]:
    # Compute vegetation, built-up, and moisture proxies.
    ndvi = s2_composite.normalizedDifference(["B8", "B4"]).rename("NDVI")
    ndbi = s2_composite.normalizedDifference(["B11", "B8"]).rename("NDBI")
    ndwi = s2_composite.normalizedDifference(["B3", "B8"]).rename("NDWI")
    return {"NDVI": ndvi, "NDBI": ndbi, "NDWI": ndwi}


# Receives: Function inputs declared in the signature for compute_lst_celsius.
# Produces: Return value and side effects defined by compute_lst_celsius.
def compute_lst_celsius(lx_composite: ee.Image) -> ee.Image:
    # Source for ST_B10 scaling constants (Collection 2, Level 2 ST):
    # Centralized references: SCIENTIFIC_WORKFLOW.md
    # 1) USGS Landsat Collection 2 Surface Temperature product guide
    #    https://www.usgs.gov/landsat-missions/landsat-collection-2-surface-temperature
    # 2) Earth Engine dataset docs for LC08/LC09 C02 T1 L2 (band ST_B10)
    #    https://developers.google.com/earth-engine/datasets/catalog/LANDSAT_LC08_C02_T1_L2
    #    https://developers.google.com/earth-engine/datasets/catalog/LANDSAT_LC09_C02_T1_L2
    # Formula: Kelvin = ST_B10 * 0.00341802 + 149.0 ; Celsius = Kelvin - 273.15
    return lx_composite.select("ST_B10").multiply(0.00341802).add(149.0).subtract(273.15).rename("LST_C")


# Receives: Function inputs declared in the signature for screen_lst_outliers.
# Produces: Return value and side effects defined by screen_lst_outliers.
def screen_lst_outliers(lst_c: ee.Image, min_c: float = 5.0, max_c: float = 60.0) -> ee.Image:
    # Keep physically plausible summer LST values and mask likely outliers.
    valid = lst_c.gte(min_c).And(lst_c.lte(max_c))
    return lst_c.updateMask(valid).rename("LST_C")


# Receives: AOI bounding box rectangle and target scale for the distance image.
# Produces: DIST_COAST image in meters where each land pixel holds its Euclidean distance
#           to the nearest sea pixel, clipped to aoi_bbox.
def compute_distance_to_coast(
    aoi_bbox: ee.Geometry,
    target_scale: int = 30,
    max_distance_m: int = 100_000,
    output_projection: ee.Projection | None = None,
) -> ee.Image:
    # Filter LSIB to all countries that intersect the bbox so that neighboring-country
    # land areas are also marked as land.  Without this, an inland border shared with a
    # neighboring country would be misidentified as a coastline.
    all_land = ee.FeatureCollection("USDOS/LSIB_SIMPLE/2017").filterBounds(aoi_bbox)
    # Sea = constant 1 everywhere within bbox; paint every intersecting land polygon as 0.
    sea_image = ee.Image.constant(1).paint(all_land, 0).clip(aoi_bbox)
    # Reproject to metric CRS and cap kernel size to avoid EE limit errors.
    # EE limits kernel size (diameter). For odd-sized kernels: size = 2 * r + 1.
    # To keep size <= 512, use r <= 255.
    max_kernel_radius_px = 255
    min_safe_scale_m = int((max_distance_m + max_kernel_radius_px - 1) // max_kernel_radius_px)
    kernel_scale = max(min_safe_scale_m, int(target_scale))
    kernel_radius_px = max(1, min(max_kernel_radius_px, int(max_distance_m // kernel_scale)))
    sea_metric = sea_image.reproject(crs="EPSG:3857", scale=kernel_scale)
    # Run distance in pixel units (bounded kernel) and convert back to meters.
    # Pixels farther than max_distance_m from any sea pixel are filled with max_distance_m.
    dist = sea_metric.distance(ee.Kernel.euclidean(kernel_radius_px, "pixels")).multiply(kernel_scale)
    dist = dist.unmask(max_distance_m).rename("DIST_COAST").toFloat()
    if output_projection is not None:
        dist = dist.reproject(output_projection).toFloat()
    return dist


# Receives: Function inputs declared in the signature for build_feature_stack.
# Produces: Return value and side effects defined by build_feature_stack.
def build_feature_stack(
    s2_composite: ee.Image,
    indices: Dict[str, ee.Image],
    lst_c: ee.Image,
    target_scale: int = 30,
    aoi: ee.Geometry = None,
) -> ee.Image:
    # Harmonize predictors to one grid before stacking for modeling.
    target_proj = lst_c.projection().atScale(target_scale)
    # Apply optional AOI clipping per layer before concatenation to keep footprints consistent.
    clip_if_needed = (lambda image: image.clip(aoi)) if aoi is not None else (lambda image: image)
    # Include all Sentinel spectral bands (B*) as model predictors.
    sentinel_bands = clip_if_needed(
        s2_composite.select("B.*").reproject(target_proj).toFloat()
    )
    # Force a shared numeric dtype to prevent mixed Float32/Float64 export failures.
    ndvi = clip_if_needed(indices["NDVI"].reproject(target_proj).toFloat())
    ndbi = clip_if_needed(indices["NDBI"].reproject(target_proj).toFloat())
    ndwi = clip_if_needed(indices["NDWI"].reproject(target_proj).toFloat())
    lst = clip_if_needed(lst_c.reproject(target_proj).toFloat())
    bands = [sentinel_bands, ndvi, ndbi, ndwi, lst]
    stack = ee.Image.cat(bands).toFloat()
    # Force common valid-pixel support across all predictor bands.
    common_mask = stack.mask().reduce(ee.Reducer.min())
    return stack.updateMask(common_mask)


# Receives: Function inputs declared in the signature for build_heat_risk_classes.
# Produces: Return value and side effects defined by build_heat_risk_classes.
def build_heat_risk_classes(
    lst_c: ee.Image,
    aoi: ee.Geometry,
    target_scale: int = 30,
    low_percentile: int = 33,
    high_percentile: int = 66,
) -> Tuple[ee.Image, Dict[str, float]]:
    # Build a simple, reproducible heat-risk target from the seasonal LST distribution.
    # The class breaks are AOI-specific quantiles so the baseline stays balanced across runs.
    # Harmonize to the requested LST grid so target/export share one projection and scale.
    lst_target = lst_c.reproject(lst_c.projection().atScale(target_scale)).toFloat()

    # Compute AOI-local percentile thresholds that define low/medium/high heat classes.
    thresholds = lst_target.reduceRegion(
        reducer=ee.Reducer.percentile([low_percentile, high_percentile]),
        geometry=aoi,
        scale=target_scale,
        bestEffort=True,
        maxPixels=1_000_000_000,
    ).getInfo() or {}

    low_key = f"LST_C_p{low_percentile}"
    high_key = f"LST_C_p{high_percentile}"
    
    # Fail fast when EE cannot derive percentiles (for example, no valid pixels).
    if low_key not in thresholds or high_key not in thresholds:
        raise RuntimeError(
            "Heat-risk percentile thresholds could not be computed from LST for the current AOI/date range. "
            f"Missing keys: expected '{low_key}' and '{high_key}', got {list(thresholds.keys())}."
        )
    low_threshold = float(thresholds[low_key])
    high_threshold = float(thresholds[high_key])

    # Keep only pixels with valid LST support to prevent bbox-wide visual artifacts.
    valid_mask = lst_target.mask().reduce(ee.Reducer.min()).gt(0)
    # Default class is medium risk (2), then overwrite low/high tails by threshold.
    heat_risk = lst_target.multiply(0).add(2).rename("HEAT_RISK").toInt16()
    heat_risk = heat_risk.where(lst_target.lte(low_threshold), 1)
    heat_risk = heat_risk.where(lst_target.gt(high_threshold), 3)
    # Enforce both valid-data mask and AOI geometry on the final categorical raster.
    heat_risk = heat_risk.updateMask(valid_mask).clip(aoi)

    return heat_risk, {
        "low_percentile": float(low_percentile),
        "high_percentile": float(high_percentile),
        "low_threshold_c": low_threshold,
        "high_threshold_c": high_threshold,
    }


# Receives: Function inputs declared in the signature for print_collection_summary.
# Produces: Return value and side effects defined by print_collection_summary.
def print_collection_summary(name: str, collection: ee.ImageCollection) -> None:
    # Retrieve lightweight metadata to confirm data availability.
    count = collection.size().getInfo()
    first = ee.Image(collection.sort("system:time_start").first())
    first_date = ee.Date(first.get("system:time_start")).format("YYYY-MM-dd").getInfo() if count else "n/a"
    message = f"{name}: {count} images | first image date: {first_date}"
    LOGGER.info(message)


# Receives: Function inputs declared in the signature for print_band_stats.
# Produces: Return value and side effects defined by print_band_stats.
def print_band_stats(image: ee.Image, aoi: ee.Geometry, scale: int, label: str) -> None:
    # Print min/max/mean for quick numerical sanity checks.
    stats = image.reduceRegion(
        reducer=ee.Reducer.minMax().combine(ee.Reducer.mean(), sharedInputs=True),
        geometry=aoi,
        scale=scale,
        bestEffort=True,
        maxPixels=1_000_000_000,
    ).getInfo()
    message = f"{label} stats: {stats}"
    LOGGER.info(message)


# Receives: Function inputs declared in the signature for print_valid_pixel_fraction.
# Produces: Return value and side effects defined by print_valid_pixel_fraction.
def print_valid_pixel_fraction(image: ee.Image, aoi: ee.Geometry, scale: int, label: str) -> None:
    # Report fraction of pixels with any non-zero mask support.
    # Use a binary mask to avoid under-reporting when masks become fractional after resampling.
    valid_mask = image.mask().reduce(ee.Reducer.min()).gt(0).rename("valid")
    try:
        fraction_stats = valid_mask.reduceRegion(
            reducer=ee.Reducer.mean(),
            geometry=aoi,
            scale=scale,
            bestEffort=True,
            maxPixels=1_000_000_000,
        ).getInfo() or {}
    except ee.ee_exception.EEException as exc:
        # Optional validation should not fail production when EE response payload is oversized.
        if "Object too large" in str(exc):
            LOGGER.warning(
                "%s valid pixel fraction skipped due to Earth Engine payload limit: %s",
                label,
                exc,
            )
            return
        raise
    value = fraction_stats.get("valid")
    message = f"{label} valid pixel fraction: {value}"
    LOGGER.info(message)


# Receives: Function inputs declared in the signature for print_lst_outlier_fraction.
# Produces: Return value and side effects defined by print_lst_outlier_fraction.
def print_lst_outlier_fraction(lst_c: ee.Image, aoi: ee.Geometry, scale: int, min_c: float, max_c: float) -> None:
    # Report fraction of LST pixels outside accepted physical bounds.
    total_stats = lst_c.reduceRegion(
        reducer=ee.Reducer.count(),
        geometry=aoi,
        scale=scale,
        bestEffort=True,
        maxPixels=1_000_000_000,
    ).getInfo() or {}
    outlier_stats = lst_c.lt(min_c).Or(lst_c.gt(max_c)).reduceRegion(
        reducer=ee.Reducer.sum(),
        geometry=aoi,
        scale=scale,
        bestEffort=True,
        maxPixels=1_000_000_000,
    ).getInfo() or {}
    total = float(total_stats.get("LST_C", 0.0) or 0.0)
    outlier = float(outlier_stats.get("LST_C", 0.0) or 0.0)
    fraction = (outlier / total) if total > 0 else None
    message = f"LST outlier fraction outside the thermal interval [{min_c}, {max_c}] C: {fraction}"
    LOGGER.info(message)


# Receives: Function inputs declared in the signature for print_class_distribution.
# Produces: Return value and side effects defined by print_class_distribution.
def print_class_distribution(image: ee.Image, aoi: ee.Geometry, scale: int, label: str) -> None:
    # Report class counts so the heat-risk target can be checked quickly.
    band_name = image.bandNames().getInfo()[0]
    histogram = image.reduceRegion(
        reducer=ee.Reducer.frequencyHistogram(),
        geometry=aoi,
        scale=scale,
        bestEffort=True,
        maxPixels=1_000_000_000,
    ).getInfo() or {}
    classes = histogram.get(band_name, {})
    message = f"{label} class distribution: {classes}"
    LOGGER.info(message)


# Receives: Function inputs declared in the signature for export_image_to_drive.
# Produces: Return value and side effects defined by export_image_to_drive.
def export_image_to_drive(
    image: ee.Image,
    aoi: ee.Geometry,
    description: str,
    scale: int,
    drive_folder: str,
) -> ee.batch.Task:
    # Normalize dtype at export boundary so all exported bands are consistent.
    image = image.toFloat()
    # Start an asynchronous GeoTIFF export to Google Drive.
    task = ee.batch.Export.image.toDrive(
        image=image,
        description=description,
        folder=drive_folder,
        fileNamePrefix=description,
        region=aoi,
        scale=scale,
        maxPixels=1e13,
    )
    task.start()
    return task


# Receives: Function inputs declared in the signature for export_image_to_cloud_storage.
# Produces: Return value and side effects defined by export_image_to_cloud_storage.
def export_image_to_cloud_storage(
    image: ee.Image,
    aoi: ee.Geometry,
    description: str,
    scale: int,
    bucket: str,
    file_name_prefix: str,
) -> ee.batch.Task:
    # Normalize dtype at export boundary so all exported bands are consistent.
    image = image.toFloat()
    # Start an asynchronous GeoTIFF export to Google Cloud Storage.
    task = ee.batch.Export.image.toCloudStorage(
        image=image,
        description=description,
        bucket=bucket,
        fileNamePrefix=file_name_prefix,
        region=aoi,
        scale=scale,
        maxPixels=1e13,
    )
    task.start()
    return task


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
def wait_for_export_tasks(tasks: list[object], poll_seconds: int, timeout_minutes: int, logger: logging.Logger) -> list[dict]:
    # Poll Earth Engine export tasks until all finish or timeout is reached.
    start = time.monotonic()
    timeout_seconds = timeout_minutes * 60

    while True:
        statuses: list[dict] = []
        state_counts: Dict[str, int] = {}
        for task in tasks:
            status = task.status() or {}
            statuses.append(status)
            state = str(status.get("state", "UNKNOWN"))
            state_counts[state] = state_counts.get(state, 0) + 1

        logger.info("Export task states: %s", state_counts)
        if all(str(status.get("state", "UNKNOWN")) in {"COMPLETED", "FAILED", "CANCELLED"} for status in statuses):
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
def list_drive_files_for_prefix(drive_service: object, folder_id: str, file_prefix: str) -> list[dict]:
    # Collect all tiles/files emitted for one export prefix.
    query = f"'{folder_id}' in parents and trashed=false and name contains '{file_prefix}'"
    page_token = None
    files: list[dict] = []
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
    export_descriptions: list[str],
    destination_dir: Path,
    poll_seconds: int,
    timeout_minutes: int,
    logger: logging.Logger,
) -> list[dict]:
    # Download only files associated with the specific export prefixes from this run.
    drive_service = build_drive_service()
    folder_id = resolve_drive_folder_id(drive_service, drive_folder_name)
    logger.info("Resolved Drive folder '%s' to id %s", drive_folder_name, folder_id)

    downloaded: list[dict] = []
    for description in export_descriptions:
        # EE task completion can precede Drive file visibility by a short delay.
        start = time.monotonic()
        timeout_seconds = timeout_minutes * 60
        matched_files: list[dict] = []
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
def list_gcs_blobs_for_prefix(storage_client: object, bucket_name: str, object_prefix: str) -> list[object]:
    # Collect all files emitted for one export object prefix.
    blobs = storage_client.list_blobs(bucket_name, prefix=object_prefix)
    return [blob for blob in blobs if not str(blob.name).endswith("/")]


# Receives: Function inputs declared in the signature for download_exported_files_from_gcs.
# Produces: Return value and side effects defined by download_exported_files_from_gcs.
def download_exported_files_from_gcs(
    bucket_name: str,
    project_id: str | None,
    export_object_prefixes: list[str],
    destination_dir: Path,
    poll_seconds: int,
    timeout_minutes: int,
    logger: logging.Logger,
) -> list[dict]:
    # Download only files associated with the specific export prefixes from this run.
    storage_client = build_storage_client(project_id)
    downloaded: list[dict] = []

    for object_prefix in export_object_prefixes:
        # EE task completion can precede object listing visibility by a short delay.
        start = time.monotonic()
        timeout_seconds = timeout_minutes * 60
        matched_blobs: list[object] = []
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
    export_targets: list[str],
    export_payload: Dict[str, tuple[object, int, str]],
    repo_tag: str,
    date_tag: str,
) -> tuple[list[object], list[str], list[str]]:
    # Build and start EE export tasks for the selected destination backend.
    tasks: list[object] = []
    export_descriptions: list[str] = []
    export_object_prefixes: list[str] = []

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
    export_descriptions: list[str],
    export_object_prefixes: list[str],
    destination_dir: Path,
    logger: logging.Logger,
) -> list[dict]:
    # Route post-export download through the destination-specific implementation.
    if args.download_gcs:
        print_step("Export - Download from Google Cloud Storage", logger)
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
        print_step("Export - Download from Google Drive", logger)
        return download_exported_files_from_drive(
            drive_folder_name=args.drive_folder,
            export_descriptions=export_descriptions,
            destination_dir=destination_dir,
            poll_seconds=args.drive_file_poll_seconds,
            timeout_minutes=args.drive_file_timeout_minutes,
            logger=logger,
        )


# Receives: Function inputs declared in the signature for print_step.
# Produces: Return value and side effects defined by print_step.
def print_step(title: str, logger: logging.Logger) -> None:
    # Emit a compact step banner so users can follow long workflow runs.
    message = f"\n=== {title} ==="
    logger.info(message)


