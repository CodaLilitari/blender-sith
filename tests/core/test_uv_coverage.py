# SPDX-License-Identifier: GPL-3.0-or-later
"""Sampling-grid checks with synthetic native faces and independently encoded MATs."""
import json
from pathlib import Path
import random
import tempfile
import unittest

from fixtures import INDEX8, RGB565, mat_bytes, packed_mat_cels
from sith.audit.uv_coverage import auditUvCoverage, readUvDimensions
from sith.model.model3do import GeometryMode, Mesh3do, Mesh3doFace, Model3do, Model3doGeoSet
from sith.types import Vector2f


GRID = {'a.mat': (256, 256, 4)}
HIT = [(0, 0), (1, 0), (0, 1)]  # Closed edge contains (.5,.5).
MISS = [(0, .55), (2.12, .55), (2.12, 1.46), (0, 1.46)]
POINT = [(3, 4)] * 3
LINE = [(0, 0), (1, 1), (2, 2 + 1e-10)]  # Roundoff in a text export.


def model(*polygons):
    obj = Model3do()
    obj.materials = ['A.MAT']
    group = Model3doGeoSet()
    obj.geosets.append(group)
    mesh = Mesh3do()
    group.meshes.append(mesh)
    for polygon in polygons:
        face = Mesh3doFace()
        face.geometryMode = GeometryMode.Texture
        face.materialIdx = 0
        face.vertexIdxs = list(range(len(polygon)))
        face.uvIdxs = list(range(len(mesh.uvs), len(mesh.uvs) + len(polygon)))
        mesh.uvs.extend(Vector2f(*xy) for xy in polygon)
        mesh.faces.append(face)
    return obj


class CoverageTests(unittest.TestCase):
    def test_area_alone_cannot_guarantee_a_center(self):
        # A narrow positive-area quad fits between adjacent rows.
        recentered = [(x, y - .5) for x, y in MISS]
        result = auditUvCoverage(model(MISS, recentered, HIT), GRID, mip_levels=(0, 1))
        self.assertEqual(result['status'], 'review')
        self.assertEqual(result['counts']['nondegenerate'], 3)
        self.assertEqual(result['per_level']['0']['missed'], 1)
        self.assertEqual(result['per_level']['1']['missed'], 2)
        self.assertEqual([e['missed_levels'] for e in result['examples']], [[0], [1], [1]])
        self.assertEqual(result['examples'][0]['face'], 0)

    def test_logical_cap_preserves_small_axis_and_normalized_mode(self):
        tiny = [(0, 0), (.25, 0), (0, 1)]
        obj = model(tiny, tiny)
        obj.materials.append('b.mat')
        obj.geosets[0].meshes[0].faces[1].materialIdx = 1
        grids = {'a.mat': (1024, 16, 2), 'b.mat': (8, 8, 1)}
        self.assertEqual(auditUvCoverage(obj, grids)['counts']['missed'], 2)
        self.assertEqual(auditUvCoverage(obj, grids, logical_size=0)['counts']['missed'], 2)
        r = auditUvCoverage(obj, grids, logical_size=256)
        self.assertEqual(r['counts']['missed'], 1)
        self.assertEqual(r['examples'][0]['slot'], 1)
        self.assertEqual(r['materials'][0]['per_level']['0']['hit'], 1)
        self.assertEqual(auditUvCoverage(obj, grids, logical_size=(1, 1))['status'], 'clear')

    def test_swatches_require_an_explicit_material_and_do_not_hide_lines(self):
        r = auditUvCoverage(model(POINT), GRID)
        self.assertEqual(r['status'], 'review')
        self.assertEqual(r['counts']['point'], 1)
        r = auditUvCoverage(model(POINT), GRID, swatch_materials=['a.mat'])
        self.assertEqual(r['status'], 'clear')
        self.assertEqual(r['counts']['swatch'], 1)
        r = auditUvCoverage(model(POINT, LINE, MISS), GRID, swatch_materials=['a.mat'])
        self.assertEqual(r['status'], 'review')
        self.assertEqual(r['counts']['line'], 1)
        self.assertEqual(r['counts']['missed'], 1)
        self.assertEqual(r['per_level']['0']['no_center'], 3)
        self.assertEqual(r['per_level']['0']['collapsed'], 2)

    def test_missing_mip_never_reported_as_a_miss(self):
        r = auditUvCoverage(model(HIT), GRID, mip_levels=(0, 4))
        self.assertEqual(r['status'], 'review')
        self.assertEqual(r['per_level']['4']['unavailable'], 1)
        self.assertEqual(r['per_level']['4']['no_center'], 0)
        self.assertEqual(r['examples'][0]['unavailable_levels'], [4])

    def test_odd_rectangular_grids_and_tiled_uvs(self):
        # Level 1 of 5x1 is 2x1. The first center is at (1.25,.5) in base units.
        tri = [(1, 0), (1.5, 0), (1.25, 1)]
        obj = model(tri, [(x - 5, y - 3) for x, y in tri[::-1]])
        r = auditUvCoverage(obj, {'a.mat': (5, 1, 2)}, mip_levels=(0, 1))
        self.assertEqual(r['per_level']['0']['missed'], 2)
        self.assertEqual(r['per_level']['1']['hit'], 2)

    def test_missing_bindings_and_uvs(self):
        self.assertEqual(auditUvCoverage(model(HIT), {})['counts']['missing_material'], 1)
        self.assertEqual(auditUvCoverage(model(HIT), {'a.mat': None})['counts']['color_only'], 1)
        obj = model(HIT, HIT, HIT, HIT, HIT, HIT)
        mesh = obj.geosets[0].meshes[0]
        mesh.faces[0].geometryMode = GeometryMode.Solid
        mesh.faces[1].materialIdx = -1
        mesh.faces[2].materialIdx = 2
        mesh.faces[3].uvIdxs[0] = -1
        mesh.faces[4].uvIdxs.pop()
        mesh.uvs[-1] = Vector2f(float('nan'), 0)
        r = auditUvCoverage(obj, GRID)
        self.assertEqual(r['status'], 'incompatible')
        self.assertEqual(r['counts']['invalid_uv'], 3)
        self.assertEqual(r['counts']['invalid_material'], 1)
        self.assertEqual(r['counts']['untextured'], 2)
        json.dumps(r, allow_nan=False)

    def test_budget_is_inconclusive_not_a_false_negative(self):
        thin = [(0, .1), (1000000, 1000000.1), (0, .2)]
        huge = [(1e200, 1e200), (0, 0), (1, 1)]
        r = auditUvCoverage(model(thin, huge), GRID)
        self.assertEqual(r['status'], 'review')
        self.assertEqual(r['per_level']['0']['unresolved'], 2)
        self.assertEqual(r['per_level']['0']['no_center'], 0)

    def test_bounded_detail_and_stable_zero_based_indices(self):
        obj = model(HIT)
        obj.geosets.append(Model3doGeoSet())
        obj.geosets[1].meshes.extend([Mesh3do(), model(LINE, MISS, POINT).geosets[0].meshes[0]])
        r = auditUvCoverage(obj, GRID, geoset=1, detail_limit=1)
        self.assertEqual(r['counts']['faces'], 3)
        self.assertEqual(r['examples_total'], 3)
        self.assertEqual(len(r['examples']), 1)
        self.assertEqual([r['examples'][0][k] for k in ('geoset', 'mesh', 'face')], [1, 1, 1])
        full = auditUvCoverage(obj, GRID, detail_limit=None)
        self.assertEqual(full['counts']['faces'], 4)
        self.assertEqual(len(full['examples']), 3)

    def test_mat_dimensions_and_ambiguous_cels(self):
        with tempfile.TemporaryDirectory() as folder:
            mat = Path(folder) / 'A.MAT'
            flat = Path(folder) / 'flat.mat'
            flat.write_bytes(mat_bytes(INDEX8, color_indices=[4]))
            mat.write_bytes(mat_bytes(RGB565, packed_mat_cels()[:1]))
            self.assertEqual(readUvDimensions([mat, flat]), {'a.mat': (4, 2, 3), 'flat.mat': None})
            with self.assertRaisesRegex(ValueError, 'Duplicate'):
                readUvDimensions([mat, mat])
            mat.write_bytes(mat_bytes(RGB565, packed_mat_cels()))
            with self.assertRaisesRegex(ValueError, 'sampling grid'):
                readUvDimensions([mat])

    def test_invalid_options(self):
        for kwargs in ({'geoset': 1}, {'mip_levels': ()}, {'mip_levels': (0, 0)},
                       {'mip_levels': (False,)}, {'logical_size': -1}, {'detail_limit': -1}):
            with self.assertRaises(ValueError):
                auditUvCoverage(model(HIT), GRID, **kwargs)
        with self.assertRaises(ValueError):
            auditUvCoverage(model(HIT), {'A.mat': (2, 2, 4)})

    def test_closed_triangle_scan_matches_independent_half_plane_test(self):
        # Integer coordinates make the half-plane comparisons exact.
        rng = random.Random(9634)
        triangles = []
        expected = []
        for _ in range(700):
            tri = [(rng.randint(-4, 4), rng.randint(-4, 4)) for _ in range(3)]
            (a, b), (c, d), (e, f) = tri
            if (c - a) * (f - b) == (e - a) * (d - b):
                continue
            triangles.append(tri)
            def inside(x, y):
                sides = [(s - u) * (y - v) - (t - v) * (x - u)
                         for (u, v), (s, t) in zip(tri, tri[1:] + tri[:1])]
                return max(sides) <= 0 or min(sides) >= 0
            if not any(inside(x + .5, y + .5) for x in range(-4, 4) for y in range(-4, 4)):
                expected.append(len(triangles) - 1)
        r = auditUvCoverage(model(*triangles), GRID, detail_limit=None)
        self.assertEqual([e['face'] for e in r['examples']], expected)
