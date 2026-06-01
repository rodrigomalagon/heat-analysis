# Scientific Workflow for Heat Analysis

This document describes the scientific preprocessing methodology, compositing strategies, thermal retrieval, and validation procedures implemented in this repository.

## Workflow Steps

The heat analysis workflow follows these steps:

1. **Define AOI and summer date window** — Set geographic bounds and temporal window for analysis.

2. **Apply optional AOI coastal clipping** — By default, remove sea by clipping AOI bbox to country coastal land geometry while keeping inland waters.

3. **Retrieve satellite collections** — Obtain Sentinel-2 SR and Landsat 8/9 L2 imagery for the AOI and date range.

4. **Apply per-pixel QA masking** — Before compositing, mask contaminated pixels per dataset:
   - **Sentinel-2:** Scene Classification Layer (SCL) masking removes cloud, shadow, cirrus, snow/ice, and invalid pixels.
   - **Landsat L2:** QA_PIXEL bitwise checks plus QA_RADSAT saturation flag remove fill, clouds, cirrus, shadows, and snow.

5. **Build seasonal composites** — Reduce time-series collections to single images:
   - Default: `median` reduction (standard outlier suppression).
   - Alternative: `percentile` reduction (configurable, e.g., 60th percentile for haze robustness).

6. **Derive spectral indices and LST** — Calculate from composites:
   - **From Sentinel-2:** NDVI, NDBI, NDWI using surface reflectance bands.
   - **From Landsat:** LST in Celsius using ST_B10 thermal band with USGS scaling formula.

7. **Screen LST outliers** — Mask unphysical LST values outside configurable Celsius bounds.

8. **Harmonize predictors** — Resample all index and thermal bands to a common grid (default 30 m) and resolution with bilinear interpolation.

9. **Build feature stack** — Combine all predictors into a single multiband image with a shared valid-pixel mask. Includes Sentinel-2 spectral bands, NDVI, NDBI, NDWI, LST, and **DIST_COAST** (distance to nearest sea pixel in metres).

10. **Define baseline heat-risk classes** — Build a low / medium / high label layer from AOI-specific LST quantiles (default tertiles at the 33rd and 66th percentiles).

11. **Run sanity checks** — Report before export:
   - Band statistics (min, max, mean).
   - Valid-pixel fraction per layer.
   - LST outlier fraction before screening.
## Post-Validation Sub-Phase

These steps execute after the sanity checks (step 11) to make the run outputs available for downstream ML training.

### 9.5 Distance to coast enrichment

After the core feature stack is assembled, a **DIST_COAST** band is added to each pixel:

1. Load the USDOS LSIB Simple 2017 country polygons filtered to all features that intersect the AOI bounding box.  Filtering by the *full* bounding box (not the coastal-land clip) is deliberate: it ensures that any neighboring-country territory inside the bbox is painted as land, so those pixels are never misclassified as sea.
2. Paint a constant image of 1 (sea) with 0 (land) over every intersecting land polygon and clip the result to the AOI bounding box.
3. Reproject to EPSG:3857 at the target scale (default 30 m) so the Euclidean kernel radius is measured in metres.
4. Apply `ee.Image.distance(ee.Kernel.euclidean(100 000, 'meters'))` to obtain, for every pixel, the distance in metres to the nearest sea pixel.
5. Fill pixels beyond the kernel radius (very far inland, unlikely within coastal AOIs) with the max distance value using `.unmask(100_000)` so the band stays non-null across the entire stack.
6. Reproject and clip to the harmonized target grid before concatenating into the feature stack.

**Why DIST_COAST matters for heat modelling**

Proximity to the sea modulates land surface temperature through sea-breeze circulation, higher humidity, and maritime thermal inertia.  Including DIST_COAST lets the model distinguish coastal cooling from inland warming without relying solely on spectral proxies.

**Inland boundary detection strategy**

Country boundary polygons contain both coastal edges and inland borders shared with neighbouring countries.  To avoid treating an inland border as a coastline, this workflow uses the *complement of all land polygons that intersect the bounding box* as the sea mask.  Any territory belonging to a neighbouring country is therefore still marked as land (0) and excluded from the sea region, so the distance computation is anchored only to actual sea pixels.

### 12. Export to cloud destination

1. Assemble the `export_payload` dict mapping each canonical target name to `(image, scale, suffix)`.
2. For each resolved export target, build the description string `{repo_tag}_{suffix}_{date_tag}` for traceability.
3. Submit async Earth Engine export tasks:
   - **GCS:** `Export.image.toCloudStorage` with the configured bucket and `{gcs_prefix}/{description}` object prefix.
   - **Drive:** `Export.image.toDrive` with the configured folder.
4. Record task IDs in the run manifest.

### 13. Download exported artefacts

Only executed when `--download-gcs` or `--download-drive` is passed.

1. Poll all submitted tasks every `--task-poll-seconds` seconds until every task reaches a terminal state (`COMPLETED`, `FAILED`, or `CANCELLED`), or until `--task-timeout-minutes` is reached.
2. Once tasks complete, poll the destination for each expected export prefix:
   - **GCS:** `storage.Client.list_blobs` with the object prefix, waiting up to `--gcs-file-timeout-minutes`.
   - **Drive:** Drive Files API query by parent folder and file name prefix, waiting up to `--drive-file-timeout-minutes`.
3. Stream each file to `data/00_inbox/{run_id}/`.
4. Record downloaded file metadata (name, size, md5, local path) in the run manifest.

### 14. ML pre-processing (`src/ml_preprocess.py`)

Run after downloading to produce training-ready rasters in `data/02_ml_ready/{run_id}/`:

1. Locate the latest (or specified) run folder under `data/01_preprocessed` / `data/01_preprocessed_gee`.
2. Open the feature stack GeoTIFF; resolve band names from embedded descriptions (falling back to `band_N`).
3. Drop excluded bands (default: `LST_C` to prevent label leakage).
4. Optionally scale predictors per `--scale-method`: `none` | `zscore` | `minmax`.
5. Load the heat-risk label raster and cast to `int16` (valid classes: 1 / 2 / 3).
6. Write `feature_stack_ml_ready.tif` (float32, NaN nodata) and `heat_risk_ml_ready.tif` (int16, 0 nodata).
7. Write `ml_ready_manifest.json` with feature names, excluded bands, and scaling parameters for reproducibility.


## Scientific Rationale

### Masking before compositing

Applying per-pixel QA masks during collection mapping (before reduction) prevents cloud, shadow, and snow artifacts from contaminating the composite. This is more robust than post-hoc masking or threshold-based filtering.

### Seasonal compositing strategies

- **Median:** Suppresses single-pixel outliers effectively; standard choice for most applications.
- **Percentile:** More robust under persistent haze or thin-cloud contamination; useful in humid regions with low cloud-free pixel density.

For a fixed pixel location $p$ and band $b$, let the valid (unmasked) seasonal time series be

$$
X_{p,b} = \{x_1, x_2, \ldots, x_n\}
$$

The percentile composite with percentile $q$ computes

$$
y_{p,b} = Q_q\left(X_{p,b}\right)
$$

where $Q_q$ is the empirical $q$-th quantile evaluated independently per pixel and per band. For example, if $q=60$, then about 60% of valid observations are less than or equal to $y_{p,b}$.

In Earth Engine reduction output, bands are temporarily suffixed as `_pXX` (for example `B8_p60`) and then renamed back to the original band names (`B8`) in `build_percentile_composite` so downstream code remains unchanged.

### LST physical screening

LST retrievals from satellite thermal bands can contain unphysical values due to:
- ASTER GED emissivity data gaps.
- Residual cloud and shadow misclassification.
- Radiometric saturation or sensor artifacts.

Configurable bounds (default 8–55 °C for summer in temperate zones) provide a practical QC layer.

### Distance to coast

**Code location:** `src/data_preparation_core.py` u{2192} `compute_distance_to_coast()`

**Why DIST_COAST is computed from the full bbox (not the coastal-land AOI)**

The distance-to-sea computation requires actual sea pixels to be present inside the bounding box.  If the clipped coastal-land AOI were used instead, the sea region would already be removed and the distance kernel would have no non-zero (sea) target pixels, producing a uniformly masked output.  Using the raw bounding box rectangle preserves the sea pixels on the eastern side of the AOI (Mediterranean), so every land pixel can reach at least one sea pixel within the 100 km kernel radius.

**Inland boundary detection**

Country boundary polygons contain both coastal edges and inland borders.  This workflow avoids misidentifying an inland border as a coastline by painting *all* land polygons that intersect the bounding box as land (0), regardless of which country they belong to.  Only pixels that fall outside all intersecting land polygons are treated as sea (1).

### Feature harmonization

Merging Sentinel-2 (10 m, 20 m) and Landsat (30 m) predictors requires:
- Common spatial resolution to avoid feature misalignment in ML.
- Shared validity mask so all pixels in the stack are simultaneously valid.

### Quantile heat-risk classes

This project uses a simple, reproducible baseline:

$$
	ext{HEAT\_RISK} =
\begin{cases}
1 & \text{if } LST_C \leq P_{33} \\
2 & \text{if } P_{33} < LST_C \leq P_{66} \\
3 & \text{if } LST_C > P_{66}
\end{cases}
$$

Where $P_{33}$ and $P_{66}$ are the 33rd and 66th percentiles of the seasonal AOI LST distribution. The thresholds are computed from the current run itself, so the class breaks stay comparable within an experiment and are not tied to a fixed universal Celsius cutoff.

This choice is consistent with the literature review for the project: published urban-heat mapping studies commonly use LST together with vegetation and built-up variables (for example NDVI, NDBI, and LULC), but they do not provide one universal threshold set that transfers cleanly to a particular AOI. The quantile baseline therefore provides a defensible starting point until a locally calibrated rule set is available.

**Why quantiles here**
- Keeps the three classes balanced enough for later Random Forest training.
- Avoids arbitrary hard-coded Celsius cutoffs.
- Makes the labels reproducible for one AOI and season.

### Data fusion benefits

- **Landsat 8 + 9:** Doubled temporal sampling (8-day revisit) improves seasonal coverage and reduces cloud-contaminated pixels.
- **Landsat + Sentinel-2:** Combines thermal (LST) and optical (indices) at complementary resolutions.

## CLI Parameters

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `--start-date` | str | `2025-06-01` | Start date in `YYYY-MM-DD`. |
| `--end-date` | str | `2025-09-30` | End date in `YYYY-MM-DD`. |
| `--ee-project-id` | str | from `.env` (`EE_PROJECT_ID`) | Google Cloud project for Earth Engine initialization. |
| `--sentinel-cloud-max` | int | `20` | Max `CLOUDY_PIXEL_PERCENTAGE` for Sentinel-2 pre-filter. |
| `--landsat-cloud-max` | int | `20` | Max `CLOUD_COVER` for Landsat pre-filter. |
| `--composite-method` | enum | `median` | Seasonal compositing method: `median` or `percentile`. |
| `--seasonal-percentile` | int | `50` | Percentile used when `--composite-method percentile` (0-100). |
| `--target-scale` | int | `30` | Target pixel size (meters) for harmonized feature stack. |
| `--lst-min-c` | float | `5.0` | Lower plausible LST bound for outlier screening (C). |
| `--lst-max-c` | float | `60.0` | Upper plausible LST bound for outlier screening (C). |
| `--heat-risk-low-percentile` | int | `33` | Lower percentile break for heat-risk classes. |
| `--heat-risk-high-percentile` | int | `66` | Upper percentile break for heat-risk classes. |
| `--bbox MIN_LON MIN_LAT MAX_LON MAX_LAT` | float x4 | `-0.25 39.7 0.15 40.10` | AOI bounding box coordinates. |
| `--aoi-clip-mode` | enum | `coastal_land` | AOI clip mode: `coastal_land` removes sea by clipping bbox to coastal land geometry, `none` keeps full bbox. |
| `--aoi-country-iso3` | str | `ESP` | ISO-3 country code used by `--aoi-clip-mode coastal_land` (for example `ESP`). |
| `--export` | flag | `False` | Enable export of derived outputs. |
| `--export-destination` | enum | `gcs` | Export backend: `drive` or `gcs`. |
| `--export-targets TARGET [TARGET ...]` | list[str] | all supported targets | Export subset. Aliases: `s2|s2_composite`, `ndvi`, `ndbi`, `ndwi`, `lst|lst_c`, `stack|feature_stack`, `heat_risk`. |
| `--download-drive` | flag | `False` | Wait for tasks and download matching exports from Drive. |
| `--download-gcs` | flag | `False` | Wait for tasks and download matching exports from GCS. |
| `--drive-folder` | str | `gee_exports` | Drive folder that receives Earth Engine exports. |
| `--gcs-bucket` | str | `None` | GCS bucket for exports when destination is `gcs` (required for GCS export). |
| `--gcs-prefix` | str | `gee_exports` | Object prefix inside GCS bucket for exports. |
| `--task-poll-seconds` | int | `30` | Polling interval while waiting for Earth Engine task completion. |
| `--task-timeout-minutes` | int | `180` | Timeout while waiting for Earth Engine task completion. |
| `--drive-file-poll-seconds` | int | `15` | Polling interval while waiting for Drive files to appear. |
| `--drive-file-timeout-minutes` | int | `20` | Timeout while waiting per Drive export prefix. |
| `--gcs-file-poll-seconds` | int | `15` | Polling interval while waiting for GCS objects to appear. |
| `--gcs-file-timeout-minutes` | int | `20` | Timeout while waiting per GCS export prefix. |

Notes:
- `--download-drive` requires `--export` and `--export-destination drive`.
- `--download-gcs` requires `--export` and `--export-destination gcs`.
- `--gcs-bucket` is required when exporting to GCS.
- Default `--aoi-clip-mode coastal_land` is recommended for coastal AOIs to avoid sea influence on LST thresholds and stats while keeping inland waters.
- Passing `--export-targets` implies export mode, even if `--export` is omitted.

---

## References

This section documents the official sources for all QA classes, thermal formulas, and scientific caveats used in this workflow.

### 1) Sentinel-2 SCL classes

**Code location:** `src/workflow_core.py` → `mask_sentinel2_sr()`

**Masked classes in this project:**
- 0: No data
- 1: Saturated or defective
- 3: Cloud shadow
- 8: Cloud medium probability
- 9: Cloud high probability
- 10: Thin cirrus
- 11: Snow or ice

**Kept classes (valid land surface):**
- 2: Dark area pixels (forests, water bodies)
- 4: Vegetation
- 5: Not vegetated (bare soil, urban)
- 6: Water
- 7: Unclassified

**Primary source:**
- Google Earth Engine Dataset: [COPERNICUS/S2_SR_HARMONIZED](https://developers.google.com/earth-engine/datasets/catalog/COPERNICUS_S2_SR_HARMONIZED)

### 2) Landsat Collection 2 QA_PIXEL and QA_RADSAT bits

**Code location:** `src/workflow_core.py` → `mask_landsat_l2()`

**QA_PIXEL bits masked in this project:**
- Bit 0: Fill
- Bit 1: Dilated cloud
- Bit 2: Cirrus
- Bit 3: Cloud
- Bit 4: Cloud shadow
- Bit 5: Snow

**Additional mask:**
- QA_RADSAT = 0 (exclude pixels with radiometric saturation in any band)

**Primary sources:**
- USGS Landsat Collection 2 QA overview: [Landsat Collection 2 Quality Assessment Bands](https://www.usgs.gov/landsat-missions/landsat-collection-2-quality-assessment-bands)
- Google Earth Engine Landsat 8 C2: [LANDSAT_LC08_C02_T1_L2](https://developers.google.com/earth-engine/datasets/catalog/LANDSAT_LC08_C02_T1_L2)
- Google Earth Engine Landsat 9 C2: [LANDSAT_LC09_C02_T1_L2](https://developers.google.com/earth-engine/datasets/catalog/LANDSAT_LC09_C02_T1_L2)

### 3) Landsat ST_B10 scaling to LST (Celsius)

**Code location:** `src/workflow_core.py` → `compute_lst_celsius()`

**Formula used in code:**
```
Kelvin = ST_B10 * 0.00341802 + 149.0
Celsius = Kelvin - 273.15
```

**Primary sources:**
- USGS Landsat Collection 2 Surface Temperature: [Landsat Collection 2 Surface Temperature](https://www.usgs.gov/landsat-missions/landsat-collection-2-surface-temperature)
- Google Earth Engine Landsat 8 C2 L2 example: [LANDSAT_LC08_C02_T1_L2](https://developers.google.com/earth-engine/datasets/catalog/LANDSAT_LC08_C02_T1_L2)
- Google Earth Engine Landsat 9 C2 L2 example: [LANDSAT_LC09_C02_T1_L2](https://developers.google.com/earth-engine/datasets/catalog/LANDSAT_LC09_C02_T1_L2)

### 4) Important scientific caveats

The official dataset documentation notes these limitations relevant to this workflow:

- **Empty ST bands:** Some Level-2 assets may have ST_B10 present but empty (non-L2SP processing). These pixels will be masked by the LST outlier screening step.
- **ASTER GED gaps:** Missing ASTER GED emissivity data can produce persistent ST_B10 missing values through time. This contributes to valid-pixel loss in seasonal composites.
- **Residual cloud errors:** Known cloud and cloud-shadow misclassification errors may remain in QA_PIXEL and ST retrievals despite masking.

**Source documentation:**
- [LANDSAT_LC08_C02_T1_L2](https://developers.google.com/earth-engine/datasets/catalog/LANDSAT_LC08_C02_T1_L2)
- [LANDSAT_LC09_C02_T1_L2](https://developers.google.com/earth-engine/datasets/catalog/LANDSAT_LC09_C02_T1_L2)
- [Landsat Collection 2 Surface Temperature](https://www.usgs.gov/landsat-missions/landsat-collection-2-surface-temperature)

### 5) Percentile reducer and quantile definition

**Code location:** `src/workflow_core.py` -> `build_percentile_composite()`

**Reference documentation:**
- Earth Engine API: [ee.Reducer.percentile](https://developers.google.com/earth-engine/apidocs/ee-reducer-percentile)
- Earth Engine API: [ee.ImageCollection.reduce](https://developers.google.com/earth-engine/apidocs/ee-imagecollection-reduce)

### 6) Heat-risk classing baseline and literature context

**Code location:** `src/workflow_core.py` -> `build_heat_risk_classes()`

**Baseline implemented in this project:**
- LST tertiles over the current AOI and seasonal window.
- Low risk: $LST_C \leq P_{33}$.
- Medium risk: $P_{33} < LST_C \leq P_{66}$.
- High risk: $LST_C > P_{66}$.

**Why this baseline:**
- It uses a simple, local, data-driven break scheme when no universally transferable thresholds are available for the study area.
- It keeps classes reproducible across runs with the same AOI and date window.

**Literature context used to justify the variables, not fixed universal cutoffs:**
- The Heat adaptation priority index (HAPI): A practical tool for urban heat adaptation planning. ScienceDirect, 2025. https://www.sciencedirect.com/science/article/pii/S2210670725002963
- Urban Heat Island Index Change Detection Based on Land Surface Temperature, Normalized Difference Vegetation Index, and Normalized Difference Built-Up Index: A Case Study. ResearchGate / JEENG snippet source. https://www.researchgate.net/publication/375171481_Urban_Heat_Island_Index_Change_Detection_Based_on_Land_Surface_Temperature_Normalized_Difference_Vegetation_Index_and_Normalized_Difference_Built-Up_Index_A_Case_Study
- Assessing Vulnerability to Urban Heat: A Study of Disproportionate Heat Exposure. PMC article search result. https://pmc.ncbi.nlm.nih.gov/articles/PMC5923682/

**Implementation note:**
- If a future calibration study provides AOI-specific thresholds, this section can be replaced with a hybrid rule using LST + NDVI + NDBI instead of a pure quantile split.
