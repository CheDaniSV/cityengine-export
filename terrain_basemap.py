"""Prepare matching imagery and elevation grids from the CityEngine terrain OBJ."""
from pathlib import Path
import math

import numpy as np
from osgeo import gdal
from pyproj import CRS, Transformer

gdal.UseExceptions()


def local_file(root, name):
    path = (root / name.replace('\\', '/').strip('"')).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise ValueError('Missing or external terrain texture/MTL: ' + name)
    return path


def read_texture_mapping(obj, relief=None):
    vertices, uv, pairs, libraries = [], [], set(), []
    materials = set()
    material = None
    with obj.open(encoding='utf-8-sig', errors='strict') as source:
        for line in source:
            fields = line.strip().split()
            if not fields or fields[0].startswith('#'):
                continue
            key = fields[0]
            if key == 'v':
                vertices.append((float(fields[1]), -float(fields[3]), float(fields[2])))
            elif key == 'vt':
                uv.append((float(fields[1]), float(fields[2])))
            elif key == 'mtllib':
                libraries.append(local_file(obj.parent, line.strip()[7:].strip()))
            elif key == 'usemtl':
                material = line.strip()[7:].strip()
            elif key == 'f':
                materials.add(material)
                for token in fields[1:]:
                    indices = token.split('/')
                    if len(indices) < 2 or not indices[1]:
                        raise ValueError('Terrain OBJ has faces without UV coordinates')
                    vi, ti = int(indices[0]), int(indices[1])
                    if vi == 0 or ti == 0:
                        raise ValueError('Invalid zero OBJ index')
                    vi = vi - 1 if vi > 0 else len(vertices) + vi
                    ti = ti - 1 if ti > 0 else len(uv) + ti
                    if not (0 <= vi < len(vertices) and 0 <= ti < len(uv)):
                        raise ValueError('Invalid terrain OBJ vertex/UV index')
                    pairs.add((vi, ti))
    textures = {}
    for library in libraries:
        current = None
        for line in library.read_text(encoding='utf-8-sig').splitlines():
            fields = line.strip().split(None, 1)
            if len(fields) != 2:
                continue
            key, value = fields
            if key == 'newmtl':
                current = value
            elif key == 'map_Kd':
                if value.startswith('-'):
                    raise ValueError('Terrain MTL texture transforms are not supported')
                textures[current] = local_file(library.parent, value)
    if not pairs or not materials or any(m not in textures for m in materials):
        raise ValueError('Terrain needs an active basemap texture (MTL map_Kd and UV faces)')
    files = {textures[m] for m in materials}
    if len(files) != 1:
        raise ValueError('Terrain uses multiple textures; a single basemap image is required')
    pairs = sorted(pairs)
    coords = np.array([vertices[v] for v, _ in pairs])
    texture_uv = np.array([uv[t] for _, t in pairs])
    if not np.isfinite(coords).all() or not np.isfinite(texture_uv).all():
        raise ValueError('Non-finite terrain coordinates')
    if texture_uv.min() < -1e-6 or texture_uv.max() > 1 + 1e-6:
        raise ValueError('Repeated/tiled terrain UV coordinates are not supported')
    design = np.column_stack((texture_uv, np.ones(len(texture_uv))))
    if relief is not None:
        relief.update(uv=texture_uv, heights=coords[:, 2])
    coords = coords[:, :2]
    affine, _, rank, _ = np.linalg.lstsq(design, coords, rcond=None)
    if rank != 3 or abs(np.linalg.det(affine[:2])) < 1e-12:
        raise ValueError('Terrain UV mapping is degenerate')
    residual = float(np.linalg.norm(design @ affine - coords, axis=1).max())
    if residual > 0.05:
        raise ValueError('Terrain UV mapping is not affine: residual %.3f m exceeds 0.05 m' % residual)
    return files.pop(), affine, residual


def elevation_grid(relief, affine, crs, corners, output):
    """Sample scene Y (metres) at pixel centres of the Web Mercator image extent."""
    from scipy.interpolate import RegularGridInterpolator, LinearNDInterpolator
    uv, heights = relief['uv'], relief['heights']
    if heights.min() < -12000 or heights.max() > 12000:
        raise ValueError('Terrain height outside supported range')
    u, i = np.unique(uv[:, 0], return_inverse=True)
    v, j = np.unique(uv[:, 1], return_inverse=True)
    if len(u)*len(v) <= len(uv):
        grid = np.full((len(v), len(u)), np.nan)
        grid[j, i] = heights
    else:
        grid = None
    if grid is not None and np.isfinite(grid).all():
        sample = RegularGridInterpolator((u, v), grid.T)
    else:
        sample = LinearNDInterpolator(uv, heights)
    project = Transformer.from_crs(4326, 3857, always_xy=True)
    west, north = project.transform(*corners[0])
    east, south = project.transform(*corners[2])
    to_scene = Transformer.from_crs(3857, crs, always_xy=True)
    size = min(2048, max(2, round(math.sqrt(len(uv)))))
    axis = (np.arange(size)+.5)/size
    x, y = to_scene.transform(*np.meshgrid(west+axis*(east-west), north+axis*(south-north)))
    points = (np.stack((x, y), axis=-1)-affine[2]) @ np.linalg.inv(affine[:2])
    values = sample(np.clip(points, [u[0], v[0]], [u[-1], v[-1]]))
    if not np.isfinite(values).all():
        raise ValueError('Terrain does not cover the image')
    values.astype('<f4').tofile(output)
    return {'size': size, 'file': str(output)}


def prepare_terrain_image(config):
    obj = Path(config['terrainObj']).resolve()
    crs = CRS.from_user_input(config['sourceCrs'])
    if not crs.is_projected or any(abs(a.unit_conversion_factor - 1) > 1e-9 for a in crs.axis_info[:2]):
        raise ValueError('Terrain basemap requires a projected scene CRS in meters')
    max_size = config.get('maxSize', 4096)
    if isinstance(max_size, bool) or not isinstance(max_size, int) or not 256 <= max_size <= 16384:
        raise ValueError('Basemap maxSize must be an integer from 256 to 16384')
    print('Preparing terrain basemap: reading texture and checking UV georeferencing...', flush=True)
    relief = {}
    texture, affine, residual = read_texture_mapping(obj, relief)
    image = gdal.Open(str(texture), gdal.GA_ReadOnly)
    if image is None or image.RasterCount not in (1, 2, 3, 4):
        raise ValueError('Unsupported terrain texture image')
    if any(image.GetRasterBand(i).DataType != gdal.GDT_Byte for i in range(1, image.RasterCount + 1)):
        raise ValueError('Terrain texture must be an 8-bit image, not an elevation raster')
    width, height = image.RasterXSize, image.RasterYSize
    palette = image.GetRasterBand(1).GetColorTable() is not None
    vrt = gdal.Translate('', image, format='VRT', **({'rgbExpand': 'rgba'} if palette else {}))
    # OBJ v increases upward; raster rows increase downward. CityEngine uses
    # X=easting and -Z=northing, as in the object exporter/calibration.
    vrt.SetGeoTransform((float(affine[1, 0] + affine[2, 0]), float(affine[0, 0] / width),
                         float(-affine[1, 0] / height), float(affine[1, 1] + affine[2, 1]),
                         float(affine[0, 1] / width), float(-affine[1, 1] / height)))
    vrt.SetProjection(crs.to_wkt())
    suggested = gdal.AutoCreateWarpedVRT(vrt, None, CRS.from_epsg(3857).to_wkt(), gdal.GRA_Bilinear)
    scale = min(1.0, max_size / max(suggested.RasterXSize, suggested.RasterYSize))
    out_width = max(1, round(suggested.RasterXSize * scale))
    out_height = max(1, round(suggested.RasterYSize * scale))
    suggested = None
    tif = obj.parent / 'basemap-3857.tif'
    png = obj.parent / 'basemap.png'
    print('Reprojecting terrain basemap to EPSG:3857: %d x %d pixels; UV residual %.6f m' %
          (out_width, out_height, residual), flush=True)
    keep_tif = config.get('includeGeoTiff', False)
    warped = gdal.Warp(str(tif) if keep_tif else '', vrt, format='GTiff' if keep_tif else 'MEM', dstSRS='EPSG:3857',
                       width=out_width, height=out_height, resampleAlg='bilinear', dstAlpha=True,
                       creationOptions=['COMPRESS=DEFLATE', 'TILED=YES'] if keep_tif else [])
    if warped is None:
        raise ValueError('GDAL failed to reproject terrain basemap')
    result = gdal.Translate(str(png), warped, format='PNG', creationOptions=['WORLDFILE=YES'])
    if result is None:
        raise ValueError('GDAL failed to write terrain PNG')
    result = None
    gt = warped.GetGeoTransform()
    to_lonlat = Transformer.from_crs(3857, 4326, always_xy=True)
    corners = []
    for px, py in [(0, 0), (warped.RasterXSize, 0), (warped.RasterXSize, warped.RasterYSize), (0, warped.RasterYSize)]:
        x, y = gt[0] + px * gt[1] + py * gt[2], gt[3] + px * gt[4] + py * gt[5]
        lon, lat = to_lonlat.transform(x, y, errcheck=True)
        if not math.isfinite(lon) or not math.isfinite(lat):
            raise ValueError('Invalid terrain basemap extent')
        corners.append([lon, lat])
    warped, vrt, image = None, None, None
    print('Terrain basemap ready: ' + str(png), flush=True)
    result = {'file': str(png), 'coordinates': corners, 'attribution': config.get('attribution', '')}
    result['elevation'] = elevation_grid(relief, affine, crs, corners, obj.parent / 'elevation.bin')
    if keep_tif:
        result['geotiffFile'] = str(tif)
    return result
