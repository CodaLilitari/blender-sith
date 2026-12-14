# SPDX-License-Identifier: GPL-3.0-or-later
"""Triangles split to fit the engine's per-mesh limits.

``rdModel3_Load`` refuses a mesh with more than 512 vertices, more than 768 texture vertices or more
than 512 faces (``numVertices > 0x200``, ``numUVs > 0x300``, ``numFaces > 0x200`` in OpenJKDF2's
``src/Primitives/rdModel3.c``, as in retail). ``sith.audit.budget`` holds those numbers
(``kModelLimits``) and checks a finished model against them; the three names here are read from it,
so there is one place to change. A node carries one mesh, so a part with more triangles needs more
nodes: an *overflow node* rides on the part's node with an identity KEY track (the same frame) and
carries the rest of its triangles.

``chunkTriangles`` orders triangles along their main axis and fills chunks greedily, so each chunk
is a compact strip of the part. On the SWGOH Droideka (Red, 2026-11-30) the pelvis had 842
triangles; four bones needed one overflow node each, at a limit of 500 faces and 500 distinct
vertices (a margin under 512).

Texture vertices are counted when ``textureKeys`` is given. A mesh stores a texture vertex per
distinct UV pair, not per corner, so a part cut along many UV seams can pass 768 of them while its
vertices and faces are within their limits; without ``textureKeys`` that is not seen here, and
``auditBudget`` on the finished model is the check.
"""
from typing import Callable, Hashable, Iterable, List, Optional, Sequence

import numpy as np

from ..audit.budget import kModelLimits

__all__ = ['kMaxMeshVertices', 'kMaxMeshTextureVertices', 'kMaxMeshFaces', 'chunkTriangles']

kMaxMeshVertices = kModelLimits['JKDF2']['vertices']
kMaxMeshTextureVertices = kModelLimits['JKDF2']['texture_vertices']
kMaxMeshFaces = kModelLimits['JKDF2']['faces']


def chunkTriangles(triangles: Sequence, centroid: Callable[[object], Sequence[float]],
                   vertexKeys: Callable[[object], Iterable[Hashable]], *, maxFaces: int = kMaxMeshFaces,
                   maxVertices: int = kMaxMeshVertices,
                   textureKeys: Optional[Callable[[object], Iterable[Hashable]]] = None,
                   maxTextureVertices: int = kMaxMeshTextureVertices) -> List[list]:
    """Split ``triangles`` into chunks of at most ``maxFaces`` triangles, ``maxVertices`` distinct vertex keys and,
    when ``textureKeys`` is given, ``maxTextureVertices`` distinct texture-vertex keys. ``centroid(t)`` gives a
    triangle's centre, ``vertexKeys(t)`` the keys of its corners as the mesh will share them (position and normal,
    say), ``textureKeys(t)`` the keys of its corners' texture vertices (the UV pair, say). Every triangle lands in
    exactly one chunk, in order along the main axis."""
    if not triangles:
        return []
    centres = np.array([centroid(t) for t in triangles], float)
    if len(triangles) > 2:
        axis = np.linalg.svd(centres - centres.mean(0), full_matrices=False)[2][0]
    else:
        axis = np.eye(centres.shape[1])[0]
    chunks, current, keys, uvs = [], [], set(), set()
    for i in np.argsort(centres @ axis, kind='stable'):
        own = set(vertexKeys(triangles[i]))
        ownUvs = set(textureKeys(triangles[i])) if textureKeys is not None else set()
        if len(own) > maxVertices:
            raise ValueError('One triangle has more vertex keys than a mesh may hold')
        if len(ownUvs) > maxTextureVertices:
            raise ValueError('One triangle has more texture-vertex keys than a mesh may hold')
        if current and (len(current) + 1 > maxFaces or len(keys | own) > maxVertices
                        or len(uvs | ownUvs) > maxTextureVertices):
            chunks.append(current)
            current, keys, uvs = [], set(), set()
        current.append(triangles[i])
        keys |= own
        uvs |= ownUvs
    chunks.append(current)
    return chunks
