# SPDX-License-Identifier: GPL-3.0-or-later
"""Exercise the fixed worker with small, self-contained Blender inputs."""
import json
from pathlib import Path
import tempfile
import unittest

try:
    import bpy
except ImportError:
    bpy = None
else:
    if __package__:
        from . import character_worker as worker
    else:
        import character_worker as worker


@unittest.skipUnless(bpy and bpy.app.background, "requires background bpy")
class WorkerTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.path = self.root / "input-0.blend"
        bpy.ops.wm.read_factory_settings(use_empty=True)
        bpy.ops.mesh.primitive_cube_add(size=1)
        obj = self.obj = bpy.context.object
        obj.name = "Face"
        obj.shape_key_add(name="Basis")
        blink = obj.shape_key_add(name="Blink", from_mix=False)
        blink.data[0].co.z += .003
        blink.value = .65
        bpy.ops.object.camera_add()

    def save(self):
        bpy.ops.wm.save_as_mainfile(filepath=str(self.path))
        return worker.artifact(self.path)

    def test_omitted_controls_reset_and_only_appended_mesh_is_measured(self):
        entry = self.save()
        worker.run(self.root, dict(kind="inspect_expression", inputs=[entry], external_motion=False,
                                   options={"sweep": [{"Blink": 1}, {}]}))
        data = json.loads((self.root / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(data["status"], "passed")
        self.assertEqual(data["sampling"][0]["control_owner"], "Face")
        rows = data["measurements"]["worst"]
        self.assertAlmostEqual(rows[0]["max_displacement_mm"], 3, places=3)
        self.assertEqual(rows[1]["moved_vertices"], 0)
        self.assertEqual([o.type for o in bpy.context.scene.objects], ["MESH"])
        self.assertEqual(worker.artifact(self.path), entry)

    def test_reject_absent_keys_or_tracks(self):
        with self.assertRaisesRegex(ValueError, "covering active action"):
            worker.prepare([self.obj], {"frames": [1, 2]}, None, {}, 0)
        for name in ("Basis", "Unknown"):
            with self.assertRaises(ValueError):
                worker.prepare([self.obj], {"sweep": [{name: 1}]}, None, {}, 0)

    def test_embedded_action_and_range(self):
        self.obj.keyframe_insert(data_path="location", frame=2)
        self.obj.location.x = 2.
        self.obj.keyframe_insert(data_path="location", frame=5)
        self.save()
        meshes = worker.load_model(self.path)
        info = {}
        poses = worker.prepare(meshes, {"frames": [2, 5]}, None, info, 0)
        self.assertEqual([meshes[0].matrix_world.translation.x for _ in poses], [0., 2.])
        self.assertEqual(info["mode"], "embedded action")
        with self.assertRaisesRegex(ValueError, "covering active action"):
            worker.prepare(meshes, {"frames": [1, 5]}, None, {}, 0)

    def test_reject_external_image(self):
        mat = bpy.data.materials.new("Surface")
        mat.use_nodes = True
        self.obj.data.materials.append(mat)
        image = bpy.data.images.new("unpacked", width=1, height=1)
        image.source = "FILE"
        image.filepath = "//missing.png"
        mat.node_tree.nodes.new("ShaderNodeTexImage").image = image
        self.save()
        with self.assertRaisesRegex(ValueError, "Embed or pack"):
            worker.load_model(self.path)

    def test_reject_changed_snapshot(self):
        entry = self.save()
        entry["sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "snapshot mismatch"):
            worker.run(self.root, dict(kind="inspect_rig", inputs=[entry], external_motion=False, options={}))
