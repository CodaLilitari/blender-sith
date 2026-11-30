# SPDX-License-Identifier: GPL-3.0-or-later
"""Hierarchy link consistency of a native 3DO, without Blender.

A HIERARCHY row stores the node's parent and also the links the engine walks: first child,
next sibling and child count. JK uses both. ``rdModel3_LoadEntry`` turns all three indices into
pointers, and ``rdThing_AccumulateMatrices`` (Engine/rdThing.c in OpenJKDF2, reconstructed from
retail JK.EXE 1.01) builds every joint matrix by starting at the root and following ``child``
for ``numChildren`` steps along ``nextSibling``, while the pivot correction reads ``parent``.
When the columns disagree, the game moves a node with a different chain than the parent column
describes, or never reaches it at all, and an editor that rebuilds from parents shows a model
that the game does not draw.

``auditHierarchyLinks`` rebuilds the links from the parent column, in the order of the rows, and
compares each stored link with them. Siblings in any order are accepted: the engine visits them
in link order and the matrices do not depend on it. Unreachable nodes, cycles in either the
parent column or the sibling chains, and a root count other than one are reported. The model is
not changed; ``Model3do.reorderNodes`` rebuilds the links when an edit is intended.

Run ``python -m sith.audit.hierarchylinks model.3do`` for a JSON report.
"""
import argparse
import json
import sys
from typing import Dict, List

__all__ = ['auditHierarchyLinks']


def _finding(kind: str, node: int, **details) -> Dict:
    return dict({'kind': kind, 'node': node}, **details)


def auditHierarchyLinks(model) -> Dict:
    """Compare every node's first child, next sibling and child count with its parent column.

    Returns ``status`` (``consistent`` or ``inconsistent``), ``nodes``, ``roots`` and ``findings``.
    Each finding names its node and kind: ``parent_out_of_range``, ``parent_cycle``,
    ``root_count``, ``child_count``, ``child_out_of_range``, ``sibling_out_of_range``,
    ``sibling_cycle``, ``foreign_child`` (a linked child whose parent column names another node),
    ``missing_child`` (a node whose parent column names this node but the links never reach it)
    and ``unreachable`` (a node the engine's walk from the root does not visit).
    """
    nodes = model.meshHierarchy
    count = len(nodes)
    findings: List[Dict] = []
    parents = [node.parentIdx for node in nodes]
    for index, parent in enumerate(parents):
        if parent < -1 or parent >= count:
            findings.append(_finding('parent_out_of_range', index, parent=parent))
    roots = [index for index, parent in enumerate(parents) if parent == -1]
    if count and len(roots) != 1:
        findings.append(_finding('root_count', roots[0] if roots else -1, roots=roots))
    for index in range(count):
        seen, current = set(), index
        while 0 <= current < count and current not in seen:
            seen.add(current)
            current = parents[current]
        if 0 <= current < count:
            findings.append(_finding('parent_cycle', index, at=current))
            break

    expected: Dict[int, List[int]] = {index: [] for index in range(count)}
    for index, parent in enumerate(parents):
        if 0 <= parent < count:
            expected[parent].append(index)

    def walk(index):
        """Children as the engine reaches them; stops at bad indices or repeated siblings."""
        node = nodes[index]
        reached, current, steps = [], node.firstChildIdx, max(node.numChildren, 0)
        if steps and not 0 <= current < count:
            findings.append(_finding('child_out_of_range', index, child=current))
            return reached
        while steps and 0 <= current < count:
            if current in reached:
                findings.append(_finding('sibling_cycle', index, at=current))
                break
            reached.append(current)
            steps -= 1
            following = nodes[current].siblingIdx
            if steps and not 0 <= following < count:
                findings.append(_finding('sibling_out_of_range', current, sibling=following))
                break
            current = following
        return reached

    reachedFrom: Dict[int, List[int]] = {}
    for index in range(count):
        node = nodes[index]
        children = walk(index)
        reachedFrom[index] = children
        if node.numChildren != len(expected[index]):
            findings.append(_finding('child_count', index, stored=node.numChildren, expected=len(expected[index])))
        for child in children:
            if parents[child] != index:
                findings.append(_finding('foreign_child', index, child=child, childParent=parents[child]))
        for child in expected[index]:
            if child not in children:
                findings.append(_finding('missing_child', index, child=child))

    if len(roots) == 1:
        visited, stack = set(), [roots[0]]
        while stack:
            index = stack.pop()
            if index in visited:
                continue
            visited.add(index)
            stack.extend(reachedFrom.get(index, []))
        for index in range(count):
            if index not in visited:
                findings.append(_finding('unreachable', index))

    return {'status': 'inconsistent' if findings else 'consistent', 'nodes': count, 'roots': roots,
            'findings': findings}


def main(argv=None) -> int:
    from ..model.model3doLoader import load3do
    parser = argparse.ArgumentParser(description='Compare a 3DO hierarchy\'s child/sibling links with its parent column.')
    parser.add_argument('model')
    options = parser.parse_args(argv)
    model, _ = load3do(options.model)
    report = auditHierarchyLinks(model)
    json.dump(report, sys.stdout, indent=1)
    sys.stdout.write('\n')
    return 0 if report['status'] == 'consistent' else 1


if __name__ == '__main__':
    sys.exit(main())
