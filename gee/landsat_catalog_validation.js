// A JS code for Landsat 8 catalog validation in CastellÃ³ de la Plana, Spain

// ================================
// 1. Area of interest: CastellÃ³ de la Plana
// Replace with a more precise polygon later
// ================================
var aoi = ee.Geometry.Rectangle([-0.25, 39.7, 0.15, 40.10]);

// ================================
// 1b. AOI land mask options
// Keep sea pixels out of coastal analyses by default.
// ================================
var aoiClipMode = 'coastal_land'; // 'coastal_land' or 'none'
var aoiCountryIso3 = 'ESP';

// Receives: AOI geometry and ISO-3 country code.
// Produces: AOI geometry clipped to country coastal land footprint.
function buildCoastalLandAoi(aoiGeometry, countryIso3) {
  var source = ee.FeatureCollection('USDOS/LSIB_SIMPLE/2017');
  var byIso = source.filter(ee.Filter.eq('iso_alpha3', countryIso3));
  var byBounds = source.filterBounds(aoiGeometry);
  var selected = ee.FeatureCollection(ee.Algorithms.If(byIso.size().gt(0), byIso, byBounds));
  var selectedGeometry = ee.Geometry(ee.Algorithms.If(selected.size().gt(0), selected.geometry(), aoiGeometry));
  return aoiGeometry.intersection(selectedGeometry, ee.ErrorMargin(1));
}

var analysisAoi = (aoiClipMode === 'coastal_land') ? buildCoastalLandAoi(aoi, aoiCountryIso3) : aoi;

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
  .filterBounds(analysisAoi)
  .filterDate(start, end)
  .filter(ee.Filter.lt('CLOUD_COVER', 20));

print('Landsat 8 L2 collection', l8);
print('Landsat 8 image count', l8.size());

// Build a median seasonal composite for visualization and quick QA
var l8Composite = l8.median().clip(analysisAoi);

// Center map on AOI and display RGB composite
// Landsat 8 SR bands: B4=Red, B3=Green, B2=Blue
Map.centerObject(aoi, 11);
Map.addLayer(analysisAoi, {color: 'yellow'}, 'AOI analysis (sea removed)', false);
Map.addLayer(l8Composite, {bands: ['SR_B4', 'SR_B3', 'SR_B2'], min: 7000, max: 15000}, 'Landsat RGB');
