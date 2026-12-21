# SPDX-License-Identifier: GPL-3.0-or-later
"""Preserve an imported 2.1 player's detached attachment without accepting forests."""
from copy import deepcopy
from pathlib import Path
import tempfile

import bpy

from app.support import SceneTestCase
from fixtures import TV
from sith.model.model3do import Mesh3doNode, Mesh3doNodeType
from sith.model.model3doExporter import export3do, makeModel3doFromObj
from sith.model.model3doImporter import import3do
from sith.model.model3doLoader import load3do, Model3doFileVersion
from sith.model.model3doWriter import save3do

JK = Model3doFileVersion.Version2_1


class DetachedDummyTests(SceneTestCase):
    def setUp(self):
        super().setUp()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'in.3do'
        self.target = self.path.with_name('out.3do')
        self.model, _ = load3do(TV / 'model/triangle.3do')
        # Keep a mesh-bearing joint with the same name immediately after the
        # isolated slot. Mesh numbering and traversal deliberately disagree.
        meshes = self.model.geosets[0].meshes
        meshes.append(deepcopy(meshes[0]))
        meshes[1].idx, meshes[1].name = 1, 'first'
        self.model.meshHierarchy[1].meshIdx = 1
        self.model.meshHierarchy[1].firstChildIdx = 3
        self.model.meshHierarchy[1].numChildren = 1
        slot = Mesh3doNode('$$$dummy')
        slot.idx, slot.type, slot.numChildren = 2, Mesh3doNodeType.Hip, 0
        slot.position = (0.125, 0.25, -0.5)
        slot.pivot = (0.625, -0.75, 0.25)
        hand = Mesh3doNode('$$$dummy')
        hand.idx, hand.parentIdx, hand.meshIdx, hand.numChildren = 3, 1, 0, 0
        self.model.meshHierarchy.extend([slot, hand])

    def load(self, version=JK, **kwargs):
        save3do(self.model, self.path, version, '')
        self.root = import3do(self.path, preserveOrder=False, loadExternalMaterials=False, **kwargs)
        self.objects = {o.sith_model3do_hnode_idx: o for o in self.root.children_recursive}

    def reject(self, version=JK, *, absolute=None):
        with self.assertRaisesRegex(ValueError, 'exactly one root'):
            export3do(self.root, str(self.target), version, version == JK if absolute is None else absolute,
                      False, True)
        self.assertFalse(self.target.exists())

    def test_file_roundtrip_preserves_slot_pose_and_binding(self):
        self.load()
        for sync in (True, False):
            with self.subTest(sync=sync):
                export3do(self.root, str(self.target), JK, True, False, sync)
                model, _ = load3do(self.target)
                nodes = model.meshHierarchy
                self.assertEqual([n.idx for n in nodes], [0, 1, 2, 3])
                self.assertEqual([n.meshIdx for n in nodes], [-1, 0, -1, 1] if sync else [-1, 1, -1, 0])
                self.assertEqual(model.geosets[0].meshes[nodes[1].meshIdx].name, 'first')
                for n, src in zip(nodes, self.model.meshHierarchy):
                    for field in ('parentIdx', 'firstChildIdx', 'siblingIdx', 'numChildren', 'name', 'flags', 'type'):
                        self.assertEqual(getattr(n, field), getattr(src, field))
                self.assert_vector(nodes[2].position, self.model.meshHierarchy[2].position)
                self.assert_vector(nodes[2].pivot, self.model.meshHierarchy[2].pivot)
        key = makeModel3doFromObj('pose', self.root, hierarchyOnly=True)
        self.assertEqual([n.parentIdx for n in key.meshHierarchy], [-1, 0, -1, 1])

    def test_requires_strict_import_and_native_21(self):
        self.load(allowErrors=True)
        self.reject()
        self.load(Model3doFileVersion.Version2_2)
        self.reject(Model3doFileVersion.Version2_2)
        self.load()
        self.reject(Model3doFileVersion.Version2_2, absolute=True)

    def test_no_exception_for_disconnected_geometry_or_another_root(self):
        self.load()
        self.objects[3].parent = self.objects[2]
        self.reject()
        self.objects[3].parent = self.root
        self.reject()
        self.objects[2].parent = self.objects[1]
        self.reject()

    def test_slot_cannot_be_renamed_moved_or_replaced(self):
        self.load()
        slot = self.objects[2]
        slot.sith_model3do_hnode_name = 'new_root'
        self.reject()
        slot.sith_model3do_hnode_name = '$$$dummy'
        slot.sith_model3do_hnode_idx, self.objects[3].sith_model3do_hnode_idx = 3, 2
        self.reject()
        bpy.data.objects.remove(slot, do_unlink=True)
        other = bpy.data.objects.new('standin', None)
        bpy.context.scene.collection.objects.link(other)
        other.sith_model3do_hnode_name = '$$$dummy'
        other.sith_model3do_hnode_type = '10'
        other.sith_model3do_hnode_idx = 2
        self.objects[3].sith_model3do_hnode_idx = 3
        other.parent = self.root
        self.reject()

    def test_cannot_renumber_by_removing_nodes(self):
        self.load()
        bpy.data.objects.remove(self.objects[3], do_unlink=True)
        self.reject()

    def test_incoming_sibling_link_is_not_an_isolated_slot(self):
        self.model.meshHierarchy[1].siblingIdx = 2
        self.load()
        self.reject()
