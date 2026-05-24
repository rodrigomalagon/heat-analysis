#!/usr/bin/env python3
"""Shared Earth Engine helpers for CastellÃ³ heat workflows."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Dict, Tuple

import ee
from dotenv import load_dotenv


LOGGER = logging.getLogger("heat_analysis")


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


# Receives: Function inputs declared in the signature for build_feature_stack.
# Produces: Return value and side effects defined by build_feature_stack.
def build_feature_stack(
    s2_composite: ee.Image,
    indices: Dict[str, ee.Image],
    lst_c: ee.Image,
    target_scale: int = 30,
) -> ee.Image:
    # Harmonize predictors to one grid before stacking for modeling.
    target_proj = lst_c.projection().atScale(target_scale)
    # Include all Sentinel spectral bands (B*) as model predictors.
    sentinel_bands = s2_composite.select("B.*").resample("bilinear").reproject(target_proj).toFloat()
    # Force a shared numeric dtype to prevent mixed Float32/Float64 export failures.
    ndvi = indices["NDVI"].resample("bilinear").reproject(target_proj).toFloat()
    ndbi = indices["NDBI"].resample("bilinear").reproject(target_proj).toFloat()
    ndwi = indices["NDWI"].resample("bilinear").reproject(target_proj).toFloat()
    lst = lst_c.resample("bilinear").reproject(target_proj).toFloat()
    stack = ee.Image.cat([sentinel_bands, ndvi, ndbi, ndwi, lst]).toFloat()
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
    target_proj = lst_c.projection().atScale(target_scale)
    lst_target = lst_c.resample("bilinear").reproject(target_proj).toFloat()

    thresholds = lst_target.reduceRegion(
        reducer=ee.Reducer.percentile([low_percentile, high_percentile]),
        geometry=aoi,
        scale=target_scale,
        bestEffort=True,
        maxPixels=1_000_000_000,
    ).getInfo() or {}

    low_key = f"LST_C_p{low_percentile}"
    high_key = f"LST_C_p{high_percentile}"
    low_threshold = float(thresholds.get(low_key, 0.0) or 0.0)
    high_threshold = float(thresholds.get(high_key, 0.0) or 0.0)

    heat_risk = lst_target.multiply(0).add(2).rename("HEAT_RISK").toInt16()
    heat_risk = heat_risk.where(lst_target.lte(low_threshold), 1)
    heat_risk = heat_risk.where(lst_target.gt(high_threshold), 3)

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
    fraction_stats = valid_mask.reduceRegion(
        reducer=ee.Reducer.mean(),
        geometry=aoi,
        scale=scale,
        bestEffort=True,
        maxPixels=1_000_000_000,
    ).getInfo() or {}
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


# Receives: Function inputs declared in the signature for print_step.
# Produces: Return value and side effects defined by print_step.
def print_step(title: str) -> None:
    # Emit a compact step banner so users can follow long workflow runs.
    message = f"\n=== {title} ==="
    LOGGER.info(message)


