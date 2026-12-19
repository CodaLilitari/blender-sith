# SPDX-License-Identifier: GPL-3.0-or-later
"""One-click 3DO hierarchy and pivot-offset transplant, pure Python + Blender-hookable.

Maps a target 3DO's meshes onto a reference 3DO's hierarchy (such as stock ``ky.3do`` or a
custom adapter rig), preserving exact ``3do_pivot`` offsets, ``INSERT OFFSET``, joint transforms,
flags/types and parent/child/sibling links, while checking retail slot-18 safety.

Run ``python -m sith.model.hierarchyTransplant --help`` for the file-to-file CLI.
"""
from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import copy
import json
import math
from pathlib import Path
import re
import sys
from typing import Dict, List, Mapping, Optional, Sequence, Tuple, Union

import numpy as np

from ..audit.pose import restPose
from ..audit.slotownership import auditSlotOwnership
from ..types import Vector3f
from .model3do import Mesh3do, Mesh3doNode, Model3do, Model3doGeoSet
from .model3doLoader import Model3doFileVersion, load3do
from .model3doWriter import save3do

__all__ = [
    'SLOT_18', 'checkSlot18Safety', 'transplantHierarchy',
    'transplantHierarchyFiles', 'applyHierarchyTransplantToBlender',
]

SLOT_18 = 18
_ORDER_PREFIX_RE = re.compile(r'^\d+_(.+)$')


def _strip_order_prefix(name: str) -> str:
    match = _ORDER_PREFIX_RE.match(name)
    return match.group(1) if match else name


def _rebuild_links(nodes: List[Mesh3doNode]) -> None:
    """Recompute firstChildIdx, siblingIdx and numChildren from parentIdx without changing slot indices."""
    for i, node in enumerate(nodes):
        node.idx = i
        node.firstChildIdx = -1
        node.siblingIdx = -1
        node.numChildren = 0
    for i, node in enumerate(nodes):
        parent = node.parentIdx
        if parent is None or parent < 0:
            node.parentIdx = -1
            continue
        if parent >= len(nodes) or parent == i:
            raise ValueError(f'Invalid parent index {parent} on hierarchy node {i} ({node.name!r})')
        pnode = nodes[parent]
        if pnode.firstChildIdx < 0:
            pnode.firstChildIdx = i
        else:
            sib = pnode.firstChildIdx
            while nodes[sib].siblingIdx >= 0:
                sib = nodes[sib].siblingIdx
            nodes[sib].siblingIdx = i
        pnode.numChildren += 1


def checkSlot18Safety(model: Model3do, reference: Optional[Model3do] = None) -> dict:
    """Verify retail slot-18 safety (protects 4 stock JOINTS 19 animations from moving body parts).

    Retail stock animations include 19-joint KEYs whose slot 18 track can move any mesh or
    descendant placed under slot 18. A safe character rig leaves slot 18 absent or as a
    childless, meshless leaf (unless the reference rig intentionally binds slot 18 itself).
    """
    nodes = model.meshHierarchy
    if len(nodes) <= SLOT_18:
        return {
            'present': False, 'safe': True, 'has_mesh': False, 'has_children': False,
            'node_name': None, 'warnings': [],
        }
    node18 = nodes[SLOT_18]
    has_mesh = node18.meshIdx is not None and int(node18.meshIdx) >= 0
    has_children = bool(node18.numChildren > 0 or any(n.parentIdx == SLOT_18 for n in nodes))
    ref_has_mesh = False
    ref_has_children = False
    if reference is not None and len(reference.meshHierarchy) > SLOT_18:
        r18 = reference.meshHierarchy[SLOT_18]
        ref_has_mesh = r18.meshIdx is not None and int(r18.meshIdx) >= 0
        ref_has_children = bool(r18.numChildren > 0 or any(n.parentIdx == SLOT_18 for n in reference.meshHierarchy))

    warnings: List[str] = []
    if has_mesh and not ref_has_mesh:
        warnings.append(f"Slot 18 ('{node18.name}') carries mesh {node18.meshIdx}; stock 19-joint KEYs can move it")
    if has_children and not ref_has_children:
        warnings.append(f"Slot 18 ('{node18.name}') has child nodes; stock 19-joint KEYs can drive its subtree")
    return {
        'present': True,
        'safe': not warnings,
        'has_mesh': has_mesh,
        'has_children': has_children,
        'node_name': node18.name,
        'warnings': warnings,
    }


def _transform_mesh_in_place(mesh: Mesh3do, delta: np.ndarray) -> None:
    """Apply a 4x4 rigid transform ``delta`` to mesh vertices and normals in place."""
    if np.allclose(delta, np.eye(4), rtol=0.0, atol=1e-12):
        return
    rot = delta[:3, :3]
    trans = delta[:3, 3]
    if mesh.vertices:
        verts = np.array([tuple(v) for v in mesh.vertices], dtype=np.float64)
        moved = verts @ rot.T + trans
        mesh.vertices = [Vector3f(float(x), float(y), float(z)) for x, y, z in moved]
    if mesh.normals:
        norms = np.array([tuple(n) for n in mesh.normals], dtype=np.float64) @ rot.T
        lens = np.linalg.norm(norms, axis=1, keepdims=True)
        norms = np.divide(norms, lens, out=np.zeros_like(norms), where=lens > 1e-12)
        mesh.normals = [Vector3f(float(x), float(y), float(z)) for x, y, z in norms]
    for face in mesh.faces:
        fn = rot @ np.array(tuple(face.normal), dtype=np.float64)
        length = float(np.linalg.norm(fn))
        if length > 1e-12:
            fn /= length
        face.normal = Vector3f(float(fn[0]), float(fn[1]), float(fn[2]))


def _mesh_radius(mesh: Mesh3do) -> float:
    if not mesh.vertices:
        return 0.0
    verts = np.array([tuple(v) for v in mesh.vertices], dtype=np.float64)
    return math.ceil(float(np.max(np.linalg.norm(verts, axis=1))) * 1e6) / 1e6


def _resolve_ref_key(reference: Model3do, key: Union[int, str]) -> int:
    nodes = reference.meshHierarchy
    if isinstance(key, int) and not isinstance(key, bool):
        if not 0 <= key < len(nodes):
            raise ValueError(f'Reference hierarchy has no slot {key}')
        return key
    if not isinstance(key, str):
        raise ValueError(f'Reference mapping key must be a slot index or node name: {key!r}')
    folded = key.casefold()
    matches = [n.idx for n in nodes if n.name.casefold() == folded]
    if len(matches) != 1:
        reason = 'Unknown' if not matches else 'Ambiguous'
        raise ValueError(f'{reason} reference hierarchy node {key!r} (matches: {matches})')
    return matches[0]


def _resolve_target_source(target: Model3do, value: Union[int, str, None]) -> Optional[Tuple[Optional[int], int]]:
    """Resolve a target specifier to ``(target_node_idx_or_None, target_mesh_idx)`` or None."""
    if value is None:
        return None
    nodes = target.meshHierarchy
    meshes = target.geosets[0].meshes if target.geosets else []
    if isinstance(value, int) and not isinstance(value, bool):
        if 0 <= value < len(nodes) and nodes[value].meshIdx >= 0:
            return value, int(nodes[value].meshIdx)
        if 0 <= value < len(meshes):
            owner = next((n.idx for n in nodes if n.meshIdx == value), None)
            return owner, value
        raise ValueError(f'Target has no mesh-bearing node or mesh at index {value}')
    if not isinstance(value, str):
        raise ValueError(f'Target mapping value must be a node/mesh name, index, or None: {value!r}')
    folded = value.casefold()
    node_matches = [n.idx for n in nodes if n.meshIdx >= 0 and (
        n.name.casefold() == folded or _strip_order_prefix(n.name).casefold() == folded)]
    if len(node_matches) == 1:
        idx = node_matches[0]
        return idx, int(nodes[idx].meshIdx)
    if len(node_matches) > 1:
        raise ValueError(f'Ambiguous target node {value!r} (matched slots {node_matches})')
    mesh_matches = [i for i, m in enumerate(meshes) if m.name.casefold() == folded]
    if len(mesh_matches) == 1:
        midx = mesh_matches[0]
        owner = next((n.idx for n in nodes if n.meshIdx == midx), None)
        return owner, midx
    raise ValueError(f'Target has no mesh-bearing node or mesh named {value!r}')


def transplantHierarchy(
    target: Model3do,
    reference: Model3do,
    *,
    mapping: Optional[Mapping[Union[int, str], Union[int, str, None]]] = None,
    preserveGeometry: bool = True,
    keepExtraNodes: bool = False,
    extraParent: int = 0,
    copyInsertOffset: bool = True,
    copyModelRadius: bool = False,
    checkSlot18: bool = True,
    keys: Optional[Mapping[str, object]] = None,
) -> Tuple[Model3do, dict]:
    """Transplant ``reference``'s hierarchy, pivots and INSERT OFFSET onto ``target``'s meshes.

    Returns ``(newModel, report)`` without mutating ``target`` or ``reference``.

    - ``mapping`` optionally overrides auto-matching: ``{refSlotOrName: targetNodeOrMeshOrNone}``.
      Pass ``None`` as a value to explicitly leave a reference slot meshless.
    - ``preserveGeometry=True`` transforms each transplanted mesh from its target world mesh
      frame into the reference node's exact world mesh frame (including ``position``, ``rotation``
      and ``3do_pivot``), keeping the character's rest silhouette identical in model space.
    - ``keepExtraNodes=True`` appends unmatched mesh-bearing target nodes after the reference
      slots, inserting a childless meshless guard leaf at slot 18 if needed so slot 18 is never
      occupied by body geometry or children.
    - ``keys`` (optional ``{name: Key}`` dict) runs ``auditSlotOwnership`` on the result.
    """
    if not reference.meshHierarchy:
        raise ValueError('Reference 3DO has an empty hierarchy')
    if not target.geosets:
        raise ValueError('Target 3DO has no geosets')

    ref_nodes = reference.meshHierarchy
    tgt_nodes = target.meshHierarchy
    ref_rest = restPose(reference, vertices=False)
    tgt_rest = restPose(target, vertices=False) if tgt_nodes else None

    # 1. Resolve explicit mapping overrides first.
    explicit: Dict[int, Optional[Tuple[Optional[int], int]]] = {}
    if mapping is not None:
        for ref_key, tgt_val in mapping.items():
            rslot = _resolve_ref_key(reference, ref_key)
            if rslot in explicit:
                raise ValueError(f'Reference slot {rslot} is mapped more than once')
            explicit[rslot] = _resolve_target_source(target, tgt_val)

    # 2. Build lookup indexes for automatic matching on target.
    tgt_by_name: Dict[str, List[int]] = {}
    for n in tgt_nodes:
        if n.meshIdx >= 0:
            for key_name in {n.name.casefold(), _strip_order_prefix(n.name).casefold()}:
                tgt_by_name.setdefault(key_name, []).append(n.idx)
    tgt_meshes_by_name: Dict[str, List[int]] = {}
    for mi, m in enumerate(target.geosets[0].meshes):
        tgt_meshes_by_name.setdefault(m.name.casefold(), []).append(mi)

    # Map reference slot -> (target_node_idx_or_None, target_mesh_idx)
    assignments: Dict[int, Tuple[Optional[int], int]] = {}
    # Earlier automatic matches cannot claim a source reserved by a later explicit slot.
    used_target_nodes = {src[0] for src in explicit.values() if src and src[0] is not None}
    used_target_meshes = {src[1] for src in explicit.values() if src}
    ref_slot_by_tgt_node: Dict[int, int] = {}

    for rslot, rnode in enumerate(ref_nodes):
        if rslot in explicit:
            resolved = explicit[rslot]
            if resolved is not None:
                assignments[rslot] = resolved
                if resolved[0] is not None:
                    ref_slot_by_tgt_node.setdefault(resolved[0], rslot)
            continue
        # Auto-match: exact/prefix-stripped node name, then mesh name.
        candidates = [idx for idx in tgt_by_name.get(rnode.name.casefold(), ())
                      if idx not in used_target_nodes]
        if len(candidates) == 1:
            tidx = candidates[0]
            midx = int(tgt_nodes[tidx].meshIdx)
            assignments[rslot] = (tidx, midx)
            used_target_nodes.add(tidx)
            used_target_meshes.add(midx)
            ref_slot_by_tgt_node[tidx] = rslot
            continue
        mcands = [mi for mi in tgt_meshes_by_name.get(rnode.name.casefold(), ())
                  if mi not in used_target_meshes]
        if len(mcands) == 1:
            midx = mcands[0]
            owner = next((n.idx for n in tgt_nodes if n.meshIdx == midx), None)
            assignments[rslot] = (owner, midx)
            if owner is not None:
                used_target_nodes.add(owner)
                ref_slot_by_tgt_node.setdefault(owner, rslot)
            used_target_meshes.add(midx)

    # 3. Copy the reference hierarchy verbatim (preserving exact pivots, positions, rotations, links).
    out = Model3do(target.name)
    out.insertOffset = Vector3f(*reference.insertOffset) if copyInsertOffset else Vector3f(*target.insertOffset)
    out_nodes: List[Mesh3doNode] = []
    for rslot, rnode in enumerate(ref_nodes):
        node = Mesh3doNode(rnode.name)
        node.idx = rslot
        node.flags = rnode.flags
        node.type = rnode.type
        node.meshIdx = -1
        node.parentIdx = int(rnode.parentIdx)
        node.firstChildIdx = int(rnode.firstChildIdx)
        node.siblingIdx = int(rnode.siblingIdx)
        node.numChildren = int(rnode.numChildren)
        node.position = Vector3f(*rnode.position)
        node.rotation = Vector3f(*rnode.rotation)
        node.pivot = Vector3f(*rnode.pivot)
        out_nodes.append(node)

    # 4. Optionally append unmatched mesh-bearing target nodes, guarding slot 18.
    extra_nodes_added = []
    slot18_guard_inserted = False
    extra_assignments: Dict[int, Tuple[int, int]] = {}
    if keepExtraNodes:
        unmatched_tgt = [n for n in tgt_nodes if n.meshIdx >= 0 and n.idx not in used_target_nodes]
        if unmatched_tgt:
            if not 0 <= extraParent < len(out_nodes):
                raise ValueError(f'extraParent {extraParent} is outside reference hierarchy (0..{len(out_nodes) - 1})')
            for tnode in unmatched_tgt:
                if len(out_nodes) == SLOT_18:
                    guard = Mesh3doNode('$$$slot18_guard')
                    guard.idx = SLOT_18
                    guard.meshIdx = -1
                    guard.parentIdx = 0
                    guard.position = Vector3f(0.0, 0.0, 0.0)
                    guard.rotation = Vector3f(0.0, 0.0, 0.0)
                    guard.pivot = Vector3f(0.0, 0.0, 0.0)
                    out_nodes.append(guard)
                    slot18_guard_inserted = True
                new_slot = len(out_nodes)
                parent_slot = ref_slot_by_tgt_node.get(tnode.parentIdx, extraParent)
                extra = Mesh3doNode(tnode.name)
                extra.idx = new_slot
                extra.flags = tnode.flags
                extra.type = tnode.type
                extra.meshIdx = -1
                extra.parentIdx = parent_slot
                extra.position = Vector3f(*tnode.position)
                extra.rotation = Vector3f(*tnode.rotation)
                extra.pivot = Vector3f(*tnode.pivot)
                out_nodes.append(extra)
                ref_slot_by_tgt_node[tnode.idx] = new_slot
                extra_assignments[new_slot] = (tnode.idx, int(tnode.meshIdx))
                extra_nodes_added.append({'slot': new_slot, 'name': extra.name, 'parent': parent_slot,
                                          'source_slot': tnode.idx})
            _rebuild_links(out_nodes)

    out.meshHierarchy = out_nodes
    out_rest = restPose(out, vertices=False)

    # 5. Material table remapping & geoset mesh transplant.
    out_materials: List[str] = []
    mat_map: Dict[int, int] = {}

    def map_material(old_idx: int) -> int:
        if old_idx < 0 or old_idx >= len(target.materials):
            return -1
        if old_idx not in mat_map:
            name = target.materials[old_idx]
            if name in out_materials:
                mat_map[old_idx] = out_materials.index(name)
            else:
                mat_map[old_idx] = len(out_materials)
                out_materials.append(name)
        return mat_map[old_idx]

    all_assignments = {**assignments, **extra_assignments}
    num_geosets = len(target.geosets)
    out.geosets = [Model3doGeoSet() for _ in range(num_geosets)]
    matched_report = []

    for slot in sorted(all_assignments):
        t_node_idx, t_mesh_idx = all_assignments[slot]
        node = out_nodes[slot]
        new_mesh_idx = len(out.geosets[0].meshes)
        node.meshIdx = new_mesh_idx

        delta = np.eye(4, dtype=np.float64)
        if preserveGeometry and t_node_idx is not None and tgt_rest is not None:
            m_tgt = tgt_rest.meshFrames[t_node_idx]
            m_dst = out_rest.meshFrames[slot]
            delta = np.linalg.inv(m_dst) @ m_tgt

        for g_idx in range(num_geosets):
            src_meshes = target.geosets[g_idx].meshes
            src_mesh = src_meshes[t_mesh_idx] if t_mesh_idx < len(src_meshes) else target.geosets[0].meshes[t_mesh_idx]
            cloned = copy.deepcopy(src_mesh)
            cloned.idx = new_mesh_idx
            for face in cloned.faces:
                face.materialIdx = map_material(face.materialIdx)
            if preserveGeometry:
                _transform_mesh_in_place(cloned, delta)
            cloned.radius = _mesh_radius(cloned)
            out.geosets[g_idx].meshes.append(cloned)

        matched_report.append({
            'ref_slot': slot,
            'ref_node': node.name,
            'target_node_slot': t_node_idx,
            'target_node': tgt_nodes[t_node_idx].name if t_node_idx is not None else None,
            'target_mesh_idx': t_mesh_idx,
            'new_mesh_idx': new_mesh_idx,
            'pivot': [float(v) for v in node.pivot],
            'geometry_compensated': bool(preserveGeometry and not np.allclose(delta, np.eye(4), atol=1e-9)),
        })

    out.materials = out_materials

    # 6. Recompute world-space geometry radius in the transplanted pose.
    posed_out = restPose(out, vertices=True)
    all_verts = [v for v in posed_out.vertices.values() if len(v)]
    if all_verts:
        stacked = np.vstack(all_verts)
        # Measure distance from model origin (subtracting insertOffset because restPose adds insertOffset).
        shifted = stacked - np.array(tuple(out.insertOffset), dtype=np.float64)
        geom_radius = math.ceil(float(np.max(np.linalg.norm(shifted, axis=1))) * 1e6) / 1e6
    else:
        geom_radius = 0.0
    out.radius = float(reference.radius) if copyModelRadius else geom_radius

    unmatched_ref = [{'slot': i, 'name': n.name} for i, n in enumerate(ref_nodes) if i not in assignments]
    unmatched_target = [
        {'slot': n.idx, 'name': n.name, 'mesh_idx': int(n.meshIdx)}
        for n in tgt_nodes if n.meshIdx >= 0 and n.idx not in used_target_nodes
        and not (keepExtraNodes and n.idx in ref_slot_by_tgt_node)
    ]

    slot18_report = checkSlot18Safety(out, reference) if checkSlot18 else None
    ownership_report = auditSlotOwnership(reference, out, keys) if keys else None

    status = 'clear'
    if (slot18_report and not slot18_report['safe']) or (
            ownership_report and ownership_report['status'] == 'conflict'):
        status = 'warning'
    elif unmatched_target or (ownership_report and ownership_report['status'] == 'review'):
        status = 'review'

    report = {
        'status': status,
        'reference_nodes': len(ref_nodes),
        'output_nodes': len(out_nodes),
        'matched_count': len(assignments),
        'extra_nodes_added': extra_nodes_added,
        'slot18_guard_inserted': slot18_guard_inserted,
        'insert_offset': [float(v) for v in out.insertOffset],
        'radius': float(out.radius),
        'geometry_radius': float(geom_radius),
        'matched': matched_report,
        'unmatched_reference': unmatched_ref,
        'unmatched_target': unmatched_target,
        'slot_18': slot18_report,
        'slot_ownership': ownership_report,
    }
    return out, report


def transplantHierarchyFiles(
    targetPath: Union[Path, str],
    referencePath: Union[Path, str],
    outputPath: Union[Path, str],
    *,
    mapping: Optional[Mapping[Union[int, str], Union[int, str, None]]] = None,
    preserveGeometry: bool = True,
    keepExtraNodes: bool = False,
    extraParent: int = 0,
    copyInsertOffset: bool = True,
    copyModelRadius: bool = False,
    classicScalar21: bool = True,
    sortWalkableFacesFirst: bool = False,
    overwrite: bool = False,
) -> dict:
    """Load ``targetPath`` and ``referencePath``, transplant hierarchy/pivots, and write ``outputPath``."""
    out_path = Path(outputPath)
    if out_path.exists() and not overwrite:
        raise ValueError(f'Output file already exists (pass overwrite=True to replace): {out_path}')
    target_model, _ = load3do(targetPath)
    ref_model, _ = load3do(referencePath)
    transplanted, report = transplantHierarchy(
        target_model, ref_model, mapping=mapping, preserveGeometry=preserveGeometry,
        keepExtraNodes=keepExtraNodes, extraParent=extraParent,
        copyInsertOffset=copyInsertOffset, copyModelRadius=copyModelRadius,
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    save3do(transplanted, out_path, Model3doFileVersion.Version2_1,
            f"3DO model '{out_path.name}' (hierarchy transplanted from '{Path(referencePath).name}')",
            classicScalar21=classicScalar21, sortWalkableFacesFirst=sortWalkableFacesFirst)
    report['output'] = str(out_path)
    return report


def applyHierarchyTransplantToBlender(
    targetRoot,
    reference: Union[Model3do, Path, str],
    *,
    mapping: Optional[Mapping[Union[int, str], Union[int, str, None]]] = None,
    copyInsertOffset: bool = True,
    checkSlot18: bool = True,
    collection=None,
) -> dict:
    """Blender-hookable helper: re-parent target Blender mesh objects onto a reference 3DO hierarchy.

    Sets exact ``sith_model3do_hnode_idx``, ``sith_model3do_hnode_name``, ``sith_model3do_hnode_flags``,
    ``sith_model3do_hnode_type``, native ``3do_pivot`` offsets (``setObjNativePivot``), parent links,
    and wrapper ``INSERT OFFSET`` in one call without Notepad/ZED roundtrips.
    """
    import bpy
    import mathutils
    from .utils import objSetEulerRotation, setNativePivot

    ref_model = reference if isinstance(reference, Model3do) else load3do(reference)[0]
    if not ref_model.meshHierarchy:
        raise ValueError('Reference 3DO has an empty hierarchy')
    col = collection or bpy.context.collection

    # Gather all mesh objects under targetRoot.
    def collect_meshes(obj, acc):
        if obj.type == 'MESH':
            acc.append(obj)
        for child in obj.children:
            collect_meshes(child, acc)

    target_objs = []
    collect_meshes(targetRoot, target_objs)
    by_name = {}
    for obj in target_objs:
        hname = getattr(obj, 'sith_model3do_hnode_name', '') or _strip_order_prefix(obj.name)
        by_name.setdefault(hname.casefold(), obj)
        by_name.setdefault(_strip_order_prefix(obj.name).casefold(), obj)
        if obj.data is not None:
            by_name.setdefault(obj.data.name.casefold(), obj)

    explicit = {}
    if mapping:
        for rk, tv in mapping.items():
            rslot = _resolve_ref_key(ref_model, rk)
            if rslot in explicit:
                raise ValueError(f'Reference slot {rslot} is mapped more than once')
            if tv is None:
                explicit[rslot] = None
                continue
            if isinstance(tv, int) and not isinstance(tv, bool):
                matches = [o for o in target_objs if o.sith_model3do_hnode_idx == tv]
                if len(matches) != 1:
                    raise ValueError(f'Expected one Blender mesh at target slot {tv}, found {len(matches)}')
                chosen = matches[0]
            else:
                chosen = by_name.get(str(tv).casefold())
                if chosen is None:
                    raise ValueError(f'No Blender mesh object matched target {tv!r} for reference slot {rslot}')
            if chosen in explicit.values():
                raise ValueError(f'Blender object {chosen.name!r} is mapped more than once')
            explicit[rslot] = chosen

    wrapper = targetRoot
    if wrapper.type != 'EMPTY':
        wrapper = bpy.data.objects.new(f'{ref_model.name}_root', None)
        col.objects.link(wrapper)
    if copyInsertOffset:
        wrapper.location = mathutils.Vector(tuple(ref_model.insertOffset))

    slot_objs = {}
    matched = []
    used = {obj for obj in explicit.values() if obj is not None}
    for rslot, rnode in enumerate(ref_model.meshHierarchy):
        chosen = None
        if rslot in explicit:
            chosen = explicit[rslot]
        else:
            cand = by_name.get(rnode.name.casefold())
            if cand is not None and cand not in used:
                chosen = cand

        if chosen is not None:
            obj = chosen
            used.add(obj)
            matched.append({'ref_slot': rslot, 'ref_node': rnode.name, 'blender_object': obj.name,
                            'pivot': [float(v) for v in rnode.pivot]})
        else:
            obj = bpy.data.objects.new(f'{rslot:02d}_{rnode.name}', None)
            col.objects.link(obj)
        obj.sith_model3do_hnode_idx = rslot
        obj.sith_model3do_hnode_name = rnode.name
        obj.sith_model3do_hnode_flags = f'0x{int(rnode.flags):04X}'
        obj.sith_model3do_hnode_type = f'0x{int(rnode.type):05X}'
        obj.location = mathutils.Vector(tuple(rnode.position))
        objSetEulerRotation(obj, rnode.rotation)
        setNativePivot(obj, mathutils.Vector(tuple(rnode.pivot)))
        slot_objs[rslot] = obj

    for rslot, rnode in enumerate(ref_model.meshHierarchy):
        obj = slot_objs[rslot]
        obj.parent = slot_objs[rnode.parentIdx] if rnode.parentIdx >= 0 else wrapper

    # Build a lightweight Model3do representation for slot-18 safety reporting.
    probe = copy.deepcopy(ref_model)
    matched_slots = {m['ref_slot'] for m in matched}
    for n in probe.meshHierarchy:
        n.meshIdx = n.idx if n.idx in matched_slots else -1
    slot18 = checkSlot18Safety(probe, ref_model) if checkSlot18 else None
    return {
        'status': 'warning' if (slot18 and not slot18['safe']) else 'clear',
        'wrapper': wrapper.name,
        'reference_nodes': len(ref_model.meshHierarchy),
        'matched_count': len(matched),
        'insert_offset': [float(v) for v in ref_model.insertOffset],
        'matched': matched,
        'slot_18': slot18,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('target', type=Path, help='Target 3DO containing the meshes to transplant')
    parser.add_argument('reference', type=Path, help='Reference 3DO supplying hierarchy, pivots and INSERT OFFSET')
    parser.add_argument('output', type=Path, help='Destination 3DO path')
    parser.add_argument('--mapping', help='JSON object mapping reference slot/name -> target node/mesh name')
    parser.add_argument('--raw-geometry', action='store_true',
                        help='Keep target mesh vertices verbatim instead of compensating to reference world frames')
    parser.add_argument('--keep-extra-nodes', action='store_true',
                        help='Append unmatched mesh-bearing target nodes (auto-guarding slot 18)')
    parser.add_argument('--extra-parent', type=int, default=0,
                        help='Fallback parent slot for extra nodes (default: 0)')
    parser.add_argument('--keep-target-insert-offset', action='store_true',
                        help='Keep target INSERT OFFSET instead of copying reference INSERT OFFSET')
    parser.add_argument('--sort-walkable-first', action='store_true',
                        help='Write horizontal walkable faces (normal.z > 0.8) first')
    parser.add_argument('--overwrite', action='store_true', help='Allow overwriting an existing output file')
    args = parser.parse_args(argv)
    try:
        mapping = json.loads(args.mapping) if args.mapping else None
        if mapping is not None and not isinstance(mapping, dict):
            raise ValueError('--mapping must decode to a JSON object')
        if mapping is not None:
            # JSON object keys are always strings. Recognize canonical slot numbers.
            mapping = {(int(k) if k.isascii() and k.isdecimal() and k == str(int(k)) else k): v
                       for k, v in mapping.items()}
        with redirect_stdout(sys.stderr):
            report = transplantHierarchyFiles(
                args.target, args.reference, args.output, mapping=mapping,
                preserveGeometry=not args.raw_geometry, keepExtraNodes=args.keep_extra_nodes,
                extraParent=args.extra_parent, copyInsertOffset=not args.keep_target_insert_offset,
                sortWalkableFacesFirst=args.sort_walkable_first, overwrite=args.overwrite,
            )
        sys.stdout.write(json.dumps(report, indent=2) + '\n')
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        parser.error(str(exc))
    return int(report['status'] == 'warning')


if __name__ == '__main__':
    raise SystemExit(main())
