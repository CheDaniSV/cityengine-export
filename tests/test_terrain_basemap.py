from pathlib import Path
import sys
import tempfile
import unittest
import json
import zipfile

import numpy as np
from osgeo import gdal
from pyproj import Transformer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from terrain_basemap import read_texture_mapping, prepare_terrain_image
from build_package import prepare_basemap
from build_package import build
from export_cityengine import export_terrain_basemap
from test_batch_export import Settings
from test_package import write_shp
from shapely.geometry import Polygon


class TerrainBasemapTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.obj = self.root / 'terrain.obj'
        image = gdal.GetDriverByName('GTiff').Create(str(self.root / 'texture.tif'), 64, 64, 3, gdal.GDT_Byte)
        rgb = np.zeros((3, 64, 64), dtype=np.uint8)
        rgb[0, :32, :] = 255  # north: red; south: blue
        rgb[2, 32:, :] = 255
        for i in range(3):
            image.GetRasterBand(i + 1).WriteArray(rgb[i])
        image = None
        (self.root / 'terrain.mtl').write_text('newmtl ground\nmap_Kd texture.tif\n', encoding='utf-8')
        self.obj.write_text(
            'mtllib terrain.mtl\n'
            'v 500000 0 -5350064\nv 500064 0 -5350064\n'
            'v 500064 0 -5350000\nv 500000 0 -5350000\n'
            'vt 0 1\nvt 1 1\nvt 1 0\nvt 0 0\n'
            'usemtl ground\nf 1/1 2/2 3/3\nf 1/1 3/3 4/4\n', encoding='utf-8')
        self.config = {'terrainObj': str(self.obj), 'sourceCrs': 'EPSG:32653', 'maxSize': 256}

    def tearDown(self):
        self.tmp.cleanup()

    def test_texture_mapping_preserves_easting_northing_and_uv_orientation(self):
        texture, affine, residual = read_texture_mapping(self.obj)
        self.assertEqual(texture, self.root / 'texture.tif')
        np.testing.assert_allclose(np.array([0, 1, 1]) @ affine, [500000, 5350064], atol=1e-6)
        np.testing.assert_allclose(np.array([1, 0, 1]) @ affine, [500064, 5350000], atol=1e-6)
        self.assertLess(residual, 1e-6)

    def test_gdal_output_location_resolution_alpha_and_north_south(self):
        result = prepare_terrain_image(self.config)
        dataset = gdal.Open(result['file'])
        self.assertLessEqual(max(dataset.RasterXSize, dataset.RasterYSize), 256)
        self.assertEqual(dataset.RasterCount, 4)
        pixels = dataset.ReadAsArray()
        x = dataset.RasterXSize // 2
        self.assertGreater(pixels[0, dataset.RasterYSize // 4, x], 240)
        self.assertGreater(pixels[2, 3 * dataset.RasterYSize // 4, x], 240)
        dataset = None
        corners = result['coordinates']
        expected = Transformer.from_crs(32653, 4326, always_xy=True).transform(500000, 5350064)
        np.testing.assert_allclose(corners[0], expected, atol=0.00002)
        self.assertGreater(corners[0][1], corners[3][1])
        self.assertLess(corners[0][0], corners[1][0])
        self.assertFalse((self.root / 'basemap-3857.tif').exists())
        self.assertTrue((self.root / 'basemap.wld').is_file())

    def test_package_preparation_accepts_terrain_job(self):
        entry, image = prepare_basemap(self.config)
        self.assertEqual(entry['type'], 'image')
        self.assertEqual(entry['path'], 'basemap/image.png')
        self.assertTrue(image.is_file())
        self.assertEqual(len(entry['coordinates']), 4)

    def test_scene_y_elevation_keeps_absolute_height_and_north(self):
        text = self.obj.read_text().replace(' 0 -5350064', ' 50 -5350064').replace(' 0 -5350000', ' 30 -5350000')
        self.obj.write_text(text)
        files = {}
        entry, _ = prepare_basemap(self.config, files)
        dem = entry['elevation']
        self.assertEqual(dem['size'], 2)
        np.testing.assert_allclose(np.fromfile(files[dem['path']], '<f4'), [45, 45, 35, 35], atol=.2)

    def test_complete_zip_contains_terrain_image_and_corners(self):
        shp = self.root / 'shape.shp'
        write_shp(shp, Polygon([(500000, 5350000), (500064, 5350000),
                               (500064, 5350064), (500000, 5350064)]))
        job = {'scene': 'test', 'sourceCrs': 'EPSG:32653', 'basemap': self.config,
               'layers': [{'id': 'layer', 'name': 'Objects', 'objects': [
                   {'id': 'object', 'name': 'Object', 'kind': 'shape', 'shp': str(shp)}]}]}
        output = self.root / 'citymap.zip'
        manifest = build(job, output)
        with zipfile.ZipFile(output) as archive:
            self.assertIsNone(archive.testzip())
            stored = json.loads(archive.read('manifest.json'))
            self.assertEqual(stored['basemap'], manifest['basemap'])
            self.assertEqual(archive.read(stored['basemap']['path']), (self.root / 'basemap.png').read_bytes())
            self.assertNotIn('geotiff', stored['basemap'])
            self.assertNotIn('basemap/terrain.tif', archive.namelist())
            self.assertEqual(len(archive.read(stored['basemap']['elevation']['path'])), 16)
        self.config['includeGeoTiff'] = True
        build(job, output)
        with zipfile.ZipFile(output) as archive:
            stored = json.loads(archive.read('manifest.json'))
            self.assertEqual(stored['basemap']['geotiff'], 'basemap/terrain.tif')
            self.assertEqual(archive.read('basemap/terrain.tif'), (self.root / 'basemap-3857.tif').read_bytes())
        self.assertEqual(manifest['featureCount'], 1)

    def test_texture_path_cannot_escape_export_directory(self):
        (self.root / 'terrain.mtl').write_text('newmtl ground\nmap_Kd ../outside.png\n')
        with self.assertRaisesRegex(ValueError, 'external terrain texture'):
            read_texture_mapping(self.obj)

    def test_non_affine_uv_does_not_silently_misplace_image(self):
        with self.obj.open('a') as target:
            target.write('v 500040 0 -5350032\nvt 0.5 0.5\nf 1/1 2/2 5/5\n')
        with self.assertRaisesRegex(ValueError, 'not affine'):
            read_texture_mapping(self.obj)

    def test_untextured_or_tiled_uv_is_rejected(self):
        text = self.obj.read_text()
        self.obj.write_text(text.replace('vt 0 1', 'vt 0 2'))
        with self.assertRaisesRegex(ValueError, 'tiled'):
            read_texture_mapping(self.obj)
        self.obj.write_text(text.replace('usemtl ground', 'usemtl missing'))
        with self.assertRaisesRegex(ValueError, 'active basemap texture'):
            read_texture_mapping(self.obj)

    def test_native_export_uses_only_named_layer_and_preserves_selection(self):
        outer = self
        class CE:
            scene = object()
            isMapLayer = object()
            def getObjectsFrom(self, *args): return ['terrain', 'other']
            def getName(self, layer): return 'Target' if layer == 'terrain' else 'Other'
            def export(self, layers, settings, interactive):
                outer.assertEqual(layers, ['terrain'])
                outer.assertEqual(settings.values['setTerrainLayers'], 'TERRAIN_ALL_SELECTED')
                outer.assertEqual(settings.values['setTerrainMeshResolution'], [512, 512])
                outer.assertEqual(settings.values['setTextureCoordinates'], 'FIRST')
                outer.assertTrue(settings.values['setCollectTextures'])
                Path(settings.values['setOutputPath'], 'terrain.obj').touch()
        result = export_terrain_basemap(CE(), Settings, {'terrainLayer': 'Target'}, str(self.root), 'EPSG:32653')
        self.assertTrue(Path(result['terrainObj']).is_file())


if __name__ == '__main__':
    unittest.main()
