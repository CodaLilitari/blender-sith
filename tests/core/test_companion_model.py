# SPDX-License-Identifier: GPL-3.0-or-later
"""Body and companion models on synthetic data (no Blender, no game data)."""
from pathlib import Path
import tempfile
import unittest

import numpy as np

from sith.audit.budget import auditBudget
from sith.audit.hierarchylinks import auditHierarchyLinks
from sith.audit.pose import PoseLayer, poseModel, posedNodeVertices
from sith.key.key import Key, Keyframe, KeyframeFlag, KeyNode
from sith.key.keyLoader import loadKey
from sith.key.keyWriter import saveKey
from sith.model.companionModel import (carrierChain, companionCog, companionPup, companionTemplate,
                                       kPuppetNodeLimit, splitCompanions)
from sith.model.model3do import Mesh3do, Mesh3doFace, Mesh3doNode, Model3do, Model3doGeoSet
from sith.model.model3doLoader import Model3doFileVersion, load3do
from sith.model.model3doWriter import save3do
from sith.types import Vector2f, Vector3f, Vector4f

LEAVES = 68


def quad(index, name, x):
    mesh = Mesh3do(index, name)
    mesh.vertices = [Vector3f(x, 0.0, 0.0), Vector3f(x + 0.01, 0.0, 0.0), Vector3f(x, 0.0, 0.01)]
    mesh.vertexColors = [Vector4f(0.0, 0.0, 0.0, 1.0)] * 3
    mesh.normals = [Vector3f(0.0, -1.0, 0.0)] * 3
    mesh.uvs = [Vector2f(0.0, 0.0), Vector2f(1.0, 0.0), Vector2f(0.0, 1.0)]
    mesh.radius = 0.02
    face = Mesh3doFace()
    face.materialIdx = index % 2
    face.vertexIdxs = [0, 1, 2]
    face.uvIdxs = [0, 1, 2]
    face.normal = Vector3f(0.0, -1.0, 0.0)
    mesh.faces.append(face)
    return mesh


def bigModel():
    """root -> roll (with a mesh) -> 68 leaves, each with its own mesh: 70 nodes."""
    model = Model3do('big.3do')
    model.materials = ['a.mat', 'b.mat']
    model.radius = 0.5
    model.insertOffset = Vector3f(0.0, 0.0, 0.1)
    geoset = Model3doGeoSet()
    geoset.meshes = [quad(i, 'm%d' % i, 0.01 * i) for i in range(LEAVES + 1)]
    model.geosets.append(geoset)
    for i in range(LEAVES + 2):
        node = Mesh3doNode('root' if i == 0 else 'roll' if i == 1 else 'leaf%d' % (i - 2))
        node.idx = i
        node.parentIdx = -1 if i == 0 else 0 if i == 1 else 1
        node.meshIdx = -1 if i == 0 else i - 1
        node.position = Vector3f(0.0, 0.0, 0.05) if i == 1 else Vector3f(0.002 * i, 0.0, 0.0) if i > 1 else Vector3f(0.0, 0.0, 0.0)
        node.rotation = Vector3f(0.0, 0.0, 0.0)
        node.pivot = Vector3f(0.0, 0.0, 0.0)
        model.meshHierarchy.append(node)
    model.reorderNodes(requireRoot=True)
    return model


def bigKey(model, name='big00.key'):
    key = Key(name)
    key.numFrames = 10
    key.fps = 15.0
    key.numJoints = len(model.meshHierarchy)
    for i, node in enumerate(model.meshHierarchy):
        track = KeyNode()
        track.idx = i
        track.meshName = node.name
        for frame in (0, 5):
            kf = Keyframe()
            kf.frame = float(frame)
            kf.flags = KeyframeFlag(3)
            s = frame / 5.0
            kf.position = Vector3f(0.01 * s if i == 0 else 0.0, 0.0, 0.0)
            kf.orientation = Vector3f(10.0 * s * (i % 3), 0.0, 40.0 * s if i == 1 else 3.0 * s * i)
            kf.deltaPosition = Vector3f(0.002 if i == 0 else 0.0, 0.0, 0.0)
            kf.deltaRotation = Vector3f(2.0 * (i % 3), 0.0, 8.0 if i == 1 else 0.6 * i)
            track.keyframes.append(kf)
        key.nodes.append(track)
    return key


class CompanionModelTests(unittest.TestCase):
    def setUp(self):
        self.model = bigModel()
        self.key = bigKey(self.model)
        self.parts = [[0, 1] + list(range(2, 42)), list(range(42, LEAVES + 2))]

    def test_carriers_are_the_ancestors_outside_the_part(self):
        self.assertEqual(carrierChain(self.model, self.parts[1]), [0, 1])
        self.assertEqual(carrierChain(self.model, self.parts[0]), [])

    def test_split_counts_links_and_budget(self):
        split = splitCompanions(self.model, [self.key], self.parts)
        body, part = split.models
        self.assertEqual((len(body.meshHierarchy), len(part.meshHierarchy)), (42, 30))
        self.assertEqual(split.carriers, [[], [0, 1]])
        self.assertEqual([n.meshIdx for n in part.meshHierarchy[:2]], [-1, -1])
        self.assertEqual([n.name for n in part.meshHierarchy[:3]], ['root', 'roll', 'leaf40'])
        self.assertEqual(len(part.geosets[0].meshes), 28)
        self.assertEqual(part.materials, self.model.materials)
        for m in split.models:
            self.assertEqual(auditHierarchyLinks(m)['status'], 'consistent')
            self.assertEqual(auditBudget(m)['status'], 'within_limits')
        self.assertEqual([k.numJoints for k in (split.keys[0][0], split.keys[1][0])], [42, 30])
        self.assertEqual(len(self.model.meshHierarchy), LEAVES + 2)  # input untouched

    def test_carrier_tracks_are_copied_entry_for_entry(self):
        split = splitCompanions(self.model, [self.key], self.parts)
        partKey = split.keys[1][0]
        for source in (0, 1):
            original = next(t for t in self.key.nodes if t.idx == source)
            copied = next(t for t in partKey.nodes if t.idx == split.nodeMaps[1][source])
            self.assertEqual([(tuple(k.position), tuple(k.orientation), tuple(k.deltaPosition), tuple(k.deltaRotation), k.frame)
                              for k in original.keyframes],
                             [(tuple(k.position), tuple(k.orientation), tuple(k.deltaPosition), tuple(k.deltaRotation), k.frame)
                              for k in copied.keyframes])

    def test_every_node_poses_where_the_whole_model_puts_it(self):
        split = splitCompanions(self.model, [self.key], self.parts)
        for frame in (0.0, 2.5, 5.0, 7.5):
            whole = poseModel(self.model, [PoseLayer.playKey(self.key, frame, 1)], vertices=False).frames
            wholeVerts = posedNodeVertices(self.model, whole)
            for m, keys, nodeMap in zip(split.models, split.keys, split.nodeMaps):
                frames = poseModel(m, [PoseLayer.playKey(keys[0], frame, 1)], vertices=False).frames
                verts = posedNodeVertices(m, frames)
                for source, new in nodeMap.items():
                    self.assertTrue(np.allclose(frames[new], whole[source], atol=1e-12), (frame, source))
                    if new in verts:
                        self.assertTrue(np.allclose(verts[new], wholeVerts[source], atol=1e-12))

    def test_written_parts_load_back(self):
        split = splitCompanions(self.model, [self.key], self.parts)
        with tempfile.TemporaryDirectory() as folder:
            for i, (m, keys) in enumerate(zip(split.models, split.keys)):
                path = Path(folder) / ('part%d.3do' % i)
                save3do(m, path, Model3doFileVersion.Version2_1, 'companion test')
                loaded, _ = load3do(path)
                self.assertEqual([n.name for n in loaded.meshHierarchy], [n.name for n in m.meshHierarchy])
                self.assertEqual(auditHierarchyLinks(loaded)['status'], 'consistent')
                kpath = Path(folder) / ('part%d.key' % i)
                saveKey(keys[0], kpath, 'companion test')
                reread = loadKey(kpath)
                self.assertEqual(reread.numJoints, len(m.meshHierarchy))
                self.assertEqual(sorted(t.idx for t in reread.nodes), list(range(len(m.meshHierarchy))))

    def test_markers_stay_with_the_body(self):
        from sith.key.key import KeyMarker, KeyMarkerType
        marker = KeyMarker()
        marker.frame = 2.0
        marker.type = KeyMarkerType(1)
        self.key.markers = [marker]
        split = splitCompanions(self.model, [self.key], self.parts)
        self.assertEqual((len(split.keys[0][0].markers), len(split.keys[1][0].markers)), (1, 0))
        kept = splitCompanions(self.model, [self.key], self.parts, companionMarkers=True)
        self.assertEqual(len(kept.keys[1][0].markers), 1)

    def test_refusals(self):
        with self.assertRaisesRegex(ValueError, 'limit'):
            splitCompanions(self.model, [self.key], [list(range(LEAVES + 2))])
        with self.assertRaisesRegex(ValueError, 'no part'):
            splitCompanions(self.model, [self.key], [[0, 1]])
        with self.assertRaisesRegex(ValueError, 'parts 0 and 1'):
            splitCompanions(self.model, [self.key], [self.parts[0], self.parts[1] + [5]])
        with self.assertRaisesRegex(ValueError, 'root'):
            splitCompanions(self.model, [self.key], [self.parts[1], self.parts[0]])
        self.assertEqual(kPuppetNodeLimit, 64)

    def test_resources(self):
        self.assertEqual(companionPup(), 'joints\r\nend\r\n')
        self.assertTrue(companionPup('second model').startswith('# second model\r\n'))
        self.assertEqual(companionTemplate('eddka_parts', 'eddkb.3do', 'eddkb.pup'),
                         'eddka_parts  none  type=cog  model3d=eddkb.3do  puppet=eddkb.pup  collide=0  move=none')
        cog = companionCog(['a0.key', 'a1.key'], [{'template': 'p', 'keys': ['b0.key', 'b1.key']}], bodySymbol='droid')
        for line in ('thing       droid', 'part = CreateThing(partTpl, droid);', 'AttachThingToThingEx(part, droid, 0x8);',
                     'partTrack = PlayKey(part, part0[clip], GetParam(1), GetParam(2));', 'ReturnEx(bodyTrack);'):
            self.assertIn(line, cog)
        two = companionCog(['a0.key'], [{'template': 'p', 'keys': ['b0.key']}, {'template': 'q', 'keys': ['c0.key']}])
        self.assertIn('part2 = CreateThing(partTpl2, body);', two)
        self.assertIn('partTrack2 = PlayKey(part2, part2_0[clip], GetParam(1), GetParam(2));', two)
        with self.assertRaises(ValueError):
            companionCog(['a0.key', 'a1.key'], [{'template': 'p', 'keys': ['b0.key']}])


if __name__ == '__main__':
    unittest.main()
