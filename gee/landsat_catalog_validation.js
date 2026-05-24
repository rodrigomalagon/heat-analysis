// A JS code for Landsat 8 catalog validation in CastellÃ³ de la Plana, Spain

// ================================
// 1. Area of interest: CastellÃ³ de la Plana
// Replace with a more precise polygon later
// ================================
var aoi = ee.Geometry.Rectangle([-0.25, 39.7, 0.15, 40.10]);

// ================================
// 2. Time window
// Start simple: one summer season
// ================================
var start = '2025-06-01';
var end   = '2025-09-30';

// ================================
// 3. Landsat 8 Collection 2, Tier 1, Level 2
// Filter by AOI, date range, and cloud cover
// ================================
var l8 = ee.ImageCollection('LANDSAT/LC08/C02/T1_L2')
  .filterBounds(aoi)
  .filterDate(start, end)
  .filter(ee.Filter.lt('CLOUD_COVER', 20));

print('Landsat 8 L2 collection', l8);
print('Landsat 8 image count', l8.size());

// Build a median seasonal composite for visualization and quick QA
var l8Composite = l8.median().clip(aoi);

// Center map on AOI and display RGB composite
// Landsat 8 SR bands: B4=Red, B3=Green, B2=Blue
Map.centerObject(aoi, 11);
Map.addLayer(l8Composite, {bands: ['SR_B4', 'SR_B3', 'SR_B2'], min: 7000, max: 15000}, 'Landsat RGB');
