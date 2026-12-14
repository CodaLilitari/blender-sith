# SPDX-License-Identifier: GPL-3.0-or-later
"""Small isolated studio regression. Run in a disposable Python/bpy process."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

try:
    import bpy
except ImportError:
    bpy = None
else:
    if __package__:
        from . import character_render as studio
    else:
        import character_render as studio


@unittest.skipUnless(bpy and bpy.app.background, "requires background bpy")
class CharacterRenderTests(unittest.TestCase):
    def setUp(self):
        self.options = dict(width=160, height=128, samples=2, yaw=0, threads=2, fps=12, span=0, center=[])
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.folder = Path(self.dir.name)

    @staticmethod
    def load(index):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        bpy.ops.mesh.primitive_cube_add(size=1)
        mesh = bpy.context.object
        # Unlisted geometry, a source camera, and source lights must be excluded.
        bpy.ops.mesh.primitive_cube_add(size=50)
        bpy.ops.object.light_add(type="POINT", location=(0, -1, 0))
        bpy.context.object.data.energy = 1e6
        bpy.ops.object.camera_add()
        bpy.context.scene.camera = bpy.context.object

        def motion():
            for frame in range(3):
                mesh.location.x = index + frame - 1
                yield "frame-" + str(frame)
        return [mesh], motion()

    def test_matching_bounds(self):
        report = studio.render_comparison(self.load, self.options, self.folder)
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["sample_labels"], ["frame-0", "frame-0"])
        self.assertAlmostEqual(report["camera"]["span"], 2.14, places=5)
        self.assertEqual(report["camera"]["center"], [-0.5, 0, 0])
        self.assertNotEqual((self.folder / "before.png").read_bytes(), (self.folder / "after.png").read_bytes())
        with self.assertRaises(FileExistsError):
            studio.render_comparison(self.load, self.options, self.folder)

    def test_motion(self):
        try:
            studio._ffmpeg()
        except ValueError as exc:
            self.skipTest(str(exc))
        with patch.dict("os.environ", {"IMAGEIO_FFMPEG_EXE": "invalid-path"}):
            report = studio.render_motion_test(self.load, self.options, self.folder)
        self.assertEqual(report["frames"], 3)
        self.assertAlmostEqual(report["camera"]["span"], 3.21)
        self.assertEqual(report["duration_seconds"], 0.25)
        self.assertEqual(report["distinct_poses"], 3)
        self.assertEqual(report["distinct_decoded_frames"], 3)
        self.assertEqual({p.name for p in self.folder.iterdir()}, {"motion.mp4", "preview.png"})

    def test_static_motion_and_shape_keys(self):
        try:
            studio._ffmpeg()
        except ValueError as exc:
            self.skipTest(str(exc))

        def loader(index):
            meshes, _ = self.load(index)
            obj = meshes[0]
            obj.shape_key_add(name="Basis")
            key = obj.shape_key_add(name="Shift", from_mix=False)
            for point in key.data:
                point.co.x += 1

            def poses():
                for frame in range(2):
                    key.value = frame * amount
                    yield str(frame)
            return meshes, poses()

        for amount, status in [(0, "review"), (1, "passed")]:
            target = self.folder / str(amount)
            target.mkdir()
            report = studio.render_motion_test(loader, self.options, target)
            self.assertEqual(report["status"], status)
            self.assertEqual(report["distinct_poses"], 1 + amount)
            if amount:
                self.assertEqual(report["distinct_decoded_frames"], 2)
                self.assertAlmostEqual(report["camera"]["span"], 2.14)

    def test_invalid(self):
        self.options["height"] = 101
        with self.assertRaisesRegex(ValueError, "even"):
            studio.render_motion_test(self.load, self.options, self.folder)
        with self.assertRaisesRegex(ValueError, "mesh"):
            studio.render_comparison(lambda i: ([], iter([])), self.options, self.folder)


if __name__ == "__main__":
    unittest.main()
