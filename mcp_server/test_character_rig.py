# SPDX-License-Identifier: GPL-3.0-or-later
"""Small offline FBX checks. Run in a fresh, background bpy 5.1.2 process."""
import json
from pathlib import Path
import tempfile
import unittest

try:
    import bpy
except ModuleNotFoundError:
    bpy = None

if bpy is not None:
    if __package__:
        from . import character_rig as rig
    else:
        import character_rig as rig


def _load(path):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.ops.import_scene.fbx(filepath=str(path), use_anim=False, use_image_search=False,
                             automatic_bone_orientation=False, ignore_leaf_bones=False)
    return [obj for obj in bpy.context.scene.objects if obj.type == 'MESH']


@unittest.skipUnless(bpy is not None and bpy.app.background, "Requires isolated background bpy")
class RigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name).resolve() / "sample.fbx"
        bpy.ops.wm.read_factory_settings(use_empty=True)
        bpy.ops.object.armature_add(enter_editmode=True)
        arm = bpy.context.object
        root = arm.data.edit_bones[0]
        child = arm.data.edit_bones.new("Head")
        child.parent, child.head, child.tail = root, root.tail, (0, 0, 2)
        bpy.ops.object.mode_set(mode='OBJECT')
        bpy.ops.mesh.primitive_cube_add(size=0.2)
        obj = self.mesh = bpy.context.object
        obj.name = "Portrait"
        obj.modifiers.new("Skin", 'ARMATURE').object = arm
        obj.parent = arm
        obj.vertex_groups.new(name="Head").add(list(range(8)), 1.0, 'REPLACE')
        obj.vertex_groups.new(name="Expression mask").add([0], 0.75, 'REPLACE')
        obj.data.materials.append(bpy.data.materials.new("Skin"))
        obj.shape_key_add(name="Basis")
        for axis, shift in (("+X", 0.0025), ("-X", -0.0025)):
            key = obj.shape_key_add(name="Look toward " + axis, from_mix=False)
            key.value = 0.0
            key.data[0].co.x += shift
        bpy.context.view_layer.update()

    def test_inventory_and_gaze_conflict(self):
        report = rig.inspect_rig([self.mesh], {})
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["armatures"][0]["bone_count"], 2)
        self.assertEqual(report["meshes"][0]["components"], 1)
        self.assertEqual(report["meshes"][0]["weights"]["unnormalized"], 0)
        self.assertEqual(report["meshes"][0]["shape_keys"][1]["affected_vertices"], 1)
        self.assertAlmostEqual(report["meshes"][0]["shape_keys"][1]["travel_mm"], 2.5, places=4)
        for key in self.mesh.data.shape_keys.key_blocks[1:]:
            key.value = 1
        self.mesh.vertex_groups["Head"].remove([0])
        report = rig.inspect_rig([self.mesh], {})
        self.assertEqual(report["status"], "review")
        self.assertEqual(report["meshes"][0]["weights"]["unweighted"], 1)
        self.assertIn("opposing gaze", str(report["findings"]))

    def test_component_count_includes_isolated_vertices(self):
        mesh = bpy.data.meshes.new("Disconnected")
        mesh.from_pydata([(x, 0, 0) for x in range(7)],
                         [(0, 3), (2, 3), (1, 2), (4, 5)], [])
        self.assertEqual(rig._component_count(mesh), 3)

    def test_roundtrip(self):
        report = rig.audit_fbx_roundtrip([self.mesh], {}, self.path, _load)
        self.assertEqual(report["status"], "passed", report["findings"])
        self.assertEqual(report["checks"]["shape_keys_compared"], 2)
        self.assertEqual(report["checks"]["joints_compared"], 2)
        self.assertLess(report["checks"]["max_shape_delta_error_mm"], 0.001)
        self.assertLess(len(json.dumps(report, allow_nan=False)), 256 * 1024)

    def test_faults_are_visible(self):
        def faulty(path):
            objects = _load(path)
            obj = objects[0]
            obj.vertex_groups["Head"].add([1], 0.35, 'REPLACE')
            obj.data.uv_layers[0].data[0].uv[0] += 0.75
            obj.data.materials[0].name = "Changed"
            obj.data.vertices[1].co.x += 0.01
            keys = obj.data.shape_keys.key_blocks
            keys[1].data[2].co.x += 0.02
            keys[2].value = 1.0
            arm = obj.modifiers[0].object
            arm.location.x += 0.01
            bpy.context.view_layer.update()
            return objects

        report = rig.audit_fbx_roundtrip([self.mesh], {}, self.path, faulty)
        self.assertEqual(report["status"], "review")
        for name in ("max_vertex_error_mm", "max_shape_delta_error_mm", "max_uv_error",
                     "max_weight_error", "max_joint_error_mm", "materials", "default changed"):
            self.assertIn(name, str(report["findings"]))

    def test_preflight_denies_overwrites_and_unpacked_images(self):
        self.path.write_bytes(b"untouched")
        with self.assertRaisesRegex(ValueError, "new absolute"):
            rig.audit_fbx_roundtrip([self.mesh], {}, self.path, _load)
        self.assertEqual(self.path.read_bytes(), b"untouched")
        bpy.data.images.new("unpacked", width=1, height=1)
        with self.assertRaisesRegex(ValueError, "embedded"):
            rig.audit_fbx_roundtrip([self.mesh], {}, self.path.with_name("other.fbx"), _load)
        self.assertFalse(self.path.with_name("other.fbx").exists())


if __name__ == "__main__":
    unittest.main()
