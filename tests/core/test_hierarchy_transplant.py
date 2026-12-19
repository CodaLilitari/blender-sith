# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for one-click 3DO hierarchy & pivot-offset transplant (no Blender required)."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest

import numpy as np

from sith.audit.pose import restPose
from sith.key.key import Key, KeyFlag, Keyframe, KeyframeFlag, KeyNode
from sith.model.hierarchyTransplant import (SLOT_18, checkSlot18Safety, main as cli_main,
                                            transplantHierarchy, transplantHierarchyFiles)
from sith.model.model3do import (FaceType, GeometryMode, LightMode, Mesh3do, Mesh3doFace,
                                 Mesh3doNode, Mesh3doNodeFlags, Mesh3doNodeType, Model3do,
                                 Model3doGeoSet, TextureMode)
from sith.model.model3doLoader import load3do
from sith.model.model3doWriter import save3do
from sith.model.model3doLoader import Model3doFileVersion
from sith.types import Vector2f, Vector3f, Vector4f


def _unit_tri_mesh(idx, name, offset=(0.0, 0.0, 0.0), mat_idx=0):
    ox, oy, oz = offset
    m = Mesh3do(idx, name)
    m.geometryMode = GeometryMode.Texture
    m.lightMode = LightMode.Gouraud
    m.textureMode = TextureMode.PerspectiveCorrected
    m.vertices = [
        Vector3f(ox, oy, oz),
        Vector3f(ox + 0.05, oy, oz),
        Vector3f(ox, oy + 0.05, oz + 0.02),
    ]
    m.vertexColors = [Vector4f(0.5, 0.5, 0.5, 1.0)] * 3
    m.uvs = [Vector2f(0.0, 0.0), Vector2f(16.0, 0.0), Vector2f(0.0, 16.0)]
    m.normals = [Vector3f(0.0, 0.0, 1.0)] * 3
    f = Mesh3doFace()
    f.materialIdx = mat_idx
    f.type = FaceType.Normal
    f.geometryMode = GeometryMode.Texture
    f.lightMode = LightMode.Gouraud
    f.textureMode = TextureMode.PerspectiveCorrected
    f.color = Vector4f(0.0, 0.0, 0.0, 1.0)
    f.vertexIdxs = [0, 1, 2]
    f.uvIdxs = [0, 1, 2]
    f.normal = Vector3f(0.0, 0.0, 1.0)
    m.faces = [f]
    m.radius = 0.1
    return m


def _build_model(name, specs, *, insert_offset=(0.0, 0.0, 0.0), materials=('skin.mat',), geosets=1):
    """specs: [(node_name, parent, pos, rot, pivot, flags, ntype, has_mesh, mesh_offset, mat_idx)]"""
    model = Model3do(name)
    model.materials = list(materials)
    model.insertOffset = Vector3f(*insert_offset)
    model.geosets = [Model3doGeoSet() for _ in range(geosets)]
    nodes = []
    for i, (nname, parent, pos, rot, pivot, flags, ntype, has_mesh, moff, midx) in enumerate(specs):
        node = Mesh3doNode(nname)
        node.idx = i
        node.parentIdx = parent
        node.flags = flags
        node.type = ntype
        node.position = Vector3f(*pos)
        node.rotation = Vector3f(*rot)
        node.pivot = Vector3f(*pivot)
        if has_mesh:
            mesh_slot = len(model.geosets[0].meshes)
            node.meshIdx = mesh_slot
            for g in range(geosets):
                model.geosets[g].meshes.append(_unit_tri_mesh(mesh_slot, nname, moff, midx))
        else:
            node.meshIdx = -1
        nodes.append(node)
    # Link parent/child/sibling properly.
    for i, node in enumerate(nodes):
        node.firstChildIdx = -1
        node.siblingIdx = -1
        node.numChildren = 0
    for i, node in enumerate(nodes):
        if node.parentIdx >= 0:
            p = nodes[node.parentIdx]
            if p.firstChildIdx < 0:
                p.firstChildIdx = i
            else:
                sib = p.firstChildIdx
                while nodes[sib].siblingIdx >= 0:
                    sib = nodes[sib].siblingIdx
                nodes[sib].siblingIdx = i
            p.numChildren += 1
    model.meshHierarchy = nodes
    model.radius = 0.25
    return model


def _kyle_like_18_reference():
    """18-slot Kyle-style reference rig with nontrivial pivots, rotations and INSERT OFFSET."""
    T = Mesh3doNodeType
    F = Mesh3doNodeFlags.Nothing
    names_parents = [
        ('$$$dummy', -1, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0), T.Nothing, False),
        ('$$$dummy', 0, (0.0, 0.0, 0.01), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0), T.Nothing, False),
        ('k_hip', 0, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, -0.005), T.Hip, True),
        ('k_torso', 1, (0.0, 0.0, 0.02), (0.0, 15.0, 0.0), (0.002, -0.003, 0.007), T.Torso, True),
        ('k_lthigh', 2, (-0.01, 0.0, -0.01), (0.0, 0.0, 0.0), (0.0, 0.0, -0.02), T.LeftLeg, True),
        ('k_rthigh', 2, (0.01, 0.0, -0.01), (0.0, 0.0, 0.0), (0.0, 0.0, -0.02), T.RightLeg, True),
        ('k_lcalf', 4, (0.0, 0.0, -0.04), (0.0, 0.0, 0.0), (0.0, 0.0, -0.02), T.LeftLeg, True),
        ('k_rcalf', 5, (0.0, 0.0, -0.04), (0.0, 0.0, 0.0), (0.0, 0.0, -0.02), T.RightLeg, True),
        ('k_lfoot', 6, (0.0, 0.0, -0.04), (0.0, 0.0, 0.0), (0.0, 0.01, 0.0), T.LeftLeg, True),
        ('k_rfoot', 7, (0.0, 0.0, -0.04), (0.0, 0.0, 0.0), (0.0, 0.01, 0.0), T.RightLeg, True),
        ('k_lshouldr', 3, (-0.02, 0.0, 0.03), (0.0, 0.0, 0.0), (-0.005, 0.0, 0.0), T.LeftArm, True),
        ('k_lforearm', 10, (-0.03, 0.0, 0.0), (0.0, 0.0, 0.0), (-0.01, 0.0, 0.0), T.LeftArm, True),
        ('k_lhand', 11, (-0.03, 0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0), T.LeftHand, True),
        ('k_rshouldr', 3, (0.02, 0.0, 0.03), (0.0, 0.0, 0.0), (0.005, 0.0, 0.0), T.RightArm, True),
        ('k_rforearm', 13, (0.03, 0.0, 0.0), (0.0, 0.0, 0.0), (0.01, 0.0, 0.0), T.RightArm, True),
        ('k_rhand', 14, (0.03, 0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0), T.RightHand, True),
        ('k_neck', 3, (0.0, 0.0, 0.04), (0.0, 0.0, 0.0), (0.0, 0.0, 0.004), T.Head, True),
        ('k_head', 16, (0.0, 0.0, 0.01), (0.0, 0.0, 0.0), (0.0, 0.003, 0.012), T.Head, True),
    ]
    specs = [(n, p, pos, rot, piv, F, t, hm, (0.0, 0.0, 0.0), 0)
             for (n, p, pos, rot, piv, t, hm) in names_parents]
    return _build_model('ky.3do', specs, insert_offset=(0.0, 0.0, 0.120114), materials=('ky_ref.mat',))


class HierarchyTransplantTests(unittest.TestCase):
    def test_preserves_exact_pivots_links_insert_offset_and_world_geometry(self):
        ref = _kyle_like_18_reference()
        T = Mesh3doNodeType
        F = Mesh3doNodeFlags.Nothing
        # Custom target modeled flat at origin with zero pivots, order prefixes, different insertOffset.
        target = _build_model(
            'custom.3do',
            [
                ('00_k_hip', -1, (0.0, 0.0, 0.05), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0), F, T.Nothing, True, (0.01, 0.0, 0.0), 0),
                ('01_k_torso', 0, (0.0, 0.0, 0.03), (5.0, -10.0, 0.0), (0.0, 0.0, 0.0), F, T.Nothing, True, (0.0, 0.02, 0.0), 1),
                ('02_k_head', 1, (0.0, 0.0, 0.07), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0), F, T.Nothing, True, (0.0, 0.0, 0.01), 0),
            ],
            insert_offset=(0.0, 0.0, 0.0),
            materials=('unused.mat', 'armor.mat', 'helmet.mat'),
            geosets=2,
        )
        # Re-assign face material indices to armor (1) and helmet (2) so material table compacts cleanly.
        for g in target.geosets:
            g.meshes[0].faces[0].materialIdx = 1
            g.meshes[1].faces[0].materialIdx = 2
            g.meshes[2].faces[0].materialIdx = 1

        out, report = transplantHierarchy(target, ref)
        self.assertEqual(report['status'], 'clear')
        self.assertEqual(report['matched_count'], 3)
        self.assertEqual(report['output_nodes'], 18)
        self.assertTrue(report['slot_18']['safe'])
        self.assertFalse(report['slot_18']['present'])
        # Exact INSERT OFFSET preserved from reference.
        self.assertEqual(tuple(out.insertOffset), tuple(ref.insertOffset))
        # Exact reference hierarchy links, flags, types, positions, rotations, and 3do_pivot offsets preserved!
        for rnode, onode in zip(ref.meshHierarchy, out.meshHierarchy):
            self.assertEqual((onode.idx, onode.name, onode.parentIdx, onode.firstChildIdx,
                              onode.siblingIdx, onode.numChildren),
                             (rnode.idx, rnode.name, rnode.parentIdx, rnode.firstChildIdx,
                              rnode.siblingIdx, rnode.numChildren))
            self.assertEqual((onode.flags, onode.type), (rnode.flags, rnode.type))
            self.assertEqual(tuple(onode.position), tuple(rnode.position))
            self.assertEqual(tuple(onode.rotation), tuple(rnode.rotation))
            self.assertEqual(tuple(onode.pivot), tuple(rnode.pivot))
        # Unused material dropped and material table remapped cleanly across both geosets.
        self.assertEqual(out.materials, ['armor.mat', 'helmet.mat'])
        self.assertEqual(len(out.geosets), 2)

        # World-space rest geometry matches target's original world-space geometry to < 1e-6!
        tgt_pose = restPose(target, vertices=True)
        out_pose = restPose(out, vertices=True)
        for ref_slot, tgt_mesh_idx in ((2, 0), (3, 1), (17, 2)):
            out_mesh_idx = out.meshHierarchy[ref_slot].meshIdx
            self.assertGreaterEqual(out_mesh_idx, 0)
            np.testing.assert_allclose(out_pose.vertices[out_mesh_idx], tgt_pose.vertices[tgt_mesh_idx], atol=1e-6)

    def test_later_explicit_slot_takes_precedence_over_automatic_match(self):
        ref = _kyle_like_18_reference()
        out, _ = transplantHierarchy(ref, ref, mapping={'k_torso': 'k_hip'})
        self.assertEqual(out.meshHierarchy[2].meshIdx, -1)
        torso = out.meshHierarchy[3]
        self.assertGreaterEqual(torso.meshIdx, 0)
        self.assertEqual(out.geosets[0].meshes[torso.meshIdx].name, 'k_hip')

    def test_explicit_mapping_and_raw_geometry_mode(self):
        ref = _kyle_like_18_reference()
        F, T = Mesh3doNodeFlags.Nothing, Mesh3doNodeType.Nothing
        target = _build_model(
            'alien.3do',
            [('chest_mesh', -1, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0), F, T, True, (0.1, 0.2, 0.3), 0)],
        )
        out, report = transplantHierarchy(target, ref, mapping={'k_torso': 'chest_mesh'}, preserveGeometry=False)
        self.assertEqual(report['matched_count'], 1)
        torso_mesh = out.geosets[0].meshes[out.meshHierarchy[3].meshIdx]
        # Raw vertices kept verbatim when preserveGeometry=False.
        self.assertEqual(tuple(torso_mesh.vertices[0]), (0.1, 0.2, 0.3))
        # Pivot still comes from reference!
        self.assertEqual(tuple(out.meshHierarchy[3].pivot), tuple(ref.meshHierarchy[3].pivot))

        with self.assertRaisesRegex(ValueError, 'Unknown reference'):
            transplantHierarchy(target, ref, mapping={'no_such_slot': 'chest_mesh'})
        with self.assertRaisesRegex(ValueError, 'no mesh-bearing'):
            transplantHierarchy(target, ref, mapping={'k_torso': 'missing_mesh'})

    def test_keep_extra_nodes_inserts_slot18_guard_and_stays_safe(self):
        ref = _kyle_like_18_reference()
        F, T = Mesh3doNodeFlags.Nothing, Mesh3doNodeType.Nothing
        target = _build_model(
            'cape_hero.3do',
            [
                ('k_torso', -1, (0.0, 0.0, 0.1), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0), F, T, True, (0.0, 0.0, 0.0), 0),
                ('cape', 0, (0.0, -0.02, 0.01), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0), F, T, True, (0.0, -0.01, 0.0), 0),
            ],
        )
        out, report = transplantHierarchy(target, ref, keepExtraNodes=True)
        self.assertTrue(report['slot18_guard_inserted'])
        self.assertEqual(report['output_nodes'], 20)
        # Slot 18 is a childless, meshless guard leaf; cape lands safely at slot 19 under k_torso (slot 3)!
        self.assertEqual((out.meshHierarchy[SLOT_18].meshIdx, out.meshHierarchy[SLOT_18].numChildren), (-1, 0))
        self.assertEqual((out.meshHierarchy[19].name, out.meshHierarchy[19].parentIdx), ('cape', 3))
        self.assertGreaterEqual(out.meshHierarchy[19].meshIdx, 0)
        self.assertTrue(report['slot_18']['safe'])
        # World-space geometry of the extra cape mesh also stayed intact!
        np.testing.assert_allclose(
            restPose(out, vertices=True).vertices[out.meshHierarchy[19].meshIdx],
            restPose(target, vertices=True).vertices[1],
            atol=1e-6,
        )

    def test_unsafe_slot18_mesh_and_stock_key_ownership_check(self):
        ref = _kyle_like_18_reference()
        # Add an empty slot 18 leaf on reference, then map a target mesh onto slot 18 -> unsafe!
        leaf = Mesh3doNode('k_rhand_empty')
        leaf.idx = SLOT_18
        leaf.meshIdx = -1
        leaf.parentIdx = 15
        leaf.firstChildIdx = -1
        leaf.siblingIdx = -1
        leaf.numChildren = 0
        ref.meshHierarchy.append(leaf)
        ref.meshHierarchy[15].firstChildIdx = SLOT_18
        ref.meshHierarchy[15].numChildren = 1

        F, T = Mesh3doNodeFlags.Nothing, Mesh3doNodeType.Nothing
        target = _build_model('snout.3do', [('snout', -1, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0), F, T, True, (0.0, 0.0, 0.0), 0)])

        # Stock 19-joint KEY moving slot 18 off bind.
        k = Key('stock19.key')
        k.flags = KeyFlag.Loop
        k.numFrames = 4
        k.fps = 15.0
        k.numJoints = 19
        tn = KeyNode()
        tn.idx = SLOT_18
        tn.meshName = 'k_rhand_empty'
        kf = Keyframe()
        kf.frame = 0.0
        kf.flags = KeyframeFlag.NoChange
        kf.position = Vector3f(0.05, 0.0, 0.0)
        tn.keyframes = [kf]
        k.nodes = [tn]

        out, report = transplantHierarchy(target, ref, mapping={SLOT_18: 'snout'}, keys={'stock19.key': k})
        self.assertEqual(report['status'], 'warning')
        self.assertFalse(report['slot_18']['safe'])
        self.assertTrue(report['slot_18']['has_mesh'])
        self.assertEqual(report['slot_ownership']['status'], 'review')
        self.assertFalse(checkSlot18Safety(out, ref)['safe'])

    def test_file_to_file_cli_round_trip(self):
        ref = _kyle_like_18_reference()
        F, T = Mesh3doNodeFlags.Nothing, Mesh3doNodeType.Nothing
        target = _build_model('hero.3do', [('k_torso', -1, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0), F, T, True, (0.0, 0.0, 0.0), 0)])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ref_path = root / 'ky.3do'
            tgt_path = root / 'hero.3do'
            out_path = root / 'hero_rigged.3do'
            save3do(ref, ref_path, Model3doFileVersion.Version2_1, 'ref')
            save3do(target, tgt_path, Model3doFileVersion.Version2_1, 'tgt')
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main([str(tgt_path), str(ref_path), str(out_path), '--mapping', '{"3": "k_torso"}'])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload['status'], 'clear')
            loaded, ver = load3do(out_path)
            self.assertEqual(ver, Model3doFileVersion.Version2_1)
            self.assertEqual(len(loaded.meshHierarchy), 18)
            self.assertAlmostEqual(loaded.insertOffset.z, 0.120114, places=6)
            self.assertEqual(tuple(loaded.meshHierarchy[3].pivot), tuple(ref.meshHierarchy[3].pivot))
            # Refuses overwrite by default.
            with self.assertRaisesRegex(ValueError, 'already exists'):
                transplantHierarchyFiles(tgt_path, ref_path, out_path)


if __name__ == '__main__':
    unittest.main()
