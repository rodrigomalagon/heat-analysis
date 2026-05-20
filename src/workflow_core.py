#!/usr/bin/env python3
"""Shared Earth Engine helpers for Castelló heat workflows."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Dict

import ee
from dotenv import load_dotenv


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


def load_default_project_id() -> str:
    # Load local environment variables and normalize project ID value.
    load_dotenv()
    return os.getenv("EE_PROJECT_ID", "").strip().strip('"').strip("'")


def init_ee(project_id: str) -> None:
    """Initialize Earth Engine for the provided Cloud project."""
    try:
        ee.Initialize(project=project_id)
    except Exception:
        ee.Authenticate()
        ee.Initialize(project=project_id)


def build_aoi(config: WorkflowConfig) -> ee.Geometry:
    # Build AOI geometry from configured bbox.
    return ee.Geometry.Rectangle(list(config.bbox))


def get_sentinel_collection(aoi: ee.Geometry, config: WorkflowConfig) -> ee.ImageCollection:
    # Retrieve Sentinel-2 SR scenes constrained by AOI, dates, and cloudiness.
    return (
        ee.ImageCollection("COPERNICUS/S2_SR_HARMONIZED")
        .filterBounds(aoi)
        .filterDate(config.start_date, config.end_date)
        .filter(ee.Filter.lt("CLOUDY_PIXEL_PERCENTAGE", config.sentinel_cloud_max))
    )


def get_landsat_collection(aoi: ee.Geometry, config: WorkflowConfig) -> ee.ImageCollection:
    # Merge Landsat 8 and 9 L2 collections for broader thermal coverage.
    l8 = (
        ee.ImageCollection("LANDSAT/LC08/C02/T1_L2")
        .filterBounds(aoi)
        .filterDate(config.start_date, config.end_date)
        .filter(ee.Filter.lt("CLOUD_COVER", config.landsat_cloud_max))
    )
    l9 = (
        ee.ImageCollection("LANDSAT/LC09/C02/T1_L2")
        .filterBounds(aoi)
        .filterDate(config.start_date, config.end_date)
        .filter(ee.Filter.lt("CLOUD_COVER", config.landsat_cloud_max))
    )
    return l8.merge(l9).sort("system:time_start")


def build_median_composite(collection: ee.ImageCollection, aoi: ee.Geometry) -> ee.Image:
    # Use median reduction to suppress outliers and clip to AOI.
    return collection.median().clip(aoi)


def compute_indices(s2_composite: ee.Image) -> Dict[str, ee.Image]:
    # Compute vegetation, built-up, and moisture proxies.
    ndvi = s2_composite.normalizedDifference(["B8", "B4"]).rename("NDVI")
    ndbi = s2_composite.normalizedDifference(["B11", "B8"]).rename("NDBI")
    ndwi = s2_composite.normalizedDifference(["B3", "B8"]).rename("NDWI")
    return {"NDVI": ndvi, "NDBI": ndbi, "NDWI": ndwi}


def compute_lst_celsius(lx_composite: ee.Image) -> ee.Image:
    # Source for ST_B10 scaling constants (Collection 2, Level 2 ST):
    # 1) USGS Landsat Collection 2 Surface Temperature product guide
    #    https://www.usgs.gov/landsat-missions/landsat-collection-2-surface-temperature
    # 2) Earth Engine dataset docs for LC08/LC09 C02 T1 L2 (band ST_B10)
    #    https://developers.google.com/earth-engine/datasets/catalog/LANDSAT_LC08_C02_T1_L2
    #    https://developers.google.com/earth-engine/datasets/catalog/LANDSAT_LC09_C02_T1_L2
    # Formula: Kelvin = ST_B10 * 0.00341802 + 149.0 ; Celsius = Kelvin - 273.15
    return lx_composite.select("ST_B10").multiply(0.00341802).add(149.0).subtract(273.15).rename("LST_C")


def print_collection_summary(name: str, collection: ee.ImageCollection) -> None:
    # Retrieve lightweight metadata to confirm data availability.
    count = collection.size().getInfo()
    first = ee.Image(collection.sort("system:time_start").first())
    first_date = ee.Date(first.get("system:time_start")).format("YYYY-MM-dd").getInfo() if count else "n/a"
    print(f"{name}: {count} images | first image date: {first_date}")


def print_band_stats(image: ee.Image, aoi: ee.Geometry, scale: int, label: str) -> None:
    # Print min/max/mean for quick numerical sanity checks.
    stats = image.reduceRegion(
        reducer=ee.Reducer.minMax().combine(ee.Reducer.mean(), sharedInputs=True),
        geometry=aoi,
        scale=scale,
        bestEffort=True,
        maxPixels=1_000_000_000,
    ).getInfo()
    print(f"{label} stats: {stats}")


def export_image_to_drive(image: ee.Image, aoi: ee.Geometry, description: str, scale: int) -> ee.batch.Task:
    # Start an asynchronous GeoTIFF export to Google Drive.
    task = ee.batch.Export.image.toDrive(
        image=image,
        description=description,
        folder="gee_exports",
        fileNamePrefix=description,
        region=aoi,
        scale=scale,
        maxPixels=1e13,
    )
    task.start()
    return task
