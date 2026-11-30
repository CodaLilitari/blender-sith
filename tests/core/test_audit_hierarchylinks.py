# SPDX-License-Identifier: GPL-3.0-or-later
"""Hierarchy link audit on synthetic models (no Blender, no game data)."""
import unittest

from sith.audit.hierarchylinks import auditHierarchyLinks
from sith.model.model3do import Mesh3doNode, Model3do


def tree(parents):
    model = Model3do('links.3do')
    for i, parent in enumerate(parents):
        node = Mesh3doNode('n%d' % i)
        node.idx = i
        node.parentIdx = parent
        model.meshHierarchy.append(node)
    model.reorderNodes()
    return model


def kinds(report):
    return sorted({f['kind'] for f in report['findings']})


class HierarchyLinkTests(unittest.TestCase):
    def test_rebuilt_links_are_consistent(self):
        report = auditHierarchyLinks(tree([-1, 0, 0, 1, 1, 2]))
        self.assertEqual(report['status'], 'consistent')
        self.assertEqual(report['roots'], [0])

    def test_sibling_order_is_free(self):
        model = tree([-1, 0, 0, 0])
        root = model.meshHierarchy[0]
        root.firstChildIdx = 3
        model.meshHierarchy[3].siblingIdx = 1
        model.meshHierarchy[1].siblingIdx = 2
        model.meshHierarchy[2].siblingIdx = -1
        self.assertEqual(auditHierarchyLinks(model)['status'], 'consistent')

    def test_parent_column_and_links_disagree(self):
        model = tree([-1, 0, 0, 1])
        model.meshHierarchy[3].parentIdx = 2           # links still hang node 3 from node 1
        self.assertEqual(kinds(auditHierarchyLinks(model)), ['child_count', 'foreign_child', 'missing_child'])

    def test_child_count_short_leaves_a_node_unvisited(self):
        model = tree([-1, 0, 0])
        model.meshHierarchy[0].numChildren = 1
        report = auditHierarchyLinks(model)
        self.assertIn('unreachable', kinds(report))
        self.assertIn({'kind': 'unreachable', 'node': 2}, report['findings'])

    def test_bad_indices_cycles_and_roots(self):
        model = tree([-1, 0, 0])
        model.meshHierarchy[1].siblingIdx = 1
        self.assertIn('sibling_cycle', kinds(auditHierarchyLinks(model)))
        model = tree([-1, 0])
        model.meshHierarchy[0].firstChildIdx = 9
        self.assertIn('child_out_of_range', kinds(auditHierarchyLinks(model)))
        model = tree([-1, 0, -1])
        self.assertIn('root_count', kinds(auditHierarchyLinks(model)))
        model = tree([-1, 0, 1])
        model.meshHierarchy[1].parentIdx = 2
        self.assertIn('parent_cycle', kinds(auditHierarchyLinks(model)))

    def test_empty_model(self):
        self.assertEqual(auditHierarchyLinks(Model3do('empty.3do'))['status'], 'consistent')


if __name__ == '__main__':
    unittest.main()
