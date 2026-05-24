// QA mask visual validation for Sentinel-2 and Landsat 8/9 in CastellÃ³ de la Plana.

// ================================
// 1. Area of interest and season
// ================================
var aoi = ee.Geometry.Rectangle([-0.25, 39.7, 0.15, 40.10]);
var start = '2025-06-01';
var end = '2025-09-30';

// AOI coastal-clipping controls for sea exclusion while keeping inland waters.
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

Map.centerObject(aoi, 11);
Map.addLayer(aoi, {color: 'red'}, 'AOI');
Map.addLayer(analysisAoi, {color: 'yellow'}, 'AOI analysis (sea removed)', false);

// ================================
// 2. Sentinel-2 mask procedure
// ================================
// Receives: Function inputs declared in the signature for maskSentinel2Sr.
// Produces: Return value and side effects defined by maskSentinel2Sr.
function maskSentinel2Sr(image) {
  var scl = image.select('SCL');
  var valid = scl.neq(0)
    .and(scl.neq(1))
    .and(scl.neq(3))
    .and(scl.neq(8))
    .and(scl.neq(9))
    .and(scl.neq(10))
    .and(scl.neq(11));
  return image.updateMask(valid);
}

var s2Raw = ee.ImageCollection('COPERNICUS/S2_SR_HARMONIZED')
  .filterBounds(analysisAoi)
  .filterDate(start, end)
  .filter(ee.Filter.lt('CLOUDY_PIXEL_PERCENTAGE', 20));

var s2Masked = s2Raw.map(maskSentinel2Sr);

print('Sentinel-2 raw count', s2Raw.size());
print('Sentinel-2 masked count', s2Masked.size());

var s2RawComposite = s2Raw.median().clip(analysisAoi);
var s2MaskedComposite = s2Masked.median().clip(analysisAoi);

Map.addLayer(
  s2RawComposite,
  {bands: ['B4', 'B3', 'B2'], min: 0, max: 3000},
  'S2 RGB raw composite'
);
Map.addLayer(
  s2MaskedComposite,
  {bands: ['B4', 'B3', 'B2'], min: 0, max: 3000},
  'S2 RGB masked composite'
);

// Inspect SCL classes from first scene for QA debugging.
var s2First = ee.Image(s2Raw.first()).clip(aoi);
Map.addLayer(
  s2First.select('SCL'),
  {
    min: 0,
    max: 11,
    palette: ['000000', 'ff0000', '2f2f2f', '8b4513', '006400', '7fff00', '00ff7f', 'ffff00', 'ff8c00', 'ff4500', '87cefa', 'ffffff']
  },
  'S2 SCL (first image)',
  false
);

// ================================
// 3. Landsat 8/9 mask procedure
// ================================
// Receives: Function inputs declared in the signature for maskLandsatL2.
// Produces: Return value and side effects defined by maskLandsatL2.
function maskLandsatL2(image) {
  var qaPixel = image.select('QA_PIXEL');
  var clear = qaPixel.bitwiseAnd(1 << 0).eq(0)
    .and(qaPixel.bitwiseAnd(1 << 1).eq(0))
    .and(qaPixel.bitwiseAnd(1 << 2).eq(0))
    .and(qaPixel.bitwiseAnd(1 << 3).eq(0))
    .and(qaPixel.bitwiseAnd(1 << 4).eq(0))
    .and(qaPixel.bitwiseAnd(1 << 5).eq(0));
  var nonsaturated = image.select('QA_RADSAT').eq(0);
  return image.updateMask(clear).updateMask(nonsaturated);
}

var l8 = ee.ImageCollection('LANDSAT/LC08/C02/T1_L2')
  .filterBounds(analysisAoi)
  .filterDate(start, end)
  .filter(ee.Filter.lt('CLOUD_COVER', 20));

var l9 = ee.ImageCollection('LANDSAT/LC09/C02/T1_L2')
  .filterBounds(analysisAoi)
  .filterDate(start, end)
  .filter(ee.Filter.lt('CLOUD_COVER', 20));

var lxRaw = l8.merge(l9).sort('system:time_start');
var lxMasked = lxRaw.map(maskLandsatL2);

print('Landsat 8/9 raw count', lxRaw.size());
print('Landsat 8/9 masked count', lxMasked.size());

var lxRawComposite = lxRaw.median().clip(analysisAoi);
var lxMaskedComposite = lxMasked.median().clip(analysisAoi);

Map.addLayer(
  lxRawComposite,
  {bands: ['SR_B4', 'SR_B3', 'SR_B2'], min: 7000, max: 15000},
  'L8/L9 RGB raw composite'
);
Map.addLayer(
  lxMaskedComposite,
  {bands: ['SR_B4', 'SR_B3', 'SR_B2'], min: 7000, max: 15000},
  'L8/L9 RGB masked composite'
);

// Inspect QA bits from first scene for QA debugging.
var lxFirst = ee.Image(lxRaw.first()).clip(aoi);
Map.addLayer(lxFirst.select('QA_PIXEL'), {}, 'L8/L9 QA_PIXEL (first image)', false);
Map.addLayer(lxFirst.select('QA_RADSAT'), {}, 'L8/L9 QA_RADSAT (first image)', false);

// ================================
// 4. Coverage sanity checks (valid fraction by mask)
// ================================
var s2ValidFrac = s2MaskedComposite.select('B4').mask().reduceRegion({
  reducer: ee.Reducer.mean(),
  geometry: analysisAoi,
  scale: 10,
  bestEffort: true,
  maxPixels: 1e9
});
print('S2 masked valid fraction (B4)', s2ValidFrac);

var lxValidFrac = lxMaskedComposite.select('SR_B4').mask().reduceRegion({
  reducer: ee.Reducer.mean(),
  geometry: analysisAoi,
  scale: 30,
  bestEffort: true,
  maxPixels: 1e9
});
print('L8/L9 masked valid fraction (SR_B4)', lxValidFrac);
