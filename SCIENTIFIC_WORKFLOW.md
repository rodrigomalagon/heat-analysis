# Scientific Workflow for Heat Analysis

This document describes the scientific preprocessing methodology, compositing strategies, thermal retrieval, and validation procedures implemented in this repository.

## Workflow Steps

The heat analysis workflow follows these steps:

1. **Define AOI and summer date window** — Set geographic bounds and temporal window for analysis.

2. **Retrieve satellite collections** — Obtain Sentinel-2 SR and Landsat 8/9 L2 imagery for the AOI and date range.

3. **Apply per-pixel QA masking** — Before compositing, mask contaminated pixels per dataset:
   - **Sentinel-2:** Scene Classification Layer (SCL) masking removes cloud, shadow, cirrus, snow/ice, and invalid pixels.
   - **Landsat L2:** QA_PIXEL bitwise checks plus QA_RADSAT saturation flag remove fill, clouds, cirrus, shadows, and snow.

4. **Build seasonal composites** — Reduce time-series collections to single images:
   - Default: `median` reduction (standard outlier suppression).
   - Alternative: `percentile` reduction (configurable, e.g., 60th percentile for haze robustness).

5. **Derive spectral indices and LST** — Calculate from composites:
   - **From Sentinel-2:** NDVI, NDBI, NDWI using surface reflectance bands.
   - **From Landsat:** LST in Celsius using ST_B10 thermal band with USGS scaling formula.

6. **Screen LST outliers** — Mask unphysical LST values outside configurable Celsius bounds.

7. **Harmonize predictors** — Resample all index and thermal bands to a common grid (default 30 m) and resolution with bilinear interpolation.

8. **Build feature stack** — Combine all predictors into a single multiband image with a shared valid-pixel mask.

9. **Define baseline heat-risk classes** — Build a low / medium / high label layer from AOI-specific LST quantiles (default tertiles at the 33rd and 66th percentiles).

10. **Run sanity checks** — Report before export:
   - Band statistics (min, max, mean).
   - Valid-pixel fraction per layer.
   - LST outlier fraction before screening.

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

| Parameter | Default | Description |
|-----------|---------|-------------|
| `--start-date` | 2025-06-01 | ISO date (YYYY-MM-DD) |
| `--end-date` | 2025-09-30 | ISO date (YYYY-MM-DD) |
| `--bbox` | -0.25 39.7 0.15 40.10 | West North East South (decimal degrees) |
| `--sentinel-cloud-max` | 20 | Max cloud % for Sentinel-2 pre-filter |
| `--landsat-cloud-max` | 20 | Max cloud % for Landsat pre-filter |
| `--composite-method` | median | `median` or `percentile` |
| `--seasonal-percentile` | 50 | Percentile (0–100) when method=percentile |
| `--lst-min-c` | 8 | LST lower bound in Celsius |
| `--lst-max-c` | 55 | LST upper bound in Celsius |
| `--target-scale` | 30 | Output grid resolution in meters |
| `--ee-project-id` | (from .env) | GCP project ID for Earth Engine |
| `--export` | False | Export results to Google Drive |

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
