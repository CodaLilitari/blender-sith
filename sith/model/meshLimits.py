# SPDX-License-Identifier: GPL-3.0-or-later
"""The engine's per-mesh limits, and triangles split to fit them.

``rdModel3_Load`` refuses a mesh with more than 512 vertices or more than 512 faces (``numVertices >
0x200``, ``numFaces > 0x200`` in OpenJKDF2's ``src/Primitives/rdModel3.c``, as in retail). A node
carries one mesh, so a part with more triangles needs more nodes: an *overflow node* rides on the
part's node with an identity KEY track (the same frame) and carries the rest of its triangles.

``chunkTriangles`` orders triangles along their main axis and fills chunks greedily, so each chunk
is a compact strip of the part. On the SWGOH Droideka (Red, 2026-11-30) the pelvis had 842
triangles; four bones needed one overflow node each, at a limit of 500 faces and 500 distinct
vertices (a margin under 512).
"""
from typing import Callable, Hashable, Iterable, List, Sequence

import numpy as np

__all__ = ['kMaxMeshVertices', 'kMaxMeshFaces', 'chunkTriangles']

kMaxMeshVertices = 512
kMaxMeshFaces = 512


def chunkTriangles(triangles: Sequence, centroid: Callable[[object], Sequence[float]],
                   vertexKeys: Callable[[object], Iterable[Hashable]], *, maxFaces: int = kMaxMeshFaces,
                   maxVertices: int = kMaxMeshVertices) -> List[list]:
    """Split ``triangles`` into chunks of at most ``maxFaces`` triangles and ``maxVertices`` distinct vertex keys.
    ``centroid(t)`` gives a triangle's centre, ``vertexKeys(t)`` the keys of its corners as the mesh will share them
    (position and normal, say). Every triangle lands in exactly one chunk, in order along the main axis."""
    if not triangles:
        return []
    centres = np.array([centroid(t) for t in triangles], float)
    if len(triangles) > 2:
        axis = np.linalg.svd(centres - centres.mean(0), full_matrices=False)[2][0]
    else:
        axis = np.eye(centres.shape[1])[0]
    chunks, current, keys = [], [], set()
    for i in np.argsort(centres @ axis, kind='stable'):
        own = set(vertexKeys(triangles[i]))
        if len(own) > maxVertices:
            raise ValueError('One triangle has more vertex keys than a mesh may hold')
        if current and (len(current) + 1 > maxFaces or len(keys | own) > maxVertices):
            chunks.append(current)
            current, keys = [], set()
        current.append(triangles[i])
        keys |= own
    chunks.append(current)
    return chunks
