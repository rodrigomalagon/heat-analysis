// Lansat validation script
var aoi = ee.Geometry.Rectangle([-0.25, 39.7, 0.15, 40.10]);
var start = '2023-06-01';
var end   = '2023-09-30';

var l8 = ee.ImageCollection('LANDSAT/LC08/C02/T1_L2')
  .filterBounds(aoi)
  .filterDate(start, end)
  .filter(ee.Filter.lt('CLOUD_COVER', 20));

print('Landsat 8 L2 collection', l8);
print('Landsat 8 image count', l8.size());

var l8Composite = l8.median().clip(aoi);
Map.centerObject(aoi, 11);
Map.addLayer(l8Composite, {bands: ['SR_B4', 'SR_B3', 'SR_B2'], min: 7000, max: 15000}, 'Landsat RGB');