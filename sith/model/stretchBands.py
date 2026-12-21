# SPDX-License-Identifier: GPL-3.0-or-later
"""Rigid nodes for triangles that stretch between bones, without Blender.

A skinned source can stretch a triangle whose corners follow different bones. JK cannot: every
3DO node is rigid (``rdThing_AccumulateMatrices`` moves a mesh only with its node's matrix), so
a stretch triangle given to one bone tears away from the other side (a *fin*) or leaves a gap.
A KEY can, however, animate a node freely, frame by frame. The method here, worked out for the
FoC Droideka's deploy (Red, 2026-11-30), covers such triangles with *blend nodes*:

1. ``stretchFaces`` finds triangles whose corners follow two or three bones.
2. A two-bone triangle is cut into ``K`` bands across the stretch. Barycentric weight on the
   corners of bone A (``l``) runs from 1 at A's side to 0 at B's; band ``k`` covers
   ``1 - k/K >= l >= 1 - (k+1)/K`` (``bandLimits``, ``bandPolygon``). A source point moves as
   ``l * A + (1 - l) * B``, so a thin band moves almost rigidly.
3. Each band rides on its own node, fitted to the band's source motion at every frame by least
   squares (``fitRigid``, the Kabsch solution). Neighbouring triangles of the same bone pair can
   share a node where the fit holds. ``allocateBands`` spends a node budget on the worst fit first.
4. A rigid band cannot grow. Where the source stretches a panel far, the bands pull apart into
   stripes. ``telescopeReach`` lets each band reach under its neighbours by half its largest
   stretch beyond 1 (at least a quarter of its width): closed, the bands lie on top of each other
   in the triangle's plane; opened, they spread like telescoping plates. The reaches are not
   meant to match the source point of the same barycentric position.
5. A three-bone triangle is cut into a grid (``triangleGrid``) whose cells are gathered into a
   few groups (``groupCells``), each group on its own node.
6. Node frames: put each node's origin at the centre of its points and give it the rest rotation
   that is the inverse of its mean rotation relative to its parent (``restFrame``). Its KEY angles
   then stay small, away from pitch +-90 where yaw and roll merge, and the engine's linear
   interpolation of (pitch, yaw, roll) between entries stays close to the true rotation
   (``halfFrameDrift``). Parenting blend nodes to the rolling node, not the root, keeps the roll
   out of their tracks.

``pyrFromMatrix`` inverts ``sith.audit.pose.rotationMatrix``: ``R = Rz(yaw) Rx(pitch) Ry(roll)``.
All functions take and return numpy arrays and do not change their inputs.
"""
import math
from typing import Callable, Dict, Hashable, Iterable, List, Optional, Sequence, Tuple

import numpy as np

from ..audit.pose import rotationMatrix

__all__ = ['stretchFaces', 'bandLimits', 'bandPolygon', 'bandStretch', 'telescopeReach', 'triangleGrid',
           'groupCells', 'fitRigid', 'meanRotation', 'restFrame', 'pyrFromMatrix', 'matrixFromPyr',
           'halfFrameDrift', 'allocateBands', 'weightShares', 'weightBandPolygon', 'cubeTurns', 'eulerSafeRotation']


def stretchFaces(faces, vertexBone) -> Dict[str, list]:
    """Triangles whose corners follow more than one bone.

    ``faces`` is an (F, 3) array of vertex indices and ``vertexBone`` the bone of every vertex
    (hard skinning; for a weighted source pass each vertex's dominant bone, or split it first).
    Returns ``{'two': [(face, boneA, boneB)], 'three': [face]}`` with ``boneA < boneB``.
    """
    faces = np.asarray(faces, dtype=int)
    bones = np.asarray(vertexBone, dtype=int)[faces]
    two, three = [], []
    for f, row in enumerate(bones):
        distinct = sorted(set(int(b) for b in row))
        if len(distinct) == 2:
            two.append((f, distinct[0], distinct[1]))
        elif len(distinct) == 3:
            three.append(f)
    return {'two': two, 'three': three}


def bandLimits(k: int, K: int, reach: float = 0.0) -> Tuple[float, float]:
    """Barycentric limits ``(l0, l1)`` of band ``k`` of ``K``, each inner edge moved out by ``reach``.

    ``reach`` is in barycentric units (``telescopeReach(...) * (1 / K)``). Edges at the
    triangle's own sides (``l = 1`` or ``l = 0``) stay where they are.
    """
    if not 0 <= k < K:
        raise ValueError('Band index outside 0..K-1')
    l0, l1 = 1.0 - k / K, 1.0 - (k + 1) / K
    return (l0 if l0 >= 1.0 else min(1.0, l0 + reach), l1 if l1 <= 0.0 else max(0.0, l1 - reach))


def _bandEdges(cornerBones, boneA):
    """Both cross-bone edges, each indexed (A, B), in incoming then outgoing order around A."""
    if len(cornerBones) != 3 or len(set(cornerBones)) != 2 or boneA not in cornerBones:
        raise ValueError('Expected a two-bone triangle with one or two corners following boneA')
    onA = [bone == boneA for bone in cornerBones]
    if onA.count(True) == 1:
        a = onA.index(True)
        return (a, (a - 1) % 3), (a, (a + 1) % 3)
    b = onA.index(False)
    return ((b + 1) % 3, b), ((b - 1) % 3, b)


def bandPolygon(cornerBones: Sequence[int], boneA: int, l0: float, l1: float) -> np.ndarray:
    """Barycentric corners (rows) in source winding order of the band ``l0 >= l >= l1``.

    ``l`` is the total weight on the corners that follow ``boneA``. The polygon has three or four
    corners: a band that reaches a lone corner of either bone ends in that corner.
    """
    incoming, outgoing = _bandEdges(cornerBones, boneA)
    poly: List[np.ndarray] = []
    for l, (a, b) in ((l0, incoming), (l0, outgoing), (l1, outgoing), (l1, incoming)):
        w = np.zeros(3)
        w[a], w[b] = l, 1 - l
        if not poly or np.abs(poly[-1] - w).max() > 1e-12:
            poly.append(w)
    if len(poly) > 1 and np.abs(poly[0] - poly[-1]).max() < 1e-12:
        poly.pop()
    return np.array(poly)


def bandStretch(cornerBones, boneA: int, l0: float, l1: float, rest, frames) -> float:
    """Largest factor by which the source stretches the band's two side edges over ``frames``.

    ``rest`` is the triangle's (3, 3) corner positions at rest and ``frames`` its (T, 3, 3)
    positions per frame. A rigid band keeps factor 1. For any nonempty band, both rest and
    posed lengths scale by the same ``l0 - l1``, so measure the whole cross-bone edges.
    """
    rest = np.asarray(rest, float)
    frames = np.asarray(frames, float)
    ratio = 1.0
    for i, j in _bandEdges(cornerBones, boneA):
        length = np.linalg.norm(rest[i] - rest[j])
        if length > 1e-12:
            posed = np.linalg.norm(frames[:, i] - frames[:, j], axis=1)
            ratio = max(ratio, float(posed.max() / length))
    return ratio


def telescopeReach(stretch: float, minimum: float = 0.25) -> float:
    """How far a band reaches under its neighbours, as a fraction of its width: half its largest
    stretch beyond 1, and at least ``minimum``."""
    return max(minimum, (float(stretch) - 1.0) / 2.0)


def triangleGrid(sub: int) -> List[np.ndarray]:
    """The ``sub * sub`` cells of a triangle cut into a regular grid, as (3, 3) barycentric rows."""
    cells = []
    for i in range(sub):
        for j in range(sub - i):
            cells.append([(i, j), (i + 1, j), (i, j + 1)])
            if i + j < sub - 1:
                cells.append([(i + 1, j), (i + 1, j + 1), (i, j + 1)])
    return [np.array([[a, b, sub - a - b] for a, b in cell], float) / sub for cell in cells]


def groupCells(cells: Sequence[np.ndarray], groups: int) -> np.ndarray:
    """Gather grid cells into ``groups`` compact groups: seeds spread by farthest-point sampling
    from the cell nearest the first corner, each cell to its nearest seed. Returns a label per cell."""
    centres = np.array([np.asarray(c).mean(0) for c in cells])
    seeds = [int(np.argmax(centres[:, 0]))]
    for _ in range(max(0, groups - 1)):
        distance = np.min([np.linalg.norm(centres - centres[s], axis=1) for s in seeds], axis=0)
        seeds.append(int(np.argmax(distance)))
    return np.argmin(np.linalg.norm(centres[:, None] - centres[seeds][None], axis=-1), axis=1)


def fitRigid(rest, frames) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Least-squares rigid motion of points, per frame (Kabsch, reflections excluded).

    ``rest`` is (N, 3), ``frames`` (T, N, 3). Returns ``R`` (T, 3, 3), ``t`` (T, 3) with
    ``frames[t] ~ rest @ R[t].T + t[t]``, and the largest point error of every frame (T,).
    """
    P = np.asarray(rest, float); Q = np.asarray(frames, float)
    pc = P.mean(0); qc = Q.mean(1)
    H = np.einsum('pi,tpj->tij', P - pc, Q - qc[:, None])
    U, _, Vt = np.linalg.svd(H)
    d = np.sign(np.linalg.det(np.einsum('tij,tjk->tik', U, Vt)))
    d[d == 0] = 1.0
    U[:, :, 2] *= d[:, None]
    R = np.einsum('tij,tjk->tki', U, Vt)
    t = qc - np.einsum('tij,j->ti', R, pc)
    error = np.linalg.norm(np.einsum('tij,pj->tpi', R, P) + t[:, None] - Q, axis=-1).max(axis=1)
    return R, t, error


def meanRotation(R) -> np.ndarray:
    """The rotation nearest the average of ``R`` (T, 3, 3) (chordal mean, projected by SVD)."""
    U, _, Vt = np.linalg.svd(np.asarray(R, float).mean(0))
    D = np.diag([1.0, 1.0, np.sign(np.linalg.det(U @ Vt)) or 1.0])
    return U @ D @ Vt


def restFrame(relative, points) -> np.ndarray:
    """A node's rest frame (4x4, in the rest pose's space): origin at the centre of ``points``,
    rotation the inverse of the node's mean rotation relative to its parent (``relative``, T x 3 x 3).

    With this rest frame the node's KEY rotations are the deviations from that mean, which keeps
    their angles small.
    """
    F = np.eye(4)
    F[:3, :3] = meanRotation(relative).T
    F[:3, 3] = np.asarray(points, float).mean(0)
    return F


def pyrFromMatrix(R) -> np.ndarray:
    """(pitch, yaw, roll) degrees of ``R = Rz(yaw) Rx(pitch) Ry(roll)``; works on (..., 3, 3)."""
    R = np.asarray(R, float)
    pitch = np.degrees(np.arcsin(np.clip(R[..., 2, 1], -1.0, 1.0)))
    yaw = np.degrees(np.arctan2(-R[..., 0, 1], R[..., 1, 1]))
    roll = np.degrees(np.arctan2(-R[..., 2, 0], R[..., 2, 2]))
    return np.stack([pitch, yaw, roll], axis=-1)


def matrixFromPyr(pyr) -> np.ndarray:
    """``sith.audit.pose.rotationMatrix`` for (..., 3) arrays of (pitch, yaw, roll) degrees."""
    pyr = np.asarray(pyr, float)
    return np.array([rotationMatrix(row) for row in pyr.reshape(-1, 3)]).reshape(pyr.shape[:-1] + (3, 3))


def _axisAngle(R):
    angle = math.acos(max(-1.0, min(1.0, (np.trace(R) - 1.0) / 2.0)))
    if angle < 1e-12:
        return np.zeros(3), 0.0
    axis = np.array([R[2, 1] - R[1, 2], R[0, 2] - R[2, 0], R[1, 0] - R[0, 1]])
    norm = np.linalg.norm(axis)
    if norm < 1e-9:  # 180 degrees: take the axis from the symmetric part
        w, v = np.linalg.eigh((R + np.eye(3)) / 2.0)
        return v[:, int(np.argmax(w))], angle
    return axis / norm, angle


def _rotate(axis, angle):
    k = np.asarray(axis, float)
    K = np.array([[0, -k[2], k[1]], [k[2], 0, -k[0]], [-k[1], k[0], 0]])
    return np.eye(3) + math.sin(angle) * K + (1 - math.cos(angle)) * K @ K


def halfFrameDrift(pyr, points) -> float:
    """Largest distance, at the midpoint between consecutive entries, between ``points`` turned by
    the engine's linear interpolation of (pitch, yaw, roll) and by the true (shortest) rotation.

    ``pyr`` is a (T, 3) track as stored, with the components already continuous
    (``sith.key.keyEuler.unwrapEuler``); ``points`` (N, 3) are in the node's own frame.
    Positions interpolate linearly in both cases and drop out.
    """
    pyr = np.asarray(pyr, float); P = np.asarray(points, float)
    worst = 0.0
    for a, b in zip(pyr[:-1], pyr[1:]):
        Ra, Rb = rotationMatrix(a), rotationMatrix(b)
        linear = rotationMatrix((a + b) / 2.0)
        axis, angle = _axisAngle(Ra.T @ Rb)
        slerp = Ra @ _rotate(axis, angle / 2.0)
        worst = max(worst, float(np.linalg.norm(P @ (linear - slerp).T, axis=1).max()))
    return worst


def allocateBands(worst: Callable[[Hashable, int], float], groups: Iterable[Hashable], budget: int, *,
                  cost: Callable[[Hashable, int], int] = lambda g, k: k, maxBands: int = 64) -> Dict[Hashable, int]:
    """Spend ``budget`` nodes on bands, worst fit first.

    Every group starts with one band. While nodes remain, the group whose ``worst(group, bands)``
    is largest gets one more band, if ``cost(group, bands + 1)`` still fits; a group that cannot
    grow is frozen. ``cost`` defaults to one node per band. Returns bands per group.
    """
    bands = {g: 1 for g in groups}
    used = sum(cost(g, 1) for g in bands)
    if used > budget:
        raise ValueError(f'One band per group already needs {used} nodes; the budget is {budget}')
    frozen = set()
    while True:
        open_ = [g for g in bands if g not in frozen and bands[g] < maxBands]
        if not open_:
            return bands
        g = max(open_, key=lambda x: worst(x, bands[x]))
        extra = cost(g, bands[g] + 1) - cost(g, bands[g])
        if used + extra > budget:
            frozen.add(g)
            continue
        bands[g] += 1
        used += extra


def weightShares(weights, boneA: int, boneB: int) -> np.ndarray:
    """Each corner's share of bone ``boneA`` against ``boneB``: ``w[A] / (w[A] + w[B])``. ``weights`` is (corners, bones).

    For a weighted (soft-skinned) source a triangle can stretch between two bones without any corner owned outright
    by either: its corners carry fractions. The share plays the part of ``bandPolygon``'s ``l``: a hard-skinned corner
    on A has share 1, one on B share 0. Found on the SWGOH Droideka (Red, 2026-11-30): 310 triangles whose corners all
    had the same dominant bone still left the source by up to 0.02 JKU when ridden rigidly, through their soft weights.
    """
    w = np.asarray(weights, float)
    return w[:, boneA] / np.maximum(w[:, boneA] + w[:, boneB], 1e-12)


def weightBandPolygon(shares, lo: float, hi: float) -> Optional[np.ndarray]:
    """Barycentric corners (rows) of the part of a triangle where ``lo <= l <= hi``, with ``l`` linear over the triangle
    and ``shares`` its value at the three corners (``weightShares``). ``None`` when the part is empty or degenerate.
    With shares of 0 and 1 this is the band ``bandPolygon`` cuts. If the whole face lies on an
    internal cut, only the band starting at that value owns it. The end at 1 stays inclusive.
    """
    shares = np.asarray(shares, float)
    if lo >= hi:
        return None
    if np.ptp(shares) <= 1e-12:
        value = float(np.median(shares))
        return np.eye(3) if lo <= value and (value < hi or value == hi == 1.0) else None
    poly = [np.eye(3)[i] for i in range(3)]
    for sign, bound in ((1.0, lo), (-1.0, hi)):
        clipped = []
        for i in range(len(poly)):
            p, q = poly[i], poly[(i + 1) % len(poly)]
            fp, fq = sign * (p @ shares - bound), sign * (q @ shares - bound)
            if fp >= -1e-12:
                clipped.append(p)
            if (fp >= -1e-12) != (fq >= -1e-12):
                clipped.append(p + fp / (fp - fq) * (q - p))
        poly = clipped
        if len(poly) < 3:
            return None
    kept = [poly[0]]
    for q in poly[1:]:
        if np.abs(q - kept[-1]).max() > 1e-9:
            kept.append(q)
    if len(kept) > 1 and np.abs(kept[0] - kept[-1]).max() <= 1e-9:
        kept.pop()
    return np.array(kept) if len(kept) >= 3 else None


def cubeTurns() -> List[np.ndarray]:
    """The 24 proper rotations that map the axes onto the axes."""
    turns = []
    for perm in ([0, 1, 2], [0, 2, 1], [1, 0, 2], [1, 2, 0], [2, 0, 1], [2, 1, 0]):
        for signs in ((1, 1, 1), (1, 1, -1), (1, -1, 1), (1, -1, -1), (-1, 1, 1), (-1, 1, -1), (-1, -1, 1), (-1, -1, -1)):
            Q = np.zeros((3, 3))
            Q[np.arange(3), perm] = signs
            if np.linalg.det(Q) > 0:
                turns.append(Q)
    return turns


def eulerSafeRotation(relative) -> Tuple[np.ndarray, float]:
    """A node's rest rotation that keeps its KEY pitch away from +-90 degrees, and that pitch.

    ``relative`` (T, 3, 3) is the node's rotation relative to its parent at every frame. Candidates are the inverse
    of the mean rotation (``restFrame``'s choice, which centres the angles on zero) followed by each of the 24 axis
    turns; the one with the smallest largest |pitch| wins, then the smallest mean |angle|. A part that spins about one
    axis (a rolling body) then spins in yaw or roll, which the engine's linear interpolation of pitch, yaw and roll
    follows, instead of in pitch, which folds at +-90 degrees. On the SWGOH Droideka (106 nodes, 297 frames) the largest
    pitch came out at 53.2 degrees.
    """
    relative = np.asarray(relative, float)
    base = meanRotation(relative).T
    best = None
    for Q in cubeTurns():
        rotation = base @ Q
        pyr = pyrFromMatrix(relative @ rotation)
        unwrapped = np.degrees(np.unwrap(np.radians(pyr), axis=0))
        score = (float(np.abs(pyr[:, 0]).max()), float(np.abs(unwrapped).mean()))
        if best is None or score < best[0]:
            best = (score, rotation)
    return best[1], best[0][0]
