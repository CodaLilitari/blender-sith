# SPDX-License-Identifier: GPL-3.0-or-later
"""KEY lint on synthetic models and KEYs (no Blender, no game data)."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import numpy as np

from fixtures import TV
from sith.audit.keylint import (Character, PopLimits, keyPriorityReport, lintKeyFiles, lintKeyHeader,
                                main as keylintMain, rotationAngle, scanKeyPops, trackRegistry)
from sith.audit.pose import PoseLayer, rotationMatrix
from sith.key.key import Key, Keyframe, KeyframeFlag, KeyMarker, KeyMarkerType, KeyNode
from sith.key.keyEuler import eulerTwin, nearestEuler, unwrapEuler
from sith.key.keyLoader import loadKey
from sith.key.keyWriter import saveKey
from sith.key.modelBinding import auditModelKey, keyTargetFindings
from sith.model.model3do import Mesh3do, Mesh3doNode, Mesh3doNodeType, Model3do, Model3doGeoSet
from sith.model.model3doLoader import load3do
from sith.types import Vector3f

T = Mesh3doNodeType


def entry(frame, rot=(0, 0, 0), drot=(0, 0, 0), pos=(0, 0, 0)):
    k = Keyframe()
    k.frame = frame
    k.flags = KeyframeFlag.OrientationChange if any(drot) else KeyframeFlag.NoChange
    k.position = Vector3f(*pos)
    k.orientation = Vector3f(*rot)
    k.deltaPosition = Vector3f(0.0, 0.0, 0.0)
    k.deltaRotation = Vector3f(*drot)
    return k


def path(rotations, start=0):
    """Entries one frame apart, each moving linearly to the next stored triple."""
    out = []
    for i, rot in enumerate(rotations):
        nxt = rotations[i + 1] if i + 1 < len(rotations) else rot
        out.append(entry(start + i, rot, tuple(b - a for a, b in zip(rot, nxt))))
    return out


def key(tracks, joints=3, frames=10, fps=15.0, types=T.Nothing, name='test.key'):
    """tracks: {node index: [Keyframe]} or a list of (index, [Keyframe]) pairs."""
    k = Key(name)
    k.numJoints, k.numFrames, k.fps, k.nodeTypes = joints, frames, fps, types
    for idx, entries in (tracks if isinstance(tracks, list) else list(tracks.items())):
        node = KeyNode()
        node.idx = idx
        node.meshName = 'n%d' % idx
        node.keyframes = entries
        k.nodes.append(node)
    return k


def model(specs, name='m'):
    """specs: (name, type, parent, position, has_mesh) per node; meshes hold one vertex."""
    m = Model3do(name)
    m.insertOffset = Vector3f(0.0, 0.0, 0.0)
    geoset = Model3doGeoSet()
    nodes = []
    for i, (node_name, kind, parent, position, has_mesh) in enumerate(specs):
        node = Mesh3doNode(node_name)
        node.idx, node.type, node.parentIdx = i, kind, parent
        node.position = Vector3f(*position)
        node.rotation = Vector3f(0.0, 0.0, 0.0)
        node.pivot = Vector3f(0.0, 0.0, 0.0)
        node.meshIdx = -1
        if has_mesh:
            mesh = Mesh3do(len(geoset.meshes), node_name)
            mesh.vertices = [Vector3f(0.0, 0.0, 0.0), Vector3f(0.0, 0.0, 0.2)]
            node.meshIdx = len(geoset.meshes)
            geoset.meshes.append(mesh)
        nodes.append(node)
    m.geosets = [geoset]
    m.meshHierarchy = nodes
    return m


def chain():
    """root (torso) -> arm (left arm) -> hand (left hand), 1 unit apart."""
    return model([('root', T.Torso, -1, (0, 0, 0), True),
                  ('arm', T.LeftArm, 0, (1, 0, 0), True),
                  ('hand', T.LeftHand, 1, (1, 0, 0), True)])


class EulerTests(unittest.TestCase):
    def test_twin_is_the_same_rotation(self):
        rng = np.random.default_rng(3)
        for pyr in rng.uniform(-400, 400, size=(30, 3)):
            np.testing.assert_allclose(rotationMatrix(eulerTwin(pyr)), rotationMatrix(pyr), atol=1e-12)

    def test_unwrap_moves_whole_turns_only(self):
        self.assertEqual(unwrapEuler((0, 170, 0), (0, -170, 720)), (0.0, 190.0, 0.0))
        self.assertEqual(unwrapEuler((0, 0, 0), (0, 180, -180)), (0.0, 180.0, -180.0))

    def test_nearest_takes_the_twin_over_the_top(self):
        # Red's lightwhip case: past pitch 90, a decomposition returns the other form.
        self.assertEqual(nearestEuler((88, 10, 20), (88, 190, 200)), (92.0, 10.0, 20.0))
        self.assertEqual(nearestEuler((0, 170, 0), (0, -170, 0)), (0.0, 190.0, 0.0))
        self.assertEqual(nearestEuler((10, 20, 30), (10, 20, 30)), (10.0, 20.0, 30.0))
        for previous, current in (((88, 10, 20), (88, 190, 200)), ((5, -100, 40), (170, 70, 230))):
            np.testing.assert_allclose(rotationMatrix(nearestEuler(previous, current)),
                                       rotationMatrix(current), atol=1e-12)

    def test_rotation_angle(self):
        self.assertAlmostEqual(rotationAngle((0, 0, 0), (0, 30, 0)), 30.0, places=6)
        self.assertAlmostEqual(rotationAngle((10, 20, 30), eulerTwin((10, 20, 30))), 0.0, places=4)


class HeaderTests(unittest.TestCase):
    def test_clean_key_with_model_is_consistent(self):
        m = chain()
        k = key({0: [entry(0)], 1: [entry(0)], 2: [entry(0)]}, joints=3)
        for track, node in zip(k.nodes, m.meshHierarchy):
            track.meshName = node.name
        report = lintKeyHeader(k, m)
        self.assertEqual((report['status'], report['findings']), ('consistent', []))
        self.assertEqual(report['binding']['status'], 'consistent')
        # Following the JOINTS 64 recommendation stays consistent on a model with fewer nodes.
        self.assertEqual([r['code'] for r in report['recommendations']], ['joints_64'])
        k.numJoints = 64
        report = lintKeyHeader(k, m)
        self.assertEqual((report['findings'], report['recommendations']), ([], []))
        self.assertEqual((report['binding']['status'], report['binding']['issue_counts']), ('consistent', {}))
        self.assertEqual((report['issue_counts'], report['status']), ({}, 'consistent'))
        # Non-64 joint-count mismatches still trigger declared_joint_count_differs and review.
        k.numJoints = 20
        report = lintKeyHeader(k, m)
        self.assertEqual(report['binding']['issue_counts'], {'declared_joint_count_differs': 1})
        self.assertEqual((report['issue_counts'], report['status']), ({}, 'review'))

    def test_kyle_18_node_model_accepts_both_18_and_recommended_64_joints(self):
        kyle = model([('n%d' % i, T.Torso, i - 1, (0, 0, 0.05), True) for i in range(18)], 'ky.3do')
        clip = key({i: [entry(0)] for i in range(18)}, joints=18, name='rp_sit.key')
        at_18 = lintKeyHeader(clip, kyle)
        self.assertEqual((at_18['status'], at_18['binding']['status']), ('consistent', 'consistent'))
        self.assertEqual([r['code'] for r in at_18['recommendations']], ['joints_64'])
        clip.numJoints = 64
        at_64 = lintKeyHeader(clip, kyle)
        self.assertEqual((at_64['status'], at_64['binding']['status']), ('consistent', 'consistent'))
        self.assertEqual((at_64['recommendations'], at_64['binding']['issue_counts']), ([], {}))
        # A track past the 18-node model is still caught as missing_model_slot even with JOINTS 64.
        extra = KeyNode()
        extra.idx, extra.meshName, extra.keyframes = 18, 'n18', [entry(0)]
        clip.nodes.append(extra)
        bad = lintKeyHeader(clip, kyle)
        self.assertEqual(bad['status'], 'incompatible')
        self.assertEqual(bad['binding']['issue_counts'], {'missing_model_slot': 1})

    def test_track_past_joints_and_duplicates(self):
        k = key([(1, [entry(0, (5, 0, 0))]), (1, [entry(0, (7, 0, 0))]), (3, [entry(0)]),
                 (-1, [entry(0)])], joints=3)
        report = lintKeyHeader(k)
        self.assertEqual(report['status'], 'incompatible')
        self.assertEqual(report['issue_counts'], {'track_past_joints': 2, 'duplicate_track': 1})
        dup = next(f for f in report['findings'] if f['code'] == 'duplicate_track')
        self.assertEqual((dup['index'], dup['tracks'], dup['kept_track']), (1, 2, 1))
        past = [f['index'] for f in report['findings'] if f['code'] == 'track_past_joints']
        self.assertEqual(past, [3, -1])

    def test_entry_order_and_entries_after_frames(self):
        k = key({0: [entry(0), entry(4), entry(4), entry(2)],
                 1: [entry(0), entry(10), entry(11)]}, frames=10)
        report = lintKeyHeader(k)
        self.assertEqual(report['status'], 'incompatible')
        order = next(f for f in report['findings'] if f['code'] == 'entry_order')
        self.assertEqual((order['index'], order['entry'], order['frame'], order['previous_frame'],
                          order['entries']), (0, 2, 4.0, 4.0, 2))
        late = next(f for f in report['findings'] if f['code'] == 'entry_past_frames')
        # An entry at FRAMES plays when the play holds its last frame; one after never plays.
        self.assertEqual((late['index'], late['entries'], late['first_frame']), (1, 1, 11.0))

    def test_joints_below_model_and_recommendation(self):
        m = model([('n%d' % i, T.Torso, i - 1, (0, 0, 1), True) for i in range(5)])
        k = key({0: [entry(0)], 1: [entry(0)]}, joints=3)
        report = lintKeyHeader(k, m, target='MOTS')
        self.assertEqual(report['status'], 'review')
        below = next(f for f in report['findings'] if f['code'] == 'joints_below_model')
        self.assertEqual((below['declared_joints'], below['model_joints'], below['undriven_nodes']), (3, 5, 2))
        self.assertEqual([r['code'] for r in report['recommendations']], ['joints_64'])
        self.assertEqual(report['recommended_joints'], 64)
        self.assertEqual(report['binding']['key_target'], 'MOTS')

    def test_binding_verdict_raises_status(self):
        m = chain()
        k = key({0: [entry(0)]}, joints=64)
        k.nodes[0].meshName = 'not_root'
        report = lintKeyHeader(k, m)
        self.assertEqual(report['findings'], [])
        self.assertEqual(report['binding']['issue_counts'], {'joint_name_differs': 1})
        self.assertEqual(report['status'], 'review')
        k.numJoints = 20
        report = lintKeyHeader(k, m)
        self.assertEqual(report['binding']['issue_counts'], {'declared_joint_count_differs': 1,
                                                             'joint_name_differs': 1})
        self.assertEqual(report['status'], 'review')

    def test_target_and_empty_key(self):
        with self.assertRaises(ValueError):
            lintKeyHeader(key({}), target='IJIM')
        self.assertEqual(lintKeyHeader(key({}, joints=64))['status'], 'no_tracks')

    def test_lenient_loader_keeps_tracks_the_engine_reads(self):
        k = key([(0, [entry(0)]), (0, [entry(0, (1, 0, 0))]), (2, [entry(0)])], joints=2, name='bad.key')
        with tempfile.TemporaryDirectory() as temp:
            path_ = Path(temp) / 'bad.key'
            saveKey(k, path_, 'synthetic')
            with self.assertRaisesRegex(ValueError, 'outside its joint count'):
                loadKey(path_)
            loaded = loadKey(path_, strictTracks=False)
        self.assertEqual([n.idx for n in loaded.nodes], [0, 0, 2])
        self.assertEqual(lintKeyHeader(loaded)['issue_counts'], {'track_past_joints': 1, 'duplicate_track': 1})

    def test_tracks_past_the_puppet_cursor_array_without_a_model(self):
        # JOINTS 70: tracks 64 and up lie inside JOINTS but past the puppet's 64 entry cursors.
        moving = [entry(0), entry(5, (0, 10, 0))]
        k = key({0: moving, 64: moving, 65: [], 66: [entry(0)], 69: moving}, joints=70)
        report = lintKeyHeader(k)
        self.assertEqual(report['status'], 'incompatible')
        self.assertEqual(report['issue_counts'], {'key_target_limit': 1, 'track_past_puppet_nodes': 3})
        past = [(f['index'], f['key_name'], f['entries'], f['joints']) for f in report['findings']
                if f['code'] == 'track_past_puppet_nodes']
        # The empty track 65 is never read; a one-entry track is read past the array too.
        self.assertEqual(past, [(64, 'n64', 2, 70), (66, 'n66', 1, 70), (69, 'n69', 2, 70)])
        limit = next(f for f in report['findings'] if f['code'] == 'key_target_limit')
        self.assertIn('at most 64 KEY joints; found 70', limit['detail'])
        # At or past JOINTS the track is outside the allocation instead, and only that is reported.
        self.assertEqual(lintKeyHeader(key({64: moving}, joints=64))['issue_counts'], {'track_past_joints': 1})

    def test_markers_frames_and_fps_without_a_model(self):
        markers = key({0: [entry(0)]}, joints=64)
        for frame in range(9):
            marker = KeyMarker()
            marker.frame, marker.type = float(frame), KeyMarkerType.LeftFoot
            markers.markers.append(marker)
        declared = key({0: [entry(0)]}, joints=64)
        declared.sourceMarkerCount, declared.sourceSkippedMarkers = 9, 9   # the loader kept none of 9
        cases = [(markers, {'key_target_limit': 1}, 'at most 8 KEY markers; found 9'),
                 (declared, {'key_target_limit': 1, 'unrecognized_markers': 1}, 'source declares 9'),
                 (key({0: [entry(0)]}, joints=64, frames=0), {'invalid_playback_header': 1}, 'must be positive'),
                 (key({0: [entry(0)]}, joints=64, fps=0.0), {'invalid_playback_header': 1}, 'must be positive')]
        for k, counts, detail in cases:
            with self.subTest(counts=counts, detail=detail):
                report = lintKeyHeader(k)
                self.assertEqual((report['status'], report['issue_counts']), ('incompatible', counts))
                self.assertIn(detail, report['findings'][0]['detail'])
                # One shared helper: the binding audit reports the same header findings.
                self.assertEqual([code for _, code, _ in keyTargetFindings(k)], list(counts))
                binding = auditModelKey(chain(), k)['issue_counts']
                self.assertEqual({code: binding[code] for code in counts}, counts)
                # With a model they are the binding audit's, not counted twice.
                withModel = lintKeyHeader(k, chain())
                self.assertEqual((withModel['issue_counts'], withModel['status']), ({}, 'incompatible'))
        with self.assertRaises(ValueError):
            keyTargetFindings(markers, 'IJIM')


class PopTests(unittest.TestCase):
    def test_smooth_motion_has_no_findings(self):
        k = key({1: path([(0, 2 * f, f) for f in range(21)])}, frames=20)
        report = scanKeyPops(k, chain())
        self.assertEqual(report['status'], 'consistent')
        self.assertEqual((report['issue_counts'], report['tracks_scanned']), ({}, 1))
        self.assertEqual(report['nodes_scanned'], 2)  # the arm and the hand it carries

    def test_euler_twin_flip_between_entries(self):
        # Yaw turns 1 degree per frame; from entry 11 the KEY stores the other Euler form.
        rots = [(0, f, 0) if f <= 10 else eulerTwin((0, f, 0)) for f in range(21)]
        k = key({1: path(rots)}, frames=20)
        report = scanKeyPops(k, chain())
        self.assertEqual(report['issue_counts'], {'euler_flip': 1, 'position_jump': 1})
        flip = next(f for f in report['findings'] if f['code'] == 'euler_flip')
        self.assertEqual((flip['index'], flip['entry'], flip['frame'], flip['end_frame'], flip['form']),
                         (1, 10, 10.0, 11.0, 'twin'))
        self.assertAlmostEqual(flip['rotation_change'], 1.0, places=3)
        self.assertGreater(flip['detour'], 300)
        np.testing.assert_allclose(flip['nearest'], (0, 11, 0), atol=1e-9)
        jump = next(f for f in report['findings'] if f['code'] == 'position_jump')
        # The arm turns about its own origin; only the hand it carries is thrown around.
        self.assertEqual((jump['name'], jump['nodes']), ('hand', 1))
        self.assertGreaterEqual(jump['frame'], 10.0)
        self.assertLessEqual(jump['end_frame'], 11.0)

    def test_whole_turn_wrap_and_wide_step(self):
        k = key({0: [entry(0, (0, 170, 0), (0, -340, 0)), entry(1, (0, -170, 0))],
                 1: [entry(0, (-39.1, -47.0, -177.5), (0.2, -172.5, 56.3)),
                     entry(1, (-38.9, -219.5, -121.2))]}, frames=2)
        report = scanKeyPops(k)
        by_code = {f['code']: f for f in report['findings']}
        self.assertEqual(report['issue_counts'], {'euler_flip': 1, 'wide_step': 1})
        self.assertEqual((by_code['euler_flip']['index'], by_code['euler_flip']['form']), (0, 'turn'))
        self.assertAlmostEqual(by_code['euler_flip']['rotation_change'], 20.0, places=3)
        np.testing.assert_allclose(by_code['euler_flip']['nearest'], (0, 190, 0), atol=1e-9)
        self.assertEqual(by_code['wide_step']['index'], 1)
        self.assertGreater(by_code['wide_step']['detour'], 45)

    def test_yaw_roll_exchange_near_pitch_90_is_not_a_flip(self):
        # The rotation barely moves although yaw and roll each change by 150 degrees.
        k = key({1: [entry(0, (89.5, 0, 0), (0, 150, -150)), entry(1, (89.5, 150, -150))]}, frames=2)
        self.assertEqual(scanKeyPops(k)['issue_counts'], {})

    def test_form_switch_at_a_continuous_entry(self):
        rot = (10.0, 20.0, 30.0)
        k = key({1: [entry(0, rot), entry(5, eulerTwin(rot)), entry(8, eulerTwin(rot))],
                 2: [entry(0, (0, 10, 0)), entry(5, (0, 370, 0))]}, frames=10)
        report = scanKeyPops(k)
        self.assertEqual(report['issue_counts'], {'form_switch': 1})
        switch = report['findings'][0]
        self.assertEqual((switch['index'], switch['entry'], switch['frame']), (1, 1, 5.0))
        self.assertAlmostEqual(switch['component_change'], 180.0, places=6)

    def test_velocity_spike_against_neighbours(self):
        # 2 degrees per frame, then 120 degrees in one frame, at 30 FPS: 3600 deg/s against 60.
        rots = [(0, 2 * f, 0) if f <= 10 else (0, 2 * f + 118, 0) for f in range(21)]
        k = key({1: path(rots)}, frames=20, fps=30.0)
        report = scanKeyPops(k)
        self.assertEqual(report['issue_counts'], {'velocity_spike': 1})
        spike = report['findings'][0]
        self.assertEqual((spike['index'], spike['frame'], spike['end_frame']), (1, 10.0, 11.0))
        self.assertAlmostEqual(spike['speed'], 3600.0, places=3)
        self.assertAlmostEqual(spike['reference'], 360.0, places=6)  # the floor
        self.assertAlmostEqual(spike['ratio'], 10.0, places=3)
        quiet = scanKeyPops(k, limits=PopLimits(spikeRatio=12.0))
        self.assertEqual(quiet['issue_counts'], {})

    def test_two_frame_burst_sets_its_own_reference(self):
        # A deliberate two-frame strike is not a pop; ignoring a frame each side would flag its edges.
        rots = [(0, 2 * f, 0) if f <= 10 else (0, 2 * f + 118 * (min(f, 12) - 10), 0) for f in range(21)]
        k = key({1: path(rots)}, frames=20, fps=30.0)
        self.assertEqual(scanKeyPops(k)['issue_counts'], {})
        self.assertGreaterEqual(scanKeyPops(k, limits=PopLimits(guard=1.0))['issue_counts']['velocity_spike'], 1)

    def test_spike_needs_eight_times_the_floor_by_default(self):
        # One frame of motion between still neighbours, keyed with deltas: no entry jumps.
        def burst(degrees, fps):
            rots = [(0, 0, 0)] * 10 + [(0, degrees, 0)] * 11
            return scanKeyPops(key({1: path(rots)}, frames=20, fps=fps))['issue_counts']

        self.assertEqual(burst(150, 15.0), {})                      # 2,250 degrees per second
        self.assertEqual(burst(190, 15.0), {})                      # 2,850: still below 8 x 360
        self.assertEqual(burst(150, 30.0), {'velocity_spike': 1})   # 4,500

    def test_entry_jump_where_the_previous_motion_ends_elsewhere(self):
        # Still at (0, 0, 0), then still at (0, 30, 0) from frame 10, at 15 FPS: too slow for a spike.
        report = scanKeyPops(key({1: [entry(0), entry(10, (0, 30, 0))]}, frames=20))
        self.assertEqual((report['status'], report['issue_counts']), ('review', {'entry_jump': 1}))
        jump = report['findings'][0]
        self.assertEqual((jump['index'], jump['key_name'], jump['entry'], jump['frame'], jump['distance'],
                          jump['form']), (1, 'n1', 1, 10.0, 0.0, None))
        self.assertAlmostEqual(jump['angle'], 30.0, places=3)
        # A jump big enough for a speed spike is one finding; with a model the hand it throws is another.
        big = key({1: [entry(0), entry(10, (0, 50, 0))]}, frames=20)
        self.assertEqual(scanKeyPops(big)['issue_counts'], {'entry_jump': 1})
        self.assertEqual(scanKeyPops(big, chain())['issue_counts'], {'entry_jump': 1, 'position_jump': 1})
        # The entry's own delta runs from where it starts; a delta that reaches the next entry is smooth.
        smooth = key({1: [entry(0, drot=(0, 3, 0)), entry(10, (0, 30, 0))]}, frames=20)
        self.assertEqual(scanKeyPops(smooth)['issue_counts'], {})

    def test_entry_jump_names_the_euler_form_and_position(self):
        twin = scanKeyPops(key({1: [entry(0), entry(10, eulerTwin((0, 30, 0)))]}, frames=20))
        self.assertEqual(twin['issue_counts'], {'entry_jump': 1})
        self.assertEqual(twin['findings'][0]['form'], 'twin')
        self.assertAlmostEqual(twin['findings'][0]['angle'], 30.0, places=3)
        turn = scanKeyPops(key({1: [entry(0), entry(10, (0, 390, 0))]}, frames=20))
        self.assertEqual((turn['issue_counts'], turn['findings'][0]['form']), ({'entry_jump': 1}, 'turn'))
        moved = scanKeyPops(key({1: [entry(0), entry(10, pos=(0, 0, 0.004))]}, frames=20))
        self.assertEqual(moved['issue_counts'], {'entry_jump': 1})
        self.assertEqual((moved['findings'][0]['angle'], moved['findings'][0]['distance']), (0.0, 0.004))
        self.assertEqual(scanKeyPops(key({1: [entry(0), entry(10, pos=(0, 0, 0.0009))]}, frames=20))['issue_counts'], {})
        glide = [entry(0), entry(10, pos=(0, 0, 0.004))]
        glide[0].flags, glide[0].deltaPosition = KeyframeFlag.PositionChange, Vector3f(0.0, 0.0, 0.0004)
        self.assertEqual(scanKeyPops(key({1: glide}, frames=20))['issue_counts'], {})

    def test_entry_angle_is_the_limit_of_a_continuous_entry(self):
        small = key({1: [entry(0), entry(5, (0, 1.5, 0))]}, frames=10)
        self.assertEqual(scanKeyPops(small)['issue_counts'], {})
        self.assertEqual(scanKeyPops(small, limits=PopLimits(entryAngle=1.0))['issue_counts'], {'entry_jump': 1})
        # Within entryAngle an entry stored in the other Euler form is a form switch; past it, a jump.
        switched = key({1: [entry(0, (10, 20, 30)), entry(5, eulerTwin((10, 21.5, 30)))]}, frames=10)
        report = scanKeyPops(switched)
        self.assertEqual(report['issue_counts'], {'form_switch': 1})
        self.assertAlmostEqual(report['findings'][0]['component_change'], 180.0, places=6)
        tight = scanKeyPops(switched, limits=PopLimits(entryAngle=1.0))
        self.assertEqual((tight['issue_counts'], tight['findings'][0]['form']), ({'entry_jump': 1}, 'twin'))
        self.assertEqual((tight['limits']['entryAngle'], tight['limits']['entryDistance']), (1.0, 0.001))
        for bad in ({'entryAngle': -1.0}, {'entryDistance': float('nan')}):
            with self.assertRaises(ValueError):
                PopLimits(**bad)

    def test_position_scan_node_selection_and_base_layers(self):
        rots = [(0, f, 0) if f <= 10 else eulerTwin((0, f, 0)) for f in range(21)]
        k = key({1: path(rots)}, frames=20)
        m = chain()
        only_hand = scanKeyPops(k, m, nodes=['HAND'])
        self.assertEqual(only_hand['nodes_scanned'], 1)
        self.assertEqual(only_hand['issue_counts']['position_jump'], 1)
        with self.assertRaises(ValueError):
            scanKeyPops(k, m, nodes=[7])
        base = key({0: [entry(0, (0, 0, 45))]}, frames=1)
        layered = scanKeyPops(k, m, baseLayers=[PoseLayer(base, 0.0, lowPri=0)])
        self.assertEqual(layered['issue_counts'], {'euler_flip': 1, 'position_jump': 1})
        self.assertEqual(layered['jump_floor'], 0.2)  # model height per second

    def test_skips_unordered_tracks_and_bounds_findings(self):
        flips = {i: path([(0, 0, 0), eulerTwin((0, 1, 0))]) for i in range(40)}
        flips[40] = [entry(0), entry(3), entry(2)]
        report = scanKeyPops(key(flips, joints=64, frames=2))
        self.assertEqual(report['issue_counts'], {'euler_flip': 40})
        self.assertEqual(len(report['findings']), 32)
        self.assertTrue(report['findings_truncated'])
        self.assertEqual(report['tracks_skipped'], [{'index': 40, 'key_name': 'n40', 'reason': 'entry_order'}])
        with self.assertRaises(ValueError):
            scanKeyPops(key(flips, joints=64, frames=0))
        with self.assertRaises(ValueError):
            PopLimits(step=0)
        self.assertEqual(scanKeyPops(key({}, frames=2))['status'], 'no_tracks')


class PriorityTests(unittest.TestCase):
    def test_mask_splits_high_low_and_lower_layers(self):
        k = key({0: [entry(0)], 1: [entry(0)], 3: [entry(0)], 4: [entry(0)], 2: []},
                joints=4, types=T.LeftArm | T.Head)
        report = keyPriorityReport(k, chain(), priority=1)
        self.assertEqual((report['node_types'], report['node_type_names']), ('0x000A', ['LeftArm', 'Head']))
        self.assertEqual((report['low_priority'], report['high_priority']), (1, 3))
        self.assertEqual([n['name'] for n in report['high']], ['arm'])
        self.assertEqual([n['name'] for n in report['low']], ['root'])
        self.assertEqual([n['name'] for n in report['lower_layers']], ['hand'])
        self.assertEqual(report['counts'], {'high': 1, 'low': 1, 'lower_layers': 1})
        self.assertEqual([(t['index'], t['reason']) for t in report['unused_tracks']],
                         [(3, 'no_model_node'), (4, 'past_joints'), (2, 'empty')])

    def test_explicit_priorities_and_arguments(self):
        k = key({1: [entry(0)]})
        report = keyPriorityReport(k, chain(), lowPri=2, highPri=5)
        self.assertEqual((report['low_priority'], report['high_priority']), (2, 5))
        self.assertEqual(keyPriorityReport(k, chain(), lowPri=2)['high_priority'], 2)
        for kwargs in ({}, {'priority': 1, 'lowPri': 1}, {'priority': 1, 'highPri': 4}):
            with self.assertRaises(ValueError):
                keyPriorityReport(k, chain(), **kwargs)


def character(name, prefix, extra_tracks, keys_extra=()):
    """Six-node character: 0-2 shared stock names, 3-5 its own; node 5 of 'a' has no mesh."""
    specs = [('k_root', T.Torso, -1, (0, 0, 0), True), ('k_a', T.Torso, 0, (0, 0, 1), True),
             ('k_b', T.Torso, 1, (0, 0, 1), True)]
    specs += [('%s_%d' % (prefix, i), T.Torso, 0, (0, 0, 0), not (prefix == 'a' and i == 5))
              for i in (3, 4, 5)]
    stock = {i: [entry(0, (i, 0, 0))] for i in range(3)}
    run = key({**stock, **extra_tracks}, joints=64, name='KYRUN1.KEY' if prefix == 'b' else 'kyrun1.key')
    idle = key({**stock, 3: [entry(0, (0, 0, 9))]}, joints=64, name='kyidle.key')
    return Character(name, model(specs, prefix), [run, idle, *keys_extra])


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.a = character('A', 'a', {3: [entry(0, (1, 2, 3))], 4: [entry(0, (4, 0, 0))]},
                           [key({3: [entry(0)]}, joints=64, name='awave.key')])
        self.b = character('B', 'b', {3: [entry(0, (9, 9, 9))], 5: [entry(0, (5, 0, 0))]})

    def test_collision_intrusion_and_listing(self):
        report = trackRegistry([self.a, self.b], custom=3)
        self.assertEqual(report['status'], 'incompatible')
        self.assertEqual(report['custom_rule'], {'rule': 'index', 'from': 3})
        self.assertEqual(report['issue_counts'], {'slot_collision': 1, 'slot_intrusion': 1})
        collision, intrusion = report['findings']
        self.assertEqual((collision['code'], collision['slot'], collision['nodes'], collision['keys'],
                          collision['key_names']), ('slot_collision', 3, ['a_3', 'b_3'], 1, ['kyrun1.key']))
        self.assertEqual((intrusion['code'], intrusion['slot'], intrusion['driven_by']),
                         ('slot_intrusion', 4, 'A'))
        # B's slot 5 track lands on A's meshless leaf: not a finding.
        a, b = report['characters']
        self.assertEqual([(s['slot'], s['node'], s['keys']) for s in a['slots']],
                         [(3, 'a_3', 3), (4, 'a_4', 1)])
        self.assertEqual([(s['slot'], s['keys']) for s in b['slots']], [(3, 2), (5, 1)])

    def test_rules_and_identical_tracks(self):
        names = trackRegistry([self.a, self.b], custom='names')
        self.assertEqual(names['issue_counts'], {'slot_collision': 1, 'slot_intrusion': 1})
        only4 = trackRegistry([self.a, self.b], custom={4})
        self.assertEqual(only4['custom_rule'], {'rule': 'slots', 'slots': [4]})
        self.assertEqual(only4['issue_counts'], {'slot_intrusion': 1})
        # Everything is custom: stock slots 0-2 are equal in both packs, so still no finding there.
        everything = trackRegistry([self.a, ('B', self.b.model, self.b.keys)], custom=0)
        self.assertEqual(everything['issue_counts'], {'slot_collision': 1, 'slot_intrusion': 1})
        same = character('C', 'c', {3: [entry(0, (1, 2, 3))], 4: [entry(0, (4, 0, 0))]})
        clean = trackRegistry([self.a, same], custom=3)
        self.assertEqual((clean['status'], clean['findings']), ('consistent', []))

    def test_rejects_ambiguous_inputs(self):
        twice = Character('D', self.a.model, [key({}, name='x.key'), key({}, name='X.KEY')])
        with self.assertRaises(ValueError):
            trackRegistry([twice])
        with self.assertRaises(ValueError):
            trackRegistry([self.a], custom='kyle')


class CliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.model_path = TV / 'model' / 'triangle.3do'
        self.model_obj, _ = load3do(self.model_path)
        self.keys_dir = self.root / 'keys'
        self.keys_dir.mkdir()

    def write_key(self, filename, tracks, *, joints=2, frames=10):
        k = key(tracks, joints=joints, frames=frames, name=filename)
        for track in k.nodes:
            if 0 <= track.idx < len(self.model_obj.meshHierarchy):
                track.meshName = self.model_obj.meshHierarchy[track.idx].name
        out = self.keys_dir / filename
        saveKey(k, out, 'synthetic')
        return out

    def run_cli(self, argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                code = keylintMain(argv)
            except SystemExit as exc:
                code = int(exc.code) if exc.code is not None else 0
        return code, stdout.getvalue(), stderr.getvalue()

    def test_module_cli_help_and_clean_directory_json(self):
        repo = Path(__file__).resolve().parents[2]
        help_run = subprocess.run([sys.executable, '-B', '-m', 'sith.audit.keylint', '--help'],
                                  cwd=repo, capture_output=True, text=True, timeout=15)
        self.assertEqual(help_run.returncode, 0, help_run.stderr)
        self.assertIn('--model', help_run.stdout)
        self.assertIn('--output', help_run.stdout)

        self.write_key('a_idle.key', {0: [entry(0)], 1: [entry(0)]}, joints=2)
        self.write_key('b_padded.key', {0: [entry(0)], 1: [entry(0)]}, joints=64)
        out_json = self.root / 'lint.json'
        proc = subprocess.run(
            [sys.executable, '-B', '-m', 'sith.audit.keylint', str(self.keys_dir),
             '--model', str(self.model_path), '--output', str(out_json)],
            cwd=repo, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, '')
        report = json.loads(out_json.read_text(encoding='utf-8'))
        self.assertEqual(report['status'], 'consistent')
        self.assertEqual(report['keys_checked'], 2)
        self.assertEqual(report['totals']['consistent'], 2)
        self.assertEqual(report['recommendations'], {'joints_64': 1})
        self.assertEqual([row['key'] for row in report['keys']], ['a_idle.key', 'b_padded.key'])

        # Existing --output is never overwritten.
        code, _, err = self.run_cli([str(self.keys_dir), '--output', str(out_json)])
        self.assertEqual(code, 2)
        self.assertIn('Choose a new output file', err)

    def test_cli_returns_nonzero_on_incompatible_unreadable_and_strict_review(self):
        bad = self.write_key('bad_slot.key', {2: [entry(0)]}, joints=3)
        code, out, _ = self.run_cli([str(bad), '--model', str(self.model_path)])
        self.assertEqual(code, 1)
        parsed = json.loads(out)
        self.assertEqual(parsed['status'], 'incompatible')
        self.assertEqual(parsed['issue_counts'], {'declared_joint_count_differs': 1, 'missing_model_slot': 1})

        # Unreadable / truncated KEY yields JSON with unreadable status and exit code 1.
        corrupt = self.keys_dir / 'corrupt.key'
        corrupt.write_text('NOT A KEY FILE\n', encoding='utf-8')
        code, out, _ = self.run_cli([str(corrupt)])
        self.assertEqual(code, 1)
        parsed = json.loads(out)
        self.assertEqual((parsed['status'], parsed['totals']['unreadable']), ('incompatible', 1))

        # Pop review returns 0 by default (advisory) and 1 under --strict; --no-pops skips pop scan.
        pop_key = self.write_key('jump.key', {1: [entry(0), entry(5, (0, 30, 0))]}, joints=64)
        code_default, out_default, _ = self.run_cli([str(pop_key), '--model', str(self.model_path)])
        self.assertEqual(code_default, 0)
        self.assertEqual(json.loads(out_default)['status'], 'review')
        code_strict, _, _ = self.run_cli([str(pop_key), '--model', str(self.model_path), '--strict'])
        self.assertEqual(code_strict, 1)
        code_nopops, out_nopops, _ = self.run_cli([str(pop_key), '--model', str(self.model_path), '--no-pops', '--strict'])
        self.assertEqual(code_nopops, 0)
        self.assertEqual(json.loads(out_nopops)['status'], 'consistent')

        # Missing path or empty folder fails argument validation with exit code 2.
        empty_dir = self.root / 'empty'
        empty_dir.mkdir()
        for invalid in ([str(self.root / 'missing.key')], [str(empty_dir)]):
            code, _, _ = self.run_cli(invalid)
            self.assertEqual(code, 2)


if __name__ == '__main__':
    unittest.main()
