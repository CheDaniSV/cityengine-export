"""Reduce triangle lists without merging features or crossing material boundaries."""
import math
import numpy as np


def optimizer():
    try:
        from _vendor import almeshopt
    except ImportError as error:
        raise RuntimeError("Для упрощения 3D запустите install_meshoptimizer.cmd или выберите 100%.") from error
    return almeshopt


def options(layer):
    settings = layer.get("simplification", {})
    percent = settings.get("percent", 100)
    error_cm = settings.get("errorCm", 5)
    if type(percent) is not int or not 1 <= percent <= 100:
        raise ValueError("3D percent must be an integer from 1 to 100")
    if type(error_cm) is not int or not 1 <= error_cm <= 1000:
        raise ValueError("3D errorCm must be an integer from 1 to 1000")
    if percent < 100:
        optimizer()
    return percent, error_cm


def simplify(data, percent, tolerance, textured):
    """Input is local XYZ + UV, with XYZ and tolerance in the same units."""
    target = max(4, math.ceil(len(data) / 3 * percent / 100)) * 3
    if target >= len(data):
        return data
    mesh = optimizer()
    # Index identical corners, keeping separate UVs at texture seams.
    vertices = np.ascontiguousarray(data, dtype=np.float32)
    indices, count = mesh.generate_vertex_remap(np.arange(len(data), dtype=np.uint32), vertices)
    if count == len(data):
        return data
    compact = mesh.remap_vertex_buffer(vertices, indices)[:count]
    xyz = np.ascontiguousarray(compact[:, :3])
    flags = mesh.SIMPLIFY_LOCK_BORDER | mesh.SIMPLIFY_ERROR_ABSOLUTE
    if textured:
        uv = np.ascontiguousarray(compact[:, 3:])
        weights = np.ones(2, dtype=np.float32)
        reduced, error = mesh.simplify_with_attributes(indices, xyz, uv, weights, target,
                                                       tolerance, options=flags)
    else:
        reduced, error = mesh.simplify(indices, xyz, target, tolerance, options=flags)
    if not 0 < len(reduced) < len(data) or not 0 <= error <= tolerance:
        return data
    return compact[reduced]
