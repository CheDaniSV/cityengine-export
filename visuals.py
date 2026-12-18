"""Visual components from calibrated CityEngine OBJ. Coordinates are metres, east/north/up."""
from collections import defaultdict
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import math

import numpy as np
from PIL import Image
from pyproj import Transformer
from shapely import polygons, union_all, transform, get_parts
from shapely.affinity import translate
from shapely.geometry import Polygon, mapping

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


def mesh(file, with_materials):
    vertices, uv, library, name = [], [], {}, ""
    groups = defaultdict(list)
    for key, value in records(file):
        if key == "v":
            x, y, z = map(float, value.split())
            vertices.append((x, -z, y))
        elif key == "vt":
            uv.append(tuple(map(float, value.split()[:2])))
        elif key == "mtllib" and with_materials:
            library.update(materials(sibling(file, value)))
        elif key == "usemtl" and with_materials:
            name = value
        elif key == "f" and len(value.split()) == 3:
            for token in value.split():
                fields = token.split("/")
                i = int(fields[0])
                t = int(fields[1]) if len(fields) > 1 and fields[1] else 0
                tex = uv[t - 1 if t > 0 else t] if t else (0, 0)
                groups[name].append(vertices[i - 1 if i > 0 else i] + tex)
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
    return union_all(pieces, grid_size=.005).difference(footprint)


def png(image):
    stream = BytesIO()
    image.save(stream, format="PNG")
    return stream.getvalue()


def paint(canvas, depth, triangles, color, texture):
    """Orthographic z-buffer. Process strips so a large triangle cannot exhaust memory."""
    for a, b, c in triangles:
        u, v = b - a, c - a
        det = u[0]*v[1] - v[0]*u[1]
        if abs(det) < 1e-8:
            continue
        x0, y0 = np.floor(np.minimum(np.minimum(a, b), c)[:2]).astype(int)
        x1, y1 = np.ceil(np.maximum(np.maximum(a, b), c)[:2]).astype(int)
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


class Visuals:
    def __init__(self, layer, crs):
        self.states = layer["components"]
        self.to_map = Transformer.from_crs(crs, 3857, always_xy=True)
        self.to_geo = Transformer.from_crs(3857, 4326, always_xy=True)
        self.groups = defaultdict(list)
        self.shadows, self.outlines = [], []

    def wants(self, key):
        return self.states.get(key, "omit") != "omit"

    def add(self, item, footprint):
        visual = self.wants("render2d") or self.wants("model3d")
        if not visual and not self.wants("shadows"):
            return
        chunks = [pair for path in item["obj"] for pair in mesh(Path(path), visual)]
        vertices = np.concatenate([data[:, :3] for _, data in chunks])
        if self.wants("shadows"):
            height = item.get("shadowHeight", item.get("attributes", {}).get("height"))
            try:
                height = float(height)
            except (TypeError, ValueError):
                height = None
            self.shadows.append(projected_shadow(vertices, footprint, height))
            self.outlines.append(footprint)
        if visual:
            for material, data in chunks:
                data[:, 0], data[:, 1] = self.to_map.transform(data[:, 0], data[:, 1], errcheck=True)
                self.groups[material].append(data)

    def write(self, archive, digest, converter, encode):
        result = {}
        prefix = "visuals/" + digest
        if self.wants("geometry"):
            result["geometry"] = {}
        if self.shadows:
            shadow = union_all(self.shadows, grid_size=.02).difference(union_all(self.outlines)).simplify(.12)
            if shadow.geom_type == "GeometryCollection":
                shadow = union_all([g for g in get_parts(shadow) if g.area > 0])
            if shadow.area > 0:
                world = transform(shadow, lambda xy: np.column_stack(converter.transform(*xy.T)))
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
        pixel = max(.08*scale, (east-west)/2048, (north-south)/2048)
        width, height = math.ceil((east-west)/pixel)+2, math.ceil((north-south)/pixel)+2
        if self.wants("render2d"):
            image = np.zeros((height, width, 4), dtype=np.uint8)
            depth = np.full((height, width), -np.inf)
        result, parts, binary = {}, [], bytearray()
        for (color, file), data in groups:
            texture = None
            if file:
                with Image.open(file) as original:
                    original.thumbnail((2048, 2048))
                    texture = original.convert("RGBA")
            data[:, 0] -= west
            data[:, 1] = north - data[:, 1]
            if self.wants("model3d"):
                part = dict(count=len(data), color=color)
                if texture:
                    raw = png(texture)
                    path = "visuals/" + sha256(raw).hexdigest() + ".png"
                    if path not in archive.namelist():
                        archive.writestr(path, raw)
                    part["texture"] = path
                parts.append(part)
                local = data.copy()
                local[:, 2] = (local[:, 2] - base)*scale
                binary.extend(local.astype("<f4").tobytes())
            if self.wants("render2d"):
                data[:, :2] = data[:, :2]/pixel + 1
                paint(image, depth, data.reshape(-1, 3, 5), color,
                      np.asarray(texture) if texture else None)
        if self.wants("render2d"):
            x, y = west - pixel, north + pixel
            right, bottom = x + width*pixel, y - height*pixel
            corners = [(x, y), (right, y), (right, bottom), (x, bottom)]
            path = prefix + "-top.png"
            archive.writestr(path, png(Image.fromarray(image)))
            result["render2d"] = dict(path=path, coordinates=[self.to_geo.transform(*p) for p in corners])
        if self.wants("model3d"):
            path = prefix + ".bin"
            archive.writestr(path, binary)
            result["model3d"] = dict(path=path, origin=[lon, lat], parts=parts)
        return result
