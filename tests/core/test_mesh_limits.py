# SPDX-License-Identifier: GPL-3.0-or-later
"""Triangles split to the engine's per-mesh limits (no Blender)."""
import unittest

import numpy as np

from sith.audit.budget import auditBudget, kModelLimits
from sith.model.meshLimits import chunkTriangles, kMaxMeshFaces, kMaxMeshTextureVertices, kMaxMeshVertices
from sith.model.model3do import Mesh3do, Mesh3doFace, Mesh3doNode, Model3do, Model3doGeoSet
from sith.types import Vector2f, Vector3f, Vector4f


def fanModel(triangles):
    """One mesh: every triangle is (centre, rim i, rim i + 1) of a fan, with its own three texture vertices."""
    mesh = Mesh3do(0, 'fan')
    count = len(triangles)
    mesh.vertices = [Vector3f(0.0, 0.0, 0.0)] + [Vector3f(0.001 * i, 0.01, 0.0) for i in range(count + 1)]
    mesh.vertexColors = [Vector4f(0.0, 0.0, 0.0, 1.0)] * len(mesh.vertices)
    mesh.normals = [Vector3f(0.0, 0.0, 1.0)] * len(mesh.vertices)
    mesh.radius = 1.0
    for n, triangle in enumerate(triangles):
        face = Mesh3doFace()
        face.materialIdx = 0
        face.vertexIdxs = [0, 1 + n, 2 + n]
        face.uvIdxs = [len(mesh.uvs), len(mesh.uvs) + 1, len(mesh.uvs) + 2]
        mesh.uvs += [Vector2f(float(triangle), 0.0), Vector2f(float(triangle), 1.0), Vector2f(float(triangle), 2.0)]
        face.normal = Vector3f(0.0, 0.0, 1.0)
        mesh.faces.append(face)
    model = Model3do('fan.3do')
    model.materials = ['a.mat']
    model.radius = 1.0
    model.insertOffset = Vector3f(0.0, 0.0, 0.0)
    geoset = Model3doGeoSet()
    geoset.meshes = [mesh]
    model.geosets.append(geoset)
    node = Mesh3doNode('fan')
    node.idx, node.parentIdx, node.meshIdx = 0, -1, 0
    node.position = node.rotation = node.pivot = Vector3f(0.0, 0.0, 0.0)
    model.meshHierarchy.append(node)
    return model


class ChunkTests(unittest.TestCase):
    def test_limits_and_coverage(self):
        rng = np.random.default_rng(3)
        tris = [tuple(int(v) for v in rng.integers(0, 900, 3)) for _ in range(1300)]
        chunks = chunkTriangles(tris, lambda t: [t[0] * 0.01, 0.0, 0.0], lambda t: t, maxFaces=500, maxVertices=500)
        self.assertEqual(sorted(t for c in chunks for t in c), sorted(tris))
        for c in chunks:
            self.assertLessEqual(len(c), 500)
            self.assertLessEqual(len({v for t in c for v in t}), 500)

    def test_engine_limits_are_the_budget_audit_s(self):
        self.assertEqual((kMaxMeshVertices, kMaxMeshTextureVertices, kMaxMeshFaces), (512, 768, 512))
        for target in ('JKDF2', 'MOTS'):
            limits = kModelLimits[target]
            self.assertEqual((limits['vertices'], limits['texture_vertices'], limits['faces']),
                             (kMaxMeshVertices, kMaxMeshTextureVertices, kMaxMeshFaces))

    def test_small_part_is_one_chunk(self):
        self.assertEqual(len(chunkTriangles([(0, 1, 2), (2, 3, 0)], lambda t: [0, 0, 0], lambda t: t)), 1)
        self.assertEqual(chunkTriangles([], lambda t: [0, 0, 0], lambda t: t), [])

    def test_texture_vertices_split_a_part_its_vertices_and_faces_would_not(self):
        # 300 fan triangles: 302 vertices and 300 faces fit one mesh, their 900 texture vertices do not.
        tris = list(range(300))
        corners = lambda t: (0, 1 + t, 2 + t)
        centre = lambda t: [0.001 * t, 0.0, 0.0]
        one = chunkTriangles(tris, centre, corners)
        self.assertEqual(len(one), 1)
        self.assertEqual(auditBudget(fanModel(one[0]))['issue_counts'], {'too_many_texture_vertices': 1})
        chunks = chunkTriangles(tris, centre, corners, textureKeys=lambda t: ((t, 0), (t, 1), (t, 2)))
        self.assertEqual(sorted(t for c in chunks for t in c), tris)
        self.assertEqual([len(c) for c in chunks], [256, 44])
        for c in chunks:
            self.assertLessEqual(len({(t, k) for t in c for k in range(3)}), kMaxMeshTextureVertices)
            self.assertEqual(auditBudget(fanModel(c))['status'], 'within_limits')

    def test_one_triangle_past_a_limit_is_refused(self):
        with self.assertRaises(ValueError):
            chunkTriangles([0], lambda t: [0, 0, 0], lambda t: (0, 1, 2), textureKeys=lambda t: (0, 1, 2),
                           maxTextureVertices=2)
        with self.assertRaises(ValueError):
            chunkTriangles([0], lambda t: [0, 0, 0], lambda t: (0, 1, 2), maxVertices=2)


if __name__ == '__main__':
    unittest.main()
