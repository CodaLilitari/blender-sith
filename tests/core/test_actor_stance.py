# SPDX-License-Identifier: GPL-3.0-or-later
"""Standing an actor's model on the floor (no Blender, no game data)."""
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

import numpy as np

from sith.audit.ground import thingFloorHeight
from sith.audit.pose import PoseLayer, poseModel, posedNodeVertices
from sith.key.key import Key, Keyframe, KeyframeFlag, KeyNode
from sith.key.keyLoader import loadKey
from sith.key.keyWriter import saveKey
from sith.model.actorStance import actorStandHeight, kStandMargin, raiseOrigin
from sith.model.model3do import Mesh3do, Mesh3doFace, Mesh3doNode, Model3do, Model3doGeoSet
from sith.model.model3doLoader import Model3doFileVersion, load3do
from sith.model.model3doWriter import save3do
from sith.types import Vector2f, Vector3f, Vector4f


def quad(index, name, x):
    mesh = Mesh3do(index, name)
    mesh.vertices = [Vector3f(x, 0.0, 0.0), Vector3f(x + 0.01, 0.0, 0.0), Vector3f(x, 0.0, 0.01)]
    mesh.vertexColors = [Vector4f(0.0, 0.0, 0.0, 1.0)] * 3
    mesh.normals = [Vector3f(0.0, -1.0, 0.0)] * 3
    mesh.uvs = [Vector2f(0.0, 0.0), Vector2f(1.0, 0.0), Vector2f(0.0, 1.0)]
    mesh.radius = 0.02
    face = Mesh3doFace()
    face.materialIdx = 0
    face.vertexIdxs = [0, 1, 2]
    face.uvIdxs = [0, 1, 2]
    face.normal = Vector3f(0.0, -1.0, 0.0)
    mesh.faces.append(face)
    return mesh


def flatModel():
    """root -> hip (mesh) -> two legs (meshes), feet at z = 0 and the insert offset at zero, as converted."""
    model = Model3do('stand.3do')
    model.materials = ['a.mat']
    model.radius = 0.2
    model.insertOffset = Vector3f(0.0, 0.0, 0.0)
    geoset = Model3doGeoSet()
    geoset.meshes = [quad(i, 'm%d' % i, 0.01 * i) for i in range(3)]
    model.geosets.append(geoset)
    rows = [('root', -1, -1, (0.0, 0.0, 0.0)), ('hip', 0, 0, (0.0, 0.0, 0.06)), ('legl', 1, 1, (0.02, 0.0, -0.03)), ('legr', 1, 2, (-0.02, 0.0, -0.03))]
    for i, (name, parent, mesh, pos) in enumerate(rows):
        node = Mesh3doNode(name)
        node.idx = i
        node.parentIdx = parent
        node.meshIdx = mesh
        node.position = Vector3f(*pos)
        node.rotation = Vector3f(0.0, 0.0, 0.0)
        node.pivot = Vector3f(0.0, 0.0, 0.0)
        model.meshHierarchy.append(node)
    model.reorderNodes(requireRoot=True)
    return model


def flatKey(model, name='stand00.key'):
    """Root rises and turns, hip and legs swing; entries at frames 0 and 5 with deltas."""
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
            kf.position = Vector3f(0.0, 0.01 * s, 0.02 * s) if i == 0 else Vector3f(*node.position)
            kf.orientation = Vector3f(10.0 * s * i, 25.0 * s if i == 0 else 0.0, 5.0 * s * i)
            kf.deltaPosition = Vector3f(0.0, 0.002, 0.004) if i == 0 else Vector3f(0.0, 0.0, 0.0)
            kf.deltaRotation = Vector3f(2.0 * i, 5.0 if i == 0 else 0.0, 1.0 * i)
            track.keyframes.append(kf)
        key.nodes.append(track)
    return key


def thingFrameVertices(model, key, frame):
    """Posed vertices relative to the thing's position: the pose starts from the insert offset."""
    verts = posedNodeVertices(model, poseModel(model, [PoseLayer.playKey(key, frame, 1)], vertices=False).frames)
    io = np.array(tuple(model.insertOffset), float)
    return {node: v - io for node, v in verts.items()}


class StandHeightTests(unittest.TestCase):
    def test_actor_uses_its_size_not_its_move_size(self):
        self.assertAlmostEqual(actorStandHeight(0.08), 0.085)
        self.assertAlmostEqual(actorStandHeight(0.08, moveSize=0.06), 0.085)

    def test_insert_offset_wins_when_higher(self):
        self.assertAlmostEqual(actorStandHeight(0.065, 0.12), 0.12)

    def test_template_height_wins(self):
        self.assertAlmostEqual(actorStandHeight(0.08, 0.12, height=0.05), 0.05)

    def test_other_types_use_their_move_size(self):
        self.assertAlmostEqual(actorStandHeight(0.08, actor=False, moveSize=0.06), 0.06 + kStandMargin)
        self.assertAlmostEqual(actorStandHeight(0.08, actor=False), 0.085)

    def test_agrees_with_the_ground_audit_s_floor_height(self):
        # thingFloorHeight gives the floor's z in the posed frame: the insert offset minus the height held.
        self.assertEqual(kStandMargin, 0.005)
        for size in (0.0, 0.03, 0.065, 0.08, 0.2):
            for insertZ in (0.0, 0.0372, 0.07, 0.12, 0.5):
                for height in (0.0, 0.05, 0.3):
                    model = SimpleNamespace(insertOffset=(0.0, 0.0, insertZ))
                    self.assertAlmostEqual(insertZ - thingFloorHeight(model, size, height=height),
                                           actorStandHeight(size, insertZ, height=height), places=12)


class RaiseOriginTests(unittest.TestCase):
    def setUp(self):
        self.model = flatModel()
        self.key = flatKey(self.model)
        self.height = actorStandHeight(0.08)

    def test_offset_root_and_root_track_move_and_nothing_else(self):
        model, (key,) = raiseOrigin(self.model, [self.key], self.height)
        self.assertAlmostEqual(model.insertOffset.z, self.height)
        self.assertAlmostEqual(model.meshHierarchy[0].position.z, self.model.meshHierarchy[0].position.z - self.height)
        for a, b in zip(self.model.meshHierarchy[1:], model.meshHierarchy[1:]):
            self.assertEqual(tuple(a.position), tuple(b.position))
        for na, nb in zip(self.key.nodes, key.nodes):
            for ka, kb in zip(na.keyframes, nb.keyframes):
                dz = self.height if na.idx == 0 else 0.0
                self.assertAlmostEqual(kb.position.z, ka.position.z - dz)
                self.assertEqual(tuple(ka.orientation), tuple(kb.orientation))
                self.assertEqual(tuple(ka.deltaPosition), tuple(kb.deltaPosition))
        self.assertEqual(self.model.insertOffset.z, 0.0)  # inputs unchanged
        self.assertEqual(self.key.nodes[0].keyframes[0].position.z, 0.0)

    def test_every_posed_vertex_moves_down_by_the_change(self):
        model, (key,) = raiseOrigin(self.model, [self.key], self.height)
        for frame in np.arange(0.0, 10.0, 0.5):
            before = thingFrameVertices(self.model, self.key, frame)
            after = thingFrameVertices(model, key, frame)
            for node, v in before.items():
                np.testing.assert_allclose(after[node], v - [0.0, 0.0, self.height], atol=1e-9)

    def test_the_raised_model_stands_on_the_floor_for_the_ground_audit(self):
        self.assertAlmostEqual(thingFloorHeight(self.model, 0.08), -self.height)  # as converted: floating
        model, _ = raiseOrigin(self.model, [self.key], self.height)
        self.assertEqual(thingFloorHeight(model, 0.08), 0.0)

    def test_rejects_a_node_that_is_not_a_root(self):
        with self.assertRaises(ValueError):
            raiseOrigin(self.model, [self.key], self.height, root=1)

    def test_written_files_load_back(self):
        model, (key,) = raiseOrigin(self.model, [self.key], self.height)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'stand.3do'
            save3do(model, path, Model3doFileVersion.Version2_1, 'stance test')
            back, _ = load3do(path)
            kpath = Path(folder) / 'stand00.key'
            saveKey(key, kpath, 'stance test')
            kback = loadKey(kpath)
        self.assertAlmostEqual(back.insertOffset.z, self.height, places=6)
        self.assertAlmostEqual(back.meshHierarchy[0].position.z, -self.height, places=6)
        self.assertAlmostEqual(kback.nodes[0].keyframes[1].position.z, 0.02 - self.height, places=6)


if __name__ == '__main__':
    unittest.main()
