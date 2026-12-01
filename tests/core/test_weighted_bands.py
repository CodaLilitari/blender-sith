# SPDX-License-Identifier: GPL-3.0-or-later
"""Bands of softly weighted triangles, axis turns and Euler-safe rest rotations (no Blender, no game data)."""
import unittest

import numpy as np

from sith.model.stretchBands import (bandPolygon, cubeTurns, eulerSafeRotation, matrixFromPyr, pyrFromMatrix,
                                     weightBandPolygon, weightShares)


def area(poly):
    p = poly @ np.array([[0.0, 0.0], [1.0, 0.0], [0.0, 1.0]])
    return 0.5 * abs(sum(p[i, 0] * p[(i + 1) % len(p), 1] - p[(i + 1) % len(p), 0] * p[i, 1] for i in range(len(p))))


class WeightBandTests(unittest.TestCase):
    def test_shares(self):
        w = np.array([[0.7, 0.3, 0.0], [0.2, 0.6, 0.2], [0.0, 0.0, 1.0]])
        np.testing.assert_allclose(weightShares(w, 0, 1), [0.7, 0.25, 0.0])

    def test_hard_corners_match_band_polygon(self):
        for k, (l0, l1) in enumerate([(1.0, 0.75), (0.75, 0.5), (0.5, 0.0)]):
            a = weightBandPolygon([1.0, 1.0, 0.0], l1, l0); b = bandPolygon([3, 3, 5], 3, l0, l1)
            self.assertAlmostEqual(area(a), area(b), places=9)

    def test_soft_corners_cover_the_triangle_once(self):
        shares = np.array([0.9, 0.4, 0.1]); cuts = [1.0, 0.7, 0.45, 0.2, 0.0]
        parts = [weightBandPolygon(shares, lo, hi) for hi, lo in zip(cuts, cuts[1:])]
        self.assertAlmostEqual(sum(area(p) for p in parts if p is not None), 0.5, places=9)
        for (hi, lo), p in zip(zip(cuts, cuts[1:]), parts):
            l = p @ shares
            self.assertTrue((l >= lo - 1e-9).all() and (l <= hi + 1e-9).all())

    def test_outside_range_is_empty(self):
        self.assertIsNone(weightBandPolygon([0.9, 0.8, 0.85], 0.0, 0.5))


class EulerSafeTests(unittest.TestCase):
    def test_cube_turns(self):
        turns = cubeTurns()
        self.assertEqual(len(turns), 24)
        self.assertTrue(all(abs(np.linalg.det(q) - 1) < 1e-12 for q in turns))
        self.assertEqual(len({tuple(np.round(q, 6).ravel()) for q in turns}), 24)

    def test_full_spin_about_x_moves_out_of_pitch(self):
        angles = np.linspace(0, 360, 49)
        spin = matrixFromPyr(np.stack([angles, np.zeros_like(angles), np.zeros_like(angles)], -1))  # pitch spin
        self.assertGreater(np.abs(pyrFromMatrix(spin)[:, 0]).max(), 89.0)
        rotation, pitch = eulerSafeRotation(spin)
        self.assertLess(pitch, 1e-6)
        self.assertLess(np.abs(pyrFromMatrix(spin @ rotation)[:, 0]).max(), 1e-6)


if __name__ == '__main__':
    unittest.main()
