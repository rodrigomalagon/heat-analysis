// A JS code for Landsat 8/9 LST validation in CastellÃ³ de la Plana, Spain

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
// 3. Landsat 8 and 9 Collection 2, Tier 1, Level 2
// Filter by AOI, date range, and cloud cover
// ================================
var l8 = ee.ImageCollection('LANDSAT/LC08/C02/T1_L2')
  .filterBounds(analysisAoi)
  .filterDate(start, end)
  .filter(ee.Filter.lt('CLOUD_COVER', 20));

var l9 = ee.ImageCollection('LANDSAT/LC09/C02/T1_L2')
  .filterBounds(analysisAoi)
  .filterDate(start, end)
  .filter(ee.Filter.lt('CLOUD_COVER', 20));

var lx = l8.merge(l9).sort('system:time_start');

print('Landsat 8/9 L2 collection', lx);
print('Landsat 8/9 image count', lx.size());

// Build a median seasonal composite for thermal inspection.
var lxComposite = lx.median().clip(analysisAoi);

// Landsat Collection 2 L2 ST_B10 scaling:
// Kelvin = ST_B10 * 0.00341802 + 149.0
// Celsius = Kelvin - 273.15
var lstC = lxComposite.select('ST_B10')
  .multiply(0.00341802)
  .add(149.0)
  .subtract(273.15)
  .rename('LST_C');

Map.centerObject(aoi, 11);
Map.addLayer(aoi, {color: 'red'}, 'AOI');
Map.addLayer(analysisAoi, {color: 'yellow'}, 'AOI analysis (sea removed)', false);

// Visualize LST in Celsius for quick QA.
Map.addLayer(
  lstC,
  {min: 20, max: 45, palette: ['0b1d78', '2b83ba', 'abdda4', 'ffffbf', 'fdae61', 'd7191c']},
  'Landsat LST (C)'
);

// Optional RGB context for inspecting the same composite.
Map.addLayer(
  lxComposite,
  {bands: ['SR_B4', 'SR_B3', 'SR_B2'], min: 7000, max: 15000},
  'Landsat RGB'
);
