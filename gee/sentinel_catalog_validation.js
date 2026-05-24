/**** Start of imports. If edited, may not auto-convert in the playground. ****/
var geometry = 
    /* color: #d63000 */
    /* shown: false */
    /* displayProperties: [
      {
        "type": "rectangle"
      }
    ] */
    ee.Geometry.Polygon(
        [[[-0.42073076335206405, 40.12975735718408],
          [-0.42073076335206405, 39.77393143020609],
          [0.17802411946043595, 39.77393143020609],
          [0.17802411946043595, 40.12975735718408]]], null, false);
/***** End of imports. If edited, may not auto-convert in the playground. *****/
// A JS code for Sentinel-2 catalog validation in CastellÃ³ de la Plana, Spain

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

Map.centerObject(aoi, 11);
Map.addLayer(aoi, {color: 'red'}, 'AOI');
Map.addLayer(analysisAoi, {color: 'yellow'}, 'AOI analysis (sea removed)', false);

// ================================
// 2. Time window
// Start simple: one summer season
// ================================
var start = '2025-06-01';
var end   = '2025-09-30';

// ================================
// 3. Sentinel-2 SR Harmonized
// ================================
var s2 = ee.ImageCollection('COPERNICUS/S2_SR_HARMONIZED')
  .filterBounds(analysisAoi)
  .filterDate(start, end)
  .filter(ee.Filter.lt('CLOUDY_PIXEL_PERCENTAGE', 20));

print('Sentinel-2 collection', s2);
print('Sentinel-2 image count', s2.size());

// Median summer composite
var s2Composite = s2.median().clip(analysisAoi);

// True color
Map.addLayer(
  s2Composite,
  {bands: ['B4', 'B3', 'B2'], min: 0, max: 3000},
  'Sentinel-2 RGB'
);

// ================================
// 4. Spectral indices
// ================================
var ndvi = s2Composite.normalizedDifference(['B8', 'B4']).rename('NDVI');
var ndbi = s2Composite.normalizedDifference(['B11', 'B8']).rename('NDBI');
var ndwi = s2Composite.normalizedDifference(['B3', 'B8']).rename('NDWI');

Map.addLayer(ndvi, {min: -0.2, max: 0.8, palette: ['brown', 'yellow', 'green']}, 'NDVI');
Map.addLayer(ndbi, {min: -0.5, max: 0.5, palette: ['green', 'white', 'red']}, 'NDBI');
Map.addLayer(ndwi, {min: -0.5, max: 0.5, palette: ['brown', 'blue']}, 'NDWI');

// ================================
// 5. Export NDVI example
// ================================
/*Export.image.toDrive({
  image: ndvi,
  description: 'castellon_ndvi_summer_2025',
  folder: 'gee_exports',
  fileNamePrefix: 'castellon_ndvi_summer_2025',
  region: analysisAoi,
  scale: 10,
  maxPixels: 1e13
});*/
