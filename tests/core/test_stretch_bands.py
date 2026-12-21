# SPDX-License-Identifier: GPL-3.0-or-later
"""Blend-node math for stretch triangles on synthetic data (no Blender, no game data)."""
import itertools
import math
import unittest

import numpy as np

from sith.audit.pose import rotationMatrix
from sith.model.stretchBands import (allocateBands, bandLimits, bandPolygon, bandStretch, fitRigid, groupCells,
                                     halfFrameDrift, matrixFromPyr, meanRotation, pyrFromMatrix, restFrame,
                                     stretchFaces, telescopeReach, triangleGrid, weightBandPolygon)


def signedArea(points):
    p = np.asarray(points, float)
    return 0.5 * sum(p[i, 0] * p[(i + 1) % len(p), 1] - p[(i + 1) % len(p), 0] * p[i, 1] for i in range(len(p)))


def area(points):
    return abs(signedArea(points))


class StretchBandTests(unittest.TestCase):
    corners = np.array([[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0]])

    def test_stretch_faces_by_bone_count(self):
        faces = [[0, 1, 2], [0, 1, 3], [0, 3, 4], [0, 1, 1]]
        bones = [0, 0, 0, 1, 2]
        found = stretchFaces(faces, bones)
        self.assertEqual(found['two'], [(1, 0, 1)])
        self.assertEqual(found['three'], [2])

    def test_bands_partition_the_triangle(self):
        for bones in itertools.product((0, 1), repeat=3):
            if len(set(bones)) < 2:
                continue
            for K in (1, 2, 5):
                total = 0.0
                for k in range(K):
                    poly = bandPolygon(bones, 0, *bandLimits(k, K))
                    self.assertTrue(np.allclose(poly.sum(1), 1.0))
                    part = signedArea(poly @ self.corners)
                    self.assertGreater(part, 0.0, (bones, k, K))
                    total += part
                self.assertAlmostEqual(total, area(self.corners), places=12)

    def test_band_weight_on_bone_a(self):
        poly = bandPolygon([0, 0, 1], 0, 0.75, 0.5)
        weightA = poly[:, :2].sum(1)
        self.assertTrue(np.allclose(sorted(weightA), [0.5, 0.5, 0.75, 0.75]))

    def test_reach_moves_inner_edges_only(self):
        self.assertEqual(bandLimits(0, 4, 0.1), (1.0, 0.65))
        self.assertEqual(bandLimits(3, 4, 0.1), (0.35, 0.0))
        l0, l1 = bandLimits(1, 4, 0.1)
        self.assertAlmostEqual(l0, 0.85); self.assertAlmostEqual(l1, 0.4)
        with self.assertRaises(ValueError):
            bandLimits(4, 4)

    def test_telescope_reach(self):
        self.assertEqual(telescopeReach(1.0), 0.25)
        self.assertAlmostEqual(telescopeReach(5.747), 2.3735)
        self.assertEqual(telescopeReach(1.2, minimum=0.0), 0.09999999999999998)

    def test_band_stretch(self):
        frames = np.array([self.corners, self.corners * [3.0, 1.0, 1.0]])
        self.assertAlmostEqual(bandStretch([0, 1, 1], 0, 1.0, 0.0, self.corners, frames), 3.0)
        self.assertAlmostEqual(bandStretch([0, 1, 1], 0, 1.0, 0.0, self.corners, frames[:1]), 1.0)

    def test_stretch_uses_both_cross_bone_edges_in_any_order(self):
        # Only edge 1->2 stretches. Reordering the triangle or naming the other
        # bone first must not change how far the plates need to telescope.
        rest = np.array([[0, 0, 0], [1, 0, 0], [0.9, 0.1, 0]])
        moved = rest.copy()
        moved[2, 0] = -0.9
        expected = np.linalg.norm(moved[2] - moved[1]) / np.linalg.norm(rest[2] - rest[1])
        for order in itertools.permutations(range(3)):
            idx = list(order)
            bones = np.array([3, 3, 5])[idx]
            for first in (3, 5):
                for hi, lo in ((1.0, 0.0), (0.75, 0.5)):
                    stretch = bandStretch(bones, first, hi, lo, rest[idx], [rest[idx], moved[idx]])
                    self.assertAlmostEqual(stretch, expected)

    def test_constant_share_on_cut_belongs_to_one_band(self):
        for value in (0.0, 0.25, 0.5, 0.75, 1.0):
            bands = [weightBandPolygon([value] * 3, k / 4, (k + 1) / 4) for k in range(4)]
            covered = [k for k, band in enumerate(bands) if band is not None]
            self.assertEqual(covered, [min(int(value * 4), 3)])
            np.testing.assert_array_equal(bands[covered[0]], np.eye(3))
        self.assertIsNone(weightBandPolygon([0.5] * 3, 0.5, 0.5))

    def test_grid_covers_triangle_once(self):
        for sub in (1, 3, 8):
            cells = triangleGrid(sub)
            self.assertEqual(len(cells), sub * sub)
            self.assertAlmostEqual(sum(area(c @ self.corners) for c in cells), area(self.corners), places=12)
        labels = groupCells(triangleGrid(8), 6)
        self.assertEqual(len(set(labels.tolist())), 6)

    def test_fit_rigid_recovers_motion(self):
        rng = np.random.default_rng(3)
        P = rng.normal(size=(7, 3))
        Rs = np.array([rotationMatrix(v) for v in rng.uniform(-170, 170, size=(5, 3))])
        ts = rng.normal(size=(5, 3))
        Q = np.einsum('tij,pj->tpi', Rs, P) + ts[:, None]
        R, t, error = fitRigid(P, Q)
        self.assertTrue(np.allclose(R, Rs, atol=1e-9) and np.allclose(t, ts, atol=1e-9))
        self.assertLess(error.max(), 1e-9)
        self.assertTrue(np.allclose(np.linalg.det(R), 1.0))

    def test_fit_rigid_of_a_stretching_band_reports_error(self):
        frames = np.array([self.corners, self.corners * [2.0, 1.0, 1.0]])
        _, _, error = fitRigid(self.corners, frames)
        self.assertLess(error[0], 1e-12)
        self.assertGreater(error[1], 0.1)

    def test_pyr_round_trip_and_convention(self):
        rng = np.random.default_rng(5)
        for pyr in rng.uniform([-80, -179, -179], [80, 179, 179], size=(20, 3)):
            self.assertTrue(np.allclose(pyrFromMatrix(rotationMatrix(pyr)), pyr, atol=1e-9))
        self.assertTrue(np.allclose(matrixFromPyr([[10, 20, 30]])[0], rotationMatrix((10, 20, 30))))

    def test_rest_frame_keeps_track_angles_small(self):
        base = rotationMatrix((70.0, 30.0, -20.0))
        wobble = [rotationMatrix((a, -a, a / 2)) for a in np.linspace(-8, 8, 9)]
        relative = np.array([base @ w for w in wobble])
        self.assertTrue(np.allclose(meanRotation(relative), base, atol=0.01))
        F = restFrame(relative, [[0, 0, 0], [2, 0, 0]])
        self.assertTrue(np.allclose(F[:3, 3], [1, 0, 0]))
        angles = pyrFromMatrix(np.einsum('tij,jk->tik', relative, F[:3, :3]))
        self.assertLess(np.abs(angles).max(), 15.0)                         # the wobble only
        self.assertGreater(np.abs(pyrFromMatrix(relative)[:, 0]).max(), 60.0)  # without it, pitch near 70

    def test_half_frame_drift(self):
        points = np.array([[0.1, 0.0, 0.0], [0.0, 0.0, 0.1]])
        steady = np.array([[0.0, 10.0 * i, 0.0] for i in range(4)])
        self.assertLess(halfFrameDrift(steady, points), 1e-12)   # one axis: linear is exact
        mixed = np.array([[0.0, 0.0, 0.0], [60.0, 60.0, 60.0]])
        self.assertGreater(halfFrameDrift(mixed, points), 1e-3)

    def test_allocate_worst_first_within_budget(self):
        errors = {'a': 0.08, 'b': 0.02}
        bands = allocateBands(lambda g, k: errors[g] / k, errors, 6)
        self.assertEqual(sum(bands.values()), 6)
        self.assertGreater(bands['a'], bands['b'])
        frozen = allocateBands(lambda g, k: errors[g] / k, errors, 5, cost=lambda g, k: k * (3 if g == 'a' else 1))
        self.assertLessEqual(sum(k * (3 if g == 'a' else 1) for g, k in frozen.items()), 5)
        with self.assertRaises(ValueError):
            allocateBands(lambda g, k: 1.0, errors, 1)


if __name__ == '__main__':
    unittest.main()
