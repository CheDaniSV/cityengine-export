"""Visual components from calibrated CityEngine OBJ. Coordinates are metres, east/north/up."""
from collections import defaultdict
from hashlib import sha256
from io import BytesIO
import math
from tempfile import TemporaryFile
from osgeo import gdal

import numpy as np
from PIL import Image, ImageChops
from pyproj import Transformer
from shapely import polygons, union_all, transform, get_parts, from_wkb, STRtree, box, make_valid
from shapely.affinity import translate
from shapely.errors import GEOSException
from shapely.geometry import Polygon, MultiPolygon, mapping

SUN = math.sqrt(.5) / math.tan(math.radians(47))


def sibling(file, name):
    root = file.parent.resolve()
    target = (root / name).resolve()
    if not target.is_relative_to(root):
        raise ValueError(f"External material or texture: {name}")
    return target


def records(file):
    with file.open(encoding="utf-8-sig") as source:
        for line in source:
            words = line.partition("#")[0].strip().split(None, 1)
            if len(words) == 2:
                yield words


def materials(file):
    result = {}
    for key, value in records(file):
        if key == "newmtl":
            current = result[value] = {}
        elif key == "Kd":
            current["color"] = tuple(map(float, value.split()))
        elif key == "map_Kd":
            current["texture"] = sibling(file, value)
        elif key in ("d", "Tr"):
            current["opacity"] = float(value) if key == "d" else 1 - float(value)
    return result


def mesh(file, libraries, groups):
    library = {}
    for value in libraries:
        library.update(materials(sibling(file, value)))
    for name, points in groups.items():
        mat = library[name] if name else {}
        rgba = (*mat.get("color", (.72, .75, .78)), mat.get("opacity", 1))
        color = tuple(int(round(255 * min(1, max(0, v)))) for v in rgba)
        data = np.asarray(points, dtype=float)
        if not np.isfinite(data).all() or len(color) != 4:
            raise ValueError(f"Invalid visual data in {file}")
        yield (color, mat.get("texture")), data


def projected_shadow(vertices, footprint, height):
    z = vertices[:, 2] - vertices[:, 2].min()
    if z.max() < .001 and height:
        delta = float(height) * SUN
        if not math.isfinite(delta) or delta <= 0:
            return Polygon()
        pieces = [translate(footprint, -delta, delta)]
        for poly in getattr(footprint, "geoms", [footprint]):
            for ring in [poly.exterior, *poly.interiors]:
                for a, b in zip(ring.coords, list(ring.coords)[1:]):
                    pieces.append(Polygon([a, b, (b[0]-delta, b[1]+delta), (a[0]-delta, a[1]+delta)]))
    else:
        xy = vertices[:, :2] + z[:, None] * [-SUN, SUN]
        triangles = xy.reshape(-1, 3, 2)
        areas = np.linalg.det(triangles[:, 1:] - triangles[:, :1])
        pieces = polygons(triangles[abs(areas) > 1e-10])
    try:
        return union_all(pieces, grid_size=.005).difference(footprint)
    except GEOSException as error:
        # Snap rounding can detach a hole from its shell. Retry the original
        # triangles at floating precision; never silently drop a shadow.
        print("Retrying shadow without the 5 mm grid:", error, flush=True)
        return union_all(pieces).difference(footprint)


def png(image):
    stream = BytesIO()
    image.save(stream, format="PNG")
    return stream.getvalue()


def webp(image):
    # QGIS ships GDAL with WebP even when its Pillow build lacks that codec.
    rgba = np.asarray(image.convert("RGBA"))
    source = gdal.GetDriverByName("MEM").Create("", image.width, image.height, 4)
    source.WriteArray(rgba.transpose(2, 0, 1))
    driver = gdal.GetDriverByName("WEBP")
    if not driver:
        raise RuntimeError("GDAL WebP driver required")
    path = f"/vsimem/citymap-{id(source)}.webp"
    try:
        result = driver.CreateCopy(path, source, options=["QUALITY=85"])
        if result is None:
            raise RuntimeError("WebP encoding failed")
        result = None
        return bytes(gdal.VSIGetMemFileBuffer_unsafe(path))
    finally:
        gdal.Unlink(path)


def polygons_only(geometry):
    if geometry.geom_type == "Polygon":
        if not geometry.is_empty:
            yield geometry
    elif hasattr(geometry, "geoms"):
        for part in geometry.geoms:
            yield from polygons_only(part)


def valid_world_shadow(world):
    # Conversion to degrees can collapse slivers or introduce ring crossings.
    if world.is_valid:
        return world
    parts = []
    for polygon in polygons_only(world):
        if polygon.is_valid:
            parts.append(polygon)
        else:
            parts.extend(polygons_only(make_valid(polygon)))
    repaired = MultiPolygon(parts)
    if not repaired.is_valid:
        repaired = union_all(parts)
    if not repaired.is_valid or abs(repaired.area - world.area) > max(1e-14, world.area * 1e-6):
        raise ValueError("Invalid shadow geometry or excessive area change after reprojection")
    return repaired


def merge_shadows(shadows, outlines, processing):
    """Cache the unsimplified visible shadow in fixed, metre-aligned cells."""
    def whole():
        return union_all(shadows, grid_size=.02).difference(union_all(outlines))

    def spatial():
        size = 512
        margin = .1  # Include neighbours that can snap across the 2 cm grid.
        cells = set()
        references = 0
        for geometry in shadows:
            if geometry.is_empty:
                continue
            a, b, c, d = geometry.bounds
            x0, y0 = math.floor((a-margin)/size), math.floor((b-margin)/size)
            x1, y1 = math.floor((c+margin)/size), math.floor((d+margin)/size)
            count = (x1-x0+1)*(y1-y0+1)
            references += count
            if count > 256 or references > 16*len(shadows):
                return whole()
            cells.update((x, y) for x in range(x0, x1+1) for y in range(y0, y1+1))
            if len(cells) > 8192:
                return whole()
        trees = STRtree(shadows), STRtree(outlines)

        def cell(coords):
            x, y = (v*size for v in coords)
            bounds = box(x, y, x+size, y+size)
            query = box(x-margin, y-margin, x+size+margin, y+size+margin)
            key = sha256(bounds.wkb)
            groups = []
            for tree, hashes in zip(trees, fingerprints):
                indices = sorted(tree.query(query), key=hashes.__getitem__)
                key.update(len(indices).to_bytes(8, 'little'))
                for i in indices:
                    key.update(hashes[i])
                groups.append(tree.geometries.take(indices))

            def compute():
                visible = union_all(groups[0], grid_size=.02).difference(union_all(groups[1]))
                return visible.intersection(bounds).wkb

            return from_wkb(processing.cached("shadowCell", key.digest(), compute))

        # Dissolve artificial borders before simplifying so adjacent cells cannot
        # independently simplify the same edge and leave a visible seam.
        import shapely
        pieces = [p for g in processing.ordered(cell, sorted(cells)) for p in polygons_only(g)]
        if hasattr(shapely, "disjoint_subset_union_all") and shapely.geos_version >= (3, 12):
            return shapely.disjoint_subset_union_all(pieces)
        return union_all(pieces)

    fingerprints = [[sha256(g.wkb).digest() for g in group] for group in (shadows, outlines)]
    key = sha256()
    for hashes in fingerprints:
        for digest in sorted(hashes):
            key.update(digest)

    def merge():
        if len(shadows) < 64:
            return whole().simplify(.12).wkb
        try:
            simplified = spatial().simplify(.12)
        except GEOSException as error:
            print("Spatial shadow merge failed, retrying whole layer:", error, flush=True)
            simplified = whole().simplify(.12)
        if not simplified.is_valid:
            simplified = union_all(list(polygons_only(make_valid(simplified))))
            if not simplified.is_valid:
                raise ValueError("Invalid shadow geometry after merging")
        return simplified.wkb

    return from_wkb(processing.cached("spatialShadows", key.digest(), merge))


def paint(canvas, depth, triangles, color, texture):
    """Orthographic z-buffer. Process strips so a large triangle cannot exhaust memory."""
    if len(triangles) >= 64:
        # A leaf smaller than one pixel can still cover its centre. Only cull
        # triangles whose bounding box contains no sample centre on either axis.
        xy = triangles[:, :, :2]
        lo = np.ceil(xy.min(axis=1)-.5)
        hi = np.floor(xy.max(axis=1)-.5)
        keep = np.all((lo <= hi) & (hi >= 0) & (lo < depth.shape[::-1]), axis=1)
        triangles = triangles[keep]
    for a, b, c in triangles:
        u, v = b - a, c - a
        det = u[0]*v[1] - v[0]*u[1]
        if abs(det) < 1e-8:
            continue
        x0, y0 = np.maximum(0, np.floor(np.minimum(np.minimum(a, b), c)[:2]).astype(int))
        x1, y1 = np.minimum(depth.shape[::-1], np.ceil(np.maximum(np.maximum(a, b), c)[:2]).astype(int))
        if x1 <= x0 or y1 <= y0:
            continue
        for start in range(y0, y1, 64):
            dy, dx = np.ogrid[start:min(start+64, y1), x0:x1]
            dx, dy = dx + .5 - a[0], dy + .5 - a[1]
            s = (dx*v[1] - dy*v[0]) / det
            t = (dy*u[0] - dx*u[1]) / det
            iy, ix = np.nonzero((s >= 0) & (t >= 0) & (s+t <= 1))
            if not len(ix):
                continue
            hit = a[2:] + s[iy, ix, None]*u[2:] + t[iy, ix, None]*v[2:]
            iy, ix = iy + start, ix + x0
            rgba = np.broadcast_to(color, (len(ix), 4))
            if texture is not None:
                h, w = texture.shape[:2]
                rgba = rgba * texture[((-hit[:, 2] % 1)*h).astype(int) % h,
                                      ((hit[:, 1] % 1)*w).astype(int) % w] / 255
            mask = (hit[:, 0] >= depth[iy, ix]) & (rgba[:, 3] > 0)
            depth[iy[mask], ix[mask]] = hit[mask, 0]
            canvas[iy[mask], ix[mask]] = rgba[mask]


TILE = 512
WORLD = 40075016.68557849


def tile_png(image):
    """Keep full RGBA whenever indexed colour would damage edges or fine tonal gradients."""
    raw = png(image)
    if len(raw) < 8192:
        return raw
    indexed = image.quantize(256, method=Image.Quantize.FASTOCTREE)
    error = ImageChops.difference(image, indexed.convert("RGBA"))
    limits = [high for low, high in error.getextrema()]
    if limits[3] > 2 or max(limits[:3]) > 24 or np.asarray(error).mean() > 2.5:
        return raw
    return min(raw, png(indexed), key=len)


def tile_index(surfaces, west, north, limit, max_zoom):
    """Bucket triangles, not whole layers. Avoid allocating pixels for empty city blocks."""
    origin = np.array([WORLD / 2 + west, WORLD / 2 - north])
    bounds = [(tri[:, :, :2].min(1), tri[:, :, :2].max(1)) for tri, _, _ in surfaces]
    for zoom in range(max_zoom, -1, -1):
        size = WORLD / (1 << zoom)
        buckets = defaultdict(lambda: defaultdict(list))
        for group, (lo, hi) in enumerate(bounds):
            low = np.floor((lo + origin) / size).astype(int)
            high = np.floor((hi + origin) / size).astype(int)
            for i, ((x0, y0), (x1, y1)) in enumerate(zip(low, high)):
                if (x1-x0+1)*(y1-y0+1) > limit:
                    break
                for y in range(y0, y1+1):
                    for x in range(x0, x1+1):
                        buckets[x, y][group].append(i)
                if len(buckets) > limit:
                    break
            else:
                continue
            break
        else:
            return zoom, size, origin, buckets
    raise ValueError("Layer outside the tile grid")


def draw_tile(parts):
    from multiprocessing.shared_memory import SharedMemory
    depth = np.full((2*TILE, 2*TILE), -np.inf)
    canvas = np.zeros((*depth.shape, 4), dtype=np.uint8)
    for local, color, texture in parts:
        if isinstance(texture, tuple):
            name, shape = texture
            block = SharedMemory(name=name)
            try:
                paint(canvas, depth, local, color, np.ndarray(shape, np.uint8, buffer=block.buf))
            finally:
                block.close()
        else:
            paint(canvas, depth, local, color, texture)
    image = Image.fromarray(canvas).resize((TILE, TILE), Image.Resampling.BOX)
    return tile_png(image) if image.getbbox() else b""


def render_tiles(archive, prefix, surfaces, west, north, processing, max_zoom, originals, budget):
    from processing import Progress
    # Each active worker owns one depth buffer; the ZIP has a single writer.
    remaining = 24576 - len(archive.namelist())
    zoom, size, origin, buckets = tile_index(surfaces, west, north, min(budget, max(4, remaining // 2)), max_zoom)
    highest = zoom
    lowest = min(12, highest)
    paths = {}

    def encode(raw):
        if not raw:
            return b""
        def compress():
            with Image.open(BytesIO(raw)) as image:
                return webp(image)
        return processing.cached("tileWebp85", sha256(raw).digest(), compress)

    def store(x, y, raw, encoded):
        if not raw:
            return
        path = f"{prefix}-{zoom}-{x}-{y}.webp"
        archive.writestr(path, encoded, compress_type=0)
        with io_lock:
            originals.seek(0, 2)
            paths[zoom, x, y] = originals.tell(), len(raw)
            originals.write(raw)

    textures = []
    for _, _, texture in surfaces:
        if texture is None:
            textures.append(bytes(32))
        else:
            key = sha256(repr(texture.shape).encode())
            key.update(texture)
            textures.append(key.digest())

    def render(bucket):
        (x, y), groups = bucket
        parts = []
        key = sha256(str(TILE).encode())
        for group, indices in groups.items():
            triangles, color, texture = surfaces[group]
            local = triangles[indices]
            local[:, :, :2] += origin - np.array([x, y]) * size
            local[:, :, :2] *= 2*TILE / size
            key.update(len(local).to_bytes(8, "little"))
            key.update(local)
            key.update(bytes(color))
            key.update(textures[group])
            parts.append((local, color, texture))
        def draw():
            if len(buckets) < 32:
                return draw_tile(parts)
            return processing.render(draw_tile, parts)
        raw = processing.cached("tile", key.digest(), draw)
        return x, y, raw, encode(raw)

    def write_level(fn, values):
        label = f"{processing.layer} · тайлы z{zoom}"
        progress = Progress(label, len(values), processing.processes if zoom == highest else processing.workers,
                            processing.history, processing.timings)
        key = "tileHits" if zoom == highest else "tileWebp85Hits"
        initial = processing.stats[key]
        for n, result in enumerate(processing.ordered(fn, values), 1):
            store(*result)
            progress.update(n, hits=min(n, processing.stats[key]-initial))

    from threading import Lock
    io_lock = Lock()
    write_level(render, buckets.items())
    processing.release_textures()
    if not paths:
        raise ValueError("Empty 2D render: " + prefix)
    # Build lower levels from lossless tiles, avoiding repeated WebP compression.
    def parent_tile(coords):
        x, y = coords
        parent = Image.new("RGBA", (TILE, TILE))
        for i in range(2):
            for j in range(2):
                child = paths.get((zoom+1, 2*x+i, 2*y+j))
                if child:
                    with io_lock:
                        originals.seek(child[0])
                        data = originals.read(child[1])
                    with Image.open(BytesIO(data)) as image:
                        half = TILE//2
                        rgba = image.convert("RGBA")
                        parent.paste(rgba.resize((half, half), Image.Resampling.BOX), (i*half, j*half))
        raw = tile_png(parent) if parent.getbbox() else b""
        return x, y, raw, encode(raw)

    while zoom > lowest:
        parents = {(x//2, y//2) for z, x, y in paths if z == zoom}
        zoom -= 1
        write_level(parent_tile, sorted(parents))
    return dict(tiles=prefix, minZoom=lowest, maxZoom=highest)


# Each triangle has three vertices with five float32 values each.
MODEL_FILE_LIMIT = (128 * 1024**2 // 60) * 60


def write_model(archive, prefix, binary, origin, parts):
    names = []
    for offset in range(0, len(binary), MODEL_FILE_LIMIT):
        # A dash after the layer digest is reserved for XYZ tile names.
        path = prefix + (f"_{len(names)}" if names else "") + ".bin"
        archive.writestr(path, memoryview(binary)[offset:offset + MODEL_FILE_LIMIT])
        names.append(path)
    model = dict(path=names[0], origin=origin, parts=parts)
    if len(names) > 1:
        model["continuations"] = names[1:]
    return model


class Visuals:
    def __init__(self, layer, crs, processing):
        self.processing = processing
        self.states = layer["components"]
        self.max_zoom = layer.get("maxZoom2d", 21)
        self.tile_budget = 12000 if layer.get("name") == "Street Network" else 900
        if type(self.max_zoom) is not int or not 1 <= self.max_zoom <= 21:
            raise ValueError("maxZoom2d must be an integer from 1 to 21")
        self.stats = None
        if self.wants("model3d"):
            from model_simplification import options
            self.percent, self.error_cm = options(layer)
        self.to_map = Transformer.from_crs(crs, 3857, always_xy=True)
        self.to_geo = Transformer.from_crs(3857, 4326, always_xy=True)
        self.groups = defaultdict(list)
        self.owners = defaultdict(list)
        self.shadows, self.outlines = [], []

    def wants(self, key):
        return self.states.get(key, "omit") != "omit"

    def prepare(self, item, footprint, chunks):
        shadow = None
        if self.wants("shadows"):
            vertices = np.concatenate([data[:, :3] for _, data in chunks])
            height = item.get("shadowHeight", item.get("attributes", {}).get("height"))
            try:
                height = float(height)
            except (TypeError, ValueError):
                height = None
            key = sha256(footprint.wkb)
            key.update(repr((height, SUN)).encode())
            key.update(vertices)
            with self.processing.measure("shadowWorker"):
                shadow = from_wkb(self.processing.cached("shadow", key.digest(),
                    lambda: projected_shadow(vertices, footprint, height).wkb))
        if self.wants("render2d") or self.wants("model3d"):
            for _, data in chunks:
                data[:, 0], data[:, 1] = self.to_map.transform(data[:, 0], data[:, 1], errcheck=True)
        else:
            chunks = []
        return shadow, chunks

    def add(self, footprint, prepared, feature_index):
        shadow, chunks = prepared
        if shadow is not None:
            self.shadows.append(shadow)
            self.outlines.append(footprint)
        for material, data in chunks:
            self.groups[material].append(data)
            if self.wants("model3d") and len(data):
                runs = self.owners[material]
                if runs and runs[-1][1] == feature_index:
                    runs[-1][0] += len(data)
                else:
                    runs.append([len(data), feature_index])

    def write(self, archive, digest, converter, encode):
        result = {}
        prefix = "visuals/" + digest
        if self.wants("geometry"):
            result["geometry"] = {}
        if self.shadows:
            with self.processing.measure("mergeShadows"):
                shadow = merge_shadows(self.shadows, self.outlines, self.processing)
            if shadow.geom_type == "GeometryCollection":
                shadow = union_all([g for g in get_parts(shadow) if g.area > 0])
            if shadow.area > 0:
                world = transform(shadow, lambda xy: np.column_stack(converter.transform(*xy.T)))
                world = valid_world_shadow(world)
                if world.area > 0:
                    path = prefix + ".geojson"
                    archive.writestr(path, encode(mapping(world)))
                    result["shadows"] = dict(path=path)
        if self.groups:
            result.update(self.write_meshes(archive, prefix))
        for key, component in result.items():
            component["visible"] = self.states[key] == "on"
        return result

    def write_meshes(self, archive, prefix):
        groups = [(mat, np.concatenate(parts)) for mat, parts in self.groups.items()]
        west, south, base = np.min([data[:, :3].min(0) for _, data in groups], axis=0)
        east, north = np.max([data[:, :2].max(0) for _, data in groups], axis=0)
        lon, lat = self.to_geo.transform(west, north)
        scale = 1 / math.cos(math.radians(lat))
        surfaces = []
        result, parts, binary = {}, [], bytearray()
        for (color, file), data in groups:
            self.processing.check_cancel()
            texture = None
            if file:
                with Image.open(file) as original:
                    original.thumbnail((2048, 2048))
                    texture = original.convert("RGBA")
            data[:, 0] -= west
            data[:, 1] = north - data[:, 1]
            if self.wants("model3d"):
                owners = self.owners[(color, file)]
                part = dict(count=len(data), color=color, owners=owners)
                if texture:
                    key = sha256(repr(texture.size).encode())
                    key.update(texture.tobytes())
                    raw = self.processing.cached("webp85", key.digest(), lambda: webp(texture))
                    path = "visuals/" + sha256(raw).hexdigest() + ".webp"
                    if path not in archive.namelist():
                        archive.writestr(path, raw, compress_type=0)
                    part["texture"] = path
                parts.append(part)
                # Only the binary stream is reduced. 2D rendering below uses the original mesh.
                from model_simplification import simplify
                offset = 0
                for run in owners:
                    end = offset + run[0]
                    local = data[offset:end].copy()
                    local[:, 2] = (local[:, 2] - base)*scale
                    if self.percent < 100:
                        local = simplify(local, self.percent, self.error_cm * scale / 100, bool(file))
                    run[0] = len(local)
                    binary.extend(local.astype("<f4", copy=False).tobytes())
                    offset = end
                part["count"] = sum(run[0] for run in owners)
            if self.wants("render2d"):
                surfaces.append((data.reshape(-1, 3, 5), color, np.asarray(texture) if texture else None))
        if self.wants("render2d"):
            corners = [(west, north), (east, north), (east, south), (west, south)]
            with self.processing.measure("tiles"):
                with TemporaryFile() as originals:
                    result["render2d"] = render_tiles(archive, prefix, surfaces, west, north,
                                                      self.processing, self.max_zoom, originals, self.tile_budget)
            result["render2d"]["coordinates"] = [self.to_geo.transform(*p) for p in corners]
        if self.wants("model3d"):
            print(f"Stage: {self.processing.layer} · запись 3D", flush=True)
            self.stats = dict(percent=self.percent, errorCm=self.error_cm,
                              before=sum(len(data) // 3 for _, data in groups),
                              after=sum(part["count"] // 3 for part in parts))
            result["model3d"] = write_model(archive, prefix, binary, [lon, lat], parts)
            result["model3d"]["baseElevation"] = float(base)
        return result
