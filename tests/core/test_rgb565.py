# SPDX-License-Identifier: GPL-3.0-or-later
"""Seeded RGB565 output uses filtered source pixels at every level."""
import unittest

import numpy as np

from sith.material.mat import readMatRaw
from sith.material.matWriter import MatCel, encodeMat, encodeSkyMat, neutralRgb565Green


def words(cel, **options):
    levels = readMatRaw(encodeMat([cel], 'RGB565', **options)).cels[0].levels
    return [np.frombuffer(level, '<u2').reshape(cel.height >> i, cel.width >> i)
            for i, level in enumerate(levels)]


class Seeded565Tests(unittest.TestCase):
    def setUp(self):
        self.pixels = np.random.default_rng(72).random((16, 32, 4))
        self.cel = MatCel(32, 16, self.pixels)

    def test_each_seeded_level_matches_box_filter_then_rounding_in_file_order(self):
        # Independent direct area average from the original top-down source.
        levels = words(self.cel, rgb565DitherSeed=610, maxMips=3, neutralGreys=False)
        self.assertEqual(len(levels), 3)
        for i, actual in enumerate(levels):
            h, w = actual.shape
            rgb = self.pixels[::-1, :, :3].reshape(h, 2**i, w, 2**i, 3).mean(axis=(1, 3))
            noise = np.random.default_rng(610 + i).random((h, w, 1), dtype=np.float32) - 0.5
            r, g, b = np.rint(rgb * (31, 63, 31) + 0.91 * noise).astype(np.uint16).transpose(2, 0, 1)
            np.testing.assert_array_equal(actual, (r << 11) | (g << 5) | b)

    def test_zero_is_a_seed_and_animated_cels_repeat(self):
        data = encodeMat([self.cel] * 2, 'RGB565', rgb565DitherSeed=0)
        self.assertEqual(data, encodeMat([self.cel] * 2, 'RGB565', rgb565DitherSeed=0))
        self.assertNotEqual(data, encodeMat([self.cel] * 2, 'RGB565', rgb565DitherSeed=1))
        self.assertNotEqual(data, encodeMat([self.cel] * 2, 'RGB565'))
        first, second = readMatRaw(data).cels
        self.assertEqual(first.levels, second.levels)
        self.assertEqual(len(first.levels), 4)
        sky = encodeSkyMat([self.cel], 'RGB565', rgb565DitherSeed=0)
        self.assertEqual(readMatRaw(sky).cels[0].levels, first.levels[:1])

    def test_bottom_half_mask_keeps_top_half_unchanged(self):
        mask = np.zeros((16, 32))
        mask[:8, :] = 0.5
        masked = words(self.cel._replace(ditherMask=mask), rgb565DitherSeed=9)
        for m, plain, noisy in zip(masked, words(self.cel), words(self.cel, rgb565DitherSeed=9)):
            np.testing.assert_array_equal(m[:len(m)//2], plain[:len(m)//2])
            np.testing.assert_array_equal(m[len(m)//2:], noisy[len(m)//2:])

    def test_dither_preserves_endpoints_and_neutral_greys(self):
        self.pixels[..., :3] = np.linspace(0, 1, 32)[None, :, None]
        top = words(self.cel, rgb565DitherSeed=0x7fffffff)[0]
        np.testing.assert_array_equal(top[:, 0], 0)
        np.testing.assert_array_equal(top[:, -1], 0xffff)
        np.testing.assert_array_equal(top >> 11, top & 31)
        np.testing.assert_array_equal((top >> 5) & 63, neutralRgb565Green(top & 31))

    def test_reject_invalid_seeds_and_other_encodings(self):
        for seed in (-1, 2**31, False, 0.5, '2'):
            with self.subTest(seed=seed), self.assertRaisesRegex(ValueError, 'integer'):
                encodeMat([self.cel], 'RGB565', rgb565DitherSeed=seed)
        for encoding in ('INDEXED', 'RGBA32', 'RGBA1555'):
            with self.subTest(encoding=encoding), self.assertRaisesRegex(ValueError, 'RGB565'):
                encodeMat([self.cel], encoding, rgb565DitherSeed=0)
