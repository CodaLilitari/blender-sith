# SPDX-License-Identifier: GPL-3.0-or-later
"""Close the seams between a character's rigid pieces, so a bent joint shows surface, not the room.

A character cut into rigid pieces where the source skin crosses a joint has two open rims at
every cut: the thigh ends in a ring of open edges and the calf begins with the same ring. When
the joint bends far, the rims part, and the engine, which skips faces seen from behind
(``rdModel3_DrawMesh``), shows the room through both open ends: the lower leg looks detached.
``sith.audit.articulation`` measures the gap between the two pieces and counts every polygon as
cover, whichever way it faces, so by its own account an opening seen into an open shell can be
missed. Keeping the pieces seated (``sith.key.keyReseat``) narrows the gap; it cannot close the
ends, because that needs surface. ``closeSeams`` adds the surface and changes nothing else.

Where the seams are (Coda's method, from her Empire at War players): the open boundary edges of
every piece are welded in the rest pose, and edges that two pieces both have are a seam between
them. A seam of fewer than ``minEdges`` edges (3, her number) is left. Pieces that keep their
rest-pose relation in every KEY given are not a joint and are skipped. Give the KEYs the model's
puppet plays and no others: a KEY made for another skeleton has tracks at node numbers that mean
something else on this model, and makes a piece that rides on its neighbour look like a joint.

How each piece is closed, on its own side of the seam:

- A run of seam edges that goes all the way round is closed whole, whoever the neighbours are.
  A loop shared with several neighbours that cannot be closed whole is tried again neighbour by
  neighbour. Edges that do not go all the way round get the same closure without the face from
  the last vertex back to the first. A run that passes one place twice is left.
- The closure is a fan from the rim to one new vertex (``rows`` 1), or a dome of ``rows`` rows.
  Its base is the rim's own vertices, so there is no crack along the rim. Each column continues
  the texture of the face on its rim edge, folded back over the edge; closure faces copy that
  face's material, type, modes and colour.
- The new vertex is tried at ``CLOSURE_STEPS``, in order: ``height`` rim radii toward the
  neighbour, half that, flat, then recessed into the piece itself along the rim's normal (a
  socket, down to 12 times ``height``), then sockets along the piece's own axis.
- The first step that keeps the closure out of sight in the rest pose is used, so the model
  looks the same standing still. Two tests decide. Rays first: from four points of every
  closure triangle in 42 directions, a closure is wrong where nothing of the body is in front of
  it and the skin of its own piece or of a seam neighbour is behind it (one stray pair in a
  thousand passes). Then pixels: the closure is drawn against the depth of the unchanged model
  in ``REST_VIEWS`` and may cover at most ``letPass`` pixels of body, summed over the views.
  Covering the room where the unchanged model showed the room is what a closure is for and is
  never counted. A closure that covers more is moved one step on and the model is built again.
- A closure that would take its mesh over the engine's limits (``sith.audit.budget``) goes to a
  piece that rides with it instead: one that keeps its rest-pose relation to it in every KEY and
  has room, such as the overflow piece of a full torso. That piece gets its own copy of the rim.
  With no such piece the closure is left. The longest runs of a piece are closed first, so the
  short ones are what a full mesh leaves.

Every closure left open is listed with its reason. The usual ones: the run is shorter than
``minEdges``; the mesh is at its limit, so the closure needs a piece split first; or no step
stays out of sight, which happens where the rim is far from flat or the source had two shells
(a boot under a trouser leg).

Measured (2026-12-14, ``rows`` 1, ``height`` 0.12): Red's research script closed 48 Battlefront II
players (1,466 closures, 219 left open) and 21 Empire at War players (650 and 190), reading every
stock KEY. With the same KEYs this module, as first committed, gave 54 of those 69 bodies the same
faces. With the puppet's KEYs and carried closures, 16 bodies that have overflow pieces were
closed again: 492 closures where the script made 652, none of them on a seam that never opens,
and 6 left at a mesh limit where the script left 36 on joints. ``docs/seam-closures.md`` has the
numbers.

Limits. The closures close each piece's end, not the notch that opens between the two closed
ends on the outside of a far bend: there the joint still shows a gap, now with surface on both
sides of it instead of the room (``auditArticulation`` on a tube bent 90 degrees at its rim
counts as many lines after as before). Only one geoset changes; a model with several detail
levels needs the call for each. A mesh carried by more than one node is drawn and not closed.
Every face is taken as opaque: a body whose texture has cut-out texels is judged as if they were
solid. The rest-pose tests look at the rest pose only, so a closure may show in a motion that
folds a piece into its neighbour; check the result in the poses that matter and in the game.
Each closure is judged on its own: one that stands behind another is still counted.
"""

import argparse
import copy
import json
import math
from pathlib import Path
import sys
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

import numpy as np

from .model3doEdit import copyModel, weldPositions
from ..audit.budget import kBudgetTargets, kModelLimits
from ..audit.pose import PoseLayer, poseModel, restPose
from ..types import Vector2f, Vector3f

__all__ = ['CLOSURE_STEPS', 'REST_VIEWS', 'REST_PIXELS_LET_PASS', 'pieceSeams', 'stillPairs', 'closeSeams',
           'closeSeamsFiles']

# Where the closure's new vertex is tried, in this order. ('height', m): m times ``height`` rim
# radii along the rim's normal, positive toward the neighbour, negative into the piece itself.
# ('axis', f): this far from the rim's centre toward the middle of the piece's own vertices
# near the rim, for a rim that sits askew on its piece.
CLOSURE_STEPS: Tuple[Tuple[str, float], ...] = (
    ('height', 1.0), ('height', 0.5), ('height', 0.0), ('height', -1.0), ('height', -2.0), ('height', -4.0),
    ('height', -6.0), ('height', -8.0), ('height', -12.0), ('axis', 0.35), ('axis', 0.65), ('axis', 1.0))

# (azimuth, elevation) in degrees, as ``sith.audit.articulation.cameraDirection`` reads them:
# azimuth 0 looks at the character's front. Eight level views and four raised or lowered.
REST_VIEWS: Tuple[Tuple[float, float], ...] = (
    (180.0, 0.0), (135.0, 0.0), (90.0, 0.0), (45.0, 0.0), (0.0, 0.0), (-45.0, 0.0), (-90.0, 0.0), (-135.0, 0.0),
    (0.0, -25.0), (180.0, -25.0), (0.0, 25.0), (180.0, 25.0))

REST_PIXELS_LET_PASS = 2    # body pixels a closure may cover, summed over REST_VIEWS at 240 x 300

_kPieceWeld = 1e-6          # vertices of one piece this close are one point of its surface
_kNear = 3e-5               # a face corner this close to a rim vertex is that rim vertex
_kAxisReach = 2.5           # the piece's axis: its vertices within this many rim radii of the rim


class _Piece:
    """One hierarchy node and the mesh it carries, in the mesh's own coordinates."""

    def __init__(self, node: int, name: str, meshIdx: int, mesh, alone: bool):
        self.node = node
        self.name = name
        self.meshIdx = meshIdx
        self.mesh = mesh
        self.alone = alone                          # no other node carries this mesh: it can be closed
        self.local = np.array([tuple(v) for v in mesh.vertices], dtype=float).reshape(-1, 3)
        self.faceCount = len(mesh.faces)            # the piece's own faces; closures come after them
        tris = []
        for fi, face in enumerate(mesh.faces):
            idx = [int(k) for k in face.vertexIdxs]
            if any(not 0 <= k < len(self.local) for k in idx):
                raise ValueError(f'Mesh {meshIdx} ({mesh.name}), face {fi} has a vertex index out of range')
            tris += [(idx[0], idx[k], idx[k + 1]) for k in range(1, len(idx) - 1)]
        self.tris = np.array(tris, dtype=np.int64).reshape(-1, 3)
        self.used = np.unique(self.tris)

    def world(self, carried: np.ndarray, points: Optional[np.ndarray] = None) -> np.ndarray:
        """``points`` (default: the piece's vertices) in the posed frame, from mesh frames."""
        pts = self.local if points is None else points
        return pts @ carried[self.node, :3, :3].T + carried[self.node, :3, 3]


def _pieces(model, geoset: int) -> Tuple[Dict[int, _Piece], List[dict]]:
    """Every drawn mesh by its node, and the meshes that several nodes carry (drawn, never closed)."""
    if not 0 <= geoset < len(model.geosets):
        raise ValueError(f'3DO has no geoset {geoset}')
    meshes = model.geosets[geoset].meshes
    carriers: Dict[int, List[int]] = {}
    for i, node in enumerate(model.meshHierarchy):
        m = node.meshIdx
        if m is not None and 0 <= m < len(meshes) and meshes[m].faces:
            carriers.setdefault(int(m), []).append(i)
    pieces: Dict[int, _Piece] = {}
    shared = []
    for m, nodes in sorted(carriers.items(), key=lambda item: item[1][0]):
        if len(nodes) > 1:
            shared.append({'mesh': m, 'name': meshes[m].name, 'nodes': nodes})
        for i in nodes:
            pieces[i] = _Piece(i, model.meshHierarchy[i].name, m, meshes[m], len(nodes) == 1)
    return dict(sorted(pieces.items())), shared


def _openEdges(piece: _Piece) -> List[Tuple[int, int]]:
    """Edges of the piece with a face on one side only, by welded position, each as that face runs it.

    Each end is the first vertex stored at its position, so a rim the mesh stores twice is one rim.
    An edge two faces use is closed whichever way they run it: a closure made earlier closes its rim.
    """
    labels = weldPositions(piece.local, _kPieceWeld)
    uses: Dict[Tuple[int, int], int] = {}
    directed: Dict[Tuple[int, int], Tuple[int, int]] = {}
    for face in piece.mesh.faces[:piece.faceCount]:
        ids = [int(labels[k]) for k in face.vertexIdxs]
        for a, b in zip(ids, ids[1:] + ids[:1]):
            if a != b:
                edge = (a, b) if a < b else (b, a)
                uses[edge] = uses.get(edge, 0) + 1
                directed[edge] = (a, b)
    return [directed[edge] for edge in sorted(uses) if uses[edge] == 1]


def _seamEdges(pieces: Dict[int, _Piece], carried: np.ndarray, weld: float):
    """Open edges of every piece as pairs of rest-pose places.

    Returns ``(edges, local)``: ``edges[node]`` maps a pair of places to the piece's own directed
    edge there, ``local[node]`` maps a place to the piece's vertex at it.
    """
    open_ = {i: e for i, e in ((i, _openEdges(p)) for i, p in pieces.items() if p.alone) if e}
    keys: List[Tuple[int, int]] = []
    points = []
    for i, edges in open_.items():
        vertices = sorted({v for edge in edges for v in edge})
        keys += [(i, v) for v in vertices]
        points.append(pieces[i].world(carried, pieces[i].local[vertices]))
    if not keys:
        return {}, {}
    labels = weldPositions(np.concatenate(points), weld)
    place = {key: int(label) for key, label in zip(keys, labels)}
    edges = {i: {frozenset((place[(i, a)], place[(i, b)])): (a, b)
                 for a, b in e if place[(i, a)] != place[(i, b)]} for i, e in open_.items()}
    local: Dict[int, Dict[int, int]] = {i: {} for i in edges}
    for (i, v), g in place.items():
        local[i].setdefault(g, v)
    return edges, local


def _chains(edges: Iterable[frozenset]) -> List[Tuple[List[int], bool]]:
    """Edges (pairs of places) as ordered runs: ``(places in order, closed)``.

    A run stops at a place where more than two edges meet. A run that leaves such a place and
    comes back to it is a loop.
    """
    edges = list(edges)
    adjacent: Dict[int, List[int]] = {}
    for edge in edges:
        a, b = tuple(edge)
        adjacent.setdefault(a, []).append(b)
        adjacent.setdefault(b, []).append(a)
    left = set(edges)
    out: List[Tuple[List[int], bool]] = []

    def walk(start, nxt):
        run = [start, nxt]
        left.discard(frozenset((start, nxt)))
        while len(adjacent[run[-1]]) == 2:
            onward = [x for x in adjacent[run[-1]] if frozenset((run[-1], x)) in left]
            if not onward:
                break
            left.discard(frozenset((run[-1], onward[0])))
            run.append(onward[0])
        return run

    for v in sorted(adjacent):                      # open runs first, from their ends and from branch places
        if len(adjacent[v]) == 2:
            continue
        for w in sorted(adjacent[v]):
            if frozenset((v, w)) not in left:
                continue
            run = walk(v, w)
            if run[0] == run[-1] and len(run) > 3:
                out.append((run[:-1], True))
            else:
                out.append((run, False))
    while left:                                     # what remains is whole loops
        a, b = sorted(min(left, key=sorted))
        run = walk(a, b)
        closed = run[0] == run[-1]
        out.append((run[:-1] if closed else run, closed))
    return out


def pieceSeams(model, *, geoset: int = 0, weld: float = 2e-5) -> List[dict]:
    """Every two pieces whose open edges meet in the rest pose, with the number of edges they share.

    Each row gives the two ``nodes``, their ``names`` and ``shared_edges``. ``weld`` is the distance,
    in JK units, within which two rim vertices of different pieces are one place.
    """
    pieces, _ = _pieces(model, geoset)
    edges, _ = _seamEdges(pieces, restPose(model, geoset=geoset, vertices=False).meshFrames, weld)
    rows = []
    for i in sorted(edges):
        for j in sorted(edges):
            if i < j:
                count = len(set(edges[i]) & set(edges[j]))
                if count:
                    rows.append({'nodes': [i, j], 'names': [pieces[i].name, pieces[j].name], 'shared_edges': count})
    return rows


def stillPairs(model, keys: Iterable, pairs: Iterable[Tuple[int, int]], *, samples: int = 12,
               tolerance: float = 1e-5) -> Set[Tuple[int, int]]:
    """Return pairs whose relative transform stays at rest across the supplied KEYs.

    Check a spread of up to samples entries first to eliminate moving pairs cheaply. A
    surviving pair must also pass every other authored time and the midpoint of each
    interval. A KEY can move via deltas and reset at the next entry. The last interval
    counts too: the engine plays on to FRAMES, and a KEY that holds at its end stops there,
    past an entry at FRAMES - 1. This is a discrete test of individual KEYs, not a
    guarantee about blends or continuous interpolation.
    """
    pairs = sorted({tuple(pair) for pair in pairs})
    if not pairs:
        return set()
    if samples < 1:
        raise ValueError('samples must be positive')
    first = np.array([pair[0] for pair in pairs])
    second = np.array([pair[1] for pair in pairs])
    active = np.arange(len(pairs))

    def relations(frames):
        # Invert each joint once, even when testing all pairs of a large rig.
        return np.linalg.inv(frames)[first[active]] @ frames[second[active]]

    rest = relations(restPose(model, vertices=False).frames)
    for key in keys:
        end = float(max(0, key.numFrames))
        times = sorted({0.0, max(0.0, end - 1.0), end} |
                       {float(entry.frame) for node in key.nodes for entry in node.keyframes})
        probe = np.linspace(0, len(times) - 1, min(samples, len(times)), dtype=int)
        firstPass = [times[i] for i in probe]
        seen = set(firstPass)
        remaining = [t for t in times if t not in seen]
        midpoints = [(a + b) * 0.5 for a, b in zip(times, times[1:])]
        for time in firstPass + remaining + midpoints:
            now = relations(poseModel(model, (PoseLayer(key, time),), vertices=False).frames)
            active = active[np.abs(now - rest[active]).max(axis=(1, 2)) <= tolerance]
            if not len(active):
                return set()
    return {pairs[i] for i in active}


_directions = None


def _viewDirections() -> np.ndarray:
    """42 directions, evenly spread: an icosahedron with every edge halved."""
    global _directions
    if _directions is None:
        t = (1 + 5 ** .5) / 2
        v = [(-1, t, 0), (1, t, 0), (-1, -t, 0), (1, -t, 0), (0, -1, t), (0, 1, t), (0, -1, -t), (0, 1, -t),
             (t, 0, -1), (t, 0, 1), (-t, 0, -1), (-t, 0, 1)]
        faces = [(0, 11, 5), (0, 5, 1), (0, 1, 7), (0, 7, 10), (0, 10, 11), (1, 5, 9), (5, 11, 4), (11, 10, 2),
                 (10, 7, 6), (7, 1, 8), (3, 9, 4), (3, 4, 2), (3, 2, 6), (3, 6, 8), (3, 8, 9), (4, 9, 5),
                 (2, 4, 11), (6, 2, 10), (8, 6, 7), (9, 8, 1)]
        v = [np.array(x, dtype=float) / np.linalg.norm(x) for x in v]
        middle: Dict[Tuple[int, int], int] = {}
        for a, b, c in faces:
            for p, q in ((a, b), (b, c), (c, a)):
                pair = (min(p, q), max(p, q))
                if pair not in middle:
                    x = v[p] + v[q]
                    v.append(x / np.linalg.norm(x))
                    middle[pair] = len(v) - 1
        _directions = np.array(v)
    return _directions


def _firstFacingHit(origins, directions, tris, normals, chunk: int = 192):
    """For each ray, the nearest triangle it crosses whose normal runs with the ray.

    Returns ``(distance or inf, triangle index or -1)``.
    """
    v0 = tris[:, 0]
    e1 = tris[:, 1] - v0
    e2 = tris[:, 2] - v0
    distance = np.full(len(origins), np.inf)
    index = np.full(len(origins), -1)
    for a in range(0, len(origins), chunk):
        o = origins[a:a + chunk, None, :]
        d = directions[a:a + chunk, None, :]
        pv = np.cross(d, e2[None])
        det = (e1[None] * pv).sum(-1)
        ok = np.abs(det) > 1e-18
        inv = np.where(ok, 1.0 / np.where(ok, det, 1.0), 0.0)
        tv = o - v0[None]
        u = (tv * pv).sum(-1) * inv
        qv = np.cross(tv, e1[None])
        v = (d * qv).sum(-1) * inv
        t = (e2[None] * qv).sum(-1) * inv
        hit = ok & (u >= -1e-9) & (v >= -1e-9) & (u + v <= 1 + 1e-9) & (t > 1e-7) & ((d * normals[None]).sum(-1) > 0)
        t = np.where(hit, t, np.inf)
        nearest = t.argmin(1)
        best = t[np.arange(len(nearest)), nearest]
        distance[a:a + chunk] = best
        index[a:a + chunk] = np.where(np.isfinite(best), nearest, -1)
    return distance, index


def _showsOverSkin(tris: np.ndarray, scene, own: Set[int]) -> Tuple[int, int]:
    """Rest-pose ray test of one closure: ``(wrong, tested)`` pairs of sample point and direction.

    A pair is wrong when a viewer in that direction sees the closure there (nothing of the body in
    front of it) and, without it, would have seen the skin of one of the ``own`` pieces: the closure
    stands out through skin it should lie under. Four points per triangle, 42 directions. It is the
    coarse test that saves rebuilds; the rest-pose pixels decide.
    """
    sceneTris, sceneNormals, owner = scene
    g = np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0])
    length = np.linalg.norm(g, axis=1)
    keep = length > 1e-14
    if not keep.any():
        return 0, 0
    tris = tris[keep]
    normal = g[keep] / length[keep, None]
    centre = tris.mean(1)
    points = np.concatenate([centre[:, None, :], 0.6 * tris + 0.4 * centre[:, None, :]], 1).reshape(-1, 3)
    normals = np.repeat(normal, 4, 0)
    directions = _viewDirections()
    pi, di = np.nonzero((normals @ directions.T) > 0.05)
    o = points[pi]
    d = directions[di]
    t, _ = _firstFacingHit(o + 1e-6 * d, d, sceneTris, sceneNormals)
    seen = ~np.isfinite(t)
    if not seen.any():
        return 0, len(o)
    # Looking on past the closure: the first triangle that faces the viewer.
    _, behind = _firstFacingHit(o[seen] - 1e-6 * d[seen], -d[seen], sceneTris, -sceneNormals)
    behindOwner = np.where(behind >= 0, owner[np.maximum(behind, 0)], -1)
    return int(np.isin(behindOwner, list(own)).sum()), len(o)


def _viewMatrix(azimuth: float, elevation: float) -> np.ndarray:
    """Rows: screen right, depth away from the camera, screen up, for a camera at ``cameraDirection``."""
    a = math.radians(180.0 - float(azimuth))
    e = math.radians(float(elevation))
    rz = np.array([[math.cos(a), math.sin(a), 0.0], [-math.sin(a), math.cos(a), 0.0], [0.0, 0.0, 1.0]])
    rx = np.array([[1.0, 0.0, 0.0], [0.0, math.cos(e), -math.sin(e)], [0.0, math.sin(e), math.cos(e)]])
    return rx @ rz


def _screen(tris: np.ndarray, view: np.ndarray, window, size):
    """Screen x, screen y and depth of triangle corners, and each triangle's view-space normal."""
    width, height = size
    x0, x1, z0, z1 = window
    scale = min((width - 8) / (x1 - x0), (height - 8) / (z1 - z0))
    x = tris @ view.T
    sx = (x[..., 0] - (x0 + x1) / 2) * scale + width / 2
    sy = height / 2 - (x[..., 2] - (z0 + z1) / 2) * scale
    return sx, sy, x[..., 1], np.cross(x[:, 1] - x[:, 0], x[:, 2] - x[:, 0])


def _triangleCover(sx, sy, depth, size):
    """Pixels one screen triangle covers: ``(rows, columns, inside mask, depth there)`` or None."""
    width, height = size
    xa, xb = int(max(0, np.floor(sx.min()))), int(min(width - 1, np.ceil(sx.max())))
    ya, yb = int(max(0, np.floor(sy.min()))), int(min(height - 1, np.ceil(sy.max())))
    if xb < xa or yb < ya:
        return None
    d = (sy[1] - sy[2]) * (sx[0] - sx[2]) + (sx[2] - sx[1]) * (sy[0] - sy[2])
    if abs(d) < 1e-12:
        return None
    gx, gy = np.meshgrid(np.arange(xa, xb + 1) + .5, np.arange(ya, yb + 1) + .5)
    w0 = ((sy[1] - sy[2]) * (gx - sx[2]) + (sx[2] - sx[1]) * (gy - sy[2])) / d
    w1 = ((sy[2] - sy[0]) * (gx - sx[2]) + (sx[0] - sx[2]) * (gy - sy[2])) / d
    w2 = 1 - w0 - w1
    inside = (w0 >= -1e-6) & (w1 >= -1e-6) & (w2 >= -1e-6)
    return slice(ya, yb + 1), slice(xa, xb + 1), inside, w0 * depth[0] + w1 * depth[1] + w2 * depth[2]


def _restViews(tris: np.ndarray, views, size, centre) -> dict:
    """The unchanged model in the rest pose from every view: coverage and depth, back faces culled."""
    points = tris.reshape(-1, 3)
    low, high = points.min(0), points.max(0)
    centre = np.array([(low[0] + high[0]) / 2, (low[1] + high[1]) / 2] if centre is None else centre, dtype=float)
    offset = np.array([centre[0], centre[1], 0.0])
    reach = max(high[0] - low[0], high[1] - low[1]) / 2 + 0.01
    window = (-reach, reach, low[2] - 0.01, high[2] + 0.01)
    width, height = size
    drawn = []
    for azimuth, elevation in views:
        view = _viewMatrix(azimuth, elevation)
        sx, sy, depth, normal = _screen(tris - offset, view, window, size)
        length = np.linalg.norm(normal, axis=1)
        cover = np.zeros((height, width), dtype=bool)
        zbuffer = np.full((height, width), 1e9)
        for k in np.nonzero((length >= 1e-12) & (normal[:, 1] <= 0))[0]:
            got = _triangleCover(sx[k], sy[k], depth[k], size)
            if got is None:
                continue
            rows, columns, inside, z = got
            sub = zbuffer[rows, columns]
            hit = inside & (z < sub)
            sub[hit] = z[hit]
            cover[rows, columns] |= hit
        drawn.append((view, cover, zbuffer))
    return {'views': drawn, 'window': window, 'size': size, 'offset': offset}


def _restPixels(rest: dict, closures: Sequence[np.ndarray]) -> Dict[int, int]:
    """Per closure, the pixels where it would be drawn in front of the unchanged model's body.

    Pixels where the unchanged model shows the room are not counted. Summed over the views.
    """
    over: Dict[int, int] = {}
    if not closures:
        return over
    size = rest['size']
    width, height = size
    tris = np.concatenate(closures) - rest['offset']
    who = np.concatenate([np.full(len(c), n) for n, c in enumerate(closures)])
    for view, cover, zbuffer in rest['views']:
        sx, sy, depth, normal = _screen(tris, view, rest['window'], size)
        length = np.linalg.norm(normal, axis=1)
        seen = np.zeros((len(closures), height, width), dtype=bool)
        for k in np.nonzero((length >= 1e-12) & (normal[:, 1] <= 0))[0]:
            got = _triangleCover(sx[k], sy[k], depth[k], size)
            if got is None:
                continue
            rows, columns, inside, z = got
            hit = inside & (z < zbuffer[rows, columns]) & cover[rows, columns]
            if hit.any():
                seen[who[k], rows, columns] |= hit
        for n, pixels in enumerate(seen.reshape(len(closures), -1).sum(1).tolist()):
            if pixels:
                over[n] = over.get(n, 0) + pixels
    return over


def _axisPoint(piece: _Piece, loop: Sequence[int]) -> Optional[np.ndarray]:
    """Middle of the piece's vertices near the rim and not on it; None when there are fewer than three."""
    ring = piece.local[list(loop)]
    centre = ring.mean(0)
    radius = float(np.linalg.norm(ring - centre, axis=1).mean())
    points = piece.local[piece.used]
    keep = ((np.linalg.norm(points - centre, axis=1) < _kAxisReach * radius)
            & (np.linalg.norm(points[:, None, :] - ring[None], axis=2).min(1) > 1e-5))
    return points[keep].mean(0) if keep.sum() >= 3 else None


def _addClosure(piece: _Piece, loop: Sequence[int], *, height: float = 0.0, rows: int = 1, closed: bool = True,
                apex: Optional[np.ndarray] = None, carrier: Optional[_Piece] = None,
                toCarrier: Optional[np.ndarray] = None) -> dict:
    """Close ``loop`` (vertex indices of the piece, in rim order) on the piece's mesh, or on ``carrier``'s.

    ``height`` is in mean rim radii along the rim's normal, away from the piece when positive.
    ``apex`` is a point in the mesh's own coordinates to run the closure to instead. With
    ``closed`` false the vertices are an open run: the same closure without the face from the last
    vertex back to the first. Raises ``ValueError`` when a rim edge has no textured face.

    With a ``carrier`` the closure goes into that piece's mesh instead: the rim's vertices and the
    texture vertices it uses are copied there, moved by ``toCarrier`` (the piece's mesh frame seen
    from the carrier's, 4x4). The piece's own mesh is not changed.
    """
    mesh = piece.mesh
    loop = [int(v) for v in loop]
    count = len(loop)
    ring = piece.local[loop]
    centre = ring.mean(0)
    normal = np.linalg.svd(ring - centre)[2][2]
    radius = float(np.linalg.norm(ring - centre, axis=1).mean())
    away = normal @ (centre - piece.local[piece.used].mean(0))
    if abs(away) <= 1e-9 * radius:
        # Every vertex of the piece is on this rim (a lid, a sheet): neither side is away from the piece, and
        # rounding would pick one. Face the closure against the piece's own faces, so the two make a closed
        # surface: the sheet's back is what the engine does not draw. Failing that, the side the normal's largest
        # component is positive on, every time.
        tris = piece.local[piece.tris]
        away = -(normal @ np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0]).sum(0))
        if abs(away) <= 1e-9 * radius * radius:
            away = normal[np.argmax(np.abs(normal))]
    if away < 0:
        normal = -normal                                            # away from the piece
    rise = height * radius
    # A point inside the piece, for the faces' winding and the vertex normals.
    inside = centre - (max(0.5 * abs(rise), 0.25 * radius) + max(0.0, -rise)) * normal
    up = None
    if apex is not None:                                            # a socket: the inside point lies beyond the apex
        up = np.asarray(apex, dtype=float) - centre
        rise = -float(np.linalg.norm(up))
        inside = centre + up * (1 + 0.25 * radius / max(-rise, 1e-9))

    # The piece's face on each rim edge: (face, uv at rim vertex i, uv at rim vertex i + 1, uv at its next corner).
    distance = np.linalg.norm(piece.local[:, None, :] - ring[None], axis=2)
    nearest = distance.argmin(1)
    onRing = [int(k) if distance[v, k] <= _kNear else None for v, k in enumerate(nearest)]
    edgeFace: Dict[int, Tuple[int, int, int, int]] = {}
    for fi, face in enumerate(mesh.faces[:piece.faceCount]):
        corners = len(face.vertexIdxs)
        if len(face.uvIdxs) < corners:
            continue
        at = [onRing[v] for v in face.vertexIdxs]
        for x in range(corners):
            y, z = (x + 1) % corners, (x + 2) % corners
            if at[x] is None or at[y] is None:
                continue
            if (at[x] + 1) % count == at[y]:
                edgeFace[at[x]] = (fi, face.uvIdxs[x], face.uvIdxs[y], face.uvIdxs[z])
            elif (at[y] + 1) % count == at[x]:
                edgeFace[at[y]] = (fi, face.uvIdxs[y], face.uvIdxs[x], face.uvIdxs[z])
    span = count if closed else count - 1
    missing = sum(i not in edgeFace for i in range(span))
    if missing:
        raise ValueError(f'{missing} rim edges without a textured face')

    target = mesh if carrier is None else carrier.mesh
    move = np.eye(4) if toCarrier is None else np.asarray(toCarrier, dtype=float)
    before = (len(target.vertices), len(target.uvs), len(target.faces))
    hasNormals = len(target.normals) == len(target.vertices)
    hasColours = len(target.vertexColors) == len(target.vertices)
    ownNormals = len(mesh.normals) == len(mesh.vertices)
    ownColours = len(mesh.vertexColors) == len(mesh.vertices)
    place: Dict[int, np.ndarray] = {}                               # target vertex -> its point in the piece's coordinates

    def addVertex(point, outward, source):
        """A vertex of the target mesh at ``point`` (piece coordinates), coloured like the piece's vertex ``source``."""
        target.vertices.append(Vector3f(*map(float, move[:3, :3] @ point + move[:3, 3])))
        if hasNormals:
            unit = move[:3, :3] @ (outward / (np.linalg.norm(outward) or 1.0))
            target.normals.append(Vector3f(*map(float, unit)))
        if hasColours:
            target.vertexColors.append(copy.copy(mesh.vertexColors[source] if ownColours else target.vertexColors[0]))
        place[len(target.vertices) - 1] = np.asarray(point, dtype=float)
        return len(target.vertices) - 1

    if carrier is None:
        rim = loop
        place.update({v: ring[i] for i, v in enumerate(loop)})
    else:                                                           # the carrier gets its own copy of the rim
        rim = [addVertex(ring[i], np.array(tuple(mesh.normals[v])) if ownNormals else ring[i] - inside, v)
               for i, v in enumerate(loop)]
    index = [rim]
    for k in range(1, rows):
        t = k * math.pi / (2 * rows)
        row = []
        for i in range(count):
            lift = rise * math.sin(t) * normal if up is None else math.sin(t) * up
            point = centre + math.cos(t) * (ring[i] - centre) + lift
            row.append(addVertex(point, point - inside, loop[i]))
        index.append(row)
    summit = centre + rise * normal if up is None else centre + up
    top = addVertex(summit, summit - inside, loop[0])

    def uv(k):
        return np.array([mesh.uvs[k].x, mesh.uvs[k].y])

    def newUv(w):
        target.uvs.append(Vector2f(float(w[0]), float(w[1])))
        return len(target.uvs) - 1

    copied: Dict[int, int] = {}

    def ownUv(k):
        """The piece's texture vertex ``k`` in the target mesh: itself, or its copy on a carrier."""
        if carrier is None:
            return k
        if k not in copied:
            copied[k] = newUv(uv(k))
        return copied[k]

    # How far row k has moved from the rim toward the centre; the texture column narrows alike.
    inward = [1 - math.cos(k * math.pi / (2 * rows)) for k in range(rows)]
    corners = []
    for i in range(span):
        j = (i + 1) % count
        fi, ua, ub, uc = edgeFace[i]
        a = [ownUv(ua)] + [newUv(uv(ua) + inward[k] * (uv(uc) - uv(ua))) for k in range(1, rows)]
        b = [ownUv(ub)] + [newUv(uv(ub) + inward[k] * (uv(uc) - uv(ub))) for k in range(1, rows)]
        for k in range(rows - 1):
            corners.append(((index[k][i], a[k]), (index[k][j], b[k]), (index[k + 1][j], b[k + 1]), fi))
            corners.append(((index[k][i], a[k]), (index[k + 1][j], b[k + 1]), (index[k + 1][i], a[k + 1]), fi))
        corners.append(((index[rows - 1][i], a[rows - 1]), (index[rows - 1][j], b[rows - 1]), (top, ownUv(uc)), fi))
    for c0, c1, c2, fi in corners:
        p0, p1, p2 = place[c0[0]], place[c1[0]], place[c2[0]]
        g = np.cross(p1 - p0, p2 - p0)
        length = np.linalg.norm(g)
        if length < 1e-14:
            continue
        if g @ ((p0 + p1 + p2) / 3 - inside) < 0:
            c1, c2 = c2, c1
            g = -g
        face = copy.copy(mesh.faces[fi])
        face.vertexIdxs = [int(c0[0]), int(c1[0]), int(c2[0])]
        face.uvIdxs = [int(c0[1]), int(c1[1]), int(c2[1])]
        face.normal = Vector3f(*map(float, move[:3, :3] @ (g / length)))
        target.faces.append(face)
    added = np.array([tuple(v) for v in target.vertices[before[0]:]], dtype=float).reshape(-1, 3)
    return {'rim_vertices': count, 'rim_mean_radius': radius,
            'rim_out_of_plane': float(np.abs((ring - centre) @ normal).max()), 'rise': rise,
            'vertices_added': len(target.vertices) - before[0], 'texture_vertices_added': len(target.uvs) - before[1],
            'faces_added': len(target.faces) - before[2], 'first_face': before[2],
            'reach': float(np.linalg.norm(added, axis=1).max())}


def _closureTriangles(piece: _Piece, carried: np.ndarray, firstFace: int) -> np.ndarray:
    """World triangles of the piece's faces from ``firstFace`` on (closures are triangles)."""
    local = np.array([tuple(v) for v in piece.mesh.vertices], dtype=float).reshape(-1, 3)
    world = piece.world(carried, local)
    return np.array([[world[k] for k in face.vertexIdxs] for face in piece.mesh.faces[firstFace:]]).reshape(-1, 3, 3)


def _stepLabel(kind: str, amount: float, height: float):
    return height * amount if kind == 'height' else f'axis {amount:g}'


def _shape(kind: str, amount: float) -> str:
    if kind == 'axis':
        return f'socket along the piece axis ({amount:g})'
    return 'toward the neighbour' if amount > 0 else 'flat' if amount == 0 else 'socket along the rim normal'


def _room(mesh, limits, vertices: int, faces: int, textureVertices: int) -> bool:
    """Whether ``mesh`` can take that many more vertices, faces and texture vertices."""
    return not limits or (len(mesh.vertices) + vertices <= limits['vertices']
                          and len(mesh.faces) + faces <= limits['faces']
                          and len(mesh.uvs) + textureVertices <= limits['texture_vertices'])


def _build(model, geoset, carried, scene, weld, height, rows, minEdges, still, limits, start, cache):
    """One pass: a copy of ``model`` with every seam closed at the first step the ray test allows.

    ``still`` holds every two pieces that keep their rest-pose relation in the KEYs given: their seam
    is left alone, and either can carry a closure the other has no room for. ``start`` maps a closure
    to the step it begins at (moved on by the rest-pose pixels of an earlier pass); ``cache`` keeps
    ray results between passes. Returns ``(model, seams, closures, shared)``.
    """
    out = copyModel(model)
    pieces, shared = _pieces(out, geoset)
    edges, local = _seamEdges(pieces, carried, weld)
    seams: Dict[Tuple[int, int], dict] = {}
    for i in sorted(edges):
        for j in sorted(edges):
            if i < j:
                count = len(set(edges[i]) & set(edges[j]))
                if not count:
                    continue
                row = {'nodes': [i, j], 'names': [pieces[i].name, pieces[j].name], 'shared_edges': count}
                if count < minEdges:
                    row['skipped'] = f'fewer than {minEdges} shared edges'
                elif (i, j) in still:
                    row['skipped'] = 'the two pieces keep their rest-pose relation in every KEY given'
                seams[(i, j)] = row

    def live(i, j):
        return 'skipped' not in seams[(min(i, j), max(i, j))]

    closures: List[dict] = []
    for i in sorted(edges):
        piece = pieces[i]
        mesh = piece.mesh
        sharedWith: Dict[frozenset, Set[int]] = {}
        for edge in edges[i]:
            neighbours = {j for j in edges if j != i and edge in edges[j] and live(i, j)}
            if neighbours:
                sharedWith[edge] = neighbours
        if not sharedWith:
            continue
        todo: List[Tuple[List[int], bool, List[int]]] = []     # (places in order, closed, neighbours)
        used: Set[frozenset] = set()
        # First the loops that go all the way round, whoever the neighbours are; then, neighbour by neighbour,
        # what is shared with that neighbour alone. In each group the longest run comes first, so that when the
        # mesh runs out of room it is the short runs that are left.
        for run, closed in _chains(sharedWith):
            if not closed:
                continue
            ringEdges = [frozenset(pair) for pair in zip(run, run[1:] + run[:1])]
            used.update(ringEdges)
            todo.append((run, True, sorted({j for edge in ringEdges for j in sharedWith[edge]})))
        todo.sort(key=lambda item: -len(item[0]))
        runs = []
        for j in sorted({j for neighbours in sharedWith.values() for j in neighbours}):
            rest = [edge for edge in sharedWith if j in sharedWith[edge] and edge not in used]
            runs += [(run, closed, [j]) for run, closed in _chains(rest)]
        todo += sorted(runs, key=lambda item: -len(item[0]))
        for run, closed, neighbours in todo:                    # todo grows: see the retry below
            edgeCount = len(run) if closed else len(run) - 1
            loop = [local[i][place] for place in run]
            record = {'node': i, 'name': piece.name, 'mesh': piece.meshIdx, 'neighbours': neighbours,
                      'closed_loop': closed, 'edges': edgeCount}
            closures.append(record)
            if len(set(run)) != len(run):
                record['left_open'] = 'the run passes one place twice'
                continue
            if edgeCount < minEdges:
                record['left_open'] = f'fewer than {minEdges} edges in this run'
                continue
            newVertices = (rows - 1) * len(loop) + 1
            newFaces = (2 * rows - 1) * edgeCount
            newUvs = 2 * (rows - 1) * edgeCount
            carrier = None
            if not _room(mesh, limits, newVertices, newFaces, newUvs):
                # The piece's own mesh is full. A piece that rides with it can carry the closure: it needs its own
                # copy of the rim (and of up to two texture vertices a rim vertex and one an edge).
                riders = [pieces[j] for j in pieces if j != i and pieces[j].alone and (min(i, j), max(i, j)) in still
                          and _room(pieces[j].mesh, limits, newVertices + len(loop), newFaces,
                                    newUvs + 2 * len(loop) + edgeCount)]
                if not riders:
                    record['left_open'] = (f"would take the mesh over a limit ({limits['vertices']} vertices, "
                                           f"{limits['faces']} faces, {limits['texture_vertices']} texture vertices)"
                                           + ('; no piece that rides with it has room' if still else ''))
                    continue
                carrier = max(riders, key=lambda rider: (limits['faces'] - len(rider.mesh.faces), -rider.node))
                record['mesh'] = carrier.meshIdx
                record['carried_by'] = {'node': carrier.node, 'name': carrier.name, 'mesh': carrier.meshIdx}
            target = piece if carrier is None else carrier
            toCarrier = None if carrier is None else np.linalg.inv(carried[carrier.node]) @ carried[i]
            key = (i, tuple(sorted(loop)))
            record['_key'] = key
            first = start.get(key, 0)
            if first:
                record['refused_by_rest_pixels'] = [_stepLabel(*step, height) for step in CLOSURE_STEPS[:first]]
            axis = _axisPoint(piece, loop)
            tried = record['steps_tried'] = []
            settled = False
            for number, (kind, amount) in enumerate(CLOSURE_STEPS):
                if number < first or (kind == 'axis' and axis is None):
                    continue
                cacheKey = (key, kind, amount)
                label = _stepLabel(kind, amount, height)
                if cacheKey in cache and _raysRefuse(*cache[cacheKey]):
                    tried.append([label, *cache[cacheKey]])
                    continue
                into = target.mesh
                buffers = (into.vertices, into.normals, into.vertexColors, into.uvs, into.faces)
                mark = tuple(map(len, buffers))

                def rollback():
                    for buffer, size in zip(buffers, mark):
                        del buffer[size:]

                try:
                    if kind == 'height':
                        got = _addClosure(piece, loop, height=height * amount, rows=rows, closed=closed,
                                          carrier=carrier, toCarrier=toCarrier)
                    else:
                        centre = piece.local[loop].mean(0)
                        got = _addClosure(piece, loop, rows=rows, closed=closed, apex=centre + amount * (axis - centre),
                                          carrier=carrier, toCarrier=toCarrier)
                except ValueError as exc:
                    rollback()
                    record['left_open'] = str(exc)
                    record.pop('carried_by', None)
                    record['mesh'] = piece.meshIdx
                    settled = True
                    break
                # Every rim edge needs the complete strip to the apex. A flat step
                # on collinear edges can silently lose some or all of its triangles.
                if got['faces_added'] != newFaces or not got['faces_added']:
                    rollback()
                    record.setdefault('degenerate_steps', []).append(label)
                    continue
                tris = _closureTriangles(target, carried, mark[4])
                if cacheKey not in cache:
                    cache[cacheKey] = _showsOverSkin(tris, scene, {i, *neighbours})
                tried.append([label, *cache[cacheKey]])
                if not _raysRefuse(*cache[cacheKey]):
                    record.update(got)
                    record['shape'] = _shape(kind, amount)
                    record['height_in_rim_radii'] = (height * amount if kind == 'height'
                                                     else got['rise'] / got['rim_mean_radius'])
                    record['_tris'] = tris
                    record['_step'] = number
                    settled = True
                    break
                rollback()
            if not settled:
                record.pop('carried_by', None)
                record['mesh'] = piece.meshIdx
                record['left_open'] = 'every step left to try shows over the skin in the rest pose'
                if record.get('degenerate_steps'):
                    record['left_open'] = 'no complete closure passed the rest test; degenerate steps discarded'
                if closed and len(neighbours) > 1:
                    record['left_open'] += '; tried again neighbour by neighbour'
                    for j in neighbours:
                        part = [frozenset(pair) for pair in zip(run, run[1:] + run[:1])
                                if j in sharedWith[frozenset(pair)]]
                        todo += [(sub, subClosed, [j]) for sub, subClosed in _chains(part)]
    return out, [seams[pair] for pair in sorted(seams)], closures, shared


def _raysRefuse(wrong: int, tested: int) -> bool:
    """One stray pair in a thousand is a ray through a crack, not a closure in view."""
    return wrong > max(2, tested // 1000)


def closeSeams(model, keys: Iterable = (), *, geoset: int = 0, height: float = 0.12, rows: int = 1,
               minEdges: int = 3, weld: float = 2e-5, target: str = 'JKDF2',
               views: Sequence[Tuple[float, float]] = REST_VIEWS, viewSize: Tuple[int, int] = (240, 300),
               viewCentre: Optional[Sequence[float]] = None, letPass: int = REST_PIXELS_LET_PASS):
    """Close every seam between two pieces of ``model`` that move against each other, on both pieces.

    Returns ``(newModel, report)``; the input is not changed. ``keys`` are the KEYs that will drive
    the model: seams between pieces that keep their rest-pose relation in all of them are skipped.
    With no KEYs every seam is closed. ``height`` is the first closure height in mean rim radii,
    ``rows`` the rows of each closure (1: a fan to one new vertex), ``minEdges`` the fewest shared
    edges that make a seam, ``weld`` the distance within which rim vertices of two pieces are one
    place, and ``target`` the game whose mesh limits apply (``sith.audit.budget``). ``views``,
    ``viewSize`` and ``letPass`` set the rest-pose pixel test; ``viewCentre`` is the horizontal
    point the views turn about (default: the middle of the rest pose's bounds).

    The report gives ``status`` (``closed``, ``partly_closed`` or ``unchanged``); ``seams``, each
    with its two ``nodes``, ``names``, ``shared_edges`` and, when left alone, why it was
    ``skipped``; ``closures``, each with its ``node``, ``mesh``, ``neighbours``, ``closed_loop``,
    ``edges``, the ``steps_tried`` (step, wrong ray pairs, pairs tested), and either what was added
    (``shape``, ``height_in_rim_radii``, ``faces_added``, ``first_face``, ``rest_pixels``) or why it
    was ``left_open``; ``passes``, one row per build with the closures the pixel test moved on;
    totals; ``largest_mesh`` after the edit; and ``shared_meshes``, the meshes left out because
    several nodes carry them.
    """
    if rows < 1:
        raise ValueError('rows must be at least 1')
    if target not in kBudgetTargets:
        raise ValueError(f"Choose one of {', '.join(kBudgetTargets)} for the mesh limits")
    limits = kModelLimits.get(target)
    pose = restPose(model, geoset=geoset, vertices=False)
    carried = pose.meshFrames
    pieces, shared = _pieces(model, geoset)
    keys = list(keys.values()) if isinstance(keys, dict) else list(keys)
    alone = sorted(node for node, piece in pieces.items() if piece.alone)
    still = stillPairs(model, keys, [(a, b) for a in alone for b in alone if a < b]) if keys else set()

    body = [piece.world(carried)[piece.tris] for piece in pieces.values() if len(piece.tris)]
    owner = [np.full(len(piece.tris), piece.node) for piece in pieces.values() if len(piece.tris)]
    if not body:
        return copyModel(model), {'status': 'unchanged', 'seams': [], 'closures': [], 'passes': [],
                                  'closures_made': 0, 'closures_left_open': 0, 'faces_added': 0,
                                  'vertices_added': 0, 'texture_vertices_added': 0, 'shared_meshes': shared}
    body = np.concatenate(body)
    scene = (body, np.cross(body[:, 1] - body[:, 0], body[:, 2] - body[:, 0]), np.concatenate(owner))
    rest = _restViews(body, views, viewSize, viewCentre)

    start: Dict[tuple, int] = {}
    cache: Dict[tuple, Tuple[int, int]] = {}
    passes = []
    # Build, look at the rest pose, move on what shows, build again. A loop runs out of steps, then
    # its neighbour-by-neighbour runs do, before the passes run out.
    for _ in range(3 * len(CLOSURE_STEPS) + 2):
        out, seams, closures, shared = _build(model, geoset, carried, scene, weld, height, rows, minEdges, still,
                                              limits, start, cache)
        made = [c for c in closures if 'faces_added' in c]
        pixels = _restPixels(rest, [c['_tris'] for c in made])
        over = {n: count for n, count in pixels.items() if count > letPass}
        passes.append({'closures': len(made), 'moved_on': len(over), 'pixels': int(sum(over.values()))})
        if not over:
            for n, closure in enumerate(made):
                closure['rest_pixels'] = pixels.get(n, 0)
            break
        for n in over:
            start[made[n]['_key']] = made[n]['_step'] + 1
    else:
        raise ValueError('closures still in view over the skin after the last pass')

    meshes = out.geosets[geoset].meshes
    for closure in closures:
        reach = closure.pop('reach', None)
        if reach is not None and reach > meshes[closure['mesh']].radius:
            meshes[closure['mesh']].radius = reach             # a mesh's radius encloses its vertices
            closure['mesh_radius_raised_to'] = reach
        for name in [name for name in closure if name.startswith('_')]:
            del closure[name]
    made = [c for c in closures if 'faces_added' in c]
    left = [c for c in closures if 'left_open' in c]
    report = {'status': 'unchanged' if not made else 'partly_closed' if left else 'closed',
              'geoset': geoset, 'height': height, 'rows': rows, 'min_edges': minEdges, 'weld': weld,
              'target': target, 'keys': len(keys), 'views': [list(view) for view in views],
              'view_size': list(viewSize), 'let_pass': letPass,
              'seams': seams, 'closures': closures, 'passes': passes,
              'closures_made': len(made), 'closures_left_open': len(left),
              'faces_added': sum(c['faces_added'] for c in made),
              'vertices_added': sum(c['vertices_added'] for c in made),
              'texture_vertices_added': sum(c['texture_vertices_added'] for c in made),
              'largest_mesh': {'vertices': max((len(m.vertices) for m in meshes), default=0),
                               'texture_vertices': max((len(m.uvs) for m in meshes), default=0),
                               'faces': max((len(m.faces) for m in meshes), default=0)},
              'shared_meshes': shared}
    return out, report


def closeSeamsFiles(modelPath, outputPath, *, keyDir=None, keyPaths=None, puppetPath=None,
                    comment: str = 'Seam closures by sith.model.seamClosures.', **options) -> Dict:
    """Close the seams of the 3DO at ``modelPath`` and write the result to ``outputPath``.

    The KEYs that drive the model come from ``keyDir`` (a folder) or ``keyPaths`` (KEY files), not
    both. With ``puppetPath`` (the model's PUP) only the KEYs it lists are read, looked up by file
    name without case, and those not found are listed under ``puppet_keys_not_found``: a KEY made
    for another skeleton has tracks at node numbers that mean something else on this model. When
    none of the puppet's KEYs is among those given, the folder is the wrong one and a ``ValueError``
    says so, because with no KEYs every seam would count as a joint.
    ``options`` are the keyword options of ``closeSeams``.

    Returns ``closeSeams``' report with ``written``: the output path, or ``None`` when the status
    is ``unchanged`` and nothing was written. The input is never changed; the output is written in
    the input's 3DO version with ``comment`` as its header comment.
    """
    from .model3doLoader import load3do
    from .model3doWriter import save3do
    from ..audit.articulation import loadKeyFolder
    from ..key.keyLoader import loadKey
    if keyDir is not None and keyPaths is not None:
        raise ValueError('Give keyDir or keyPaths, not both')
    if puppetPath is not None and keyDir is None and keyPaths is None:
        raise ValueError('A puppet needs the KEYs it lists: give keyDir or keyPaths')
    # The direct API and CLI do not have the MCP's fresh job directory.
    # samefile also catches existing hard links, including NTFS aliases.
    destination = Path(outputPath)

    def protect(path):
        path = Path(path)
        if destination.resolve() == path.resolve() or (destination.exists() and destination.samefile(path)):
            raise ValueError(f'Output would replace input {path.name!r}')

    protect(modelPath)
    if puppetPath is not None:
        protect(puppetPath)
    if keyDir is not None and destination.exists():
        for item in Path(keyDir).iterdir():
            if item.suffix.casefold() == '.key' and item.is_file():
                protect(item)
    model, version = load3do(modelPath)
    files = None
    if keyPaths is not None:
        files = {}
        for item in map(Path, keyPaths):
            protect(item)
            if item.name.casefold() in files:
                raise ValueError(f'KEY file name {item.name!r} is given twice (names are matched without case)')
            files[item.name.casefold()] = item
    missing = None
    if puppetPath is not None:
        from ..audit.slotownership import puppetKeyUses
        wanted = {Path(name).name for name in puppetKeyUses(Path(puppetPath).read_text(encoding='latin1'))}
        if files is None:
            files = {item.name.casefold(): item for item in Path(keyDir).iterdir() if item.is_file()}
        keys = {name: loadKey(files[name]) for name in sorted(wanted) if name in files}
        missing = sorted(wanted - set(files))
        if not keys:
            raise ValueError(f'None of the {len(wanted)} KEYs the puppet lists is among the KEYs given; '
                             'give the KEYs the game loads for this model')
    elif files is not None:
        keys = {item.name: loadKey(item) for item in files.values()}
    else:
        keys = loadKeyFolder(keyDir) if keyDir is not None else {}
    out, report = closeSeams(model, keys, **options)
    if missing is not None:
        report['puppet_keys_not_found'] = missing
        report['puppet_keys_complete'] = not missing
    report['written'] = None
    if report['status'] != 'unchanged':
        save3do(out, outputPath, version, comment)
        report['written'] = str(outputPath)
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Close the seams between a 3DO\'s rigid pieces and write a new 3DO.')
    parser.add_argument('model')
    parser.add_argument('output')
    parser.add_argument('--keys', help='folder of the KEYs that drive the model; seams between pieces they never '
                                       'move against each other are left alone')
    parser.add_argument('--puppet', help="the model's PUP file: only the KEYs it lists are read from --keys")
    parser.add_argument('--geoset', type=int, default=0)
    parser.add_argument('--height', type=float, default=0.12)
    parser.add_argument('--rows', type=int, default=1)
    parser.add_argument('--min-edges', type=int, default=3)
    parser.add_argument('--target', default='JKDF2')
    parser.add_argument('--comment', default='Seam closures by sith.model.seamClosures.')
    options = parser.parse_args(argv)
    if options.puppet and not options.keys:
        parser.error('--puppet needs --keys')
    report = closeSeamsFiles(options.model, options.output, keyDir=options.keys or None,
                             puppetPath=options.puppet or None, comment=options.comment, geoset=options.geoset,
                             height=options.height, rows=options.rows, minEdges=options.min_edges,
                             target=options.target)
    json.dump(report, sys.stdout, indent=1)
    sys.stdout.write('\n')
    return 0 if report['status'] == 'closed' else 1


if __name__ == '__main__':
    sys.exit(main())
