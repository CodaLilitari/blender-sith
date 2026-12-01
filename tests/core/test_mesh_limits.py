# SPDX-License-Identifier: GPL-3.0-or-later
"""Triangles split to the engine's per-mesh limits (no Blender)."""
import unittest

import numpy as np

from sith.model.meshLimits import chunkTriangles, kMaxMeshFaces, kMaxMeshVertices


class ChunkTests(unittest.TestCase):
    def test_limits_and_coverage(self):
        rng = np.random.default_rng(3)
        tris = [tuple(int(v) for v in rng.integers(0, 900, 3)) for _ in range(1300)]
        chunks = chunkTriangles(tris, lambda t: [t[0] * 0.01, 0.0, 0.0], lambda t: t, maxFaces=500, maxVertices=500)
        self.assertEqual(sorted(t for c in chunks for t in c), sorted(tris))
        for c in chunks:
            self.assertLessEqual(len(c), 500)
            self.assertLessEqual(len({v for t in c for v in t}), 500)

    def test_engine_limits(self):
        self.assertEqual((kMaxMeshVertices, kMaxMeshFaces), (512, 512))

    def test_small_part_is_one_chunk(self):
        self.assertEqual(len(chunkTriangles([(0, 1, 2), (2, 3, 0)], lambda t: [0, 0, 0], lambda t: t)), 1)
        self.assertEqual(chunkTriangles([], lambda t: [0, 0, 0], lambda t: t), [])


if __name__ == '__main__':
    unittest.main()
