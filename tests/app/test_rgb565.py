# SPDX-License-Identifier: GPL-3.0-or-later
"""Check real Blender MAT and 3DO export operators against the raw encoder."""
from pathlib import Path
import tempfile

import bpy
import numpy as np

from app.support import SceneTestCase
from fixtures import cmp_bytes
from sith.material.cmp import ColorMap
from sith.material.mat import kMatCelImagePrefix
from sith.material.matExporter import kMatDitherMaskPrefix
from sith.material.matWriter import MatCel, encodeMat


class Seeded565ExportTests(SceneTestCase):
    def test_standalone_and_dual_export_use_the_same_seed_and_mask(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        pixels = np.random.default_rng(7).random((8, 8, 4), dtype=np.float32)
        pixels[..., 3] = 1
        mask = np.zeros_like(pixels)
        mask[:, :4] = 1
        material = bpy.data.materials.new('shade.mat')
        for key, values in ((kMatCelImagePrefix, pixels), (kMatDitherMaskPrefix, mask)):
            image = bpy.data.images.new(key, 8, 8, float_buffer=True)
            image.pixels.foreach_set(values.ravel())
            image.update()
            material[key + '0'] = image
        cel = MatCel(8, 8, pixels, mask[..., 0])
        expected = encodeMat([cel], 'RGB565', rgb565DitherSeed=0, maxMips=2)
        with bpy.context.temp_override(sith_mat_export_source=material):
            result = bpy.ops.export_material.sith_mat(filepath=str(folder / 'sample.mat'), encoding='RGB565',
                                                      rgb565_dither=True, rgb565_dither_seed=0, max_mips=2)
        self.assertEqual(result, {'FINISHED'})
        self.assertEqual((folder / 'sample.mat').read_bytes(), expected)

        mesh = bpy.data.meshes.new('triangle')
        mesh.from_pydata([(0, 0, 0), (1, 0, 0), (0, 1, 0)], [], [(0, 1, 2)])
        mesh.uv_layers.new()
        mesh.materials.append(material)
        obj = bpy.data.objects.new('triangle', mesh)
        bpy.context.scene.collection.objects.link(obj)
        bpy.context.view_layer.objects.active = obj
        obj.select_set(True)
        cmp = folder / 'sample.cmp'
        cmp.write_bytes(cmp_bytes())
        result = bpy.ops.export_scene.sith_3do(filepath=str(folder / 'sample.3do'), export_textures=True,
                                               texture_editions=True, texture_cmp_file=str(cmp), texture_max_mips=2,
                                               texture_rgb565_dither=True, texture_rgb565_dither_seed=0)
        self.assertEqual(result, {'FINISHED'})
        self.assertEqual((folder / 'mat16/shade.mat').read_bytes(), expected)
        indexed = encodeMat([MatCel(8, 8, pixels)], 'INDEXED', ColorMap.load(cmp), maxMips=2)
        self.assertEqual((folder / 'mat8/shade.mat').read_bytes(), indexed)
