"""Build the portable ZIP outside CityEngine using the QGIS Python environment."""
from __future__ import annotations

import argparse
from collections import defaultdict
from time import perf_counter
from datetime import datetime, timezone
import hashlib
import io
import json
import math
import os
from pathlib import Path
import tempfile
import zipfile

# Keep the DLL directory handle alive on Windows/Python >= 3.8.
_dll_handle = None
if os.name == 'nt' and hasattr(os, 'add_dll_directory'):
    import sys
    _dll_handle = os.add_dll_directory(str(Path(sys.executable).parent))

import numpy as np
from osgeo import ogr, gdal
from PIL import Image, ImageOps
from pyproj import CRS, Transformer
from shapely import make_valid, polygons, union_all, transform, segmentize, from_wkb
from shapely.geometry import shape, mapping, Polygon, MultiPolygon
from shapely.geometry.polygon import orient

ogr.UseExceptions()


class EmptyFootprint(ValueError):
    pass


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')


def polygonal(geometry):
    if not geometry.is_valid:
        geometry = make_valid(geometry)
    if isinstance(geometry, (Polygon, MultiPolygon)):
        result = geometry
    else:
        parts = []
        for g in getattr(geometry, 'geoms', []):
            if isinstance(g, Polygon):
                parts.append(g)
            elif isinstance(g, MultiPolygon):
                parts.extend(g.geoms)
        result = union_all(parts)
    if result.is_empty or result.area <= 0 or not isinstance(result, (Polygon, MultiPolygon)):
        raise ValueError('Object has no non-zero polygon footprint.')
    return result


def read_shp(path, expected_crs, native_scene_export=False):
    dataset = ogr.Open(str(path))
    if dataset is None:
        raise ValueError('Cannot open shapefile: ' + str(path))
    layer = dataset.GetLayer(0)
    spatial_ref = layer.GetSpatialRef()
    if spatial_ref is None and not native_scene_export:
        raise ValueError('Native SHP has no CRS (.prj missing): ' + str(path))
    if spatial_ref is not None:
        actual_crs = CRS.from_wkt(spatial_ref.ExportToWkt())
        if not actual_crs.equals(expected_crs, ignore_axis_order=True):
            raise ValueError('SHP CRS differs from scene/sourceCrs; refusing to guess: ' + str(path))
    else:
        print('Native calibration SHP has no PRJ; using recorded scene CRS: ' + expected_crs.to_string(), flush=True)
    parts = []
    for feature in layer:
        native = feature.GetGeometryRef()
        if native is None:
            raise ValueError('Null geometry in ' + str(path))
        native.FlattenTo2D()
        parts.append(shape(json.loads(native.ExportToJson())))
    dataset = None
    return polygonal(union_all(parts))


def read_obj_projection(paths, processing=None, meshes=None, with_materials=False, ring=None):
    """Read only the triangulated v/f subset emitted by our native OBJ settings.

    We deliberately reject ngons rather than invent a fan that could fill holes.
    CityEngine uses meters, Y-up: easting=X, northing=-Z, offsets disabled.
    This convention is checked against a native SHP before any model is packed.
    """
    if meshes is None and processing and processing.db is not None:
        # A geometry-only cache hit needs no parsing of OBJ vertices or faces.
        key = hashlib.sha256()
        for path in paths:
            with open(path, 'rb') as source:
                digest = hashlib.sha256()
                for block in iter(lambda: source.read(1024*1024), b''):
                    digest.update(block)
                key.update(digest.digest())
        return from_wkb(processing.cached('objOutline', key.digest(),
                                         lambda: read_obj_projection(paths).wkb))
    chunks = []
    sources = []
    digest = hashlib.sha256()

    def collect(triangles):
        data = np.asarray(triangles, dtype=float)[:, :, :2].copy()
        digest.update(len(data).to_bytes(4, 'little'))
        digest.update(data)
        chunks.append(data)

    for path in paths:
        vertices = []
        triangles = []
        uv, libraries, name = [], [], ''
        groups = defaultdict(list)
        with open(path, encoding='utf-8-sig', errors='strict') as source:
            for line_number, line in enumerate(source, 1):
                fields = line.split('#', 1)[0].split()
                if not fields:
                    continue
                if fields[0] == 'v':
                    if len(fields) != 4:
                        raise ValueError(f'Unsupported OBJ vertex at {path}:{line_number}')
                    xyz = [float(v) for v in fields[1:]]
                    if not all(math.isfinite(v) for v in xyz):
                        raise ValueError('Non-finite OBJ vertex')
                    vertices.append((xyz[0], -xyz[2], xyz[1]))
                elif fields[0] == 'vt' and with_materials:
                    uv.append(tuple(map(float, fields[1:3])))
                elif fields[0] in ('mtllib', 'usemtl') and with_materials and len(fields) > 1:
                    value = line.partition('#')[0].strip().split(None, 1)[1]
                    if fields[0] == 'mtllib':
                        libraries.append(value)
                    else:
                        name = value
                elif fields[0] == 'f':
                    if len(fields) > 4:
                        raise ValueError(f'OBJ must be triangulated: {path}:{line_number}')
                    face = []
                    for field in fields[1:]:
                        indices = field.split('/')
                        index = int(indices[0])
                        if index == 0 or index > len(vertices) or index < -len(vertices):
                            raise ValueError('Invalid OBJ vertex index')
                        face.append(vertices[index - 1 if index > 0 else index])
                        if meshes is not None and len(fields) == 4:
                            t = int(indices[1]) if with_materials and len(indices) > 1 and indices[1] else 0
                            tex = uv[t - 1 if t > 0 else t] if t else (0, 0)
                            groups[name].append(face[-1] + tex)
                    if len(face) < 3:
                        continue  # Native exporter can emit f 1 2 for a collapsed edge.
                    triangles.append(face)
                    if len(triangles) >= 10000:
                        collect(triangles)
                        triangles = []
        if triangles:
            collect(triangles)
        if meshes is not None:
            sources.append((Path(path), libraries, groups))

    # The lot owns the selection polygon, while tile_index still sees every
    # original triangle (including foliage outside the start-shape boundary).
    lot = Polygon(ring) if ring and len(ring) >= 3 else None
    if lot is not None and lot.is_valid and lot.area > 0 and chunks:
        x0, y0, x1, y1 = lot.bounds
        if not any(np.any(((chunk[:, :, 0].max(axis=1) >= x0) & (chunk[:, :, 0].min(axis=1) <= x1) &
                           (chunk[:, :, 1].max(axis=1) >= y0) & (chunk[:, :, 1].min(axis=1) <= y1))
                          & (triangle_areas(chunk) > 1e-10)) for chunk in chunks):
            lot = None
    else:
        lot = None

    def project():
        merged = union_all([union_triangles(chunk) for chunk in chunks])
        if merged.is_empty or merged.area <= 0:
            raise EmptyFootprint('OBJ has no non-zero area in top view')
        return polygonal(merged)

    if lot is not None:
        footprint = lot
        if processing:
            with processing.lock:
                processing.stats['boulevardOutlines'] += 1
    elif processing:
        with processing.measure('projectionWorker'):
            footprint = from_wkb(processing.cached('footprint', digest.digest(), lambda: project().wkb))
    else:
        footprint = project()
    if meshes is not None:
        from visuals import mesh
        for source in sources:
            meshes.extend(mesh(*source))
    return footprint


def triangle_areas(data):
    """Twice the projected area. Vertical faces collapse into lines."""
    a = data[:, 1] - data[:, 0]
    b = data[:, 2] - data[:, 0]
    return np.abs(a[:, 0] * b[:, 1] - a[:, 1] * b[:, 0])


def union_triangles(triangles):
    data = np.asarray(triangles, dtype=float)
    return union_all(polygons(data[triangle_areas(data) > 1e-10]))


def verify_calibration(calibration, crs):
    # This file was just exported from the same scene as the OBJ; CityEngine
    # 2025.0 may omit its PRJ. The job records the scene CRS via the native API.
    native = read_shp(calibration['shp'], crs, native_scene_export=True)
    projected = read_obj_projection(calibration['obj'])
    bounds_delta = max(abs(a - b) for a, b in zip(native.bounds, projected.bounds))
    difference = native.symmetric_difference(projected).area
    if bounds_delta > 0.02 or difference > max(0.01, native.length * 0.005):
        raise ValueError('OBJ/SHP georeferencing check failed: bounds delta %.4f m, area delta %.4f m2. '
                         'Check scene CRS, offsets and axis convention.' % (bounds_delta, difference))


def wgs84_geometry(geometry, converter, repairs=None):
    def convert(coordinates):
        x, y = converter.transform(coordinates[:, 0], coordinates[:, 1], errcheck=True)
        return np.column_stack((x, y))
    result = transform(geometry, convert)
    bounds = result.bounds
    if not all(math.isfinite(v) for v in bounds) or not (
            -180 <= bounds[0] <= bounds[2] <= 180 and -90 <= bounds[1] <= bounds[3] <= 90):
        raise ValueError('Coordinates outside WGS84 longitude/latitude range')
    if not result.is_valid:
        # Near-zero components can collapse at geographic floating-point precision.
        # Repair only when an inverse projection confirms negligible area change.
        from shapely.validation import explain_validity
        reason = explain_validity(result)
        # A long straight projected edge becomes curved in WGS84. At shared
        # edges, different vertex spacing can introduce overlaps on reprojection.
        # Densify only affected objects before repairing their topology.
        result = polygonal(transform(segmentize(geometry, 1.0), convert))
        def reverse(coordinates):
            x, y = converter.transform(coordinates[:, 0], coordinates[:, 1],
                                      direction='INVERSE', errcheck=True)
            return np.column_stack((x, y))
        restored = transform(result, reverse)
        delta = geometry.symmetric_difference(restored).area
        distance = geometry.hausdorff_distance(restored)
        # A zero-area spike can be far from the polygon while contributing no
        # footprint. Permit removal up to 1 cm2; otherwise require sub-mm drift.
        if (not math.isfinite(delta) or
                (delta > 0.0001 and (not math.isfinite(distance) or distance > 0.001 or
                                     delta > geometry.length * 0.001))):
            raise ValueError('Reprojection repair changes area by %.8f m2: %s' % (delta, reason))
        if repairs is not None:
            repairs.append({'reason': reason, 'areaDifferenceM2': delta, 'maxDeviationMeters': distance})
    if isinstance(result, Polygon):
        return orient(result, sign=1)
    return MultiPolygon([orient(part, sign=1) for part in result.geoms])


def prepare_basemap(config, extra_files=None):
    if config is None:
        return None, None
    if 'terrainObj' in config:
        from terrain_basemap import prepare_terrain_image
        config = prepare_terrain_image(config)
    path = Path(config['file'])
    if not path.is_absolute():
        path = Path(__file__).parent / path
    if path.suffix.lower() not in ('.png', '.jpg', '.jpeg', '.webp'):
        raise ValueError('Basemap must be a browser-ready PNG/JPEG/WebP, not a GeoTIFF.')
    coordinates = config['coordinates']
    if len(coordinates) != 4 or any(len(p) != 2 for p in coordinates):
        raise ValueError('Basemap needs four [longitude, latitude] corners: TL, TR, BR, BL.')
    for lon, lat in coordinates:
        if not (math.isfinite(lon) and math.isfinite(lat) and -180 <= lon <= 180 and -90 <= lat <= 90):
            raise ValueError('Invalid basemap coordinates')
    footprint = Polygon(coordinates)
    if not footprint.is_valid or footprint.area == 0:
        raise ValueError('Basemap corners form an invalid quadrilateral')
    if not path.is_file():
        raise FileNotFoundError(path)
    entry = {'type': 'image', 'path': 'basemap/image' + path.suffix.lower(),
             'coordinates': coordinates, 'attribution': config.get('attribution', '')}
    if extra_files is not None and config.get('elevation'):
        terrain = config['elevation']
        entry['elevation'] = {'path': 'basemap/elevation.bin', 'size': terrain['size']}
        extra_files['basemap/elevation.bin'] = Path(terrain['file'])
    if extra_files is not None and config.get('geotiffFile'):
        geotiff = Path(config['geotiffFile'])
        if not geotiff.is_file():
            raise FileNotFoundError(geotiff)
        entry['geotiff'] = 'basemap/terrain.tif'
        extra_files[entry['geotiff']] = geotiff
    return entry, path


def build(job, output, cancel_path=None):
    from processing import Processing
    processing = Processing(job, output, cancel_path)
    try:
        processing.check_cancel()
        manifest = build_package(job, output, processing)
    finally:
        processing.close()
    processing.report()
    return manifest


def component_sizes(entries):
    """Count payload bytes once, attributing shared files to their first layer."""
    sizes = {}
    for entry in entries:
        path = entry.filename
        if path.startswith('layers/'):
            key = 'geojson'
        elif path.startswith('photos/'):
            key = 'photos'
        elif path.startswith('basemap/'):
            key = 'basemap'
        elif path.endswith('.bin'):
            key = 'model3d'
        elif path.endswith('.geojson'):
            key = 'shadows'
        elif path.startswith('visuals/'):
            key = 'render2d' if '-' in path else 'textures'
        else:
            key = 'metadata'
        row = sizes.setdefault(key, dict(files=0, compressedBytes=0, bytes=0))
        row['files'] += 1
        row['compressedBytes'] += entry.compress_size
        row['bytes'] += entry.file_size
    return sizes


def log_sizes(name, sizes):
    mib = 1024**2
    detail = ', '.join(f"{key} {row['compressedBytes']/mib:.2f}/{row['bytes']/mib:.2f}"
                       for key, row in sizes.items())
    print(f'Size MiB (ZIP/unpacked) {name}: {detail}', flush=True)


def build_package(job, output, processing):
    from processing import Progress
    print('Preparing GeoJSON and ZIP: checking CRS and input metadata...', flush=True)
    crs = CRS.from_user_input(job['sourceCrs'])
    if not crs.is_projected or any(abs(axis.unit_conversion_factor - 1) > 1e-9 for axis in crs.axis_info[:2]):
        raise ValueError('MVP requires a projected scene CRS in meters, not a local/degree/feet CRS.')
    tolerance = float(job.get('simplifyMeters', 0))
    if not math.isfinite(tolerance) or tolerance < 0:
        raise ValueError('simplifyMeters must be finite and non-negative')
    if not job['layers']:
        raise ValueError('No layers to export')
    obj_geometry = any('obj' in o for layer in job['layers'] for o in layer['objects'])
    if obj_geometry:
        if not job.get('calibration'):
            raise ValueError('OBJ export requires native OBJ/SHP calibration')
        print('Verifying reference SHP/OBJ coordinates...', flush=True)
        verify_calibration(job['calibration'], crs)
        print('Coordinate verification complete', flush=True)
    converter = Transformer.from_crs(crs, 'EPSG:4326', always_xy=True, allow_ballpark=False)
    basemap_files = {}
    with processing.measure('basemap'):
        basemap, image_path = prepare_basemap(job.get('basemap'), basemap_files)
    fallback_objects = [dict(item['fallback'], layerId=layer['id'], layerName=layer['name'])
                        for layer in job['layers'] for item in layer['objects'] if item.get('fallback')]
    manifest = {'format': 'citymap', 'formatVersion': 1,
                'createdAt': datetime.now(timezone.utc).isoformat(),
                'scene': job['scene'], 'sourceCrs': crs.to_string(),
                'coordinates': 'WGS84 longitude,latitude', 'updateMode': 'replace',
                'scope': job.get('scope', 'scene'), 'geometryMode': job.get('geometryMode', 'auto'),
                'simplifyMeters': tolerance, 'layers': [], 'basemap': basemap,
                'skippedLayers': job.get('skippedLayers', []),
                'skippedObjects': list(job.get('skippedObjects', [])),
                'fallbackObjects': fallback_objects,
                'exportStatus': ('with_skips' if job.get('skippedObjects') else
                                 'with_fallbacks' if fallback_objects else 'complete'),
                'report': 'export-report.json', 'repairedObjectCount': 0,
                'attributeWarningCount': len(job.get('attributeWarnings', []))}
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    bounds = []
    layer_ids = set()
    model_stats = []
    layer_sizes = []
    total = 0
    repaired_objects = []
    handle, temporary = tempfile.mkstemp(prefix='citymap-', suffix='.tmp', dir=output.parent)
    os.close(handle)
    try:
        photo_cache = {}
        warnings = list(job.get('attributeWarnings', []))
        with zipfile.ZipFile(temporary, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            if job.get('cards'):
                manifest['cards'] = write_cards(archive, job, photo_cache, warnings)
            for order, layer in enumerate(job['layers']):
                processing.check_cancel()
                first_entry = len(archive.infolist())
                identifier = str(layer['id'])
                if identifier in layer_ids:
                    raise ValueError('Duplicate layer ID: ' + identifier)
                layer_ids.add(identifier)
                features = []
                visuals = None
                if 'components' in layer:
                    from visuals import Visuals
                    visuals = Visuals(layer, crs, processing)
                feature_ids = set()
                visual = visuals and (visuals.wants('render2d') or visuals.wants('model3d'))

                def prepare(item):
                    if 'obj' not in item:
                        return item, None, None
                    meshes = [] if visual or (visuals and visuals.wants('shadows')) else None
                    try:
                        ring = None
                        if (visuals and visuals.wants('render2d') and not visuals.wants('model3d')
                                and not visuals.wants('shadows') and not item.get('fallback')):
                            ring = item.get('boulevardRing')
                        footprint = read_obj_projection(item['obj'], processing, meshes, visual, ring)
                    except EmptyFootprint as error:
                        return item, error, None
                    return item, footprint, visuals.prepare(item, footprint, meshes) if visuals else None

                started = perf_counter()
                objects = layer['objects']
                processing.layer = f"{order+1}/{len(job['layers'])} · {layer['name']}"
                progress = Progress(processing.layer + ' · объекты', len(objects), processing.workers,
                                    processing.history, processing.timings)
                sizes = [sum(os.path.getsize(path) for path in item.get('obj', [])) for item in objects]
                weights = [max(16384, size) for size in sizes]
                work = sum(weights)
                completed = 0
                def outline_hits():
                    return processing.stats['footprintHits'] + processing.stats['objOutlineHits']
                initial = outline_hits()
                for item_number, (item, geometry, prepared) in enumerate(processing.ordered(prepare, objects, sizes)):
                    completed += weights[item_number]
                    progress.update(item_number+1, item['name'], min(item_number+1, outline_hits()-initial),
                                    completed/work)
                    if item['id'] in feature_ids:
                        raise ValueError('Duplicate object ID in layer: ' + item['id'])
                    feature_ids.add(item['id'])
                    if item['kind'] not in ('shape', 'model'):
                        raise ValueError('Unsupported object kind: ' + str(item['kind']))
                    if isinstance(geometry, EmptyFootprint):
                        manifest['skippedObjects'].append({
                            'id': item['id'], 'name': item['name'], 'layerId': identifier,
                            'layerName': layer['name'], 'code': 'zero_area_top_view', 'reason': str(geometry)})
                        continue
                    if geometry is None:
                        if item['kind'] != 'shape':
                            raise ValueError('Model has no OBJ geometry: ' + item['id'])
                        if visual or (visuals and visuals.wants('shadows')):
                            raise ValueError('Visual components require OBJ geometry: ' + item['id'])
                        geometry = read_shp(item['shp'], crs)
                    if prepared:
                        visuals.add(geometry, prepared, len(features))
                    geometry = polygonal(geometry.simplify(tolerance, preserve_topology=True))
                    repairs = []
                    geometry = wgs84_geometry(geometry, converter, repairs)
                    if repairs:
                        repaired_objects.append(dict(repairs[0], id=item['id'], name=item['name'], layerId=identifier))
                    properties = {'name': item['name'], 'layerId': identifier,
                                  'geometrySource': item['kind'], 'attributes': item.get('attributes', {})}
                    photos = write_photos(archive, job, item, identifier, photo_cache, warnings)
                    if photos:
                        properties['images'] = photos
                    features.append({'type': 'Feature', 'id': item['id'], 'properties': properties,
                                     'geometry': mapping(geometry) if not visuals or visuals.wants('geometry') else None})
                    bounds.append(geometry.bounds)
                processing.times['objects'] += perf_counter() - started
                if not features:
                    manifest['skippedLayers'].append({'id': identifier, 'name': layer['name'],
                                                       'reason': 'No non-zero area in top view'})
                    continue
                digest = hashlib.sha256(identifier.encode('utf-8')).hexdigest()
                print(f'Stage: {processing.layer} · сборка компонентов', flush=True)
                with processing.measure('visuals'):
                    components = visuals.write(archive, digest, converter, json_bytes) if visuals else None
                if visuals and not components:
                    raise ValueError('No requested components available for ' + layer['name'])
                if visuals and visuals.stats:
                    model_stats.append(dict(visuals.stats, layerId=identifier, name=layer['name']))
                    print('3D triangles: %(before)d -> %(after)d' % visuals.stats, flush=True)
                if visuals and visuals.wants('shadows') and 'shadows' not in components:
                    print('WARNING: No shadow area for ' + layer['name'], flush=True)
                path = 'layers/' + digest + '.geojson'
                print('Writing GeoJSON to ZIP: %s (%d objects)' % (layer['name'], len(features)), flush=True)
                archive.writestr(path, json_bytes({'type': 'FeatureCollection', 'features': features}))
                manifest['layers'].append({'id': identifier, 'name': layer['name'], 'path': path,
                                           'order': order, 'visible': layer.get('visible', True),
                                           'color': '#' + digest[:6], 'opacity': 0.65,
                                           'featureCount': len(features)})
                if 'display' in layer:
                    display = layer['display']
                    if identifier.endswith('-always-3d'):
                        display = dict(id=identifier, title=display['label'] + ' — 3D',
                                       label=display['label'] + ' — 3D')
                    manifest['layers'][-1]['display'] = display
                if components:
                    manifest['layers'][-1]['components'] = components
                total += len(features)
                sizes = component_sizes(archive.infolist()[first_entry:])
                layer_sizes.append(dict(layerId=identifier, name=layer['name'], components=sizes))
                log_sizes(layer['name'], sizes)
                print('Built layer: %s (%d objects)' % (layer['name'], len(features)), flush=True)
            if not bounds:
                raise ValueError('No valid polygons')
            manifest['bbox'] = [min(b[0] for b in bounds), min(b[1] for b in bounds),
                                max(b[2] for b in bounds), max(b[3] for b in bounds)]
            manifest['featureCount'] = total
            manifest['attributeWarningCount'] = len(warnings)
            if manifest['skippedObjects']:
                manifest['exportStatus'] = 'with_skips'
            elif manifest['attributeWarningCount'] and manifest['exportStatus'] == 'complete':
                manifest['exportStatus'] = 'with_attribute_warnings'
            manifest['repairedObjectCount'] = len(repaired_objects)
            if basemap:
                archive.write(image_path, basemap['path'])
                for archive_path, source_path in basemap_files.items():
                    archive.write(source_path, archive_path)
            archive.writestr('manifest.json', json_bytes(manifest))
            archive.writestr('export-report.json', json_bytes({
                'layerSizes': layer_sizes,
                'modelSimplification': model_stats,
                'exportedObjects': total, 'skippedObjectCount': len(manifest['skippedObjects']),
                'skippedObjects': manifest['skippedObjects'], 'skippedLayers': manifest['skippedLayers'],
                'fallbackObjectCount': len(fallback_objects), 'fallbackObjects': fallback_objects,
                'repairedObjects': repaired_objects, 'attributeWarnings': warnings}))
        processing.check_cancel()
        print('ZIP written. Checking archive integrity...', flush=True)
        with processing.measure('verify'), zipfile.ZipFile(temporary) as archive:
            log_sizes('TOTAL', component_sizes(archive.infolist()))
            if photo_cache or any('components' in layer for layer in manifest['layers']):
                check_limits(archive, manifest, os.stat(temporary).st_size)
            # Reading to EOF checks the CRC. Allow cancellation even in a large model chunk.
            for entry in archive.infolist():
                with archive.open(entry) as stream:
                    while stream.read(1024 * 1024):
                        processing.check_cancel()
        processing.check_cancel()
        print('ZIP integrity OK. Saving final package...', flush=True)
        os.replace(temporary, output)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    print('READY: %s | %d layers | %d objects | %d bytes' % (
        output, len(manifest['layers']), total, output.stat().st_size), flush=True)
    if manifest['skippedObjects']:
        print('WARNING: %d objects skipped. See export-report.json inside ZIP.' %
              len(manifest['skippedObjects']), flush=True)
    if fallback_objects:
        print('WARNING: %d objects were exported using their start shapes. See export-report.json.' %
              len(fallback_objects), flush=True)
    if manifest['attributeWarningCount']:
        print('WARNING: %d attributes omitted; geometry retained. See export-report.json.' %
              manifest['attributeWarningCount'], flush=True)
    return manifest


def photo_bytes(path):
    if path.stat().st_size > 64 * 1024**2:
        raise ValueError('File exceeds 64 MiB')
    if path.suffix.lower() == '.webp':
        # QGIS on Windows ships Pillow without WebP support.
        from osgeo import gdal
        ds = gdal.OpenEx(str(path), gdal.OF_RASTER, allowed_drivers=['WEBP'])
        if not ds or ds.RasterXSize * ds.RasterYSize > 50000000:
            raise ValueError('Invalid or oversized WebP')
        image = Image.fromarray(ds.ReadAsArray().transpose(1, 2, 0))
    else:
        image = Image.open(path, formats=['JPEG', 'PNG'])
    with image:
        if image.width * image.height > 50000000:
            raise ValueError('Image exceeds 50 megapixels')
        image.thumbnail((2560, 2560), Image.Resampling.LANCZOS)
        clean = ImageOps.exif_transpose(image)
        alpha = 'A' in clean.getbands() or 'transparency' in clean.info
        clean = clean.convert('RGBA' if alpha else 'RGB')
        clean.info.clear()
        out = io.BytesIO()
        clean.save(out, 'PNG' if alpha else 'JPEG', quality=92)
        return out.getvalue(), 'png' if alpha else 'jpg'


def write_cards(archive, job, cache, warnings):
    result = []
    for master in job['cards']:
        card = {k: master[k] for k in ('id', 'name', 'stage', 'substage', 'stageName', 'substageName', 'sections')}
        card['images'] = write_photos(archive, job, master, 'cards', cache, warnings)
        result.append(card)
    return result


def write_photos(archive, job, item, layer_id, cache, warnings):
    result = []
    for key, raw in item.get('photos', []):
        try:
            if not isinstance(raw, str) or not job.get('projectRoot'):
                raise ValueError('Expected a relative image path')
            relative = Path(raw.strip().replace('\\', '/'))
            if (relative.anchor or ':' in raw or '..' in relative.parts or not relative.parts
                    or relative.suffix.lower() not in ('.jpg', '.jpeg', '.png', '.webp')):
                raise ValueError('Expected a relative JPEG, PNG or WebP path')
            root = Path(job['projectRoot']).resolve()
            # Keep existing project-relative attributes working.
            if relative.parts[0] in ('images', 'photos'):
                folder = root / relative.parts[0]
                relative = Path(*relative.parts[1:])
            else:
                folder = root / 'images' / 'cards'
            path = (folder / relative).resolve()
            if not path.is_relative_to(folder) or not path.is_file():
                raise ValueError('Missing file or path outside image folder')
            if path not in cache:
                data, ext = photo_bytes(path)
                target = 'photos/' + hashlib.sha256(data).hexdigest() + '.' + ext
                if target not in archive.NameToInfo:
                    archive.writestr(target, data, compress_type=zipfile.ZIP_STORED)
                cache[path] = target
            result.append(cache[path])
        except (ValueError, TypeError, OSError, RuntimeError, Image.DecompressionBombError) as error:
            reason = str(error) if isinstance(error, ValueError) else 'Unreadable image'
            warnings.append(dict(id=item['id'], name=item['name'], layerId=layer_id,
                                 attribute=key, code='invalid_image', reason=reason))
            print('WARNING: image omitted:', item['id'], key, reason, flush=True)
    return result


def check_limits(archive, manifest, compressed_size):
    mb = 1024**2
    files = archive.infolist()
    errors = []

    def limit(label, actual, maximum, unit=1):
        if actual > maximum * unit:
            value = str(actual) if unit == 1 else f'{actual / unit:.2f} МиБ'
            errors.append(f'{label} — {value} (лимит {maximum})')

    limit('ZIP', compressed_size, 512, mb)
    limit('После распаковки', sum(e.file_size for e in files), 1024, mb)
    limit('Файлов', len(files), 24576)
    limit('Слоёв', len(manifest['layers']), 128)
    limit('Манифест', archive.getinfo('manifest.json').file_size, 4, mb)
    pixels = 0
    for layer in manifest['layers']:
        model = layer.get('components', {}).get('model3d', {})
        limit('Частей модели «' + layer['name'] + '»', len(model.get('parts', [])), 8192)
    for entry in files:
        path = entry.filename
        maximum = 64 if path.endswith('.geojson') or path.startswith('basemap/') else 128
        if path.startswith('visuals/') and path.endswith(('.png', '.webp')):
            if '-' in path:
                maximum = 2
            else:
                maximum = 32
                name = f'/vsimem/citymap-{id(entry)}{Path(path).suffix}'
                gdal.FileFromMemBuffer(name, archive.read(entry))
                try:
                    image = gdal.Open(name)
                    pixels += image.RasterXSize * image.RasterYSize
                    image = None
                finally:
                    gdal.Unlink(name)
        limit(path, entry.file_size, maximum, mb)
    limit('Пикселей текстур', pixels, 128 * mb)
    if errors:
        raise ValueError('Превышены ограничения сайта. ' + ' | '.join(errors)
                         + '. Для ненужных компонентов выберите «Исключить» вместо «Скрыть».')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--check', action='store_true')
    parser.add_argument('--components')
    parser.add_argument('--job')
    parser.add_argument('--output')
    args = parser.parse_args()
    if args.components:
        from component_dialog import choose
        choose(args.components)
        return
    if args.check:
        # Exercise PROJ and GEOS instead of only checking imports.
        Transformer.from_crs(32653, 4326, always_xy=True).transform(500000, 5350000, errcheck=True)
        polygonal(Polygon([(0, 0), (1, 0), (0, 1)]))
        print('QGIS Python / GDAL / PROJ / Shapely: OK')
        return
    if not args.job or not args.output:
        parser.error('--job and --output are required')
    from processing import BuildCancelled
    try:
        with open(args.job, encoding='utf-8-sig') as source:
            build(json.load(source), args.output, Path(args.job).with_name('cancel.request'))
    except BuildCancelled:
        print('Export cancelled. Previous ZIP unchanged.', flush=True)
        raise SystemExit(20)


if __name__ == '__main__':
    main()
