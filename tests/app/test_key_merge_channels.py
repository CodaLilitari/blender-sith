"""KEY merges preflight curve storage and effects before modifying the scene."""
from pathlib import Path
import tempfile
from unittest import mock

import bpy

from app.support import SceneTestCase
from sith.key import Key, KeyNode, Keyframe, KeyframeFlag
from sith.key.keyImporter import importKey, _insert_import_samples
from sith.key.keyUtils import getActionFCurves
from sith.key.keyWriter import saveKey
from sith.model.utils import kImEulerOrder
from sith.types import Vector3f


class KeyMergeChannelTests(SceneTestCase):
    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'merge.key'
        self.scene = bpy.context.scene
        self.scene.frame_start, self.scene.frame_end = 0, 10
        self.scene.render.fps, self.scene.render.fps_base = 48, 1
        self.scene.timeline_markers.clear()
        self.scene.timeline_markers.new('existing', frame=9)
        self.root = self.object('wrapper')
        self.obj = self.object('joint', self.root)
        for frame in (0, 10):
            self.obj.location.x = 9
            self.obj.keyframe_insert(data_path='location', frame=frame)
            self.obj.keyframe_insert(data_path='rotation_euler', frame=frame)
        self.key, self.node = Key('merge.key'), KeyNode()
        self.key.numJoints, self.key.numFrames, self.key.fps = 1, 5, 30
        self.node.idx, self.node.meshName = 0, 'joint'
        first, last = Keyframe(), Keyframe()
        first.position, first.deltaPosition = Vector3f(1, 0, 0), Vector3f(1, 0, 0)
        first.flags = KeyframeFlag.PositionChange
        last.frame, last.position = 4, Vector3f(5, 0, 0)
        self.node.keyframes = [first, last]
        self.key.nodes = [self.node]
        bpy.context.view_layer.objects.active = self.root
        self.scene.frame_set(2)

    def object(self, name, parent=None):
        obj = bpy.data.objects.new(name, None)
        self.scene.collection.objects.link(obj)
        obj.parent, obj.rotation_mode = parent, kImEulerOrder
        return obj

    def curve(self, path='location', obj=None):
        obj = self.obj if obj is None else obj
        return next(c for c in getActionFCurves(obj) if c.data_path == path and c.array_index == 0)

    def snapshot(self):
        return (self.scene.frame_start, self.scene.frame_end, self.scene.frame_current,
                self.scene.render.fps, self.scene.render.fps_base,
                [(marker.name, marker.frame) for marker in self.scene.timeline_markers],
                tuple(self.obj.location), tuple(self.obj.rotation_euler),
                self.obj.animation_data.action.as_pointer(), len(bpy.data.actions),
                [(c.data_path, c.array_index, c.mute,
                  [(tuple(p.co), p.interpolation) for p in c.keyframe_points],
                  [tuple(p.co) for p in c.sampled_points],
                  [(m.type, m.mute) for m in c.modifiers]) for c in getActionFCurves(self.obj)])

    def merge(self, clear=False):
        saveKey(self.key, self.path, '')
        importKey(self.path, self.scene, clear, True, False)

    def assert_rejected(self, message):
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, message):
            self.merge()
        self.assertEqual(self.snapshot(), before)

    def test_sampled_transform_curves_reject_before_insertion(self):
        # Never repeat the unsafe allocation in a regression test: the sentinel
        # makes a missing public preflight fail before entering native insertion.
        for path in ('location', 'rotation_euler'):
            curve = self.curve(path)
            curve.convert_to_samples(start=0, end=11)
            self.obj.animation_data.action.update_tag()
            self.scene.frame_set(2)
            with self.subTest(path=path), mock.patch(
                    'sith.key.keyImporter._insert_import_samples',
                    side_effect=AssertionError('Sampled curve reached insertion')):
                self.assert_rejected('sampled transform curves')
            curve.convert_to_keyframes(start=0, end=10)

    def test_low_level_sampled_insertion_rejects_without_touching_buffers(self):
        curve = self.curve()
        curve.convert_to_samples(start=0, end=11)
        before = self.snapshot()
        with mock.patch('sith.key.keyImporter._key_position_to_blender',
                        side_effect=AssertionError('Past preflight')):
            with self.assertRaisesRegex(ValueError, 'sampled transform curves'):
                _insert_import_samples(self.obj, self.node.keyframes)
        self.assertEqual(self.snapshot(), before)

    def test_later_sampled_joint_rejects_before_earlier_joint_or_copy_changes(self):
        outsider = self.object('other_user')
        outsider.animation_data_create()
        outsider.animation_data.action = self.obj.animation_data.action
        outsider.animation_data.action_slot = self.obj.animation_data.action_slot
        later = self.object('later', self.obj)
        later.keyframe_insert(data_path='location', frame=0)
        later.keyframe_insert(data_path='location', frame=10)
        curve = self.curve(obj=later)
        curve.convert_to_samples(start=0, end=11)
        node = KeyNode()
        node.idx, node.meshName, node.keyframes = 1, 'later', [Keyframe()]
        self.key.numJoints, self.key.nodes = 2, [self.node, node]
        before = [tuple(p.co) for p in curve.sampled_points]
        self.assert_rejected('sampled transform curves')
        self.assertEqual([tuple(p.co) for p in curve.sampled_points], before)
        self.assertEqual(outsider.animation_data.action, self.obj.animation_data.action)

    def test_active_transform_modifiers_reject_without_scene_changes(self):
        for path in ('location', 'rotation_euler'):
            curve = self.curve(path)
            modifier = curve.modifiers.new('GENERATOR')
            modifier.coefficients = (9, 0)
            with self.subTest(path=path):
                self.assert_rejected('F-curve modifiers')
            curve.modifiers.remove(modifier)

    def test_muted_transform_curve_rejects_instead_of_hiding_new_motion(self):
        self.curve().mute = True
        self.assert_rejected('Unmute transform curves')

    def test_muted_modifiers_allow_merge_and_preserve_outside_keys(self):
        modifier = self.curve().modifiers.new('GENERATOR')
        modifier.coefficients, modifier.mute = (9, 0), True
        self.merge()
        for frame, expected in ((0, 1), (2, 3), (4, 5), (10, 9)):
            self.scene.frame_set(frame)
            self.assertAlmostEqual(self.obj.location.x, expected, places=5)
        self.assertTrue(modifier.mute)

    def test_custom_property_samples_and_modifiers_are_not_destination_conflicts(self):
        self.obj['custom'] = 7.0
        for frame in (0, 10):
            self.obj.keyframe_insert(data_path='["custom"]', frame=frame)
        curve = next(c for c in getActionFCurves(self.obj) if c.data_path == '["custom"]')
        curve.convert_to_samples(start=0, end=11)
        curve.modifiers.new('GENERATOR').mute = False
        before = [tuple(p.co) for p in curve.sampled_points]
        self.merge()
        self.scene.frame_set(2)
        self.assertAlmostEqual(self.obj.location.x, 3, places=5)
        self.assertEqual([tuple(p.co) for p in curve.sampled_points], before)

    def test_empty_incoming_track_does_not_touch_sampled_storage(self):
        curve = self.curve()
        curve.convert_to_samples(start=0, end=11)
        before = [tuple(p.co) for p in curve.sampled_points]
        self.node.keyframes = []
        self.merge()
        self.assertEqual(len(curve.keyframe_points), 0)
        self.assertEqual([tuple(p.co) for p in curve.sampled_points], before)

    def test_replacement_import_can_clear_incompatible_curves(self):
        self.curve().convert_to_samples(start=0, end=11)
        rotation = self.curve('rotation_euler')
        rotation.modifiers.new('GENERATOR')
        rotation.mute = True
        self.merge(clear=True)
        for curve in getActionFCurves(self.obj):
            self.assertFalse(curve.sampled_points)
            self.assertFalse(curve.modifiers)
            self.assertFalse(curve.mute)
        self.scene.frame_set(2)
        self.assertAlmostEqual(self.obj.location.x, 3, places=5)


class ReplaceDrivenTracksTests(SceneTestCase):
    """Layered KEY preview (clearScene=False, replaceDrivenTracks=True) clears only driven joints."""

    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.scene = bpy.context.scene
        self.scene.timeline_markers.clear()
        self.root = self.make_joint('wrapper', -1)
        self.lower = self.make_joint('k_hip', 0, self.root)
        self.upper = self.make_joint('k_rforearm', 1, self.lower)
        bpy.context.view_layer.objects.active = self.root

        # Base full-body clip (frames 0..12, with intermediate keys at frames 2, 6, 11).
        base = Key('base_sit.key')
        base.numJoints, base.numFrames, base.fps = 2, 12, 15.0
        lower_node, upper_node = KeyNode(), KeyNode()
        lower_node.idx, lower_node.meshName = 0, 'k_hip'
        upper_node.idx, upper_node.meshName = 1, 'k_rforearm'
        lower_node.keyframes = [self.kf(0, pos=(0, 0, -0.04)), self.kf(6, pos=(0, 0, -0.04)),
                                self.kf(11, pos=(0, 0, -0.04))]
        upper_node.keyframes = [self.kf(0, rot=(5, 0, 0)), self.kf(2, rot=(10, 0, 0)),
                                self.kf(6, rot=(15, 0, 0)), self.kf(11, rot=(15, 0, 0))]
        base.nodes = [lower_node, upper_node]
        self.base_path = self.folder / 'base_sit.key'
        saveKey(base, self.base_path, '')

        # Layered upper-body clip driving ONLY node 1 across frames 0..30 (entries at 0, 9, 29).
        overlay = Key('overlay_drink.key')
        overlay.numJoints, overlay.numFrames, overlay.fps = 2, 30, 15.0
        drink_node = KeyNode()
        drink_node.idx, drink_node.meshName = 1, 'k_rforearm'
        e0 = self.kf(0, rot=(0, 0, 0), drot=(10, 0, 0))
        e9 = self.kf(9, rot=(90, 0, 0))
        e29 = self.kf(29, rot=(90, 0, 0))
        drink_node.keyframes = [e0, e9, e29]
        overlay.nodes = [drink_node]
        self.overlay_path = self.folder / 'overlay_drink.key'
        saveKey(overlay, self.overlay_path, '')

    def make_joint(self, name, idx, parent=None):
        obj = bpy.data.objects.new(name, None)
        self.scene.collection.objects.link(obj)
        obj.parent, obj.rotation_mode = parent, kImEulerOrder
        obj.sith_model3do_hnode_idx, obj.sith_model3do_hnode_name = idx, name
        return obj

    @staticmethod
    def kf(frame, pos=(0, 0, 0), rot=(0, 0, 0), drot=(0, 0, 0)):
        entry = Keyframe()
        entry.frame = frame
        entry.position = Vector3f(*pos)
        entry.orientation = Vector3f(*rot)
        entry.deltaRotation = Vector3f(*drot)
        entry.flags = KeyframeFlag.OrientationChange if any(drot) else KeyframeFlag.NoChange
        return entry

    def test_replace_driven_tracks_clears_driven_joint_while_preserving_lower_body_and_custom_curves(self):
        importKey(self.base_path, self.scene, True, True, False)
        self.upper['prop'] = 3.0
        self.upper.keyframe_insert(data_path='["prop"]', frame=4)
        lower_before = [(c.data_path, c.array_index, [tuple(p.co) for p in c.keyframe_points])
                        for c in getActionFCurves(self.lower)]

        # Default replaceDrivenTracks=False retains base keys at frames 2, 6, 11 on upper.
        importKey(self.overlay_path, self.scene, False, True, False)
        pitch_curve = next(c for c in getActionFCurves(self.upper)
                           if c.data_path == 'rotation_euler' and c.array_index == 0)
        self.assertIn(6.0, [round(p.co[0], 4) for p in pitch_curve.keyframe_points])

        # With replaceDrivenTracks=True, prior transform keys on upper are cleared cleanly.
        importKey(self.base_path, self.scene, True, True, False)
        self.upper['prop'] = 3.0
        self.upper.keyframe_insert(data_path='["prop"]', frame=4)
        importKey(self.overlay_path, self.scene, False, True, False, replaceDrivenTracks=True)

        # Lower body retains 100% of its base_sit F-curves.
        lower_after = [(c.data_path, c.array_index, [tuple(p.co) for p in c.keyframe_points])
                       for c in getActionFCurves(self.lower)]
        self.assertEqual(lower_after, lower_before)
        self.scene.frame_set(14)
        self.assertAlmostEqual(self.lower.location.z, -0.04, places=6)

        # Upper body evaluates pure linear ramp 0 -> 90 deg across frames 0..9 (60 deg at frame 6, not old 15 deg!).
        pitch_curve = next(c for c in getActionFCurves(self.upper)
                           if c.data_path == 'rotation_euler' and c.array_index == 0)
        self.assertEqual([round(p.co[0], 4) for p in pitch_curve.keyframe_points], [0.0, 9.0, 29.0, 30.0])
        self.scene.frame_set(6)
        self.assertAlmostEqual(self.upper.rotation_euler.x, 60.0 * 3.141592653589793 / 180.0, places=5)
        self.scene.frame_set(14)
        self.assertAlmostEqual(self.upper.rotation_euler.x, 90.0 * 3.141592653589793 / 180.0, places=5)

        # Non-transform custom property curve on upper is preserved.
        prop_curve = next(c for c in getActionFCurves(self.upper) if c.data_path == '["prop"]')
        self.assertEqual([tuple(p.co) for p in prop_curve.keyframe_points], [(4.0, 3.0)])

    def test_replace_driven_tracks_isolates_shared_slots_and_preserves_on_preflight_error(self):
        importKey(self.base_path, self.scene, True, True, False)
        outsider = self.make_joint('outsider', 99)
        outsider.animation_data_create()
        outsider.animation_data.action = self.upper.animation_data.action
        outsider.animation_data.action_slot = self.upper.animation_data.action_slot
        outsider_before = [(c.data_path, c.array_index, [tuple(p.co) for p in c.keyframe_points])
                           for c in getActionFCurves(outsider)]

        # Nearby conflicting merge time on upper (0.00005) succeeds when replaceDrivenTracks=True.
        self.upper.location.x = 5.0
        self.upper.keyframe_insert(data_path='location', index=0, frame=0.00005)
        outsider_with_conflict = [(c.data_path, c.array_index, [tuple(p.co) for p in c.keyframe_points])
                                  for c in getActionFCurves(outsider)]
        importKey(self.overlay_path, self.scene, False, True, False, replaceDrivenTracks=True)
        self.assertNotEqual(outsider.animation_data.action, self.upper.animation_data.action)
        self.assertEqual([(c.data_path, c.array_index, [tuple(p.co) for p in c.keyframe_points])
                          for c in getActionFCurves(outsider)], outsider_with_conflict)
        self.assertGreater(len(outsider_before), 0)

        # Transform driver on driven joint still rejects before mutating earlier joints.
        importKey(self.base_path, self.scene, True, True, False)
        driver = self.upper.driver_add('location', 0)
        driver.driver.expression = '2.0'
        two_track = Key('two.key')
        two_track.numJoints, two_track.numFrames, two_track.fps = 2, 10, 15.0
        n0, n1 = KeyNode(), KeyNode()
        n0.idx, n0.meshName, n0.keyframes = 0, 'k_hip', [self.kf(0, pos=(1, 2, 3))]
        n1.idx, n1.meshName, n1.keyframes = 1, 'k_rforearm', [self.kf(0)]
        two_track.nodes = [n0, n1]
        two_path = self.folder / 'two.key'
        saveKey(two_track, two_path, '')
        lower_curves = [(c.data_path, c.array_index, [tuple(p.co) for p in c.keyframe_points])
                        for c in getActionFCurves(self.lower)]
        with self.assertRaisesRegex(ValueError, 'transform drivers'):
            importKey(two_path, self.scene, False, True, False, replaceDrivenTracks=True)
        self.assertEqual([(c.data_path, c.array_index, [tuple(p.co) for p in c.keyframe_points])
                          for c in getActionFCurves(self.lower)], lower_curves)
