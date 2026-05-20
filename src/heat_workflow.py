#!/usr/bin/env python3
"""Production workflow for Castelló urban heat analysis.

This script runs:
1) AOI setup
2) Sentinel-2 retrieval and composite
3) NDVI, NDBI, NDWI generation
4) Landsat thermal retrieval and composite
5) Preliminary LST generation in Celsius
"""

from __future__ import annotations

import argparse
from pathlib import Path
from workflow_core import (
    WorkflowConfig,
    build_aoi,
    build_median_composite,
    compute_indices,
    compute_lst_celsius,
    export_image_to_drive,
    get_landsat_collection,
    get_sentinel_collection,
    init_ee,
    load_default_project_id,
    print_band_stats,
    print_collection_summary,
)


def parse_args(default_project_id: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run production workflow steps 1-5 for Castelló.")
    parser.add_argument("--start-date", default="2025-06-01", help="Start date (YYYY-MM-DD)")
    parser.add_argument("--end-date", default="2025-09-30", help="End date (YYYY-MM-DD)")
    parser.add_argument("--ee-project-id", default=default_project_id, help="Google Cloud Project ID for Earth Engine")
    parser.add_argument("--sentinel-cloud-max", type=int, default=20, help="Max CLOUDY_PIXEL_PERCENTAGE for Sentinel-2")
    parser.add_argument("--landsat-cloud-max", type=int, default=20, help="Max CLOUD_COVER for Landsat")
    parser.add_argument(
        "--bbox",
        nargs=4,
        type=float,
        default=[-0.25, 39.7, 0.15, 40.10],
        metavar=("MIN_LON", "MIN_LAT", "MAX_LON", "MAX_LAT"),
        help="AOI bounding box coordinates",
    )
    parser.add_argument("--export", action="store_true", help="Export composite and derived layers to Google Drive")
    return parser.parse_args()


def main() -> None:
    # Load default EE project ID from local environment.
    env_project_id = load_default_project_id()
    args = parse_args(env_project_id)

    if not args.ee_project_id:
        raise ValueError("Missing Earth Engine project ID. Set EE_PROJECT_ID in .env or pass --ee-project-id.")

    config = WorkflowConfig(
        start_date=args.start_date,
        end_date=args.end_date,
        sentinel_cloud_max=args.sentinel_cloud_max,
        landsat_cloud_max=args.landsat_cloud_max,
        bbox=tuple(args.bbox),
    )

    # Initialize EE session and build AOI geometry.
    init_ee(args.ee_project_id)
    aoi = build_aoi(config)

    # Retrieve imagery collections for optical and thermal streams.
    s2 = get_sentinel_collection(aoi, config)
    lx = get_landsat_collection(aoi, config)
    print_collection_summary("Sentinel-2", s2)
    print_collection_summary("Landsat 8/9 L2", lx)

    # Build composites and derive explanatory layers.
    s2_composite = build_median_composite(s2, aoi)
    lx_composite = build_median_composite(lx, aoi)
    indices = compute_indices(s2_composite)
    lst_c = compute_lst_celsius(lx_composite)

    # Print key summary stats for validation before deeper analysis.
    print_band_stats(indices["NDVI"], aoi, scale=10, label="NDVI")
    print_band_stats(indices["NDBI"], aoi, scale=20, label="NDBI")
    print_band_stats(indices["NDWI"], aoi, scale=10, label="NDWI")
    print_band_stats(lst_c, aoi, scale=30, label="LST_C")

    if args.export:
        # Include date range in task names for traceability across runs.
        date_tag = f"{args.start_date}_to_{args.end_date}".replace("-", "")
        repo_tag = Path(__file__).resolve().parents[1].name
        tasks = [
            export_image_to_drive(s2_composite, aoi, f"{repo_tag}_s2_composite_{date_tag}", scale=10),
            export_image_to_drive(indices["NDVI"], aoi, f"{repo_tag}_ndvi_{date_tag}", scale=10),
            export_image_to_drive(indices["NDBI"], aoi, f"{repo_tag}_ndbi_{date_tag}", scale=20),
            export_image_to_drive(indices["NDWI"], aoi, f"{repo_tag}_ndwi_{date_tag}", scale=10),
            export_image_to_drive(lst_c, aoi, f"{repo_tag}_lst_c_{date_tag}", scale=30),
        ]
        for task in tasks:
            print(f"Started export task: {task.id}")


if __name__ == "__main__":
    main()
