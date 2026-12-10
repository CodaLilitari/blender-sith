# SPDX-License-Identifier: GPL-3.0-or-later
"""Directed surface penetration during layered native KEY playback, based on Red's whole-body audit."""
from dataclasses import dataclass
from itertools import permutations

import numpy as np

from .pose import blendLocalPose, jointFrames, meshFrames
from .segmentation import rigidParts, windingNumbers, _pointTriangleDistance


@dataclass(frozen=True)
class Attachment:
    """Static external 3DO carried in one joint's frame, including its own hierarchy and pivots."""
    name: str
    joint: int
    model: object
    geoset: int = 0


def _transform(points, matrix):
    return points @ matrix[:3, :3].T + matrix[:3, 3]


def _meshTriangles(model, geoset):
    if not 0 <= geoset < len(model.geosets):
        raise ValueError(f'3DO has no geoset {geoset}')
    meshes = model.geosets[geoset].meshes
    for i, node in enumerate(model.meshHierarchy):
        if node.meshIdx is None or node.meshIdx < 0:
            continue
        mesh = meshes[node.meshIdx]
        vertices = np.asarray(mesh.vertices, dtype=float)
        indices = [(face.vi[0], a, b) for face in mesh.faces for a, b in zip(face.vi[1:], face.vi[2:])]
        if indices:
            triangles = vertices[indices]
            edges = triangles[:, 1:] - triangles[:, :1]
            valid = np.linalg.norm(np.cross(edges[:, 0], edges[:, 1]), axis=1) > 0
            if np.any(valid):
                yield i, triangles[valid]


class BodyGeometry:
    """Collect drawable native triangles and stable, area-stratified surface probes.

    Parts use hierarchy owner indices from rigidParts; named attachments become additional
    parts. Each triangle stays on its own drawable node even if a child inside a group moves.
    """
    def __init__(self, model, *, joints=None, geoset=0, attachments=(), samples=160, probeRanges=()):
        if not isinstance(samples, int) or samples < 1:
            raise ValueError('samples must be a positive integer')
        self.model = model
        owners = rigidParts(model, joints)
        chunks = {}
        for i, triangles in _meshTriangles(model, geoset):
            chunks.setdefault(owners[i], []).append((i, triangles, False))
        for item in attachments:
            if not isinstance(item.name, str) or not item.name or item.name in chunks:
                raise ValueError('attachments require unique non-empty names')
            if not 0 <= item.joint < len(owners):
                raise ValueError(f'unknown attachment joint {item.joint}')
            frames = jointFrames(item.model, blendLocalPose(item.model, []))
            carried = meshFrames(item.model, frames)
            pieces = [_transform(tris, carried[i]) for i, tris in _meshTriangles(item.model, item.geoset)]
            if not pieces:
                raise ValueError(f'attachment {item.name} has no usable faces')
            chunks[item.name] = [(item.joint, np.concatenate(pieces), True)]
        self.chunks = chunks
        self.probes = {}
        for label, pieces in chunks.items():
            tri = np.concatenate([tris for _, tris, _ in pieces])
            areas = np.linalg.norm(np.cross(tri[:, 1]-tri[:, 0], tri[:, 2]-tri[:, 0]), axis=1)
            cumulative = np.cumsum(areas)
            seq = np.arange(samples) + .5
            triIndex = np.searchsorted(cumulative, seq * cumulative[-1] / samples)
            # Two irrational increments distribute the points over each sampled triangle.
            u = np.sqrt(np.mod(seq * .7548776662466927, 1))
            v = np.mod(seq * .5698402909980532, 1)
            bary = np.stack((1-u, u*(1-v), u*v), axis=1)
            self.probes[label] = triIndex, bary
        if probeRanges:
            rest = jointFrames(model, blendLocalPose(model, []))
            points = self.world(rest)
            restricted = set()
            for part, endJoint, lower, upper in probeRanges:
                if (part not in self.chunks or not isinstance(part, int) or not 0 <= endJoint < len(owners)
                        or part in restricted or not np.isfinite([lower, upper]).all() or lower >= upper):
                    raise ValueError('invalid probe range (part, endJoint, lower, upper)')
                restricted.add(part)
                axis = rest[endJoint, :3, 3] - rest[part, :3, 3]
                length = np.dot(axis, axis)
                if length == 0:
                    raise ValueError('probe range needs two distinct joint positions')
                fraction = (points[part][1] - rest[part, :3, 3]) @ axis / length
                keep = (fraction >= lower) & (fraction <= upper)
                if not keep.any():
                    raise ValueError(f'probe range removed every surface sample from part {part}')
                indices, bary = self.probes[part]
                self.probes[part] = indices[keep], bary[keep]

    def world(self, frames, parts=None):
        carried = meshFrames(self.model, frames)
        out = {}
        for label in self.chunks if parts is None else parts:
            pieces = self.chunks[label]
            triangles = np.concatenate([_transform(t, frames[i] if attachment else carried[i])
                                        for i, t, attachment in pieces])
            indices, bary = self.probes[label]
            points = (triangles[indices] * bary[:, :, None]).sum(axis=1)
            out[label] = (triangles, points)
        return out

    def pairs(self, selected):
        pairs = list(permutations(self.chunks, 2)) if selected is None else list(dict.fromkeys(map(tuple, selected)))
        for a, b in pairs:
            if a == b or a not in self.chunks or b not in self.chunks:
                raise ValueError(f'invalid directed pair {a!r} into {b!r}')
        return pairs


def penetration(points, triangles, *, margin=0.):
    """Depth in JK units; a margin extends the collision penalty outside the surface."""
    if not np.isfinite(margin) or margin < 0:
        raise ValueError('margin must be finite and nonnegative')
    out = np.zeros(len(points))
    low = triangles.min(axis=(0, 1)) - margin
    high = triangles.max(axis=(0, 1)) + margin
    insideBox = np.all((points >= low) & (points <= high), axis=1)
    q = points[insideBox]
    if not len(q):
        return out
    inside = abs(windingNumbers(q, triangles)) > .5
    active = np.ones(len(q), dtype=bool) if margin else inside
    distances = _pointTriangleDistance(q[active], triangles)
    result = np.zeros(len(q))
    result[active] = np.maximum(0, margin + np.where(inside[active], distances, -distances))
    out[insideBox] = result
    return out


def auditBody(geometry, timeline, *, baseline=(), pairs=None, feet=(), tolerance=.0002):
    """Worst directed share and deepest sample independently, compared with the supplied stand.

    timeline supplies (frame label, list of PoseLayers) so each clip can use its own FPS.
    Foot lows use all polygon vertices and the lowest baseline foot in the model frame.
    """
    if not np.isfinite(tolerance) or tolerance < 0:
        raise ValueError('tolerance must be finite and nonnegative')
    pairs = geometry.pairs(pairs)
    feet = tuple(feet)
    if any(f not in geometry.chunks for f in feet):
        raise ValueError('unknown foot part')
    selected = set(feet).union(part for pair in pairs for part in pair)
    def world(layers):
        return geometry.world(jointFrames(geometry.model, blendLocalPose(geometry.model, layers)), selected)
    def measure(scene, pair):
        a, b = pair
        depths = penetration(scene[a][1], scene[b][0])
        return float(np.mean(depths > tolerance)), float(depths.max())
    baseline = tuple(baseline)
    stand = world(baseline)
    rest = world(()) if baseline else stand
    records = []
    for pair in pairs:
        share, depth = measure(stand, pair)
        restShare, restDepth = measure(rest, pair) if baseline else (share, depth)
        records.append(dict(source=pair[0], target=pair[1], standShare=share, standDepth=depth,
                            restShare=restShare, restDepth=restDepth,
                            share=-1., depth=-1., shareFrame=None, depthFrame=None))
    floor = min((stand[f][0][..., 2].min() for f in feet), default=None)
    floorRows = {f: dict(part=f, lowest=None, frame=None) for f in feet}
    count = 0
    for frame, layers in timeline:
        frame = float(frame)
        if not np.isfinite(frame):
            raise ValueError('frame must be finite')
        count += 1
        scene = world(layers)
        for pair, row in zip(pairs, records):
            share, depth = measure(scene, pair)
            if share > row['share']:
                row.update(share=share, shareFrame=frame)
            if depth > row['depth']:
                row.update(depth=depth, depthFrame=frame)
        for foot, row in floorRows.items():
            low = float(scene[foot][0][..., 2].min() - floor)
            if row['lowest'] is None or low < row['lowest']:
                row.update(lowest=low, frame=frame)
    if not count:
        raise ValueError('timeline has no poses')
    return dict(frames=count, pairs=records, feet=list(floorRows.values()), floor=floor)
