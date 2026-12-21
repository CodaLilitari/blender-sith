# SPDX-License-Identifier: GPL-3.0-or-later
"""Native 3DO look development. NumPy only. Coordinates are top-left, in pixels.

The albedo/part views are diagnostic, with no lighting or vertex colours. Both
views and the projector use the same orthographic camera and visibility pass.
"""
from dataclasses import dataclass
from pathlib import Path
import math
import struct
import zlib

import numpy as np

from .materials import _decode_level_rgb01
from .pose import PoseLayer, poseModel, posedNodeVertices
from ..material.cmp import ColorMap
from ..material.mat import MatType, readMatRaw
from ..material.matWriter import _next_coverage, kMatColorFormats


def pngBytes(pixels):
    """Encode a top-first RGB byte image without colour transforms."""
    pixels = np.ascontiguousarray(pixels, dtype=np.uint8)
    h, w, channels = pixels.shape
    if channels != 3 or not w or not h:
        raise ValueError("Expected an RGB image")

    def chunk(name, data):
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))

    raw = b"".join(b"\0" + row.tobytes() for row in pixels)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 4)) + chunk(b"IEND", b""))


def _page(path, palette, level):
    raw = readMatRaw(path)
    if raw.header.type == MatType.Color:
        if not palette or not raw.records:
            raise ValueError("Colour-only MAT needs a CMP and colour record")
        return np.array([[(*palette.palette[raw.records[0].color_index], 255)]], np.uint8), (1, 1), 0
    if not raw.cels:
        raise ValueError("Empty MAT")
    cel = raw.cels[0]
    h = cel.header
    level = min(level, len(cel.levels) - 1)
    width, height = max(1, h.width >> level), max(1, h.height >> level)
    if width * height > 4096 ** 2:
        raise ValueError("Texture preview limit is 16 megapixels per page")
    ci = raw.header.color_info
    for channel in ("red", "green", "blue", "alpha"):
        bits, shift = getattr(ci, channel + "_bpp"), getattr(ci, channel + "_shl")
        if not 0 <= bits <= ci.bpp or (bits and not 0 <= shift <= ci.bpp - bits):
            raise ValueError("Invalid MAT bit layout")
    rgb, mask = _decode_level_rgb01(cel.levels[level], width, height, raw, palette,
                                     h.transparent_color_num if h.transparent else None)
    if rgb is None:
        raise ValueError("Indexed MAT needs an explicit CMP")
    rgba = np.empty((width * height, 4), np.uint8)
    rgba[:, :3] = np.rint(rgb * 255)
    rgba[:, 3] = mask * 255
    return rgba.reshape(height, width, 4), (h.width, h.height), level


@dataclass
class Surface:
    points: np.ndarray     # triangle, corner, XYZ
    uv: np.ndarray         # triangle, corner, normalized UV with downward V
    slot: np.ndarray
    node: np.ndarray
    normal: np.ndarray
    pages: dict
    info: dict


def loadSurface(model, paths, *, logical_size=0, palette=None, level=0, key=None, frame=0):
    """Use only provided files, never interpret a model's material names as paths."""
    table = {Path(p).name.casefold(): p for p in paths}
    if len(table) != len(paths):
        raise ValueError("Ambiguous MAT basenames")
    palette = ColorMap.load(palette) if palette else None
    pages, units, levels, cache = {}, {}, {}, {}
    pixels = 0
    for idx, name in enumerate(model.materials):
        basename = name.replace("\\", "/").split("/")[-1].casefold()
        if basename not in table:
            raise ValueError("Missing MAT in supplied folder: " + basename)
        if basename not in cache:
            cache[basename] = _page(table[basename], palette, level)
            pixels += cache[basename][0].size // 4
            if pixels > 48 * 1024 * 1024:
                raise ValueError("Too many decoded MAT pixels, select a reduced mip")
        page, size, actual = cache[basename]
        pages[idx] = page
        units[idx] = np.minimum(size, logical_size) if logical_size else np.array(size)
        levels[name] = actual
    layers = [PoseLayer(key, frame)] if key is not None else []
    pose = poseModel(model, layers, vertices=False)
    xyz, uv, slots, nodes, normals = [], [], [], [], []
    for node, coords in posedNodeVertices(model, pose.frames).items():
        mesh = model.geosets[0].meshes[model.meshHierarchy[node].meshIdx]
        tex = np.asarray([tuple(t) for t in mesh.uvs], dtype=float).reshape(-1, 2)
        for face in mesh.faces:
            if int(face.geometryMode) < 3 or len(face.vertexIdxs) < 3:
                continue
            if len(xyz) + len(face.vertexIdxs) - 2 > 250000:
                raise ValueError("Preview limit is 250000 posed triangles")
            slot = face.materialIdx
            if min(face.vertexIdxs) < 0 or max(face.vertexIdxs) >= len(coords):
                raise ValueError("Invalid vertex index")
            if slot < 0 or int(face.geometryMode) == 3:
                slot = -1
                mapped = np.zeros((len(face.vertexIdxs), 2))
            else:
                if slot not in pages or len(face.uvIdxs) != len(face.vertexIdxs):
                    raise ValueError("Invalid material or UV count")
                if min(face.uvIdxs) < 0 or max(face.uvIdxs) >= len(tex):
                    raise ValueError("Invalid UV index")
                mapped = tex[face.uvIdxs] / units[slot]
            normal = pose.meshFrames[node, :3, :3] @ tuple(face.normal)
            for index in range(1, len(face.vertexIdxs) - 1):
                tri = [0, index, index + 1]
                xyz.append(coords[[face.vertexIdxs[i] for i in tri]])
                uv.append(mapped[tri])
                slots.append(slot)
                nodes.append(node)
                normals.append(normal)
    if not xyz or not all(np.isfinite(a).all() for a in (xyz, uv, normals)):
        raise ValueError("Expected finite, drawable triangles")
    return Surface(np.array(xyz), np.array(uv), np.array(slots), np.array(nodes),
                   np.array(normals), pages, {"triangles": len(xyz), "actual_levels": levels,
                                             "logical_size": logical_size, "cel": 0, "geoset": 0})


def _samples(tri, width, height, *, half_open=False):
    """Yield bounded batches of triangle IDs, pixel offsets and barycentric weights."""
    # Clip before conversion so huge projected coordinates never wrap int indices.
    lo = np.clip(np.ceil(tri.min(1) - .50000001), 0, [width, height]).astype(np.int64)
    hi = np.clip(np.floor(tri.max(1) + .50000001), 0, [width, height]).astype(np.int64)
    span = np.maximum(hi - lo, 0)
    a = tri[:, 1] - tri[:, 0]
    b = tri[:, 2] - tri[:, 0]
    det = a[:, 0] * b[:, 1] - a[:, 1] * b[:, 0]
    area = span[:, 0] * span[:, 1]
    area[np.abs(det) < 1.e-10] = 0
    ends = np.cumsum(area)
    if not len(ends):
        return
    if ends[-1] > 120_000_000:
        raise ValueError("Excessive raster work, reduce resolution or check overlapping geometry")
    for start in range(0, int(ends[-1]), 131072):
        index = np.arange(start, min(start + 131072, ends[-1]), dtype=np.int64)
        ids = np.searchsorted(ends, index, side="right")
        local = index - (ends[ids] - area[ids])
        x = lo[ids, 0] + local % span[ids, 0]
        y = lo[ids, 1] + local // span[ids, 0]
        dx = x + .5 - tri[ids, 0, 0]
        dy = y + .5 - tri[ids, 0, 1]
        s = (b[ids, 1] * dx - b[ids, 0] * dy) / det[ids]
        t = (a[ids, 0] * dy - a[ids, 1] * dx) / det[ids]
        keep = (s >= -1.e-8) & (t >= -1.e-8) & (s + t <= 1.00000001)
        if half_open:
            # Top-left tie break. A shared diagonal inside a quad is not an
            # overlapping island. Make ownership independent of winding.
            for i, distance in enumerate((1-s-t, s, t)):
                edge = tri[ids, (i+2) % 3] - tri[ids, (i+1) % 3]
                edge *= np.sign(det[ids])[:, None]
                inclusive = (edge[:, 1] < 0) | ((edge[:, 1] == 0) & (edge[:, 0] > 0))
                keep &= (distance > 1.e-8) | inclusive
        if np.any(keep):
            yield ids[keep], (x + y * width)[keep], np.column_stack((1-s-t, s, t))[keep]


def _samplePages(surface, ids, bary):
    result = np.full((len(ids), 4), [148, 148, 148, 255], dtype=np.uint8)
    samples = np.einsum("ij,ijk->ik", bary, surface.uv[ids]) % 1
    slots = surface.slot[ids]
    for slot in np.unique(slots):
        if slot < 0:
            continue
        keep = slots == slot
        page = surface.pages[slot]
        x, y = (samples[keep] * page.shape[1::-1]).astype(int).T
        result[keep] = page[y % page.shape[0], x % page.shape[1]]
    return result


def preview(surface, *, size=768, yaw=0., center=None, span=None):
    """Front is +Y. Returns matching colour and rigid-part views plus projection data."""
    angle = math.radians(yaw)
    s, c = math.sin(angle), math.cos(angle)
    basis = np.array([[-c, s, 0], [0, 0, -1], [s, c, 0]])
    if center is None:
        bounds = surface.points.reshape(-1, 3)
        center = (bounds.min(0) + bounds.max(0)) / 2
    projected = (surface.points - center) @ basis.T
    if span is None:
        span = max(1.e-8, 2.1 * float(np.max(np.abs(projected[:, :, :2]))))
    projected[:, :, :2] = projected[:, :, :2] * size / span + size / 2
    depth = np.full(size * size, -np.inf)
    owner = np.full(size * size, -1, dtype=int)
    color = np.full((size * size, 3), [83, 92, 107], np.uint8)
    for ids, pix, weights in _samples(projected[:, :, :2], size, size, half_open=True):
        rgba = _samplePages(surface, ids, weights)
        z = np.einsum("ij,ij->i", weights, projected[ids, :, 2])
        z[rgba[:, 3] == 0] = -np.inf
        np.maximum.at(depth, pix, z)
        show = np.isfinite(z) & (z == depth[pix])
        owner[pix[show]] = ids[show]
        color[pix[show]] = rgba[show, :3]
    visible = owner >= 0
    if not np.any(visible):
        raise ValueError("Nothing visible, check the selected camera")
    parts = color.copy()
    nodes = surface.node[owner[visible]]
    parts[visible] = (nodes[:, None] * [151, 67, 107] + [19, 94, 131]) % 202 + 42
    info = dict(surface.info, center=list(center), span=span, yaw=yaw, size=size,
                visible_nodes=np.unique(nodes).tolist(), visible_pixels=int(visible.sum()))
    return (color.reshape(size, size, 3), parts.reshape(size, size, 3), info,
            (projected[:, :, :2], owner, surface.normal @ basis[2], size))


def _fit(anchors):
    pairs = np.asarray(anchors, dtype=float)
    if pairs.ndim != 2 or pairs.shape[1] != 4 or len(pairs) < 2 or not np.isfinite(pairs).all():
        raise ValueError("Give paired preview and reference pixel coordinates")
    x, y, u, v = pairs.T
    if np.ptp(x) < 1 or np.ptp(y) < 1:
        raise ValueError("Landmarks must span both axes")
    slope, shift = np.linalg.lstsq(np.column_stack((x, np.ones_like(x))), u, rcond=None)[0]
    rows, inverse = np.unique(y, return_inverse=True)
    dest = np.bincount(inverse, weights=v) / np.bincount(inverse)
    if slope <= 0 or np.any(np.diff(dest) <= 0):
        raise ValueError("Landmarks would fold or mirror the reference")
    return slope, shift, rows, dest


def project(surface, camera, slot, reference, anchors, *, strength=1.):
    """Bake an RGBA feature mask into one opaque, single-tile page. Leave holes unchanged."""
    slope, shift, rows, dest = _fit(anchors)
    screen, owner, facing, side = camera
    image = surface.pages[slot]
    if (image[:, :, 3] != 255).any():
        raise ValueError("RGB565 cannot preserve this page's transparency")
    height, width = image.shape[:2]
    ids = np.flatnonzero(surface.slot == slot)
    if not len(ids):
        raise ValueError("No textured triangles on that page")
    coords = surface.uv[ids].copy()
    # Allow the JK [-1,0] V convention, including exact endpoints. Avoid
    # silently wrapping a triangle which really crosses a tile boundary.
    coords -= np.floor(coords.min(axis=1, keepdims=True) + 1.e-7)
    if coords.max() > 1.0000001:
        raise ValueError("Unwrap triangles crossing tile boundaries before projection")
    coords *= [width, height]
    # Reject shared texels even when one of their surfaces is occluded.
    counts = np.zeros(width * height, np.uint32)
    touched = np.zeros(len(coords), bool)
    for faces, pix, _ in _samples(coords, width, height, half_open=True):
        np.add.at(counts, pix, 1)
        touched[faces] = True
    # Reserve point swatches and vertex/centroid samples of unsampled slivers.
    # This only measures conflicts on the chosen sampling grid.
    small = coords[~touched]
    for sample in (*small.transpose(1, 0, 2), small.mean(axis=1)):
        x, y = np.floor(sample).astype(int).T
        counts[(y % height) * width + x % width] = 2
    painted = np.zeros(width * height, bool)
    out = image.reshape(-1, 4).astype(np.float32) / 255
    applied = 0
    for faces, pix, weights in _samples(coords, width, height, half_open=True):
        tri = ids[faces]
        x, y = np.einsum("ij,ijk->ik", weights, screen[tri]).T
        inside = ((x >= 0) & (x < side) & (y >= 0) & (y < side) & (y >= rows[0]) &
                  (y <= rows[-1]) & (facing[tri] > 0) & (counts[pix] == 1))
        x, y, tri, pix = x[inside], y[inside], tri[inside], pix[inside]
        # Require this very triangle in the z-buffer. Infer no colour across
        # an occluder, even where the material is shared with the occluder.
        visible = owner[y.astype(int) * side + x.astype(int)] == tri
        u = slope * x + shift
        v = np.interp(y, rows, dest)
        keep = visible & (u >= 0) & (v >= 0) & (u < reference.shape[1]) & (v < reference.shape[0])
        rgba = reference[v[keep].astype(int), u[keep].astype(int)]
        alpha = rgba[:, 3:4] * strength
        dst = pix[keep]
        out[dst, :3] += alpha * (rgba[:, :3] - out[dst, :3])
        painted[dst] = alpha[:, 0] > 0
        applied += int(np.count_nonzero(alpha))
    if not applied:
        raise ValueError("No visible masked texels, check the selected page, normals, camera and landmarks")
    return out.reshape(height, width, 4), painted.reshape(height, width), dict(projected_texels=applied,
        shared_texels_skipped=int(np.count_nonzero(counts > 1)), x_scale=slope, x_shift=shift,
        model_rows=rows.tolist(), reference_rows=dest.tolist())

def checkTarget(raw):
    """Avoid losing a cel, palette, alpha or colour key in an RGB565 patch."""
    if (len(raw.cels) != 1 or len(raw.records) != 1 or raw.cels[0].header.transparent
            or raw.header.color_info != kMatColorFormats["RGB565"]):
        raise ValueError("Project into one opaque, standard RGB565 cel")


def preserveOutsideMask(original, encoded, painted):
    """Restore original 565 words wherever a projected sample has zero support.

    Preserve matching original mip levels too. New levels, if requested, have
    no original counterpart and retain the writer's fresh filtered colours.
    """
    checkTarget(original)
    result = readMatRaw(encoded)
    checkTarget(result)
    levels = result.cels[0].levels
    header = result.cels[0].header
    old = original.cels[0]
    if painted.shape != (header.height, header.width) or painted.shape != (old.header.height, old.header.width):
        raise ValueError("Mask and MAT dimensions differ")
    data = bytearray(encoded)
    start = len(data) - sum(map(len, levels))
    support = painted.astype(float)
    for i, (before, after) in enumerate(zip(old.levels, levels)):
        if i:
            support = _next_coverage(support)
        values = np.frombuffer(data, "<u2", len(after) // 2, start)
        np.copyto(values, np.frombuffer(before, "<u2"), where=support.ravel() == 0)
        start += len(after)
    return bytes(data)
