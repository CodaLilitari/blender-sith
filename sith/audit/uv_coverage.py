# SPDX-License-Identifier: GPL-3.0-or-later
"""Native 3DO UV coverage preflight, independent of Blender and the game renderer.

Test closed triangle fans on the lattice of texel centers used by a bake. An
area test alone can miss narrow triangles between samples. This diagnostic
does not model filtering, visibility, overlapping islands or raster edge rules.
"""
from math import ceil, floor, isfinite
from pathlib import Path

from ..material.mat import MatType, readMatRaw
from ..model.model3do import GeometryMode

__all__ = ['auditUvCoverage', 'readUvDimensions', 'DETAIL_LIMIT']

DETAIL_LIMIT = 32
_MAX_PIXEL = 1 << 24  # Past here float32 positions cannot distinguish adjacent pixels.
_MAX_COLUMNS = 4096  # Per fan triangle, independent of tiling or texture size.
_MAX_SCANS = 2_000_000  # Across the entire model, including additional levels.
_EPS = 1e-8  # Texels, for inclusive edge ties.
_FLAT = 1e-7  # Twice the area in base texels. Allow for rounded UV text on a line.


def readUvDimensions(paths):
    """Map explicit MAT basenames to (width, height, levels), or None for solid colors.

    The caller chooses the files. No search paths, guessed sizes or implicit
    reads of names supplied by the model. All cels must share a sampling grid.
    """
    dimensions = {}
    for path in paths:
        path = Path(path)
        key = path.name.casefold()
        if key in dimensions:
            raise ValueError(f'Duplicate MAT basename: {path.name}')
        raw = readMatRaw(path)
        if raw.header.type == MatType.Color:
            dimensions[key] = None
            continue
        sizes = {(c.header.width, c.header.height, c.header.levels) for c in raw.cels}
        if len(sizes) != 1:
            raise ValueError(f'Expected one common sampling grid across all cels of {path.name}')
        dimensions[key] = sizes.pop()
    return dimensions


def _positive(n):
    return type(n) is int and 0 < n < 2**31


def _cap(size):
    if size is None or (type(size) is int and size == 0):
        return None
    if type(size) is int:
        size = (size, size)
    if not isinstance(size, (tuple, list)) or len(size) != 2 or not all(map(_positive, size)):
        raise ValueError('logical_size must be None, 0, a positive integer, or two positive axes')
    return list(size)


def _grids(dimensions):
    grids = {}
    for name, grid in dimensions.items():
        key = name.casefold()
        if key in grids:
            raise ValueError(f'Duplicate MAT name: {name}')
        if grid is not None:
            if (not isinstance(grid, (tuple, list)) or len(grid) != 3 or not all(map(_positive, grid))
                    or grid[2] > max(grid[:2]).bit_length()):
                raise ValueError(f'Invalid (width, height, level count) for {name}')
        grids[key] = grid
    return grids


def _triangle(a, b, c, remaining):
    """For a nondegenerate triangle return (True, False or inconclusive, columns tested).

    Scan along the short axis. Each column intersects a single interval.
    Center a limited search around the thickest part (the middle vertex
    along that axis). A budget cutoff is never a negative result.
    """
    x0, y0 = a
    x1, y1 = b
    x2, y2 = c
    if max(x0, x1, x2) - min(x0, x1, x2) > max(y0, y1, y2) - min(y0, y1, y2):
        a, b, c = (y0, x0), (y1, x1), (y2, x2)
    (ax, ay), (bx, by), (cx, cy) = sorted((a, b, c))
    if ax == cx:
        return None, 0
    left = ceil(ax - .5 - _EPS)
    right = floor(cx - .5 + _EPS)
    width = right - left + 1
    if width <= 0:
        return False, 0

    count = min(remaining, _MAX_COLUMNS, width)
    start = min(max(left, floor(bx) - count // 2), right - count + 1)
    for i in range(count):
        x = min(cx, max(ax, start + i + .5))
        lo = ay + (cy - ay) * ((x - ax) / (cx - ax))
        if x < bx or bx == cx:
            hi = ay + (by - ay) * ((x - ax) / (bx - ax))
        else:
            hi = by + (cy - by) * ((x - bx) / (cx - bx))
        if lo > hi:
            lo, hi = hi, lo
        if ceil(lo - .5 - _EPS) <= floor(hi - .5 + _EPS):
            return True, i + 1
    return (None if count < width else False), count


def _fan(uvs, pixel_scale):
    """Indices of non-collapsed triangles in the native corner order."""
    x, y = uvs[0]
    for i in range(1, len(uvs) - 1):
        u, v = uvs[i]
        s, t = uvs[i + 1]
        if abs((u - x) * (t - y) - (s - x) * (v - y)) * pixel_scale > _FLAT:
            yield i


def _coverage(uvs, grid, cap, levels, swatch, budget):
    w, h, stored = grid
    u, v = (min(w, cap[0]), min(h, cap[1])) if cap else (w, h)
    if any(abs(x) * (w / u) > _MAX_PIXEL or abs(y) * (h / v) > _MAX_PIXEL for x, y in uvs):
        return 'out_of_range', {n: 'unresolved' if n < stored else 'unavailable' for n in levels}, budget
    fan = list(_fan(uvs, (w / u) * (h / v)))
    if fan:
        kind = 'nondegenerate'
    elif all(p == uvs[0] for p in uvs):
        kind = 'swatch' if swatch else 'point'
    else:
        kind = 'line'
    results = {}
    for level in levels:
        if level >= stored:
            results[level] = 'unavailable'
        elif not fan:
            results[level] = 'collapsed'
        else:
            # Keep tiled UVs unwrapped. Translating V by one full height does
            # not affect the center lattice, including odd and 1-pixel mips.
            sx, sy = max(1, w >> level) / u, max(1, h >> level) / v
            points = [(x * sx, y * sy) for x, y in uvs]
            results[level] = 'missed'
            for i in fan:
                hit, scans = _triangle(points[0], points[i], points[i + 1], budget)
                budget -= scans
                if hit:
                    results[level] = 'hit'
                    break
                if hit is None:
                    results[level] = 'unresolved'
    return kind, results, budget


def _summary(levels):
    counts = dict.fromkeys(('faces', 'untextured', 'color_only', 'invalid_material', 'invalid_uv',
                            'missing_material', 'point', 'swatch', 'line', 'nondegenerate', 'out_of_range',
                            'missed', 'unavailable', 'unresolved'), 0)
    per_level = {str(level): dict.fromkeys(('hit', 'missed', 'collapsed', 'no_center',
                                            'unavailable', 'unresolved'), 0) for level in levels}
    return {'counts': counts, 'per_level': per_level}


def _count(summary, kind, results):
    counts = summary['counts']
    counts['faces'] += 1
    counts[kind] += 1
    for issue in ('missed', 'unavailable', 'unresolved'):
        if issue in results.values():
            counts[issue] += 1
    for level, result in results.items():
        totals = summary['per_level'][str(level)]
        totals[result] += 1
        if result in ('missed', 'collapsed'):
            totals['no_center'] += 1


def auditUvCoverage(model, dimensions, *, logical_size=None, mip_levels=(0,), swatch_materials=(),
                    geoset=None, detail_limit=DETAIL_LIMIT):
    """Inspect native textured faces, without modifying or loading any assets.

    Supply the model from load3do and dimensions from readUvDimensions.
    For JK 2.1, None or 0 uses physical UV units. A positive logical_size
    caps each axis independently, so 256 keeps smaller retail grids intact.
    Use 1 for normalized UVs. Mip 0 is the stored base image. Missing levels
    are reported separately. Only named materials' point UVs are accepted as
    intentional swatches. Material names are case insensitive.

    Counts refer to faces, never fan triangles. 'missed' counts positive-area
    faces missing all centers at any selected level. Per-level 'no_center'
    additionally includes points, swatches and lines. Fans whose triangles
    each have twice-area <= 1e-7 base texels are considered collapsed. Detail rows use zero-based
    geoset, mesh and face list indices. Set detail_limit=None for complete lists.
    """
    cap = _cap(logical_size)
    levels = tuple(mip_levels)
    if (not levels or not all(type(n) is int and 0 <= n <= 30 for n in levels)
            or len(set(levels)) != len(levels)):
        raise ValueError('mip_levels must contain distinct integer indices from 0 to 30')
    if geoset is not None and (type(geoset) is not int or not 0 <= geoset < len(model.geosets)):
        raise ValueError('geoset must index an existing geoset')
    if detail_limit is not None and (type(detail_limit) is not int or detail_limit < 0):
        raise ValueError('detail_limit must be a nonnegative integer or None')
    if isinstance(swatch_materials, str):
        raise ValueError('swatch_materials must be a sequence of material names')
    swatches = {name.casefold() for name in swatch_materials}
    grids = _grids(dimensions)
    report = _summary(levels)
    rows = {}
    # Invalid indices and missed base samples precede lower mip warnings
    # and intentional swatches even if the caller requests just one example.
    buckets = [[] for _ in range(5)]
    total = 0
    budget = _MAX_SCANS
    for g, group in enumerate(model.geosets):
        if geoset is not None and g != geoset:
            continue
        for m, mesh in enumerate(group.meshes):
            for f, face in enumerate(mesh.faces):
                slot = face.materialIdx
                if face.geometryMode != GeometryMode.Texture or slot == -1:
                    _count(report, 'untextured', {})
                    continue
                results = {}
                name = None
                row = None
                if not 0 <= slot < len(model.materials):
                    kind = 'invalid_material'
                else:
                    name = model.materials[slot]
                    key = name.replace('\\', '/').split('/')[-1].casefold()
                    grid = grids.get(key)
                    if slot not in rows:
                        rows[slot] = dict(_summary(levels), slot=slot, material=name[:128],
                                          dimensions=list(grid) if grid else None)
                    row = rows[slot]
                    idxs = face.uvIdxs
                    if key not in grids:
                        kind = 'missing_material'
                    elif grid is None:
                        kind = 'color_only'
                    elif (len(idxs) < 3 or len(idxs) != len(face.vertexIdxs)
                          or any(not 0 <= i < len(mesh.uvs) for i in idxs)):
                        kind = 'invalid_uv'
                    else:
                        uvs = [mesh.uvs[i] for i in idxs]
                        if any(not isfinite(x) or not isfinite(y) for x, y in uvs):
                            kind = 'invalid_uv'
                        else:
                            kind, results, budget = _coverage(uvs, grid, cap, levels, key in swatches, budget)

                _count(report, kind, results)
                if row is not None:
                    _count(row, kind, results)
                if kind == 'color_only' or (kind == 'nondegenerate' and all(v == 'hit' for v in results.values())):
                    continue
                total += 1
                if kind in ('invalid_material', 'invalid_uv'):
                    rank = 0
                elif results.get(0) == 'missed':
                    rank = 1
                elif kind in ('line', 'point', 'missing_material') or 'unresolved' in results.values():
                    rank = 2
                elif kind == 'swatch' and 'unavailable' not in results.values():
                    rank = 4
                else:
                    rank = 3
                if detail_limit is None or len(buckets[rank]) < detail_limit:
                    example = {'geoset': g, 'mesh': m, 'face': f, 'slot': slot,
                               'material': name[:128] if name else None, 'kind': kind}
                    for issue in ('missed', 'unavailable', 'unresolved'):
                        if issue in results.values():
                            example[issue + '_levels'] = [n for n, v in results.items() if v == issue]
                    buckets[rank].append(example)

    counts = report['counts']
    if counts['invalid_material'] or counts['invalid_uv']:
        status = 'incompatible'
    elif any(counts[key] for key in ('missing_material', 'line', 'point', 'missed', 'unavailable', 'unresolved')):
        status = 'review'
    else:
        status = 'clear'
    report.update(status=status, logical_size=cap, mip_levels=list(levels),
                  materials_total=len(rows), materials=[rows[k] for k in sorted(rows)][:detail_limit],
                  examples_total=total, examples=[e for group in buckets for e in group][:detail_limit])
    return report
