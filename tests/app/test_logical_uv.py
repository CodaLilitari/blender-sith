# SPDX-License-Identifier: GPL-3.0-or-later
"""HD replacement textures can have more pixels than the 2.1 UV domain."""
from pathlib import Path
import tempfile

import bpy

from app.support import SceneTestCase
from fixtures import RGB565, TV, mat_bytes
from sith.model.model3doExporter import export3do, makeModel3doFromObj
from sith.model.model3doImporter import import3do
from sith.model.model3doLoader import load3do, Model3doFileVersion
from sith.model.model3doWriter import save3do
from sith.model.utils import kModel3doLogicalUVSize

JK = Model3doFileVersion.Version2_1
RAW = [(128, -128), (-32, 0), (512, -256)]
NORMALIZED = [(0.5, -0.5), (-0.125, 0), (2, -1)]


class LogicalUVTests(SceneTestCase):
    def setUp(self):
        super().setUp()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.source, self.target = self.folder / 'in.3do', self.folder / 'out.3do'
        self.model, _ = load3do(TV / 'model/triangle.3do')
        self.model.geosets[0].meshes[0].uvs = RAW
        save3do(self.model, self.source, JK, '')

    def write_mat(self, width=1024, height=512):
        (self.folder / 'mat').mkdir()
        data = mat_bytes(RGB565, [(width, height, [b'\xff\xff' * width * height], False, 0)])
        (self.folder / 'mat/checker.mat').write_bytes(data)

    def check_blender_uvs(self, root, expected):
        mesh = next(obj.data for obj in root.children_recursive if obj.type == 'MESH')
        self.assertEqual([tuple(item.uv) for item in mesh.uv_layers.active.data], [(x, -y) for x, y in expected])

    def export(self, root, version=JK, **options):
        export3do(root, str(self.target), version, version == JK, False, True, **options)
        return load3do(self.target)[0].geosets[0].meshes[0].uvs

    def test_hd_normalization_and_reexport_keep_tiled_uvs(self):
        self.write_mat()
        root = import3do(self.source, clearScene=False, logicalUVSize=256)
        self.check_blender_uvs(root, NORMALIZED)
        self.assertEqual(root[kModel3doLogicalUVSize], 256)
        self.assertEqual(self.export(root), RAW)
        self.assertEqual(self.export(root, logicalUVSize=0), [(512, -256), (-128, 0), (2048, -512)])
        self.assertEqual(self.export(root, logicalUVSize=128), [(64, -64), (-16, 0), (256, -128)])
        self.assertEqual(self.export(root, Model3doFileVersion.Version2_2), NORMALIZED)
        self.assertEqual(self.export(root), RAW)  # overrides are local to a single export

    def test_physical_default_does_not_guess_an_hd_profile(self):
        self.write_mat()
        root = import3do(self.source, clearScene=False)
        self.assertNotIn(kModel3doLogicalUVSize, root)
        self.check_blender_uvs(root, [(0.125, -0.25), (-0.03125, 0), (0.5, -0.5)])
        self.assertEqual(self.export(root), RAW)

    def test_cap_is_per_axis(self):
        self.write_mat(2048, 128)
        root = import3do(self.source, clearScene=False, logicalUVSize=256)
        self.check_blender_uvs(root, [(0.5, -1), (-0.125, 0), (2, -2)])
        self.assertEqual(self.export(root), RAW)

    def test_missing_mat_preserves_pixel_units(self):
        root = import3do(self.source, clearScene=False, logicalUVSize=256, loadExternalMaterials=False)
        self.check_blender_uvs(root, RAW)
        self.assertEqual(self.export(root), RAW)

    def test_normalized_input_ignores_limit(self):
        self.write_mat()
        for version in (JK, Model3doFileVersion.Version2_2, Model3doFileVersion.Version2_3):
            with self.subTest(version=version):
                save3do(self.model, self.source, version, '')
                root = import3do(self.source, clearScene=False, uvAbsolute_2_1=version != JK, logicalUVSize=256)
                self.check_blender_uvs(root, RAW)
                self.assertNotIn(kModel3doLogicalUVSize, root)

    def test_invalid_limit_is_rejected_before_clear_or_overwrite(self):
        root = import3do(self.source, clearScene=False, loadExternalMaterials=False)
        self.target.write_bytes(b'previous')
        for invalid in (-1, 1.5, True, 2 ** 31, '256'):
            with self.subTest(invalid=invalid):
                with self.assertRaisesRegex(ValueError, 'logicalUVSize'):
                    import3do(self.source, clearScene=True, logicalUVSize=invalid)
                with self.assertRaisesRegex(ValueError, 'logicalUVSize'):
                    self.export(root, logicalUVSize=invalid)
        root[kModel3doLogicalUVSize] = 'damaged'
        with self.assertRaisesRegex(ValueError, 'logicalUVSize'):
            self.export(root)
        self.assertEqual(self.target.read_bytes(), b'previous')
        makeModel3doFromObj('key', root, uvAbsolute=True, hierarchyOnly=True)

    def test_operator_inherits_model_setting_and_can_override_it(self):
        self.write_mat()
        result = bpy.ops.import_scene.sith_3do(filepath=str(self.source), clear_scene=False,
                                              set_3d_view=False, logical_uv_size=256)
        self.assertEqual(result, {'FINISHED'})
        root = next(obj for obj in bpy.data.objects if obj.parent is None)
        self.check_blender_uvs(root, NORMALIZED)
        root.select_set(True)
        bpy.context.view_layer.objects.active = root
        for options, expected in (({}, RAW), ({'logical_uv_size': 0}, [(512, -256), (-128, 0), (2048, -512)])):
            result = bpy.ops.export_scene.sith_3do(filepath=str(self.target), version=JK.name, absolute_uv=True,
                                                  **options)
            self.assertEqual(result, {'FINISHED'})
            self.assertEqual(load3do(self.target)[0].geosets[0].meshes[0].uvs, expected)
