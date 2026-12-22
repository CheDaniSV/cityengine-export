import copy
import base64
import json
from pathlib import Path
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build_package as package
from osgeo import ogr, osr
from shapely.geometry import Polygon, shape
from shapely import transform


class WebsiteLimits(unittest.TestCase):
    def test_component_sizes_count_chunks_and_distinguish_tiles_from_textures(self):
        from io import BytesIO
        with zipfile.ZipFile(BytesIO(), 'w') as archive:
            for path in ('visuals/a.bin', 'visuals/a_1.bin', 'visuals/a-12-123-456.png',
                         'visuals/b.png', 'photos/c.jpg', 'basemap/terrain.png', 'manifest.json'):
                archive.writestr(path, b'xyz')
            sizes = package.component_sizes(archive.infolist())
            self.assertEqual(set(sizes), {'model3d', 'render2d', 'textures', 'photos', 'basemap', 'metadata'})
            self.assertEqual(sizes['model3d'], dict(files=2, compressedBytes=6, bytes=6))

    def test_size_error_names_limit(self):
        from io import BytesIO
        with zipfile.ZipFile(BytesIO(), 'w') as archive:
            archive.writestr('manifest.json', '{}')
            package.check_limits(archive, {'layers': []}, 512*1024**2)
            with self.assertRaisesRegex(ValueError, 'ZIP.*513.00.*512'):
                package.check_limits(archive, {'layers': []}, 513*1024**2)

    def test_model_file_boundaries(self):
        from visuals import write_model
        from unittest.mock import Mock, patch
        archive = Mock()
        data = bytearray(range(180))
        with patch('visuals.MODEL_FILE_LIMIT', 120):
            model = write_model(archive, 'visuals/a', data, [0, 0], [])
        chunks = [call.args for call in archive.writestr.call_args_list]
        self.assertEqual(model['continuations'], ['visuals/a_1.bin'])
        self.assertEqual([name for name, _ in chunks], [model['path'], *model['continuations']])
        self.assertEqual([len(chunk) for _, chunk in chunks], [120, 60])
        self.assertEqual(b''.join(chunk for _, chunk in chunks), data)


def write_shp(path, polygon):
    driver = ogr.GetDriverByName('ESRI Shapefile')
    dataset = driver.CreateDataSource(str(path))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(32653)
    layer = dataset.CreateLayer('geometry', srs, ogr.wkbPolygon)
    feature = ogr.Feature(layer.GetLayerDefn())
    feature.SetGeometry(ogr.CreateGeometryFromWkt(polygon.wkt))
    layer.CreateFeature(feature)
    dataset = None


def write_obj(path, polygon, offset=0):
    # Triangulated rectangle with both a roof and vertical wall.
    x, y, right, top = polygon.bounds
    coords = [(x + offset, 10, -y), (right + offset, 10, -y),
              (right + offset, 10, -top), (x + offset, 10, -top),
              (x + offset, 0, -y), (right + offset, 0, -y)]
    lines = ['v %s %s %s' % p for p in coords]
    lines += ['f 1 2 3', 'f 1 3 4', 'f 1 5 6', 'f 1 6 2']
    path.write_text('\n'.join(lines), encoding='utf-8')


class PackageTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.polygon = Polygon([(500000, 5350000), (500100, 5350000),
                                (500100, 5350100), (500000, 5350100)],
                               [[(500020, 5350020), (500020, 5350040),
                                 (500040, 5350040), (500040, 5350020)]])
        self.shp = self.root / 'geometry.shp'
        write_shp(self.shp, self.polygon)
        self.job = {'scene': '\u0421\u0446\u0435\u043d\u0430.cej', 'sourceCrs': 'EPSG:32653',
                    'simplifyMeters': 0.05, 'layers': [
                        {'id': 'layer-1', 'name': '\u0417\u0434\u0430\u043d\u0438\u044f',
                         'objects': [{'id': 'obj-1', 'name': 'Building', 'kind': 'shape',
                                      'shp': str(self.shp), 'attributes': {'floors': 4}}]}]}
        self.output = self.root / 'citymap.zip'

    def tearDown(self):
        self.temporary.cleanup()

    def test_cancel_during_zip_check_preserves_existing_output(self):
        from processing import BuildCancelled
        from unittest.mock import patch
        marker = self.root / 'cancel.request'
        self.output.write_bytes(b'previous')
        original = zipfile.ZipExtFile.read

        def cancel(stream, *args):
            marker.touch()
            return original(stream, *args)

        with patch.object(zipfile.ZipExtFile, 'read', cancel), self.assertRaises(BuildCancelled):
            package.build(self.job, self.output, marker)
        self.assertEqual(self.output.read_bytes(), b'previous')
        self.assertEqual(list(self.root.glob('citymap-*.tmp')), [])
        marker.unlink()
        package.build(self.job, self.output, marker)
        self.assertTrue(zipfile.is_zipfile(self.output))

    def test_shared_card(self):
        from PIL import Image
        from export_cityengine import read_cards, public_building, collect_attributes, CARD_LAYER
        from unittest.mock import Mock
        folder = self.root / 'images/cards'
        folder.mkdir(parents=True)
        Image.new('RGB', (12, 12), 'red').save(folder / 'one.jpg')
        attrs = {'name': 'Complex', 'card_id': 'C-1', 'ЭТАП': '1', 'ПОДЭТАП': '1.2',
                 'image_1': 'one.jpg', 'Площадь_ГНС': '101 м²', 'Инвестор': 'City',
                 'secret': 'private'}
        ce = Mock()
        ce.getName.side_effect = lambda obj: obj
        ce.getOID.side_effect = lambda obj: obj
        ce.getObjectsFrom.return_value = ['master']
        ce.getAttributeList.return_value = list(attrs)
        ce.getAttribute.side_effect = lambda obj, k: attrs[k]
        cards, layers = read_cards(ce, [CARD_LAYER, 'buildings'])
        self.assertEqual(layers, ['buildings'])
        self.assertEqual(cards['C-1']['sections'][0]['items'][0]['value'], '101 м²')
        self.assertNotIn('private', json.dumps(cards))
        building = {'attributes': {}}
        collect_attributes(ce, 'building', [], building, '1', [])
        self.assertEqual(building['attributes'], {'card_id': 'C-1'})
        self.assertEqual(public_building(attrs), {'card_id': 'C-1', 'name': 'Complex'})
        self.job['projectRoot'] = str(self.root)
        self.job['cards'] = list(cards.values())
        self.job['layers'][0]['objects'][0]['attributes'].update(building['attributes'])
        result = package.build(self.job, self.output)
        with zipfile.ZipFile(self.output) as z:
            self.assertIn(result['cards'][0]['images'][0], z.namelist())
        ce.getObjectsFrom.return_value = ['master', 'duplicate']
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            read_cards(ce, [CARD_LAYER])

    def test_card_photos(self):
        from PIL import Image
        from export_cityengine import collect_attributes
        from unittest.mock import Mock
        folder = self.root / 'images'
        folder.mkdir()
        first = folder / 'фасад.jpg'
        Image.new('RGB', (3000, 100), 'red').save(first)
        Image.new('RGBA', (30, 20), 'blue').save(folder / 'plan.png')
        (folder / 'bad.jpg').write_bytes(b'broken')
        values = {'image_10':'images/plan.png', 'image_2':'images/фасад.jpg',
                  'image_3':'images/absent.jpg', 'image_4':'images/../outside.jpg',
                  'image_5':'images/bad.jpg', 'image_6':str(first), 'image_7':'images/фасад.jpg'}
        ce = Mock()
        ce.getAttributeList.return_value = list(values)
        ce.getAttribute.side_effect = lambda obj, key: values[key]
        self.job['projectRoot'] = str(self.root)
        item = self.job['layers'][0]['objects'][0]
        collect_attributes(ce, None, [], item, 'layer-1', [])
        def export():
            manifest = package.build(self.job, self.output)
            self.assertEqual(manifest['attributeWarningCount'], 4)
            with zipfile.ZipFile(self.output) as z:
                p = json.loads(z.read(manifest['layers'][0]['path']))['features'][0]['properties']
                self.assertEqual(p['attributes'], {'floors':4})
                a, b, c = p['images']
                self.assertEqual(a, b)
                self.assertTrue(c.endswith('.png'))
                self.assertEqual(len([s for s in z.namelist() if s.startswith('photos/')]), 2)
                self.assertEqual(Image.open(package.io.BytesIO(z.read(a))).width, 2560)
                return a
        old = export()
        Image.new('RGB', (3000, 100), 'green').save(first)
        self.assertNotEqual(export(), old)

    def test_card_paths_relative_to_cards_and_legacy_paths(self):
        from PIL import Image
        cards = self.root / 'images' / 'cards'
        (cards / '3.5').mkdir(parents=True)
        (self.root / 'photos').mkdir()
        # QGIS Pillow cannot encode WebP. Use a 12x12 blue WebP fixture.
        (cards / '3.5' / 'двор.webp').write_bytes(base64.b64decode(
            'UklGRjoAAABXRUJQVlA4IC4AAACQAQCdASoMAAwAAUAmJaACdLoAA5gA/vtV4/+lwf/S4P/pcH/pcH8bss4bpAAA'))
        for path, color in [(cards / 'front.jpg', 'red'),
                            (self.root / 'photos' / 'plan.png', 'green'),
                            (self.root / 'images' / 'outside.jpg', 'black')]:
            Image.new('RGB', (12, 12), color).save(path)
        paths = ['front.jpg', '3.5/двор.webp', r'3.5\двор.webp', 'images/cards/front.jpg',
                 'photos/plan.png', 'outside.jpg', '../outside.jpg', '/front.jpg', 'C:front.jpg']
        self.job['projectRoot'] = str(self.root)
        item = self.job['layers'][0]['objects'][0]
        item['photos'] = [('image_%d' % i, name) for i, name in enumerate(paths, 1)]
        manifest = package.build(self.job, self.output)
        self.assertEqual(manifest['attributeWarningCount'], 4)
        with zipfile.ZipFile(self.output) as z:
            p = json.loads(z.read(manifest['layers'][0]['path']))['features'][0]['properties']
            front, yard, windows_yard, legacy_front, plan = p['images']
            self.assertEqual(front, legacy_front)
            self.assertEqual(yard, windows_yard)
            self.assertEqual(len({front, yard, plan}), 3)

    def test_roundtrip_preserves_hole_attributes_and_location(self):
        manifest = package.build(self.job, self.output)
        with zipfile.ZipFile(self.output) as archive:
            data = json.loads(archive.read(manifest['layers'][0]['path']))
            self.assertEqual(archive.testzip(), None)
        feature = data['features'][0]
        self.assertEqual(feature['properties']['attributes']['floors'], 4)
        geo = shape(feature['geometry'])
        self.assertEqual(len(geo.interiors), 1)
        self.assertAlmostEqual(geo.bounds[0], 135, places=6)
        self.assertTrue(48 < geo.centroid.y < 49)
        back = package.Transformer.from_crs(4326, 32653, always_xy=True)
        restored = transform(geo, lambda c: package.np.column_stack(back.transform(c[:, 0], c[:, 1])))
        self.assertLess(self.polygon.symmetric_difference(restored).area, 0.01)

    def test_duplicate_names_and_rename_keep_separate_ids(self):
        display = dict(id="group-a", title="Здания", label="Дом")
        self.job['layers'][0]['display'] = display
        layer2 = copy.deepcopy(self.job['layers'][0])
        layer2['id'] = 'layer-2'
        self.job['layers'].append(layer2)
        first = package.build(self.job, self.output)
        self.assertEqual([layer['display'] for layer in first['layers']], [display, display])
        self.assertNotEqual(first['layers'][0]['path'], first['layers'][1]['path'])
        self.job['layers'][0]['name'] = 'Renamed'
        self.job['layers'].pop()
        second = package.build(self.job, self.output)
        self.assertEqual(first['layers'][0]['path'], second['layers'][0]['path'])
        with zipfile.ZipFile(self.output) as archive:
            self.assertNotIn(first['layers'][1]['path'], archive.namelist())

    def test_bad_crs_preserves_previous_package(self):
        package.build(self.job, self.output)
        previous = self.output.read_bytes()
        self.job['sourceCrs'] = 'EPSG:32652'
        with self.assertRaisesRegex(ValueError, 'CRS differs'):
            package.build(self.job, self.output)
        self.assertEqual(previous, self.output.read_bytes())

    def test_cache_corruption_and_unavailable_database(self):
        from processing import Processing
        import sqlite3
        cache = Processing({}, self.output)
        try:
            self.assertEqual(cache.cached('test', b'k', lambda: b'ok'), b'ok')
        finally:
            cache.close()
        db = self.root / '.citymap-cache' / 'data.sqlite'
        connection = sqlite3.connect(db)
        try:
            connection.execute('UPDATE cache SET value=?', (b'bad',))
            connection.commit()
        finally:
            connection.close()
        cache = Processing({}, self.output)
        try:
            self.assertEqual(cache.cached('test', b'k', lambda: b'fresh'), b'fresh')
        finally:
            cache.close()
        db.write_bytes(b'broken database')
        self.assertEqual(package.build(self.job, self.output)['featureCount'], 1)

    def test_single_obj_read_and_changed_height(self):
        from unittest.mock import patch
        obj = self.root / 'flat.obj'
        obj.write_text('v 500000 0 -5350000\nv 500010 0 -5350000\n'
                       'v 500010 0 -5350010\nf -3 -2 -1\n')
        rect = Polygon([(500000, 5350000), (500010, 5350000),
                        (500010, 5350010), (500000, 5350010)])
        write_shp(self.root / 'ref.shp', rect)
        write_obj(self.root / 'ref.obj', rect)
        self.job['calibration'] = dict(shp=str(self.root / 'ref.shp'), obj=[str(self.root / 'ref.obj')])
        layer = self.job['layers'][0]
        layer['components'] = dict(geometry='on', shadows='on', model3d='hidden')
        item = layer['objects'][0]
        item.update(obj=[str(obj)], shadowHeight=3)
        areas = []
        for height in (3, 10):
            item['shadowHeight'] = height
            with patch('builtins.open', wraps=open) as opened, \
                    patch.object(Path, 'open', autospec=True, side_effect=Path.open) as path_open:
                result = package.build(self.job, self.output)
                reads = [call for call in opened.call_args_list + path_open.call_args_list
                         if call.args and str(call.args[0]) == str(obj)]
                self.assertEqual(len(reads), 1)
            path = result['layers'][0]['components']['shadows']['path']
            with zipfile.ZipFile(self.output) as z:
                areas.append(shape(json.loads(z.read(path))).area)
        self.assertGreater(areas[1], areas[0])

    def test_boulevard_preserves_render_and_changes_only_outline(self):
        from unittest.mock import patch
        from processing import Processing
        rect = Polygon([(500000, 5350000), (500012, 5350000), (500012, 5350012), (500000, 5350012)])
        path = self.root / 'trees.obj'
        write_obj(path, rect)
        write_shp(self.root / 'reference.shp', rect)
        self.job['calibration'] = dict(shp=str(self.root/'reference.shp'), obj=[str(path)])
        layer = self.job['layers'][0]
        layer.update(components=dict(geometry='on', shadows='omit', render2d='on', model3d='omit'),
                     maxZoom2d=19)
        tree = dict(id='tree', name='Lot', kind='model', obj=[str(path)])
        layer['objects'] = [tree]
        def render():
            package.build(self.job, self.output)
            with zipfile.ZipFile(self.output) as z:
                return {n:z.read(n) for n in z.namelist() if n.endswith('.webp')}
        original = render()
        self.assertTrue(original)
        tree['boulevardRing'] = list(rect.buffer(-1).exterior.coords)
        self.assertEqual(original, render())
        profile = json.loads(self.output.with_suffix('.profile.json').read_bytes())
        self.assertEqual(profile['cache']['boulevardOutlines'], 1)
        self.assertGreater(profile['cache']['tileWebp85Hits'], 0)
        self.assertTrue(package.read_obj_projection([path], ring=[[0,0],[1,1],[0,1]]).equals(rect))
        cache = Processing({}, self.output)
        try:
            self.assertTrue(package.read_obj_projection([path], cache).equals(rect))
            with patch.object(package, 'union_triangles', side_effect=AssertionError):
                self.assertTrue(package.read_obj_projection([path], cache).equals(rect))
            write_obj(path, rect, offset=1)
            self.assertFalse(package.read_obj_projection([path], cache).equals(rect))
        finally:
            cache.close()

    def test_parallel_cache_and_texture_change(self):
        from PIL import Image
        from unittest.mock import patch
        rect = Polygon([(500000, 5350000), (500012, 5350000),
                        (500012, 5350012), (500000, 5350012)])
        write_shp(self.root / 'reference.shp', rect)
        write_obj(self.root / 'reference.obj', rect)
        self.job['calibration'] = dict(shp=str(self.root / 'reference.shp'),
                                       obj=[str(self.root / 'reference.obj')])
        layer = self.job['layers'][0]
        layer['components'] = dict(geometry='hidden', shadows='on', render2d='on', model3d='hidden')
        layer['objects'] = []
        (self.root / 'paint.mtl').write_text('newmtl paint\nmap_Kd paint.png\n')
        texture = self.root / 'paint.png'
        Image.new('RGB', (4, 4), 'red').save(texture)
        for i in range(3):
            obj = self.root / f'{i}.obj'
            write_obj(obj, rect, offset=i*35)
            obj.write_text('mtllib paint.mtl\nusemtl paint\n' + obj.read_text())
            layer['objects'].append(dict(id=str(i), name='test', obj=[str(obj)], kind='model'))

        def run(workers=3, cache=True):
            manifest = package.build(dict(self.job, workers=workers, cache=cache), self.output)
            manifest.pop('createdAt')
            with zipfile.ZipFile(self.output) as z:
                files = {path: z.read(path) for path in z.namelist() if path != 'manifest.json'}
            return manifest, files

        expected = run(1, False)
        texture_path = expected[0]['layers'][0]['components']['model3d']['parts'][0]['texture']
        self.assertTrue(texture_path.endswith('.webp'))
        self.assertEqual(expected[1][texture_path][8:12], b'WEBP')
        self.assertEqual(expected, run())
        with patch('build_package.union_triangles', wraps=package.union_triangles) as project, \
                patch('visuals.projected_shadow', side_effect=AssertionError), \
                patch('visuals.paint', side_effect=AssertionError):
            self.assertEqual(expected, run())
            self.assertEqual(project.call_count, 1)  # Calibration is always repeated.
        profile = json.loads(self.output.with_suffix('.profile.json').read_text())
        self.assertEqual(profile['cache']['shadowHits'], 3)
        self.assertGreater(profile['cache']['tileHits'], 0)
        Image.new('RGB', (4, 4), 'blue').save(texture)
        changed = run()
        self.assertEqual(changed, run(1, False))
        self.assertTrue(any('-21-' in k and changed[1][k] != v for k, v in expected[1].items()))
        write_obj(self.root / '0.obj', rect, offset=2)
        self.assertEqual(run(), run(1, False))
        previous = self.output.read_bytes()
        (self.root / '1.obj').write_text('v 0 0 0\nf 1 2 3')
        with self.assertRaisesRegex(ValueError, 'Invalid OBJ vertex index'):
            run()
        self.assertEqual(previous, self.output.read_bytes())

    def test_bridge_separate_from_raster_roads(self):
        from export_cityengine import split_3d_layer
        rectangle = Polygon(self.polygon.exterior)
        write_shp(self.root / 'reference.shp', rectangle)
        obj = self.root / 'geometry.obj'
        write_obj(obj, rectangle)
        self.job['calibration'] = {'shp': str(self.root / 'reference.shp'), 'obj': [str(obj)]}
        layer = self.job['layers'][0]
        layer.update(name='Street Network', maxZoom2d=19, visible=True,
                     components=dict(geometry='omit', shadows='omit', model3d='omit', render2d='on'))
        road = layer['objects'][0]
        road.update(kind='model', obj=[str(obj)])
        self.assertEqual(split_3d_layer(layer), [layer])
        bridge = dict(road, id='bridge', always3d=True)
        layer['objects'].append(bridge)
        self.job['layers'] = split_3d_layer(layer)
        roads, models = package.build(self.job, self.output)['layers']
        self.assertEqual(list(roads['components']), ['render2d'])
        self.assertEqual(list(models['components']), ['model3d'])
        self.assertTrue(models['components']['model3d']['visible'])
        self.assertEqual(models['components']['model3d']['parts'][0]['owners'], [[12, 0]])
        with zipfile.ZipFile(self.output) as archive:
            for result, oid in [(roads, 'obj-1'), (models, 'bridge')]:
                features = json.loads(archive.read(result['path']))['features']
                self.assertEqual([f['id'] for f in features], [oid])
                self.assertEqual(features[0]['properties']['layerId'], result['id'])
        only, = split_3d_layer(dict(layer, objects=[bridge]))
        self.assertEqual(only['id'], models['id'])

    def test_component_subsets(self):
        rectangle = Polygon(self.polygon.exterior)
        write_shp(self.root / 'reference.shp', rectangle)
        obj = self.root / 'geometry.obj'
        write_obj(obj, rectangle)
        obj.write_text(obj.read_text().replace(' 10 -', ' 47 -').replace(' 0 -', ' 37 -'))
        self.job['calibration'] = {'shp': str(self.root / 'reference.shp'), 'obj': [str(obj)]}
        layer = self.job['layers'][0]
        layer['objects'][0].update(kind='model', obj=[str(obj)])
        keys = ['geometry', 'shadows', 'render2d', 'model3d']
        layer['maxZoom2d'] = 19
        for key in keys:
            with self.subTest(key=key):
                layer['components'] = {k: 'hidden' if k == key else 'omit' for k in keys}
                result = package.build(self.job, self.output)['layers'][0]
                self.assertEqual(list(result['components']), [key])
                component = result['components'][key]
                self.assertFalse(component['visible'])
                with zipfile.ZipFile(self.output) as archive:
                    feature = json.loads(archive.read(result['path']))['features'][0]
                    self.assertEqual(feature['geometry'] is not None, key == 'geometry')
                    assets = [s for s in archive.namelist() if s.startswith('visuals/')]
                    if key != 'render2d':
                        self.assertEqual(assets, [] if key == 'geometry' else [component['path']])
                    if key == 'model3d':
                        self.assertEqual(component['baseElevation'], 37)
                        self.assertEqual(component['parts'][0]['owners'], [[12, 0]])
                        self.assertEqual(len(archive.read(component['path'])), 12 * 20)
                    if key == 'render2d':
                        self.assertEqual(component['maxZoom'], 19)
                        self.assertGreater(len(assets), 1)
                        self.assertTrue(all(path.startswith(component['tiles'] + '-') for path in assets))
                        self.assertTrue(all(path.endswith('.webp') and archive.read(path)[8:12] == b'WEBP'
                                            for path in assets))
                    if key == 'shadows':
                        self.assertGreater(shape(json.loads(archive.read(component['path']))).area, 0)

    def test_textured_mesh_tolerance_and_border(self):
        try:
            from _vendor import almeshopt
        except ImportError:
            self.skipTest('Run install_meshoptimizer.cmd to test 3D simplification')
        import numpy as np
        from model_simplification import simplify
        x, y = np.meshgrid(np.arange(20), np.arange(20))
        z = .15 * np.random.default_rng(42).normal(size=x.shape)
        vertices = np.stack([x, y, z, x/20, y/20], axis=-1).reshape(-1, 5).astype('f')
        start = np.arange(400).reshape(20, 20)[:-1, :-1].ravel()
        data = vertices[(start[:, None] + [0, 1, 20, 20, 1, 21]).ravel()]
        strict = simplify(data, 25, .01, True)
        loose = simplify(data, 25, 1, True)
        self.assertLess(len(loose), len(strict))
        border = vertices[((x == 0) | (x == 19) | (y == 0) | (y == 19)).ravel()]
        self.assertTrue(set(map(tuple, border)) <= set(map(tuple, loose)) <= set(map(tuple, vertices)))

    def test_model_reduction_preserves_other_components_and_owners(self):
        try:
            from _vendor import almeshopt
        except ImportError:
            self.skipTest('Run install_meshoptimizer.cmd to test 3D simplification')
        rectangle = Polygon(self.polygon.exterior)
        write_shp(self.root / 'reference.shp', rectangle)
        obj = self.root / 'grid.obj'
        lines = [f'v {500000+x*10} 10 {-5350000-y*10}' for y in range(11) for x in range(11)]
        for y in range(10):
            for x in range(10):
                i = 1 + x + 11*y
                lines.extend([f'f {i} {i+1} {i+11}', f'f {i+11} {i+1} {i+12}'])
        obj.write_text('\n'.join(lines))
        self.job['calibration'] = {'shp': str(self.root / 'reference.shp'), 'obj': [str(obj)]}
        layer = self.job['layers'][0]
        layer['components'] = dict.fromkeys(['model3d', 'render2d', 'geometry', 'shadows'], 'on')
        layer['objects'][0].update(kind='model', obj=[str(obj)], shadowHeight=10)
        layer['objects'].append(dict(layer['objects'][0], id='other'))

        def build():
            result = package.build(self.job, self.output)['layers'][0]
            model = result['components']['model3d']
            with zipfile.ZipFile(self.output) as archive:
                others = {p: archive.read(p) for p in archive.namelist()
                          if p.startswith(('visuals/', 'layers/')) and p != model['path']}
                report = json.loads(archive.read('export-report.json'))
                stats = report['modelSimplification'][0]
                sizes = report['layerSizes'][0]['components']
                self.assertEqual(set(sizes), {'model3d', 'geojson', 'render2d', 'shadows'})
                info = archive.getinfo(model['path'])
                self.assertEqual(sizes['model3d'], dict(files=1, bytes=info.file_size,
                                                         compressedBytes=info.compress_size))
                part = model['parts'][0]
                self.assertEqual(len(archive.read(model['path'])), part['count'] * 20)
                self.assertEqual(part['count'], stats['after'] * 3)
                self.assertEqual(stats['before'], 400)
                return others, part['owners']

        original, owners = build()
        self.assertEqual(owners, [[600, 0], [600, 1]])
        layer['simplification'] = dict(percent=50, errorCm=5)
        reduced, owners = build()
        self.assertEqual(original, reduced)
        self.assertEqual([i for count, i in owners], [0, 1])
        self.assertTrue(all(0 < count < 600 and count % 3 == 0 for count, i in owners))

    def test_model_owners_share_material(self):
        rectangle = Polygon(self.polygon.exterior)
        write_shp(self.root / 'reference.shp', rectangle)
        obj = self.root / 'geometry.obj'
        write_obj(obj, rectangle)
        self.job['calibration'] = {'shp': str(self.root / 'reference.shp'), 'obj': [str(obj)]}
        layer = self.job['layers'][0]
        layer['components'] = {'model3d': 'on'}
        layer['objects'][0].update(kind='model', obj=[str(obj)])
        layer['objects'].append(dict(layer['objects'][0], id='other'))
        result = package.build(self.job, self.output)['layers'][0]
        part = result['components']['model3d']['parts'][0]
        self.assertEqual(part['owners'], [[12, 0], [12, 1]])

    def test_model_projection_and_calibration(self):
        rectangle = Polygon(self.polygon.exterior)
        write_shp(self.root / 'reference.shp', rectangle)
        obj = self.root / 'geometry.obj'
        write_obj(obj, rectangle)
        self.job['calibration'] = {'shp': str(self.root / 'reference.shp'), 'obj': [str(obj)]}
        self.job['layers'][0]['objects'][0].update(kind='model', obj=[str(obj)])
        result = package.build(self.job, self.output)
        self.assertEqual(result['featureCount'], 1)
        self.assertAlmostEqual(package.read_obj_projection([obj]).area, 10000)
        write_obj(obj, rectangle, offset=100)
        with self.assertRaisesRegex(ValueError, 'georeferencing check failed'):
            package.build(self.job, self.output)

    def test_native_calibration_uses_recorded_scene_crs_when_prj_omitted(self):
        rectangle = Polygon(self.polygon.exterior)
        reference = self.root / 'native.shp'
        write_shp(reference, rectangle)
        reference.with_suffix('.prj').unlink()
        obj = self.root / 'native.obj'
        write_obj(obj, rectangle)
        crs = package.CRS.from_epsg(32653)
        with self.assertRaisesRegex(ValueError, 'no CRS'):
            package.read_shp(reference, crs)
        package.verify_calibration({'shp': str(reference), 'obj': [str(obj)]}, crs)

    def test_batch_shape_obj_retains_shape_metadata(self):
        rectangle = Polygon(self.polygon.exterior)
        reference = self.root / 'reference.shp'
        write_shp(reference, rectangle)
        obj = self.root / 'geometry.obj'
        write_obj(obj, rectangle)
        self.job['calibration'] = {'shp': str(reference), 'obj': [str(obj)]}
        item = self.job['layers'][0]['objects'][0]
        item.pop('shp')
        item['obj'] = [str(obj)]
        result = package.build(self.job, self.output)
        with zipfile.ZipFile(self.output) as archive:
            data = json.loads(archive.read(result['layers'][0]['path']))
        self.assertEqual(data['features'][0]['properties']['geometrySource'], 'shape')
        self.assertEqual(data['features'][0]['id'], 'obj-1')

    def test_model_projection_preserves_courtyard(self):
        obj = self.root / 'courtyard.obj'
        # Four strips around an empty square, each represented by two triangles.
        vertices, faces = [], []
        for x1, y1, x2, y2 in [(0, 0, 10, 2), (0, 8, 10, 10), (0, 2, 2, 8), (8, 2, 10, 8)]:
            base = len(vertices) + 1
            vertices.extend([(x1, 5, -y1), (x2, 5, -y1), (x2, 5, -y2), (x1, 5, -y2)])
            faces.extend([(base, base + 1, base + 2), (base, base + 2, base + 3)])
        obj.write_text('\n'.join(['v %s %s %s' % v for v in vertices] +
                                 ['f %s %s %s' % f for f in faces]), encoding='utf-8')
        footprint = package.read_obj_projection([obj])
        self.assertEqual(footprint.area, 64)
        self.assertEqual(len(footprint.interiors), 1)

    def test_nontriangulated_mesh_is_rejected(self):
        obj = self.root / 'bad.obj'
        obj.write_text('v 0 0 0\nv 1 0 0\nv 1 0 -1\nv 0 0 -1\nf 1 2 3 4\n')
        with self.assertRaisesRegex(ValueError, 'triangulated'):
            package.read_obj_projection([obj])

    def test_native_two_vertex_face_is_empty_not_a_polygon(self):
        obj = self.root / 'edge.obj'
        obj.write_text('v 500000 0 -5350000\nv 500010 0 -5350010\nf 1 2\n')
        with self.assertRaises(package.EmptyFootprint):
            package.read_obj_projection([obj])

    def test_duplicate_ids_rejected(self):
        self.job['layers'].append(copy.deepcopy(self.job['layers'][0]))
        with self.assertRaisesRegex(ValueError, 'Duplicate layer ID'):
            package.build(self.job, self.output)
        self.assertFalse(self.output.exists())

    def test_basemap_requires_valid_georeferencing(self):
        self.job['basemap'] = {'file': 'missing.png', 'coordinates': [[0, 0]] * 4}
        with self.assertRaisesRegex(ValueError, 'invalid quadrilateral'):
            package.build(self.job, self.output)

    def test_skipped_objects_are_visible_in_zip_report_and_manifest(self):
        warning = {'id': 'empty-1', 'name': 'Empty', 'layerId': 'layer-1',
                   'code': 'empty_geometry_after_cleanup', 'reason': 'Native mesh cleanup failed'}
        self.job['skippedObjects'] = [warning]
        manifest = package.build(self.job, self.output)
        self.assertEqual(manifest['exportStatus'], 'with_skips')
        self.assertEqual(manifest['skippedObjects'], [warning])
        with zipfile.ZipFile(self.output) as archive:
            report = json.loads(archive.read(manifest['report']))
        self.assertEqual(report['exportedObjects'], 1)
        self.assertEqual(report['skippedObjectCount'], 1)
        self.assertEqual(report['skippedObjects'][0]['id'], 'empty-1')

    def test_shape_fallback_is_reported_as_exported_not_skipped(self):
        item = self.job['layers'][0]['objects'][0]
        item['fallback'] = {'id': item['id'], 'name': item['name'],
                            'code': 'no_rule_file_shape_fallback', 'reason': 'No rule file'}
        manifest = package.build(self.job, self.output)
        self.assertEqual(manifest['exportStatus'], 'with_fallbacks')
        with zipfile.ZipFile(self.output) as archive:
            report = json.loads(archive.read(manifest['report']))
        self.assertEqual(report['exportedObjects'], 1)
        self.assertEqual(report['skippedObjectCount'], 0)
        self.assertEqual(report['fallbackObjectCount'], 1)
        self.assertEqual(report['fallbackObjects'][0]['layerId'], 'layer-1')

    def test_attribute_warnings_keep_geometry_and_are_reported(self):
        warning = {'id': 'obj-1', 'attribute': 'name', 'code': 'unsupported_attribute_value'}
        self.job['attributeWarnings'] = [warning]
        manifest = package.build(self.job, self.output)
        self.assertEqual(manifest['attributeWarningCount'], 1)
        self.assertEqual(manifest['exportStatus'], 'with_attribute_warnings')
        with zipfile.ZipFile(self.output) as archive:
            report = json.loads(archive.read(manifest['report']))
            data = json.loads(archive.read(manifest['layers'][0]['path']))
        self.assertEqual(report['attributeWarnings'], [warning])
        self.assertEqual(len(data['features']), 1)

    def test_basemap_is_embedded_with_coordinates(self):
        image = self.root / 'satellite.png'
        image.write_bytes(base64.b64decode(
            'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a9X8AAAAASUVORK5CYII='))
        corners = [[135, 49], [136, 49], [136, 48], [135, 48]]
        self.job['basemap'] = {'file': str(image), 'coordinates': corners}
        manifest = package.build(self.job, self.output)
        with zipfile.ZipFile(self.output) as archive:
            self.assertEqual(archive.read(manifest['basemap']['path']), image.read_bytes())
        self.assertEqual(manifest['basemap']['coordinates'], corners)


if __name__ == '__main__':
    unittest.main()
