# SPDX-License-Identifier: GPL-3.0-or-later
from pathlib import Path
import tempfile

import bpy
import numpy as np

from app.support import SceneTestCase
from sith.audit.texture import pngBytes
from sith.material.png_source import loadPng


class PngSourceTests(SceneTestCase):
    def test_numeric_channels_and_top_row_survive_blender(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = folder / "source.png"
        pixels = np.arange(120, dtype=np.uint8).reshape(5, 8, 3)
        path.write_bytes(pngBytes(pixels))
        before = set(bpy.data.images)
        result = loadPng(path)
        self.assertEqual(before, set(bpy.data.images))
        np.testing.assert_allclose(result[..., :3] * 255, pixels, atol=.001)
        with self.assertRaisesRegex(ValueError, "RGBA"):
            loadPng(path, mask=True)
        path.write_bytes(b"invalid")
        with self.assertRaisesRegex(ValueError, "PNG"):
            loadPng(path)
