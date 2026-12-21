# SPDX-License-Identifier: GPL-3.0-or-later
"""Subpixel, visibility and packed-byte checks with synthetic fixtures."""
from pathlib import Path
import tempfile
import unittest

import numpy as np

from sith.audit import texture
from sith.material.mat import readMatRaw
from sith.material.matWriter import encodeMat, MatCel


def square():
    vertices = np.array([[1., 0., 1.], [-1., 0., 1.], [-1., 0., -1.], [1., 0., -1.]])
    corners = [[0, 1, 2], [2, 3, 0]]
    uv = np.array([[0., -1.], [1., -1.], [1., 0.], [0., 0.]])
    page = np.full((8, 8, 4), [10, 20, 30, 255], np.uint8)
    return texture.Surface(vertices[corners], uv[corners], np.array([0, 0]), np.array([3, 3]),
                           np.array([[0, 1, 0], [0, 1, 0]]), {0: page}, {})


def patch(model, mask):
    *_, camera = texture.preview(model, size=8)
    return texture.project(model, camera, 0, mask, [[0, 0, 0, 0], [8, 8, 8, 8]])


class TextureTests(unittest.TestCase):
    def test_registration_and_shared_diagonal(self):
        model = square()
        mask = np.ones((8, 8, 4))
        mask[:4, :, 3] = 0
        result, changed, info = patch(model, mask)
        self.assertEqual(info['projected_texels'], 32)
        self.assertEqual(info['shared_texels_skipped'], 0)
        self.assertFalse(changed[:4].any())
        self.assertTrue(changed[4:].all())
        np.testing.assert_allclose(result[:4], model.pages[0][:4] / 255)
        np.testing.assert_allclose(result[4:], 1.)
        with self.assertRaisesRegex(ValueError, 'mirror'):
            texture._fit([[0, 0, 5, 0], [6, 6, 0, 5]])

    def test_other_mesh_occludes_the_target_and_transparent_texels_do_not(self):
        model = square()
        model.points = np.vstack((model.points, model.points[:1] + [0, .1, 0]))
        model.slot = np.array([0, 0, 1])
        model.node = np.array([3, 3, 4])
        model.normal = np.array([[0, 1, 0]] * 3)
        model.uv = np.vstack((model.uv, model.uv[:1]))
        model.pages[1] = np.full((1, 1, 4), 255, np.uint8)
        image, parts, info, _ = texture.preview(model, size=8)
        self.assertEqual(info['visible_nodes'], [3, 4])
        self.assertFalse(np.array_equal(parts[1, 6], parts[6, 1]))
        self.assertTrue((image[1, 6] == 255).all())
        _, visible, _ = patch(model, np.ones((8, 8, 4)))
        self.assertFalse(visible[1, 6])
        self.assertTrue(visible[6, 1])
        model.pages[1][:, :, 3] = 0
        self.assertTrue(patch(model, np.ones((8, 8, 4)))[1].all())

    def test_exclude_backfaces_overlaps_and_cross_tile(self):
        model = square()
        model.normal *= -1
        with self.assertRaisesRegex(ValueError, 'visible'):
            patch(model, np.ones((8, 8, 4)))
        model.normal *= -1
        model.uv[1] = model.uv[0]
        with self.assertRaisesRegex(ValueError, 'visible'):
            patch(model, np.ones((8, 8, 4)))
        model.uv[0, 1, 0] = 1.2
        with self.assertRaisesRegex(ValueError, 'tile'):
            patch(model, np.ones((8, 8, 4)))

    def test_word_preservation_at_all_original_mips(self):
        pixels = np.ones((8, 8, 4)) * [.27, .27, .27, 1.]
        old = readMatRaw(encodeMat([MatCel(8, 8, pixels)], 'RGB565', neutralGreys=False))
        fresh = encodeMat([MatCel(8, 8, np.ones_like(pixels))], 'RGB565', rgb565DitherSeed=7)
        mask = np.zeros((8, 8), bool)
        mask[0, 0] = True
        new = readMatRaw(texture.preserveOutsideMask(old, fresh, mask))
        self.assertEqual(len(new.cels[0].levels), 4)
        for a, b in zip(new.cels[0].levels, old.cels[0].levels):
            self.assertEqual(a[2:], b[2:])
            self.assertEqual(a[:2], b'\xff\xff')
        with self.assertRaisesRegex(ValueError, 'opaque'):
            texture.checkTarget(readMatRaw(encodeMat([MatCel(8, 8, pixels)], 'RGBA4444')))

    def test_mip_clamp_orientation_and_png(self):
        pixels = np.ones((2, 4, 4))
        pixels[0, :, :3] = 0
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'cloth.mat'
            path.write_bytes(encodeMat([MatCel(4, 2, pixels)], 'RGB565'))
            page, size, _ = texture._page(path, None, 0)
            self.assertEqual(size, (4, 2))
            self.assertTrue((page[0, :, :3] == 255).all())
            self.assertTrue((page[-1, :, :3] == 0).all())
            self.assertTrue(texture.pngBytes(page[:, :, :3]).startswith(b'\x89PNG'))
            small, _, level = texture._page(path, None, 3)
            self.assertEqual((small.shape, level), ((1, 2, 4), 1))
