# SPDX-License-Identifier: GPL-3.0-or-later
"""Motion authoring regression fixtures use only synthetic native resources."""
import importlib.util
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import numpy as np

from core.test_audit_articulation import box, entry, key, model, two_boxes
from sith.audit.bodyclearance import Attachment, BodyGeometry, auditBody, penetration
from sith.audit.pose import PoseLayer, keyTrack, rotationMatrix, sampleTrack
from sith.key.armClearance import Grip, solveArmClearance
from sith.key.key import KeyMarker
from sith.key.keyLoader import loadKey
from sith.key.keyMotion import (BlendAnchor, auditInterpolation, auditTransition, makeBridge,
                                rebranchKey, rotationDetour)
from sith.motion import main, runJob, writeCandidate


class MotionTests(unittest.TestCase):
    def test_crossfade_detects_equivalent_endpoint_whirl(self):
        m = two_boxes()
        a, b = key({0: [entry(0)]}), key({0: [entry(0, rot=(180, 180, 180))]})
        row, = auditTransition(m, a, b, [0, 2], [1, 3])
        self.assertGreater(row['degrees'], 119)
        fixed = rebranchKey(m, b, [BlendAnchor(1, a, 0)])
        self.assertLess(auditTransition(m, a, fixed, [0], [1])[0]['degrees'], .00001)
        self.assertEqual(tuple(b.nodes[0].keyframes[0].orientation), (180, 180, 180))

    def test_rebranch_preserves_fractional_spins_holds_position_and_markers(self):
        m = two_boxes()
        a = key({0: [entry(0)]})
        b = key({0: [entry(0, rot=(180, 180, 180), dpos=(.5, 1, 2), drot=(32, 360, -7), flags=3),
                     entry(2.5, rot=(-50, 123, 345), drot=(0, 88, 0))]}, frames=5)
        b.markers = [KeyMarker()]
        fixed = rebranchKey(m, b, [BlendAnchor(0, a, 0)])
        self.assertEqual(len(fixed.markers), 1)
        self.assertEqual([(e.frame,e.flags) for e in fixed.nodes[0].keyframes], [(0,3),(2.5,0)])
        for frame in np.linspace(0, 4, 41):
            pos, ori = sampleTrack(b.nodes[0], frame)
            fpos, fori = sampleTrack(fixed.nodes[0], frame)
            np.testing.assert_allclose(fpos, pos)
            np.testing.assert_allclose(rotationMatrix(fori), rotationMatrix(ori), atol=1e-12)
        detours = auditInterpolation(m, b)
        self.assertGreater(detours[0]['degrees'], 60)
        self.assertEqual(detours[1]['degrees'], 0.)

    def test_bridge_gimbal_and_real_writer_readback(self):
        m = two_boxes()
        a = key({0: [entry(0, rot=(90, 109, -72))]})
        b = key({0: [entry(0, pos=(2, 0, 0), rot=(90, 119, -72))]})
        bridge = makeBridge(m, a, b, outgoingFrame=0, incomingFrame=1, frames=5, fps=24)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'bridge.key'
            writeCandidate(bridge, path)
            with self.assertRaises(FileExistsError):
                writeCandidate(bridge, path)
            loaded = loadKey(path)
        self.assertEqual((loaded.numFrames, loaded.fps), (5,24))
        t = keyTrack(loaded, 0)
        for f, yaw in ((0,109),(2,114),(4,119)):
            pos, ori = sampleTrack(t, f)
            np.testing.assert_allclose(pos, (f/2, 0, 0), atol=1e-12)
            np.testing.assert_allclose(rotationMatrix(ori), rotationMatrix((90,yaw,-72)), atol=1e-10)
        for f in (0,1,2,3):
            self.assertLess(auditInterpolation(m, loaded)[f]['degrees'], 1e-4)

    def test_rest_and_sparse_crossfade(self):
        m = two_boxes(rotation=(0, 175, 0))
        a = key({})
        b = key({1:[entry(0,rot=(0,-175,0))]})
        self.assertLess(auditTransition(m,a,b,[0],[1])[0]['degrees'],.00001)
        self.assertGreater(rotationDetour((0,175,0),(0,-175,0),np.zeros(3)),170)


def armModel():
    blocker = box('torso', (.35,-.08,-.08), (.65,.08,.08))
    limb = box('arm', (.47,-.025,-.025), (.53,.025,.025))
    return model([blocker, limb], [('torso',-1,0,(0,0,0),(0,0,0)), ('shoulder',0,1,(0,0,0),(0,0,0))])


class BodyTests(unittest.TestCase):
    def test_directed_pairs_attachment_baseline_and_floor(self):
        m = armModel()
        extra = model([box('cap',(-.01,-.01,-.01),(.01,.01,.01))],
                      [('cap',-1,0,(.5,0,0),(0,0,0))])
        geom = BodyGeometry(m, attachments=[Attachment('prop',1,extra)], samples=31)
        away = key({1:[entry(0, rot=(0,65,0))]})
        rows = auditBody(geom, [(0,[PoseLayer(away,0)]),(4,[])], baseline=[PoseLayer(away,0)],
                         pairs=[(1,0),('prop',0)], feet=(0,))
        for row in rows['pairs']:
            self.assertEqual((row['share'], row['shareFrame'], row['standShare']), (1.,4.,0.))
            self.assertGreater(row['depth'], .05)
        self.assertEqual(rows['feet'][0]['lowest'],0.)
        self.assertAlmostEqual(rows['floor'],-.08)
        with self.assertRaises(ValueError):
            geom.pairs([(0,0)])

    @unittest.skipUnless(importlib.util.find_spec('scipy'), 'optional optimizer')
    def test_bounded_arm_solve_preserves_lock_and_improves_readback(self):
        m = armModel()
        geom = BodyGeometry(m, samples=8)
        src = key({1:[entry(0,rot=(0,2,0))]}, frames=6)
        out, report = solveArmClearance(geom,src,[0,2,4],joints=[1],pairs=[(1,0)],lockedFrames=[0,4],
                                        grips=[Grip(1,0,weight=.01)], maxEvaluations=60)
        self.assertEqual([r['locked'] for r in report],[True,False,True])
        self.assertGreater(report[1]['before'],.02)
        self.assertLess(report[1]['after'],report[1]['before']*.02)
        for f in (0,4,5):
            np.testing.assert_allclose(sampleTrack(out.nodes[0],f)[1], (0,2,0), atol=1e-12)
        reread = auditBody(geom, [(2,[PoseLayer(out,2)])],pairs=[(1,0)])
        self.assertAlmostEqual(report[1]['after'],reread['pairs'][0]['depth'],places=9)
        self.assertEqual(len(src.nodes[0].keyframes),1)

    def test_sample_margin_closed_surface(self):
        geom = BodyGeometry(armModel(),samples=8)
        from sith.audit.pose import restPose
        tris = geom.world(restPose(geom.model).frames)[0][0]
        points = np.array([[.5,0,0],[.5,.1,0],[2.,0,0]])
        np.testing.assert_allclose(penetration(points,tris,margin=.05),(.13,.03,0),atol=1e-10)

    def test_layered_motion_gate_preserves_pair_frame_time_stand_and_rest(self):
        m = armModel()
        stand = key({1:[entry(0,rot=(0,70,0))]})
        active = key({1:[entry(0,rot=(0,70,0)), entry(2)]})
        job = dict(operation='body', model='actor.3do', keys={'stand':'stand.key','active':'action.key'},
                   frames=[0, 2], timelineFps=20, pairs=[[1,0]], baseline=[{'key':'stand'}],
                   layers=[{'key':'stand'}, {'key':'active','priority':2,'rate':1}],
                   limits={'shareAboveStand':.1}, samples=16)
        with patch('sith.motion.load3do', return_value=(m,None)), patch('sith.motion.loadKey',side_effect=[stand,active]):
            report, candidate = runJob(job,Path('.'))
        self.assertIsNone(candidate)
        self.assertEqual(report['status'],'over_limits')
        row, = report['pairs']
        self.assertEqual((row['standShare'],row['restShare'],row['share']), (0.,1.,1.))
        finding, = report['findings']
        self.assertEqual((finding['pair'],finding['frame'],finding['seconds']), ((1,0),2.,.1))

    def test_cli_errors_are_machine_readable(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'job.json'
            path.write_text(json.dumps({'operation':'bridge'}))
            with redirect_stderr(StringIO()) as err, redirect_stdout(StringIO()) as out:
                self.assertEqual(main([str(path)]),2)
            self.assertEqual(json.loads(err.getvalue())['status'],'error')
            self.assertEqual(out.getvalue(),'')

    def test_cli_rejects_invalid_settings_before_opening_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'job.json'
            for settings in ({'keys':[]}, {'limits':[]}, {'limits':{'footBelowStand':True}}):
                job = dict(operation='body', model='actor.3do', keys={}, frames=[0])
                job.update(settings)
                path.write_text(json.dumps(job))
                with self.subTest(settings=settings), redirect_stderr(StringIO()) as err, redirect_stdout(StringIO()) as out:
                    self.assertEqual(main([str(path)]),2)
                    self.assertEqual(json.loads(err.getvalue())['error'],'ValueError')
                    self.assertEqual(out.getvalue(),'')

    def test_unobserved_floor_limit_fails(self):
        job = dict(operation='body', model='actor.3do', keys={}, frames=[0],
                   samples=3, limits={'footBelowStand':.001})
        with patch('sith.motion.load3do',return_value=(armModel(),None)):
            report,_ = runJob(job,Path('.'))
        self.assertEqual(report['status'],'insufficient_coverage')
        self.assertEqual(report['findings'],[{'check':'footBelowStand','reason':'no_measurements'}])

    @unittest.skipUnless(importlib.util.find_spec('scipy'), 'optional optimizer')
    def test_multiple_bodies_share_one_translation_and_keep_their_source_rotation(self):
        m = armModel()
        geom = BodyGeometry(m,samples=7)
        other = BodyGeometry(armModel(),samples=11)
        src = key({1:[entry(0,rot=(0,4,0))]},frames=4)
        out, report = solveArmClearance(geom,src,[2],joints=[],translations=[1],pairs=[(1,0)],
                                        additionalBodies=[other],maxTranslation=.2,regularization=.000001,
                                        seeds=[[(0,.1,0)]])
        self.assertLess(report[0]['after'], .0002)
        self.assertEqual(report[0]['worstPair'],(1,0))
        np.testing.assert_array_equal(sampleTrack(out.nodes[0],2)[1],(0,4,0))
        np.testing.assert_array_equal(sampleTrack(out.nodes[0],0)[0],(0,0,0))
