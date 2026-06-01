#!/usr/bin/env python3
"""Connectivity and catalog availability validator for Earth Engine.

This script intentionally checks only:
1) Earth Engine authentication/initialization
2) AOI/date configuration parsing
3) Sentinel-2 and Landsat catalog availability
"""

from __future__ import annotations

import argparse
from data_preparation_core import (
    WorkflowConfig,
    build_aoi,
    get_landsat_collection,
    get_sentinel_collection,
    init_ee,
    load_default_project_id,
    print_collection_summary,
)


# Receives: Function inputs declared in the signature for main.
# Produces: Return value and side effects defined by main.
def main() -> None:
    # Load default EE project ID from local environment.
    env_project_id = load_default_project_id()

    parser = argparse.ArgumentParser(description="Validate Earth Engine connectivity and catalog availability.")
    parser.add_argument("--start-date", default="2025-06-01")
    parser.add_argument("--end-date", default="2025-09-30")
    parser.add_argument("--ee-project-id", default=env_project_id, help="Google Cloud Project ID for Earth Engine")
    parser.add_argument("--sentinel-cloud-max", type=int, default=20)
    parser.add_argument("--landsat-cloud-max", type=int, default=20)
    parser.add_argument(
        "--bbox",
        nargs=4,
        type=float,
        default=[-0.25, 39.7, 0.15, 40.10],
        metavar=("MIN_LON", "MIN_LAT", "MAX_LON", "MAX_LAT"),
        help="AOI bounding box coordinates",
    )
    args = parser.parse_args()

    if not args.ee_project_id:
        raise ValueError(
            "Missing Earth Engine project ID. Set EE_PROJECT_ID in .env or pass --ee-project-id."
        )

    # Build runtime configuration for catalog checks.
    config = WorkflowConfig(
        start_date=args.start_date,
        end_date=args.end_date,
        sentinel_cloud_max=args.sentinel_cloud_max,
        landsat_cloud_max=args.landsat_cloud_max,
        bbox=tuple(args.bbox),
    )

    # Validate Earth Engine authentication and session setup.
    init_ee(args.ee_project_id)
    aoi = build_aoi(config)

    # Validate that target catalogs return data for the selected window.
    s2 = get_sentinel_collection(aoi, config)
    lx = get_landsat_collection(aoi, config)

    print_collection_summary("Sentinel-2", s2)
    print_collection_summary("Landsat 8/9 L2", lx)


if __name__ == "__main__":
    main()
