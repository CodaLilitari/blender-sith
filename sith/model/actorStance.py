# SPDX-License-Identifier: GPL-3.0-or-later
"""Stand an actor's model on the floor: the engine's stand height and a model origin raised to it.

JK keeps an actor at a fixed height above the floor it stands on. ``sithPhysics_GetThingHeight``
(also used when the actor attaches to the floor) takes the template's ``height`` when it is set,
else ``max(insert offset z, move size + 0.005)``. For actors and players the template's
``movesize`` is ignored (``THINGPARAM_MOVESIZE`` in ``sithThing_ParseThingArg`` returns early for
those types), so their move size is their ``size``. The engine draws the model at the thing's
position and does not use the insert offset for drawing: the insert offset only enters that
formula.

A model whose feet are at z = 0 therefore floats by the stand height unless its root is lowered by
the same amount. ``raiseOrigin`` sets the insert offset z to the stand height and lowers the root
node's rest position and every KEY entry of that node by the change, so in the thing's frame every
posed vertex moves by exactly the change. A companion model (``companionModel``) gets the same
change, so that it is still created at the body's position (``CreateThing`` offsets a new thing by
the difference of the two insert offsets).

Measured on the FoC Droideka NPC (Red, 2026-11-30): template size 0.08, the actor stood 0.085
above the floor in OpenJKDF2; with the origin raised to 0.085 its feet met the floor.

``sith.audit.ground.thingFloorHeight`` states the same engine rule from the model's side: the
floor's z in the posed frame, standing or crouching, for a move size the caller supplies. The
margin is taken from it here, so the rule is written once. ``actorStandHeight`` adds which move
size an actor has, and ``raiseOrigin`` is the edit that makes ``thingFloorHeight`` of the result
zero: ``thingFloorHeight(raiseOrigin(model, keys, actorStandHeight(size))[0], size) == 0``.
"""
import copy
from types import SimpleNamespace
from typing import List, Optional, Sequence, Tuple

from sith.types import Vector3f

from ..audit.ground import thingFloorHeight

__all__ = ['kStandMargin', 'actorStandHeight', 'raiseOrigin']

_kAtOrigin = SimpleNamespace(insertOffset=(0.0, 0.0, 0.0))

# sithPhysics_GetThingHeight: moveSize + 0.005. Read from thingFloorHeight: with no insert offset, a
# thing of move size 0 stands 0.005 above the floor.
kStandMargin = -thingFloorHeight(_kAtOrigin, 0.0)


def actorStandHeight(size: float, insertOffsetZ: float = 0.0, height: float = 0.0, *,
                     actor: bool = True, moveSize: Optional[float] = None) -> float:
    """Height above the floor at which the engine holds a thing: ``height`` if nonzero, else
    ``max(insertOffsetZ, move size + 0.005)``. For actors and players (``actor=True``) the move size
    is ``size``; for other types pass the template's ``moveSize`` (default: ``size``)."""
    if height:
        return float(height)
    move = size if actor or moveSize is None else moveSize
    return max(float(insertOffsetZ), -thingFloorHeight(_kAtOrigin, move))


def raiseOrigin(model, keys: Sequence = (), height: float = 0.0, *, root: int = 0) -> Tuple[object, List]:
    """Copies of ``model`` and ``keys`` with the insert offset z set to ``height`` and the root node
    lowered by the change, in its rest position and in every keyframe of that node in every KEY
    (matched by node number). Deltas, rotations and all other nodes are unchanged. Inputs are not
    changed."""
    nodes = model.meshHierarchy
    if not 0 <= root < len(nodes):
        raise ValueError(f'Root node {root} does not exist')
    if nodes[root].parentIdx != -1:
        raise ValueError(f'Node {root} is not a root node (parent {nodes[root].parentIdx})')
    io = model.insertOffset
    change = float(height) - float(io.z)
    newModel = copy.deepcopy(model)
    newModel.insertOffset = Vector3f(io.x, io.y, float(height))
    pos = newModel.meshHierarchy[root].position
    newModel.meshHierarchy[root].position = Vector3f(pos.x, pos.y, pos.z - change)
    newKeys = []
    for key in keys:
        k = copy.deepcopy(key)
        for node in k.nodes:
            if node.idx == root:
                for kf in node.keyframes:
                    p = kf.position
                    kf.position = Vector3f(p.x, p.y, p.z - change)
        newKeys.append(k)
    return newModel, newKeys
