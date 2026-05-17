#!/usr/bin/env python3
"""First executable step for the Castelló urban heat project.

What this script does:
1. Initializes Google Earth Engine.
2. Defines AOI and summer date window.
3. Validates Sentinel-2 and Landsat catalog availability.
4. Builds seasonal composites.
5. Computes NDVI, NDBI, NDWI from Sentinel-2.
6. Computes preliminary LST (Celsius) from Landsat ST_B10.
7. Optionally starts GeoTIFF exports to Google Drive.
"""

from __future__ import annotations

import argparse
import os
from dataclasses import dataclass
from typing import Dict

import ee
from dotenv import load_dotenv


@dataclass(frozen=True)
class ProjectConfig:
    start_date: str = "2023-06-01"
    end_date: str = "2023-09-30"
    sentinel_cloud_max: int = 20
    landsat_cloud_max: int = 20
    # Rectangle copied from validated JS examples.
    bbox: tuple[float, float, float, float] = (-0.25, 39.7, 0.15, 40.10)


def init_ee(project_id: str) -> None:
    """Initialize Earth Engine for a specific Cloud Project, authenticating if needed."""
    try:
        ee.Initialize(project=project_id)
    except Exception:
        ee.Authenticate()
        ee.Initialize(project=project_id)


def build_aoi(config: ProjectConfig) -> ee.Geometry:
    return ee.Geometry.Rectangle(list(config.bbox))


def get_sentinel_collection(aoi: ee.Geometry, config: ProjectConfig) -> ee.ImageCollection:
    return (
        ee.ImageCollection("COPERNICUS/S2_SR_HARMONIZED")
        .filterBounds(aoi)
        .filterDate(config.start_date, config.end_date)
        .filter(ee.Filter.lt("CLOUDY_PIXEL_PERCENTAGE", config.sentinel_cloud_max))
    )


def get_landsat_collection(aoi: ee.Geometry, config: ProjectConfig) -> ee.ImageCollection:
    return (
        ee.ImageCollection("LANDSAT/LC08/C02/T1_L2")
        .filterBounds(aoi)
        .filterDate(config.start_date, config.end_date)
        .filter(ee.Filter.lt("CLOUD_COVER", config.landsat_cloud_max))
    )


def compute_indices(s2_composite: ee.Image) -> Dict[str, ee.Image]:
    ndvi = s2_composite.normalizedDifference(["B8", "B4"]).rename("NDVI")
    ndbi = s2_composite.normalizedDifference(["B11", "B8"]).rename("NDBI")
    ndwi = s2_composite.normalizedDifference(["B3", "B8"]).rename("NDWI")
    return {"NDVI": ndvi, "NDBI": ndbi, "NDWI": ndwi}


def compute_lst_celsius(l8_composite: ee.Image) -> ee.Image:
    # Landsat Collection 2 Level 2 ST_B10 scaling from USGS metadata.
    return l8_composite.select("ST_B10").multiply(0.00341802).add(149.0).subtract(273.15).rename("LST_C")


def print_collection_summary(name: str, collection: ee.ImageCollection) -> None:
    count = collection.size().getInfo()
    first = ee.Image(collection.sort("system:time_start").first())
    first_date = ee.Date(first.get("system:time_start")).format("YYYY-MM-dd").getInfo() if count else "n/a"
    print(f"{name}: {count} images | first image date: {first_date}")


def print_band_stats(image: ee.Image, aoi: ee.Geometry, scale: int, label: str) -> None:
    stats = image.reduceRegion(
        reducer=ee.Reducer.minMax().combine(ee.Reducer.mean(), sharedInputs=True),
        geometry=aoi,
        scale=scale,
        bestEffort=True,
        maxPixels=1_000_000_000,
    ).getInfo()
    print(f"{label} stats: {stats}")


def export_image_to_drive(image: ee.Image, aoi: ee.Geometry, description: str, scale: int) -> ee.batch.Task:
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


def main() -> None:
    # Load environment variables from .env file
    load_dotenv()
    env_project_id = (os.getenv("EE_PROJECT_ID")).strip().strip('"').strip("'")
    
    parser = argparse.ArgumentParser(description="Validate Earth Engine catalogs and generate first-step products.")
    parser.add_argument("--start-date", default=ProjectConfig.start_date)
    parser.add_argument("--end-date", default=ProjectConfig.end_date)
    parser.add_argument("--ee-project-id", default=env_project_id, help="Google Cloud Project ID for Earth Engine")
    parser.add_argument("--export", action="store_true", help="Start Drive exports for NDVI and LST_C")
    args = parser.parse_args()

    if not args.ee_project_id:
        raise ValueError(
            "Missing Earth Engine project ID. Set EE_PROJECT_ID in .env or pass --ee-project-id."
        )

    config = ProjectConfig(start_date=args.start_date, end_date=args.end_date)

    init_ee(args.ee_project_id)
    aoi = build_aoi(config)

    s2 = get_sentinel_collection(aoi, config)
    l8 = get_landsat_collection(aoi, config)

    print_collection_summary("Sentinel-2", s2)
    print_collection_summary("Landsat 8 L2", l8)

    s2_composite = s2.median().clip(aoi)
    l8_composite = l8.median().clip(aoi)

    indices = compute_indices(s2_composite)
    lst_c = compute_lst_celsius(l8_composite)

    print_band_stats(indices["NDVI"], aoi, scale=10, label="NDVI")
    print_band_stats(indices["NDBI"], aoi, scale=20, label="NDBI")
    print_band_stats(indices["NDWI"], aoi, scale=10, label="NDWI")
    print_band_stats(lst_c, aoi, scale=30, label="LST_C")

    if args.export:
        ndvi_desc = f"{args.ee_project_id}_ndvi_summer_2023"
        lst_desc = f"{args.ee_project_id}_lst_c_summer_2023"
        ndvi_task = export_image_to_drive(indices["NDVI"], aoi, ndvi_desc, scale=10)
        lst_task = export_image_to_drive(lst_c, aoi, lst_desc, scale=30)
        print(f"Started export task: {ndvi_task.id}")
        print(f"Started export task: {lst_task.id}")


if __name__ == "__main__":
    main()
