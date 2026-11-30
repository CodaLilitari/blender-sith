# SPDX-License-Identifier: GPL-3.0-or-later
"""Animate more nodes than one puppet allows: split a model across a body and companion models.

The limit belongs to one puppet, not to one actor. These are the retail rules involved, as
reconstructed from JK.EXE 1.01 by OpenJKDF2:

- A puppet track keeps one entry per node in ``aCurKfNodeEntryNums[RDPUPPET_MAX_NODES]`` (64),
  so KEY tracks can drive node numbers 0 to 63 (``rdPuppet_BuildJointMatrices``; the bound check
  there is marked as added). ``rdPuppet_ClearTrackNodes`` clears one entry per hierarchy node with
  no bound in retail; the bound came with Grim Fandango. ``sith.audit.budget`` therefore keeps an
  animated model to 64 nodes.
- Any thing whose template has ``puppet=`` gets its own ``rdPuppet``, whatever its type
  (``sithThing_LoadEntry`` / ``sithPuppet_NewEntry``). A PUP needs no modes; a ``joints``
  section is enough (``sithAnimClass_LoadPupEntry``).
- ``CreateThing(template, marker)`` gives the new thing the marker's orientation and offsets its
  position by the difference of the two models' insert offsets (``sithThing_CreateThing``).
- ``AttachThingToThingEx(part, body, 0x8)`` attaches with ``SITH_ATTACH_NOMOVE``: whenever the
  body moves the engine puts the part at ``body.orient * offset + body.position``
  (``sithCollision_MoveThing``). It turns the part with the body only when the body's turn goes
  through ``sithCollision_RotateThing`` (physics rotation); ``SetThingLook`` and the AI's own turning
  write the body's orientation alone, so a COG that turns the body turns the part too.
- KEYs started in the same COG call advance on the same engine clock.

So a model with more nodes than 64 can be divided into parts that each stay within one puppet.
Every part keeps copies of the ancestors its nodes hang from (*carriers*): the same rest rows
without a mesh, driven by the same KEY tracks, entry for entry. Each part then poses its nodes
exactly as the whole model would. The parts share one insert offset, so a companion created on
the body appears at the body's origin.

``splitCompanions`` divides a model and its KEYs. ``companionPup``, ``companionTemplate`` and
``companionCog`` write the resources that create and play the companions; the COG is the one
used for the FoC Droideka's two models (Red, 2026-11-30), with the body's symbol name and the
number of companions as parameters.
"""
import copy
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence

__all__ = ['kPuppetNodeLimit', 'CompanionSplit', 'carrierChain', 'splitCompanions', 'companionPup',
           'companionTemplate', 'companionCog']

kPuppetNodeLimit = 64  # rdPuppetTrack.aCurKfNodeEntryNums[RDPUPPET_MAX_NODES]


@dataclass
class CompanionSplit:
    """Result of ``splitCompanions``; the body is entry 0 of every list."""
    models: List = field(default_factory=list)
    keys: List[List] = field(default_factory=list)       # per part, one per input KEY, same order
    nodeMaps: List[Dict[int, int]] = field(default_factory=list)  # per part: source node -> part node
    carriers: List[List[int]] = field(default_factory=list)       # per part: source nodes copied as carriers


def _ancestors(nodes, index: int) -> List[int]:
    chain, seen = [], set()
    parent = nodes[index].parentIdx
    while parent != -1:
        if parent in seen or not 0 <= parent < len(nodes):
            raise ValueError('Model hierarchy has an invalid parent chain')
        seen.add(parent)
        chain.append(parent)
        parent = nodes[parent].parentIdx
    return chain


def carrierChain(model, nodes: Iterable[int]) -> List[int]:
    """Ancestors of ``nodes`` that are not themselves in ``nodes``, in source order."""
    own = set(nodes)
    hierarchy = model.meshHierarchy
    found = set()
    for index in own:
        found.update(a for a in _ancestors(hierarchy, index) if a not in own)
    return sorted(found)


def _partModel(model, own: Sequence[int], carriers: Sequence[int], suffix: str):
    """A copy of ``model`` holding ``carriers`` (meshless) and ``own`` nodes, re-indexed."""
    part = copy.deepcopy(model)
    source = model.meshHierarchy
    keep = sorted(set(own) | set(carriers))
    nodeMap = {old: new for new, old in enumerate(keep)}
    usedMeshes = sorted({source[i].meshIdx for i in own if source[i].meshIdx >= 0})
    meshMap = {old: new for new, old in enumerate(usedMeshes)}
    for geoset, original in zip(part.geosets, model.geosets):
        geoset.meshes = [copy.deepcopy(original.meshes[m]) for m in usedMeshes if m < len(original.meshes)]
        for index, mesh in enumerate(geoset.meshes):
            mesh.idx = index
    nodes = []
    for old in keep:
        node = copy.deepcopy(source[old])
        node.idx = nodeMap[old]
        node.parentIdx = nodeMap.get(source[old].parentIdx, -1) if source[old].parentIdx >= 0 else -1
        node.meshIdx = meshMap[source[old].meshIdx] if old in own and source[old].meshIdx >= 0 else -1
        nodes.append(node)
    part.meshHierarchy = nodes
    part.reorderNodes(requireRoot=True)
    if suffix and part.name:
        stem, dot, ext = part.name.rpartition('.')
        part.name = (stem + suffix + dot + ext) if dot else part.name + suffix
    return part, nodeMap


def _partKey(key, nodeMap: Dict[int, int], count: int, markers: bool = True):
    part = copy.deepcopy(key)
    if not markers:
        part.markers = []
    tracks = []
    for track in key.nodes:
        if track.idx in nodeMap:
            moved = copy.deepcopy(track)
            moved.idx = nodeMap[track.idx]
            tracks.append(moved)
    part.nodes = sorted(tracks, key=lambda track: track.idx)
    part.numJoints = count
    return part


def splitCompanions(model, keys: Sequence = (), parts: Sequence[Sequence[int]] = (), *,
                    limit: int = kPuppetNodeLimit, suffixes: Optional[Sequence[str]] = None,
                    companionMarkers: bool = False) -> CompanionSplit:
    """Divide ``model`` and ``keys`` into a body (``parts[0]``) and companions.

    ``parts`` lists source node indices; every node belongs to exactly one part and the root to
    the body. Each part becomes a copy of the model with its own nodes, the carriers they need
    (ancestors owned by other parts, copied without their mesh), only the meshes its own nodes
    draw (in every geoset, re-indexed) and the whole material list, so face material indices stay
    valid. Rows keep their position, rotation, pivot, type and flags. Insert offset and radius are
    the source's. Each KEY is divided the same way: a part's KEY holds the tracks of its nodes and
    carriers, renumbered, with ``JOINTS`` set to the part's node count; the header and every entry
    are copied unchanged. Markers stay with the body: a companion's puppet would raise every marker
    (footsteps, sounds) a second time, so companion KEYs get none unless ``companionMarkers`` is set.
    ``suffixes`` (default ``''``, ``'_c1'``, ...) rename the parts.

    Raises ``ValueError`` when parts overlap, miss a node, put the root outside the body or exceed
    ``limit`` nodes including carriers. Inputs are not changed.
    """
    hierarchy = model.meshHierarchy
    count = len(hierarchy)
    if not parts:
        raise ValueError('Give at least the body part')
    seen: Dict[int, int] = {}
    for p, nodes in enumerate(parts):
        for index in nodes:
            if not 0 <= index < count:
                raise ValueError(f'Part {p} names node {index}, outside the model')
            if index in seen:
                raise ValueError(f'Node {index} is in parts {seen[index]} and {p}')
            seen[index] = p
    missing = [i for i in range(count) if i not in seen]
    if missing:
        raise ValueError(f'Nodes {missing[:8]} belong to no part')
    roots = [i for i, node in enumerate(hierarchy) if node.parentIdx == -1]
    if len(roots) != 1 or seen[roots[0]] != 0:
        raise ValueError('The model needs one root, in the body part')
    suffixes = list(suffixes) if suffixes is not None else [''] + ['_c%d' % i for i in range(1, len(parts))]
    result = CompanionSplit()
    for p, nodes in enumerate(parts):
        carriers = carrierChain(model, nodes)
        total = len(set(nodes)) + len(carriers)
        if total > limit:
            raise ValueError(f'Part {p} needs {total} nodes ({len(carriers)} carriers); the limit is {limit}')
        partModel, nodeMap = _partModel(model, nodes, carriers, suffixes[p])
        # reorderNodes keeps the source order, so nodeMap already matches the final indices.
        assert [n.name for n in partModel.meshHierarchy] == [hierarchy[i].name for i in sorted(nodeMap)]
        result.models.append(partModel)
        result.nodeMaps.append(nodeMap)
        result.carriers.append(carriers)
        result.keys.append([_partKey(key, nodeMap, len(nodeMap), markers=(p == 0 or companionMarkers)) for key in keys])
    return result


def companionPup(comment: str = '') -> str:
    """A PUP for a companion: no modes, a ``joints`` section only (every KEY comes from COG)."""
    lines = ['# ' + line if line else '#' for line in comment.splitlines()] if comment else []
    return '\r\n'.join(lines + ([''] if lines else []) + ['joints', 'end', ''])


def companionTemplate(name: str, model3d: str, puppet: str, base: str = 'none') -> str:
    """The level template line for a companion: a COG thing that never collides or moves itself."""
    return f'{name}  {base}  type=cog  model3d={model3d}  puppet={puppet}  collide=0  move=none'


def companionCog(bodyKeys: Sequence[str], companions: Sequence[dict], *, bodySymbol: str = 'body',
                 comment: str = '') -> str:
    """The COG that creates the companions on the body and plays every action on all of them.

    ``bodyKeys`` are the body's KEY file names, indexed by action number. ``companions`` lists
    ``{'template': name, 'keys': [...]}``, one KEY per action, in the same order. Attach the COG to
    the body in the level (its first non-local symbol is the body thing). ``SendMessageEx(cog,
    user0, action, priority, flags, 0)`` stops the previous tracks, starts the action on the body
    and every companion in the same call and returns the body's track. At startup each companion
    is created on the body and attached with ``0x8``; it is destroyed with the body.
    """
    if not bodyKeys or any(len(c['keys']) != len(bodyKeys) for c in companions):
        raise ValueError('Every companion needs one KEY per body action')
    multi = len(companions) > 1
    def nm(base, i):
        return f'{base}{i + 1}' if multi else base
    pad = 48
    sym = [f'thing       {bodySymbol}', '']
    for i, c in enumerate(companions):
        sym.append(f"template    {nm('partTpl', i)}={c['template']}".ljust(pad) + 'local')
    sym.append('')
    for a, k in enumerate(bodyKeys):
        sym.append(f'keyframe    body{a}={k}'.ljust(pad) + 'local')
    for i, c in enumerate(companions):
        for a, k in enumerate(c['keys']):
            name = f"{nm('part', i)}_{a}" if multi else f'part{a}'
            sym.append(f'keyframe    {name}={k}'.ljust(pad) + 'local')
    sym.append('')
    for i, _ in enumerate(companions):
        sym.append(f"thing       {nm('part', i)}=-1".ljust(pad) + 'local')
    sym.append('int         clip'.ljust(pad) + 'local')
    sym.append('int         bodyTrack=-1'.ljust(pad) + 'local')
    for i, _ in enumerate(companions):
        sym.append(f"int         {nm('partTrack', i)}=-1".ljust(pad) + 'local')
    sym.append('')
    sym += ['message     startup', 'message     user0', 'message     removed', 'message     killed']
    code = ['startup:']
    for i, _ in enumerate(companions):
        code += [f"    {nm('part', i)} = CreateThing({nm('partTpl', i)}, {bodySymbol});",
                 f"    AttachThingToThingEx({nm('part', i)}, {bodySymbol}, 0x8);"]
    code += ['    Return;', 'user0:', '    clip = GetParam(0);', f'    if (bodyTrack != -1) StopKey({bodySymbol}, bodyTrack, 0.0);']
    for i, _ in enumerate(companions):
        code.append(f"    if ({nm('partTrack', i)} != -1) StopKey({nm('part', i)}, {nm('partTrack', i)}, 0.0);")
    code.append(f'    bodyTrack = PlayKey({bodySymbol}, body0[clip], GetParam(1), GetParam(2));')
    for i, _ in enumerate(companions):
        first = f"{nm('part', i)}_0" if multi else 'part0'
        code.append(f"    {nm('partTrack', i)} = PlayKey({nm('part', i)}, {first}[clip], GetParam(1), GetParam(2));")
    code += ['    ReturnEx(bodyTrack);', '    Return;', 'removed:', 'killed:']
    for i, _ in enumerate(companions):
        code += [f"    if ({nm('part', i)} != -1) DestroyThing({nm('part', i)});", f"    {nm('part', i)} = -1;"]
    code += ['    Return;', 'end']
    head = ['# ' + line if line else '#' for line in comment.splitlines()] if comment else []
    return '\r\n'.join(head + ([''] if head else []) + ['symbols'] + sym + ['end', '', 'code'] + code + [''])
